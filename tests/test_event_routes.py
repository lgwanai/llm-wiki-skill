"""Independent fixtures for scoped and verifiable cross-document retrieval."""

import json
import sqlite3
from pathlib import Path

import pytest

from scripts.event_facts import witnessed_aliases
from scripts.event_index import current_index, index_path, rebuild
from scripts.event_query import search
from scripts.raw_evidence import persist_raw_evidence


def _library(wiki: Path) -> dict[str, str]:
    originals = {
        "Amber Pump": "Amber Pump must be calibrated annually. "
        "Amber Pump is inspected by Grey Vale only in 2025. "
        "Amber Pump is not inspected by Red Hill. "
        "Amber Pump is inspected by BO only in 2026.",
        "Blue Office": "Blue Office (BO) delegates inspection to Plum Lab.",
        "Plum Lab": "Plum Lab registers samples with Summit Registry.",
        "Summit Registry": "The archive code is SR-875. Summit Registry refers to Blue Office.",
        "Grey Vale": "Archive code is GV-7.",
        "Red Hill": "Archive code is RH-8.",
        **{f"Reference {i}": "Inspection archive code for calibrated pumps." for i in range(12)},
    }
    for index, (title, body) in enumerate(originals.items()):
        persist_raw_evidence(
            f"# {title}\n\n{body}", title + ".md", wiki, source_id=f"{index+1:024x}"
        )
    rebuild(wiki)
    return originals


def test_relation_is_a_literal_and_keeps_its_condition(tmp_path: Path) -> None:
    originals = _library(tmp_path)
    with current_index(tmp_path) as db:
        rows = db.execute("""SELECT r.* FROM reference_edges r JOIN events e ON r.event_id=e.id
                      JOIN locators l ON l.id=e.locator_id WHERE l.title='Amber Pump'""")
        relations = {row["surface"]: row for row in rows}
    assert relations["Red Hill"]["negative"]
    edge = relations["BO"]
    assert edge["target"] == "blue office"
    assert edge["direction"] == "reverse" and edge["predicate"] == "inspected"
    assert edge["qualifier"].endswith("only in 2026.")
    start = edge["start"]
    assert ("# Amber Pump\n\n" + originals["Amber Pump"])[start : start + 2] == "BO"
    assert not witnessed_aliases(
        "Blue Office", "Blue Office appoints Glen Ford, also known as Taxi."
    )
    assert ("雪", "舟") in witnessed_aliases("北辰中心", "北辰中心（又名“雪舟”）")


def test_residual_path_preserves_each_original_within_limit(tmp_path: Path) -> None:
    originals = _library(tmp_path)
    q = "What is the archive code of the inspection registry of Amber Pump in 2026?"
    hits = search(tmp_path, [q], [], 10)
    assert len(hits) == len({h["locator"] for h in hits}) <= 10
    terminal = next(h for h in hits if h["title"] == "Summit Registry")
    pages = {h["locator"]: h["title"] for h in hits}
    assert [pages[s["from"]] for s in terminal["neighborhood_path"]] == [
        "Amber Pump",
        "Blue Office",
        "Plum Lab",
    ]
    assert "SR-875" in terminal["text"]
    for h in hits:
        assert (
            h["text"] == ("# " + h["title"] + "\n\n" + originals[h["title"]])[h["start"] : h["end"]]
        )
        for step in h.get("neighborhood_path", []):
            assert step["to"] in pages and step["from"] in pages
            assert step["surface"] not in {"Red Hill", "Grey Vale"}
    allowed = tuple(h["bundle"] for h in hits if h["title"] != "Plum Lab")
    scoped = search(tmp_path, [q], [], 10, bundles=allowed)
    assert all(h["bundle"] in allowed for h in scoped)
    assert not any(
        s["surface"] == "Plum Lab" for h in scoped for s in h.get("neighborhood_path", [])
    )


