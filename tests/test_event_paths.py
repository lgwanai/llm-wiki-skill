"""Independent witnesses for the materialized multi-source lookup."""

import sqlite3
from pathlib import Path

import pytest

from scripts import event_index, event_paths, event_query
from scripts.raw_evidence import persist_raw_evidence


def _library(wiki: Path, middle: str) -> dict:
    for i, text in enumerate(
        (
            "The survey licensed Bright Meadow.",
            "Bright Meadow transferred the samples to Pine Harbour.",
            middle,
            "Cloud District holds the serial number for the instrument.",
            "The survey shows a new meadow.",
            "Other plants in the survey.",
        ),
        1,
    ):
        persist_raw_evidence(f"# Guide {i}\n\n{text}", f"guide{i}.md", wiki, source_id=f"{i:024x}")
    return event_index.rebuild(wiki)


def _events(db: sqlite3.Connection) -> list[dict]:
    return [
        dict(row)
        for row in db.execute(
            f"SELECT {event_query._ROW} FROM events JOIN locators "
            "ON locator_id=locators.id ORDER BY locators.title"
        )
    ]


def test_pair_lookup_recovers_two_missing_articles_and_honors_existing_budget(
    tmp_path: Path,
) -> None:
    report = _library(tmp_path, "Pine Harbour appointed Cloud District.")
    assert report["path_pair"] >= 2
    q = "Which serial number belongs to the instrument in the licensed survey?"
    with event_index.current_index(tmp_path) as db:
        a, b, c, d, e, f = _events(db)
        routes, cost = event_paths.lookup(db, event_query._ROW, [a, d], q, 4, 24)
        assert 0 < cost <= 24
        assert any(
            [r["title"] for r in rows] == [a["title"], b["title"], c["title"], d["title"]]
            for rows, _, _ in routes
        )
        initial = [{**r, "score": 1} for r in [a, d, e, f]]
        result = event_paths.select(initial, routes, q, set(), [], 4, {})
        assert {r["title"] for r in result} == {x["title"] for x in (a, b, c, d)}
        assert result[-1]["joint_chain"][2]["text"] == c["text"]
        assert not event_paths.lookup(db, event_query._ROW, [a, d], q, 3, 24)[0]
        db.execute(
            "CREATE TEMP VIEW locators AS SELECT * FROM main.locators WHERE title!='Guide 3'"
        )
        assert not event_paths.lookup(db, event_query._ROW, [a, d], q, 4, 24)[0]


@pytest.mark.parametrize(
    "middle",
    [
        "Pine Harbour did not appoint Cloud District.",
        "Pine Harbour appointed Cloud District only in 2023.",
        "Pine Harbour commissioned the review. Cloud District opened the library.",
    ],
)
def test_do_not_splice_different_sentences_scopes_or_polarity(tmp_path: Path, middle: str) -> None:
    _library(tmp_path, middle)
    with event_index.current_index(tmp_path) as db:
        rows = [r for r in _events(db) if r["title"] in ("Guide 1", "Guide 4")]
        assert not event_paths.lookup(db, event_query._ROW, rows, "2025 survey number", 4, 24)[0]


def test_same_row_compaction_keeps_scope_and_each_document() -> None:
    from query_once_evidence import _distinct_quotes, passages

    raw = "## Current\n\n| Area | Owner | Scope |\n|---|---|---|\n| Bay | North | only on Friday |"
    owner, scope, row = passages(1, raw)
    other = passages(2, raw)[0]
    assert _distinct_quotes([(owner, "a"), (scope, "a"), (row, "a"), (other, "b")]) == [
        (row, "a"),
        (other, "b"),
    ]
    assert _distinct_quotes([(scope, "a"), (owner, "a")]) == [(scope, "a"), (owner, "a")]


def test_search_debits_actual_path_cost_and_handles_old_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import event_routes

    _library(tmp_path, "Pine Harbour appointed Cloud District.")
    budgets = []
    join = event_query._join

    def record(
        db: sqlite3.Connection, frontier: list, used: set, keys: set, *, budget: int
    ) -> list:
        budgets.append(budget)
        return join(db, frontier, used, keys, budget=budget)

    monkeypatch.setattr(event_query, "_join", record)
    trace = {}
    question = "Which instrument serial number corresponds to the licensed survey?"
    hits = event_query.search(tmp_path, [question], [], 4, trace=trace)
    assert hits and 0 < trace["compiled_debit"] <= 3 * event_routes._BEAM
    assert trace["compiled_debit"] + budgets[0] == event_routes.JOIN_ROWS
    with sqlite3.connect(event_index.index_path(tmp_path)) as db:
        db.executescript("DROP TABLE path_pair; DROP TABLE path_arc")
    hits = event_query.search(tmp_path, [question], [], 4, trace=trace)
    assert hits and trace["compiled_debit"] == 0
