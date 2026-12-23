"""All fixtures are built in an isolated temporary Wiki from synthetic sources."""

import sqlite3
from pathlib import Path

import pytest

from scripts import directed_index, event_index, event_query, participant_index, participant_routes
from scripts.raw_evidence import persist_raw_evidence


def test_direction_and_normal_forms() -> None:
    assert participant_index.normalize("work for") == ("employ", True)
    assert participant_index.normalize("employed") == ("employ", False)
    assert participant_index.normalize("author") == ("write", False)
    assert participant_index.normalize("继任") == ("precede", True)
    assert participant_index.normalize("任职于") == ("employ", True)
    assert participant_index.normalize("react against") == ("react against", False)


@pytest.fixture
def library(tmp_path: Path) -> Path:
    pytest.importorskip("en_core_web_sm")
    docs = [
        ("Inspector notes", "The inspector examined a quartz gauge."),
        ("Workshop", "The workshop replaced a cobalt turbine."),
        ("Damage", "A quartz gauge detected the failure."),
        ("Decision", "The council approved the cobalt turbine."),
        ("Rejection", "A quartz gauge did not detect the failure."),
        ("Conditional", "The council approved a cobalt turbine only in 2021."),
        ("Employment", "Lucia North works for Aurora Labs."),
        ("Research", "North Wind was designed by Nora Hale."),
    ]
    for n, (title, body) in enumerate(docs, 1):
        persist_raw_evidence(f"# {title}\n\n{body}", f"note{n}.md", tmp_path, source_id=f"{n:024x}")
    directed_index.rebuild(tmp_path, ("en",))
    report = event_index.rebuild(tmp_path)
    assert report["relation_slots"] == report["semantic_frames"]
    return tmp_path


def test_provenance_and_roles(library: Path) -> None:
    with event_index.current_index(library) as db:
        assert db is not None
        slots = set(
            tuple(r) for r in db.execute("SELECT actor,relation,target,reversed FROM relation_slot")
        )
        assert ("lucia north", "employ", "aurora labs", 0) not in slots
        assert ("aurora labs", "employ", "lucia north", 1) in slots
        assert ("nora hale", "design", "north wind", 0) in slots
        for r in db.execute("""
            SELECT p.page,p.start,p.end,p.surface,e.locator_id,e.start,e.text
            FROM participant p JOIN events e ON p.event=e.id"""):
            page, a, b, surface, pid, offset, text = r
            assert pid == page and text[a - offset : b - offset] == surface


def test_two_branches_replace_distinct_slots_and_respect_scope(library: Path) -> None:
    with event_index.current_index(library) as db:
        assert db is not None
        roots = [
            dict(r)
            for r in db.execute(
                f"SELECT {event_query._ROW} FROM events "
                "JOIN locators ON events.locator_id=locators.id "
                "WHERE title IN ('Inspector notes','Workshop') ORDER BY events.id"
            )
        ]
        q = "Which inspector detected the failure and who approved the workshop repair?"
        keys = list(
            db.execute(
                "SELECT value AS page, value AS bridge, 1 AS right_role,10 AS degree "
                "FROM json_each('[11,12,13,14,15,16,16]')"
            )
        )

        def exchange(rows: list[sqlite3.Row]) -> tuple[list[sqlite3.Row], list[dict]]:
            return participant_routes.exchange(
                db, event_query._ROW, rows, roots, {r["locator_id"] for r in roots}, q, trace
            )

        trace = {}
        remaining, offers = exchange(keys)
        assert {r["title"] for r in offers} == {"Damage", "Decision"}
        assert trace["join_reads"] <= trace["join_keys"]
        assert len({r["page"] for r in remaining}) + len(offers) == 6
        assert len(exchange(keys[:2])[1]) == 0
        tail = [dict(locator=f"tail-{i}", title="", text="Common words", score=1) for i in range(4)]
        result = participant_routes.select(roots + tail, offers, q, 6, trace)
        assert len(result) == 6 and len(trace["branch_selected"]) == 2
        assert {r["branch"]["root"] for r in result if "branch" in r} == {
            r["locator"] for r in roots
        }
        db.execute(
            "CREATE TEMP VIEW locators AS SELECT * FROM main.locators WHERE title!='Decision'"
        )
        assert [r["title"] for r in exchange(keys)[1]] == ["Damage"]