def test_legacy_index_keeps_original_retrieval(tmp_path: Path) -> None:
    _library(tmp_path)
    with sqlite3.connect(index_path(tmp_path)) as db:
        db.executescript("DROP TABLE reference_edges; DROP TABLE topic_pages;")
    hits = search(tmp_path, ["How is Amber Pump calibrated?"], [], 10)
    assert hits and not any("neighborhood_path" in h for h in hits)


def test_dialogue_does_not_certify_an_isolated_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from query_once_evidence import Passage, route_options

    from scripts import query_once
    from scripts.raw_evidence import evidence_revisions
    from scripts.retrieval_index import rebuild as index_sources

    query = query_once.query
    wiki = tmp_path / ".wiki"
    _library(wiki)
    index_sources(wiki, {}, evidence_revisions(wiki))
    monkeypatch.setattr(query, "WIKI_DIR", wiki)
    monkeypatch.setattr(query, "get_project_root", lambda: tmp_path)
    q = "What is the archive code of the inspection registry of Amber Pump in 2026?"
    answer = query._indexed_dialogue_answer(q, client_verifies=True)
    assert answer and answer["task_kind"] == "selection"
    path = Path(answer["answer_task"])
    try:
        task = json.loads(path.read_text())
        packet = {k: Passage(**v) for k, v in task["selection_packet"].items()}
        choices = [group[0] for group in route_options(task, packet).values()]
        assert len(choices) == 4
        partial = query.verify_agent_answer(path, choices[-1], limit_retries=True)
        assert partial["verification"]["reason"] == "selection_missing_goals"
        assert partial["retry_allowed"]
        verified = query.verify_agent_answer(path, " ".join(choices), limit_retries=True)
        assert verified["verification"]["status"] == "pass"
        assert "SR-875" in verified["answer"] and verified["answer"].count("](./") >= 4
    finally:
        path.unlink(missing_ok=True)


def test_chinese_qualified_alias_and_ambiguous_titles(tmp_path: Path) -> None:
    for number, (title, text) in enumerate(
        [
            ("镜湖月报", "仅限2024年，镜湖月报由云帆中心审核。镜湖月报引用灯塔。"),
            ("云帆中心", "云帆中心的负责人是李青。"),
            ("灯塔 (索引)", "第一本册子。"),
            ("灯塔 (年表)", "第二本册子。"),
        ]
    ):
        persist_raw_evidence(
            f"# {title}\n\n{text}", title + ".md", tmp_path, source_id=f"{number+1:024x}"
        )
    rebuild(tmp_path)
    with current_index(tmp_path) as db:
        rows = db.execute("SELECT * FROM reference_edges").fetchall()
        assert len(rows) == 1
        assert rows[0]["predicate"] == "审核" and rows[0]["direction"] == "reverse"
    hits = search(tmp_path, ["2025年镜湖月报的审核单位的负责人是谁？"], [], 5)
    assert not any(h.get("neighborhood_path") for h in hits)


def test_coverage_preserves_chain_and_replaces_only_redundant_tail() -> None:
    from scripts.event_routes import cover

    def hit(name: str, text: str) -> dict:
        return {"locator": name, "title": name, "text": text, "score": 1.0}

    ranked = [
        hit("Root", "North plant inspection"),
        hit("End", "Annual review"),
        hit("Copy", "North plant inspection"),
        hit("Bridge", "Annual review"),
    ]
    ranked[1]["event_path"] = [{"locator": "Bridge"}]
    ranked[1]["neighborhood_path"] = [{"from": "Bridge", "to": "End"}]
    added = hit("Annex", "Orange badge holders only")
    result = cover(ranked, [added], "North plant inspection annual review orange badge", 4)
    assert [r["locator"] for r in result] == ["Root", "End", "Annex", "Bridge"]


def test_single_event_path_must_fit_the_requested_limit(tmp_path: Path) -> None:
    _library(tmp_path)
    query = "What is the archive code of the inspection registry of Amber Pump in 2026?"
    for limit in range(1, 6):
        hits = search(tmp_path, [query], [], limit)
        assert len(hits) <= limit
        available = {h["locator"] for h in hits}
        for item in hits:
            for step in item.get("neighborhood_path", []):
                assert {step["from"], step["to"]} <= available
