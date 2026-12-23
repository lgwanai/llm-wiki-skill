"""Comparable benchmark metrics and the evidence-gap path have stable contracts."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from scripts.benchmark_knowledge import PassageIndex, _evidence_metrics, _pageindex_answers
from scripts.benchmark_wiki_dialogue import _audit, _command_proof
from scripts.benchmark_wiki_native import _prepare
from scripts.query_once_evidence import exact_table_answer, indexed_task
from scripts.retrieval_index import raw_candidates


def test_passage_metrics_deduplicate_and_retain_all_evidence_measure() -> None:
    scores = _evidence_metrics({"a", "b"}, ["a", "a", "x", "b"])
    assert scores["Recall@2"] == 0.5
    assert scores["AllEvidence@2"] == 0
    assert scores["AllEvidence@5"] == 1


def test_expansion_recovers_a_passage_that_shares_only_the_bridge_name() -> None:
    pages = [
        ("seed", "Who designed the Indigo Canal", "It was designed by Margot Finch."),
        ("bridge", "Margot Finch", "Margot Finch first saw daylight at Dovewick."),
        *[(f"noise-{i}", "Indigo Canal", "Indigo Canal design and canal work.") for i in range(12)],
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        index = PassageIndex(db, pages)
        question = "Where was the designer of the Indigo Canal born?"
        assert "bridge" not in index.search(question)
        assert "bridge" in index.expand(question)


def test_native_benchmark_keeps_passages_and_reuses_the_verified_wiki(tmp_path: Path) -> None:
    wiki = tmp_path / "native-wiki"
    corpus = [
        ("first", "Canal handbook", "The upper canal uses the cobalt gate."),
        ("second", "Canal handbook", "The lower canal uses the jade gate."),
        ("third", "Harbor guide", "Vessels wait outside the harbor."),
    ]
    locators, build = _prepare(wiki, corpus)
    assert build["source_documents"] == 2 and build["passages"] == 3
    hits = raw_candidates(wiki, ["jade"], limit=2)
    assert [locators[hit["locator"]] for hit in hits] == ["second"]
    reused, metadata = _prepare(wiki, corpus)
    assert reused == locators and metadata["reused"]


def test_pageindex_comparison_keeps_missing_cases_in_the_denominator(tmp_path: Path) -> None:
    prediction = tmp_path / "prediction.json"
    one = {"doc_id": "a.pdf", "question": "Where?", "answer": "A", "answer_format": "String"}
    two = {**one, "question": "When?", "answer": "B"}
    prediction.write_text(json.dumps([{**one, "llm_judge": {"equivalent": True}}]))
    result = _pageindex_answers(prediction, [one, two])
    assert (result["questions"], result["correct"], result["errors"]) == (2, 1, 1)
    prediction.write_text(json.dumps([{**one, "answer": "different"}]))
    with pytest.raises(ValueError, match="reference answer mismatch"):
        _pageindex_answers(prediction, [one, two])


def test_dialogue_benchmark_checks_delivered_body_and_real_citation(tmp_path: Path) -> None:
    (tmp_path / "ref.md").write_text("A fact", encoding="utf-8")
    answer = "A fact [Reference](./ref.md)"
    proof = _command_proof(
        {
            "exitCode": 0,
            "command": "python query.py",
            "aggregatedOutput": "Building prefix dict from the default dictionary ...\n"
            f"Prefix dict has been built successfully.\n{answer}\n\nVerification: pass\n",
        }
    )
    case = {"facts": ["A fact"], "sources": ["ref.md"]}
    assert _audit(answer, proof, case, tmp_path)["passed"]
    from scripts.query_display import VERIFIED_REPLY_HEADER

    marked = _command_proof({
        "exitCode": 0,
        "command": "python query.py",
        "aggregatedOutput": f"Copy the verified reply.\n{VERIFIED_REPLY_HEADER}\n{answer}\n"
        "\nVerification: pass\n",
    })
    assert _audit(answer, marked, case, tmp_path)["exact_markdown"]
    assert not _audit(answer.replace("Reference", "Invented"), proof, case, tmp_path)["passed"]
    assert (
        _command_proof(
            {
                "exitCode": 0,
                "command": "query.py",
                "aggregatedOutput": "pyenv: cannot rehash: shims aren't writable\n"
                f"{answer}\nVerification: pass\n",
            }
        )
        == answer
    )


def test_ordered_exits_must_be_contiguous_and_explicit() -> None:
    question = "测试移交的步骤和退出条件是什么？"
    body = (
        "## 测试移交\n"
        "第一级：现场陪同。退出条件：客户能独立完成测试。\n"
        "第二级：旁路观察。退出条件：客户独立修复故障。\n"
        "第三级：升级支持。"
    )
    task = {
        "synthesis_query": question,
        "sources": [{"id": "handoff"}],
        "evidence": {"handoff": body},
    }
    assert len(exact_table_answer(task)) == 3
    assert not exact_table_answer({**task, "synthesis_query": f"准备哪些材料，{question}"})
    task["evidence"]["handoff"] = body.replace("退出条件：客户独立修复故障。", "")
    assert not exact_table_answer(task)
    task["evidence"]["handoff"] = body.replace("第二级", "第四级")
    assert not exact_table_answer(task)


def test_indexed_lookup_reserves_evidence_discovered_by_missing_field(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import retrieval_index
    from raw_evidence import evidence_revisions, persist_raw_evidence

    wiki = tmp_path / ".wiki"
    question = "部署复盘，验证移交的步骤和退出条件是什么？"
    body = (
        "# 操作手册\n\n## 验证移交\n"
        "第一级：模拟交接。退出条件：客户独立完成检查。\n"
        "第二级：客户运行。退出条件：客户自行处理异常。\n"
        "第三级：退出与升级支持。"
    )
    for title in ("部署复盘", "部署复盘补记", "部署复盘培训"):
        persist_raw_evidence(
            f"# {title}\n\n验证移交的步骤和退出条件见《操作手册》。", f"{title}.md", wiki
        )
    persist_raw_evidence(body, "操作手册.md", wiki)
    retrieval_index.rebuild(wiki, {}, evidence_revisions(wiki))
    candidates = retrieval_index.raw_candidates(wiki, ["验证移交 退出条件"])
    appendix = next(row for row in candidates if row["title"] == "操作手册")
    distractors = [row for row in candidates if row["title"] != "操作手册"]
    monkeypatch.setattr(
        retrieval_index,
        "raw_candidates",
        lambda _, variants, limit=24: [appendix] if "操作手册 " in variants[0] else distractors,
    )
    baseline = indexed_task(question, wiki, expand_missing=False)
    improved = indexed_task(question, wiki)
    assert baseline and improved
    assert not exact_table_answer(baseline)
    assert [item.text for item in exact_table_answer(improved)] == body.splitlines()[-3:]


def test_agentic_reference_checks_digest_before_reading_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import benchmark_knowledge as bench

    folder = tmp_path / "sag2/results/agentic/fixture"
    folder.mkdir(parents=True)
    path = folder / "questions.jsonl"
    path.write_text("{}\n", encoding="utf-8")
    protocol = tmp_path / "protocol.json"
    protocol.write_text(json.dumps({"datasets": {"fixture": {"agentic_sha256": "wrong"}}}))
    monkeypatch.setattr(bench, "_PROTOCOL", protocol)
    with pytest.raises(ValueError, match="pinned SAG2"):
        bench._sag_reference(tmp_path, "fixture", [], agentic=True)
