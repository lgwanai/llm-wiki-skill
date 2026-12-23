"""Small, independent bilingual documents exercising the compiled frame projection."""

import json
import sqlite3
from pathlib import Path

import pytest

from scripts import directed_index, event_index, event_query, witness_graph
from scripts.raw_evidence import persist_raw_evidence


def _load(wiki: Path, docs: list[tuple[str, str]], languages: tuple[str, ...] = ("en",)) -> dict:
    for lang in languages:
        pytest.importorskip(f"{lang}_core_web_sm")
    for n, (title, body) in enumerate(docs, 1):
        persist_raw_evidence(f"# {title}\n\n{body}", f"source{n}.md", wiki, source_id=f"{n:024x}")
    directed_index.rebuild(wiki, languages)
    return event_index.rebuild(wiki)


def test_anonymous_description_to_role_to_pronoun(tmp_path: Path) -> None:
    docs = [
        ("Workshop ledger", "The founder of Silver Guild commissioned the blue sundial."),
        ("Ellen Rivers", "Ellen Rivers, founder of Silver Guild, was a marine ecologist."),
        ("Field notes", "The marine ecologist designed Ember Engine."),
        ("Ember Engine", "Ember Engine was an experimental device. It powered the copper ferry."),
        ("Denial", "The marine ecologist did not design a radio."),
    ]
    stats = _load(tmp_path, docs)
    assert stats["frame_kinds"]["role"] == 1
    assert stats["frame_kinds"]["coreference"] == 1
    assert directed_index.rebuild(tmp_path, ("en",))["reused_locators"] == len(docs)
    assert event_index.rebuild(tmp_path)["semantic_frames"] == stats["semantic_frames"]
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        seed = dict(
            db.execute(
                f"SELECT {event_query._ROW} FROM events JOIN locators "
                "ON events.locator_id=locators.id WHERE title='Workshop ledger'"
            ).fetchone()
        )

        def solve(budget: int) -> tuple[list[witness_graph.Trail], int]:
            return witness_graph.walk(
                db,
                event_query._ROW,
                [seed],
                "What did the device designed by the sundial patron power?",
                {"device", "design", "power"},
                set(),
                False,
                10,
                budget,
            )

        paths, paid = solve(48)
        full = next(p for p in paths if len(p.rows) == 3)
        assert paid <= 48
        assert [r["via"] for r in full.rows] == [
            "role founder silver guild",
            "marine ecologist",
            "ember engine",
        ]
        assert full.rows[-1]["text"] == "It powered the copper ferry."
        assert full.rows[-1]["binding"]["antecedent"]
        assert full.rows[-1]["binding"]["frames"]["power"]
        assert solve(5)[1] <= 5 and not any(len(p.rows) == 3 for p in solve(5)[0])
        db.execute(
            "CREATE TEMP VIEW locators AS SELECT * FROM main.locators WHERE title!='Field notes'"
        )
        assert not any(len(p.rows) == 3 for p in solve(48)[0])
    with sqlite3.connect(directed_index.index_path(tmp_path)) as db:
        db.execute("UPDATE syntax_unit SET digest='bad'")
    with pytest.raises(ValueError, match="Stale source"):
        event_index.rebuild(tmp_path)
    with event_index.current_index(tmp_path) as db:
        assert (
            db is not None
            and db.execute("SELECT count(*) FROM semantic_frame").fetchone()[0]
            == stats["semantic_frames"]
        )


def test_conditions_events_and_unresolved_subjects(tmp_path: Path) -> None:
    docs = [
        (
            "Steps",
            "After the reservoir flooded, the council relocated. "
            "Because power failed, the station closed.",
        ),
        ("Caution", "Alice Wilson met Bill Gates. She directed Moon River."),
        ("工程", "青松实验室的负责人是李云。因为工厂停产，订单被取消。"),
        ("People", "Sarah Carter won the award. She designed Meadow Station."),
        ("Device", "The ceramic kiln was invented by Nila Shah."),
        ("Scope", "Laura Grant joined the committee only in 2022. She wrote Quiet Music."),
    ]
    _load(tmp_path, docs, ("en", "zh"))
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        rows = list(db.execute("SELECT * FROM semantic_frame"))
        triples = {(r["subject"], r["relation"], r["object"]) for r in rows}
        assert ("flooded", "precedes", "relocated") in triples
        assert ("failed", "causes", "closed") in triples
        assert ("停产", "causes", "取消") in triples
        assert ("李云", "负责人", "青松实验室") in triples
        assert ("nila shah", "invent", "ceramic kiln") in triples
        resolved = [r for r in rows if r["kind"] == "coreference"]
        assert len(resolved) == 1 and resolved[0]["subject"] == "sarah carter"
        assert json.loads(resolved[0]["proof"])["pronoun"]["text"] == "She"
        for row in rows:
            for part in json.loads(row["proof"]).values():
                offset, text = db.execute(
                    "SELECT start,text FROM events WHERE id=?", (part["event"],)
                ).fetchone()
                assert text[part["start"] - offset : part["end"] - offset] == part["text"]


def test_context_does_not_replace_the_subject(tmp_path: Path) -> None:
    docs = [
        ("Records", "Oliver Hill visited Copper Valley."),
        ("Copper Valley", "A river flooded the town. As a result, the bridge collapsed."),
        ("Ledger", "The founder of Silver Guild commissioned the blue sundial."),
        ("Members", "Ellen Rivers, founder of Silver Guild, was a marine ecologist."),
        ("Later", "Morgan Wells, founder of Silver Guild, opened a cafe."),
    ]
    _load(tmp_path, docs)
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        edges = dict(db.execute("SELECT via,witness FROM witness_arc"))
        assert "role founder silver guild" not in edges
        proof = json.loads(edges["copper valley"])
        context = next(p for p in proof if p.get("heading"))
        assert context["heading"] == "Copper Valley" and context["text"] == "river"
        rec = db.execute("SELECT proof FROM semantic_frame WHERE relation='causes'").fetchone()
        assert json.loads(rec[0])["predicate"]["text"] == "As a result"
