#!/usr/bin/env python3
"""Score the production Wiki retrieval stack against the fixed SAG questions."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from raw_evidence import evidence_publication, evidence_revisions, persist_raw_evidence
from retrieval_index import index_path, raw_candidates, rebuild, source_candidates
from source_versions import publish_changes

_LOCATORS: dict[str, str] = {}


def _configure_hybrid(wiki: Path, locators: dict[str, str]) -> None:
    os.environ["LLM_WIKI_DIR"] = str(wiki)
    _LOCATORS.update(locators)


def _hybrid(question: str) -> list[str]:
    from query import multi_hop_search

    hits = multi_hop_search(question, limit=10, interactive_search=True)
    return [_LOCATORS[hit["id"]] for hit in hits if hit["id"] in _LOCATORS]


def _hybrid_case(case: dict) -> dict:
    from benchmark_knowledge import _evaluate

    return _evaluate([case], _hybrid)[0]


def _signature(passages: list[tuple[str, str, str]]) -> str:
    return hashlib.sha256("\n".join(key for key, _, _ in passages).encode()).hexdigest()


def _prepare(wiki: Path, passages: list[tuple[str, str, str]]) -> tuple[dict[str, str], dict]:
    marker = wiki / "source" / "benchmark-passages.json"
    signature = _signature(passages)
    if marker.is_file() and index_path(wiki).is_file():
        prepared = json.loads(marker.read_text(encoding="utf-8"))
        if prepared["signature"] == signature:
            return prepared["locators"], {**prepared["construction"], "reused": True}
    if wiki.exists():
        raise ValueError(f"Use a new Wiki directory for a different or incomplete corpus: {wiki}")
    # Stage on the same filesystem so only a complete, validated Wiki becomes visible.
    wiki.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=wiki.parent) as staging:
        scratch = Path(staging) / "wiki"
        locators, construction = _materialize(scratch, passages)
        scratch.rename(wiki)
        # Native projections store absolute paths and page stamps. Rebuild them at
        # the final path, after verifying corpus coverage and publication.
        started = perf_counter()
        rebuild(wiki, {}, evidence_revisions(wiki))
        construction["index_ms"] = (perf_counter() - started) * 1000
        marker.write_text(
            json.dumps(
                {
                    "signature": signature,
                    "locators": locators,
                    "construction": construction,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    return locators, {**construction, "reused": False}


def _materialize(
    wiki: Path,
    passages: list[tuple[str, str, str]],
) -> tuple[dict[str, str], dict]:
    grouped: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for key, title, body in passages:
        grouped[title].append((key, body))
    located = {}
    started = perf_counter()
    manifests = []
    for title, units in grouped.items():
        name = f"{title}.md"
        source_id = hashlib.sha256(name.encode()).hexdigest()[:24]
        text = "\n\n".join(
            f"## Page {i}\n\n# {title}\n\n{body}" for i, (_, body) in enumerate(units, 1)
        )
        bundle = persist_raw_evidence(text, name, wiki, source_id=source_id, staged=True)
        root = Path(bundle["raw_path"]).parent
        if bundle["locator_units_indexed"] != len(units):
            raise ValueError(f"Native ingestion altered the passage boundaries for {title!r}")
        manifests.append(root / "manifest.json")
        located.update(
            {
                f"source/evidence/{root.name}/pages/page-{i:04d}": key
                for i, (key, _) in enumerate(units, 1)
            }
        )

    def pointers() -> dict[str, bytes]:
        return {
            key: value
            for manifest in manifests
            for key, value in evidence_publication(wiki, manifest).items()
        }

    publish_changes(wiki, pointers)
    if len(located) != len(passages):
        raise ValueError("Native Wiki passage coverage differs from the source dataset")
    return located, {
        "source_documents": len(grouped),
        "passages": len(located),
        "ingest_publish_ms": (perf_counter() - started) * 1000,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("dataset", choices=("musique", "2wikimultihopqa", "hotpotqa"))
    parser.add_argument("--wiki", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--hybrid-limit", type=int, default=0)
    parser.add_argument("--hybrid-jobs", type=int, default=1)
    parser.add_argument(
        "--event-join", action="store_true", help="Evaluate the local event and entity index",
    )
    args = parser.parse_args()
    if not 0 <= args.hybrid_limit <= 1000:
        parser.error("--hybrid-limit must be between 0 and 1000")
    if not 1 <= args.hybrid_jobs <= 8:
        parser.error("--hybrid-jobs must be between 1 and 8")
    wiki = args.wiki.resolve()
    os.environ["LLM_WIKI_DIR"] = str(wiki)
    from benchmark_knowledge import _evaluate, _sag_material, _sag_reference, _summary
    from query import plan_query, rewrite_query

    cases, passages = _sag_material(args.data, args.dataset)
    ids, construction = _prepare(wiki, passages)
    print(f"{args.dataset}: {construction}", flush=True)

    def native(question: str) -> list[str]:
        variants = rewrite_query(question, plan_query(question), language_page_paths=())
        hits = raw_candidates(wiki, variants, limit=10)
        return [ids[hit["locator"]] for hit in hits]

    runs = {"llm_wiki_native_index": _evaluate(cases, native)}
    print(f"{args.dataset}: scored {len(cases)} native-index questions", flush=True)
    if args.event_join:
        from event_index import rebuild as rebuild_events

        construction["event_index"] = rebuild_events(wiki)

        def source(question: str) -> list[str]:
            variants = rewrite_query(question, plan_query(question), language_page_paths=())
            return [ids[item["locator"]] for item in source_candidates(wiki, variants, 10)]

        runs["llm_wiki_event_join"] = _evaluate(cases, source)
        print(f"{args.dataset}: scored {len(cases)} event-join questions", flush=True)
    if args.reference:
        runs["sag2_public_reference"] = _sag_reference(args.reference, args.dataset, cases)
        runs["agentic_sag2_public_reference"] = _sag_reference(
            args.reference, args.dataset, cases, agentic=True
        )
    if args.hybrid_limit:
        # Deterministically spread the sample over the entire dataset order.
        sample = [cases[i * len(cases) // args.hybrid_limit] for i in range(args.hybrid_limit)]
        if args.hybrid_jobs == 1:
            _configure_hybrid(wiki, ids)
            hybrid_rows = _evaluate(sample, _hybrid)
        else:
            with ProcessPoolExecutor(
                max_workers=args.hybrid_jobs,
                initializer=_configure_hybrid,
                initargs=(wiki, ids),
            ) as workers:
                hybrid_rows = []
                for row in workers.map(_hybrid_case, sample, chunksize=4):
                    hybrid_rows.append(row)
                    if len(hybrid_rows) % 100 == 0:
                        print(
                            f"{args.dataset}: scored {len(hybrid_rows)}/{len(sample)} "
                            "hybrid questions",
                            flush=True,
                        )
        runs["llm_wiki_hybrid"] = hybrid_rows
        if args.reference:
            runs["sag2_hybrid_sample_reference"] = _sag_reference(
                args.reference, args.dataset, sample
            )
        runs["llm_wiki_index_hybrid_sample"] = _evaluate(sample, native)
    report = {
        "dataset": args.dataset,
        "construction": construction,
        "hybrid_workers": args.hybrid_jobs,
        "summary": {name: _summary(rows) for name, rows in runs.items()},
        "runs": runs,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
