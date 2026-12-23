#!/usr/bin/env python3
"""Reproduce SAG passage and PageIndex document-scoped evidence benchmarks."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from statistics import mean
from time import perf_counter
from typing import Any
from urllib.request import urlretrieve

from benchmark import _percentile
from benchmark_pageindex import case_key, load_dataset, sha256_file, validate_official_dataset
from evidence_hops import bridge_terms, explicit_goals, interleave
from retrieval_index import _raw_tokens

_ROOT = Path(__file__).resolve().parents[1]
_PROTOCOL = _ROOT / "evals" / "knowledge_benchmarks" / "sag.json"
_KS = (1, 2, 5, 10)


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _fingerprint(title: str, body: str) -> str:
    return hashlib.sha256(f"{title.strip()}\n{body}".encode()).hexdigest()


def _evidence_metrics(gold: set[str], ranked: list[str]) -> dict[str, float]:
    if not gold:
        raise ValueError("Evidence questions require a nonempty reference set")
    ranked = list(dict.fromkeys(ranked))
    result = {}
    for k in _KS:
        found = gold.intersection(ranked[:k])
        result[f"Recall@{k}"] = len(found) / len(gold)
        result[f"AllEvidence@{k}"] = float(found == gold)
    return result


def _latency(values: list[float]) -> dict | None:
    if not values:
        return None
    return {"mean": mean(values), "p50": _percentile(values, 0.5), "p95": _percentile(values, 0.95)}


def _summary(rows: list[dict]) -> dict:
    return {
        "questions": len(rows),
        "errors": sum(bool(row.get("error")) for row in rows),
        "evidence": {
            name: mean(row["metrics"][name] for row in rows) for name in rows[0]["metrics"]
        },
        "latency_ms": _latency(
            [row["latency_ms"] for row in rows if row["latency_ms"] is not None]
        ),
        "timed_questions": sum(row["latency_ms"] is not None for row in rows),
    }


class PassageIndex:
    """Build a scoped, in-memory FTS5 index using the Wiki tokenizer and field weights."""

    def __init__(self, db: sqlite3.Connection, passages: list[tuple[str, str, str]]) -> None:
        self.db = db
        self.passages = {identifier: (title, body) for identifier, title, body in passages}
        self.db.execute("CREATE VIRTUAL TABLE passages USING fts5(id UNINDEXED, title, body)")
        self.db.executemany(
            "INSERT INTO passages VALUES (?,?,?)",
            (
                (key, " ".join(_raw_tokens(title)), " ".join(_raw_tokens(body)))
                for key, (title, body) in self.passages.items()
            ),
        )

    @staticmethod
    def _phrase(text: str) -> str:
        return '"' + " ".join(_raw_tokens(text)) + '"'

    def search(self, question: str, *, phrase: str = "", limit: int = 10) -> list[str]:
        words = list(dict.fromkeys(token for token in _raw_tokens(question) if len(token) > 1))[:72]
        expression = " OR ".join(f'"{word}"' for word in words)
        if phrase:
            expression = (
                f"{self._phrase(phrase)} AND ({expression})" if expression else self._phrase(phrase)
            )
        if not expression:
            return []
        return [
            row[0]
            for row in self.db.execute(
                "SELECT id FROM passages WHERE passages MATCH ? "
                "ORDER BY bm25(passages, 0, 4.5, 1), rowid LIMIT ?",
                (expression, limit),
            )
        ]

    def count(self, term: str) -> int:
        return self.db.execute(
            "SELECT count(*) FROM passages WHERE passages MATCH ?",
            (self._phrase(term),),
        ).fetchone()[0]

    def expand(self, question: str) -> list[str]:
        initial = self.search(question)
        goals = explicit_goals(question)
        focused = [self.search(goal.query, limit=5) for goal in goals]
        if not goals and initial:
            terms = bridge_terms(question, (self.passages[key] for key in initial[:3]), self.count)
            focused = [self.search(f"{term} {question}", phrase=term, limit=5) for term in terms]
        return interleave(([key] for key in initial[:3]), 3) + interleave(
            (
                [key for key in ranked if key not in initial[:3]]
                for ranked in [initial[3:], *focused]
            ),
            7,
        )


def _evaluate(cases: list[dict], search: Callable[[str], list[str]]) -> list[dict]:
    rows = []
    for case in cases:
        started = perf_counter()
        error = None
        try:
            ranked = search(case["question"])
        except sqlite3.Error as exc:
            ranked, error = [], str(exc)
        elapsed = (perf_counter() - started) * 1000
        rows.append(
            {
                "id": case["id"],
                "ranked": ranked,
                "metrics": _evidence_metrics(case["gold"], ranked),
                "latency_ms": elapsed,
                "error": error,
            }
        )
    return rows


def _sag_material(root: Path, dataset: str) -> tuple[list[dict], list[tuple[str, str, str]]]:
    protocol = _read(_PROTOCOL)["datasets"][dataset]
    questions = root / f"{dataset}.json"
    corpus = root / f"{dataset}_corpus.json"
    for path, expected in zip((questions, corpus), protocol["sha256"], strict=True):
        if sha256_file(path) != expected:
            raise ValueError(f"{path} does not match the pinned SAG question set or corpus")
    passages = list(
        dict.fromkeys(
            (_fingerprint(row["title"], row["text"]), row["title"].strip(), row["text"])
            for row in _read(corpus)
        )
    )
    cases = []
    for row in _read(questions):
        if dataset == "musique":
            evidence = [
                (p["title"], p["paragraph_text"]) for p in row["paragraphs"] if p["is_supporting"]
            ]
        else:
            titles = {fact[0] for fact in row["supporting_facts"]}
            separator = "" if dataset == "hotpotqa" else " "
            evidence = [
                (title, separator.join(body)) for title, body in row["context"] if title in titles
            ]
        cases.append(
            {
                "id": row.get("_id", row.get("id")),
                "question": row["question"].strip(),
                "gold": {_fingerprint(title, body) for title, body in evidence},
            }
        )
    ids = {key for key, _, _ in passages}
    if (
        len(cases) != 1000
        or len({row["id"] for row in cases}) != 1000
        or len(ids) != protocol["passages"]
    ):
        raise ValueError(f"Unexpected case or corpus cardinality for {dataset}")
    if any(not row["gold"] or not row["gold"].issubset(ids) for row in cases):
        raise ValueError(f"Missing reference passage for {dataset}")
    return cases, passages


def _sag_reference(
    root: Path, dataset: str, cases: list[dict], *, agentic: bool = False,
) -> list[dict]:
    result_dir = "controls/sag2_h2" if dataset == "musique" else f"benchmarks/{dataset}"
    if agentic:
        result_dir = f"agentic/{dataset}"
    path = root / "sag2" / "results" / result_dir / "questions.jsonl"
    digest = "agentic_sha256" if agentic else "reference_sha256"
    expected = _read(_PROTOCOL)["datasets"][dataset][digest]
    if sha256_file(path) != expected:
        raise ValueError(f"{path} does not match the pinned SAG2 result records")
    records = _lines(path)
    by_id = {row.get("dataset_sample_id", row.get("id")): row for row in records}
    if len(by_id) != 1000 or len(records) != 1000:
        raise ValueError(f"Wrong reference coverage in {path}")
    rows = []
    for case in cases:
        record = by_id[case["id"]]
        ranked = [hashlib.sha256(value.encode()).hexdigest() for value in record["retrieved_docs"]]
        measured = _evidence_metrics(case["gold"], ranked)
        published = {**record["metrics"], **record.get("all_evidence_metrics", {})}
        if any(abs(measured[key] - score) > 1e-10 for key, score in published.items()):
            raise ValueError(f"Reference metric mismatch for {case['id']}")
        rows.append({"id": case["id"], "ranked": ranked, "metrics": measured, "latency_ms": None})
    return rows


def _sag_external(path: Path, all_cases: list[dict], selected: list[dict]) -> list[dict]:
    records = _lines(path) if path.suffix == ".jsonl" else _read(path)
    by_case = {row["id"]: row for row in all_cases}
    predictions = {}
    for row in records:
        key = row.get("dataset_sample_id", row.get("id"))
        if key not in by_case or key in predictions:
            raise ValueError(f"Unknown or duplicate question id in {path}: {key}")
        if row.get("question", by_case[key]["question"]).strip() != by_case[key]["question"]:
            raise ValueError(f"Question text mismatch in {path}: {key}")
        predictions[key] = row

    scored = []
    for case in selected:
        record = predictions.get(case["id"], {})
        elapsed = record.get("retrieval_latency_ms")
        if elapsed is not None and (not math.isfinite(elapsed) or elapsed < 0):
            raise ValueError(f"Invalid retrieval_latency_ms in {path}: {case['id']}")
        error = record.get("error") or ("missing_prediction" if not record else None)
        ranked = (
            []
            if error
            else [hashlib.sha256(doc.encode()).hexdigest() for doc in record["retrieved_docs"]]
        )
        scored.append(
            {
                "id": case["id"],
                "ranked": ranked,
                "metrics": _evidence_metrics(case["gold"], ranked),
                "latency_ms": elapsed,
                "error": error,
            }
        )
    return scored


def run_sag(args: argparse.Namespace) -> dict:
    protocol = _read(_PROTOCOL)
    cases, passages = _sag_material(args.data, args.dataset)
    selected = cases[: args.limit]
    started = perf_counter()
    with closing(sqlite3.connect(":memory:")) as db:
        index = PassageIndex(db, passages)
        indexing_ms = (perf_counter() - started) * 1000
        runs = {
            "wiki_bm25": _evaluate(selected, index.search),
            "wiki_local_expansion": _evaluate(selected, index.expand),
        }
    if args.reference:
        runs["sag2_published_records"] = _sag_reference(args.reference, args.dataset, selected)
        runs["agentic_sag2_published_records"] = _sag_reference(
            args.reference, args.dataset, selected, agentic=True
        )
    for name, path in args.external:
        if name in runs:
            raise ValueError(f"Duplicate benchmark run name: {name}")
        runs[name] = _sag_external(Path(path), cases, selected)
    result = _report(f"sag/{args.dataset}", runs)
    result.update(
        passage_count=len(passages),
        local_indexing_ms=indexing_ms,
        data_revision=protocol["data_revision"],
        published_reference_commit=protocol["reference_commit"] if args.reference else None,
        original_sag_paper=protocol["datasets"][args.dataset]["original_sag_paper"]
        if len(selected) == 1000
        else None,
    )
    return result


def prepare_sag(args: argparse.Namespace) -> dict:
    protocol = _read(_PROTOCOL)
    args.data.mkdir(parents=True, exist_ok=True)
    files = []
    for dataset, spec in protocol["datasets"].items():
        for suffix, expected in zip((".json", "_corpus.json"), spec["sha256"], strict=True):
            target = args.data / f"{dataset}{suffix}"
            if target.exists() and sha256_file(target) != expected:
                raise ValueError(f"Existing file does not match the pinned dataset: {target}")
            if not target.exists():
                url = f"{protocol['data_repo']}/resolve/{protocol['data_revision']}/{target.name}"
                with tempfile.TemporaryDirectory(dir=args.data) as staging:
                    pending = Path(staging) / target.name
                    urlretrieve(url, pending)
                    if sha256_file(pending) != expected:
                        raise ValueError(f"Downloaded content did not match {target.name}")
                    pending.replace(target)
            files.append(str(target))
    return {"data_revision": protocol["data_revision"], "files": files}


def _pdf_pages(path: Path) -> list[tuple[str, str, str]]:
    completed = subprocess.run(
        ["pdftotext", "-layout", str(path), "-"],
        check=True,
        capture_output=True,
        text=True,
    )
    pages = completed.stdout.split("\f")
    if not pages[-1].strip():
        pages.pop()
    return [(str(n), f"Page {n}", body) for n, body in enumerate(pages, 1)]


def _pageindex_answers(path: Path, cases: list[dict]) -> dict:
    source = _read(path)
    by_case = {case_key(row): row for row in source}
    if len(by_case) != len(source):
        raise ValueError(f"Duplicate PageIndex prediction cases in {path}")
    if set(by_case) - {case_key(row) for row in cases}:
        raise ValueError(f"Unrecognized PageIndex prediction cases in {path}")
    rows, models, latencies = [], set(), []
    for case in cases:
        row = by_case.get(case_key(case), {})
        if row and (row.get("answer"), row.get("answer_format")) != (
            case["answer"],
            case["answer_format"],
        ):
            raise ValueError(f"PageIndex reference answer mismatch in {path}: {case_key(case)}")
        judge = row.get("llm_judge") or {}
        if not isinstance(judge, dict):
            raise ValueError(f"Invalid semantic judge verdict in {path}")
        verdict = judge.get("equivalent")
        if verdict is not None and not isinstance(verdict, bool):
            raise ValueError(f"Nonboolean semantic judge verdict in {path}")
        if row.get("query_seconds") is not None:
            latencies.append(float(row["query_seconds"]) * 1000)
        if model := row.get("chat_model"):
            models.add(str(model))
        rows.append(
            {
                "doc_id": case["doc_id"],
                "question": case["question"],
                "verdict": verdict,
                "error": not bool(row) or bool(row.get("error")),
            }
        )
    return {
        "questions": len(cases),
        "judged": sum(row["verdict"] is not None for row in rows),
        "correct": sum(row["verdict"] is True and not row["error"] for row in rows),
        "errors": sum(row["error"] for row in rows),
        "latency_ms": _latency(latencies),
        "models": sorted(models),
        "predictions": str(path),
        "rows": rows,
    }


def run_pageindex(args: argparse.Namespace) -> dict:
    validate_official_dataset(args.data)
    questions, documents = load_dataset(args.data)
    expected_counts = {row["doc_id"]: row["pages"] for row in documents}
    runs: dict[str, list[dict]] = {"wiki_bm25": [], "wiki_local_expansion": []}
    indexing_ms = 0.0
    for doc_id in dict.fromkeys(row["doc_id"] for row in questions):
        started = perf_counter()
        pages = _pdf_pages(args.data / "documents" / doc_id)
        if len(pages) != expected_counts[doc_id]:
            raise ValueError(
                f"PDF extraction page count differs from the source manifest: {doc_id}"
            )
        cases = [
            {
                "id": f"{i}:{doc_id}",
                "question": row["question"],
                "gold": {str(page) for page in json.loads(row["evidence_pages"])},
            }
            for i, row in enumerate(questions)
            if row["doc_id"] == doc_id
        ]
        with closing(sqlite3.connect(":memory:")) as db:
            index = PassageIndex(db, pages)
            indexing_ms += (perf_counter() - started) * 1000
            runs["wiki_bm25"].extend(_evaluate(cases, index.search))
            runs["wiki_local_expansion"].extend(_evaluate(cases, index.expand))
    result = _report("pageindex-oss", runs)
    result.update(documents=len(documents), local_indexing_ms=indexing_ms)
    result["answer_runs"] = {
        name: _pageindex_answers(Path(path), questions) for name, path in args.answers
    }
    result["pageindex_published_answers"] = _read(args.data / "results.json")
    return result


def _report(suite: str, runs: dict[str, list[dict]]) -> dict:
    return {
        "suite": suite,
        "local_latency_scope": "warm retrieval to ranked evidence, sequential",
        "summary": {name: _summary(rows) for name, rows in runs.items()},
        "rows": runs,
    }


def _name_path(value: str) -> tuple[str, str]:
    name, separator, path = value.partition("=")
    if not separator or not name or not path:
        raise argparse.ArgumentTypeError("Supply NAME=PATH")
    return name, path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="suite", required=True)
    prepare = commands.add_parser("prepare-sag", help="Download the pinned SAG benchmark material")
    prepare.add_argument("data", type=Path)
    prepare.set_defaults(run=prepare_sag)
    sag = commands.add_parser("sag")
    sag.add_argument("data", type=Path, help="Pinned Hugging Face benchmark files")
    sag.add_argument("--dataset", required=True, choices=tuple(_read(_PROTOCOL)["datasets"]))
    sag.add_argument("--reference", type=Path, help="Pinned official SAG-Benchmark checkout")
    sag.add_argument(
        "--external", type=_name_path, action="append", default=[], metavar="NAME=PATH"
    )
    sag.add_argument("--limit", type=int, default=1000)
    sag.set_defaults(run=run_sag)
    pageindex = commands.add_parser("pageindex")
    pageindex.add_argument("data", type=Path, help="Pinned PageIndex-OSS-Benchmark checkout")
    pageindex.add_argument("--answers", type=_name_path, action="append", default=[])
    pageindex.set_defaults(run=run_pageindex)
    for command in (prepare, sag, pageindex):
        command.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.suite == "sag" and not 1 <= args.limit <= 1000:
        parser.error("--limit must be between 1 and 1000")
    try:
        result = args.run(args)
    except (
        KeyError,
        OSError,
        RuntimeError,
        ValueError,
        sqlite3.Error,
        subprocess.CalledProcessError,
    ) as exc:
        parser.exit(2, f"Benchmark error: {exc}\n")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(
        json.dumps(
            {key: value for key, value in result.items() if key != "rows"},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
