"""Fixture-only checks for event-specific joins and proof boundaries."""

from __future__ import annotations

import json
import sqlite3

import pytest

from scripts import fact_solver, fact_units


def _database() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE locators(id INTEGER PRIMARY KEY,title,locator,source_digest);
    CREATE TABLE events(id INTEGER PRIMARY KEY,locator_id,start,end,kind,section,
                        context,text,predicates,year);
    CREATE TABLE semantic_frame(id INTEGER PRIMARY KEY,event,kind,relation,guard,antecedent,proof);
    CREATE TABLE aliases(alias,entity);
    CREATE TABLE branch_terms(page,terms);
    CREATE TABLE branch_df(term,n);
    """)
    for i, title in enumerate(
        (
            "East Mill",
            "Marble Group",
            "Copper Works",
            "Workshop",
            "Directory",
            "Records",
            "Archives",
        ),
        1,
    ):
        db.execute("INSERT INTO locators VALUES(?,?,?,?)", (i, title, str(i), "digest"))
        db.execute("INSERT INTO aliases VALUES(?,?)", (title.lower(), title.lower()))
    db.execute("INSERT INTO branch_df VALUES('design',1)")
    return db


def _fact(
    db: sqlite3.Connection, page: int, eid: int, actor: str, verb: str, obj: str, guard: str = ""
) -> None:
    text = f"{actor} {verb} {obj}." + guard
    proof = {}
    for key, phrase in (("subject", actor), ("predicate", verb), ("object", obj)):
        start = text.index(phrase) + 10
        proof[key] = dict(
            event=eid,
            start=start,
            end=start + len(phrase),
            text=phrase,
            label="ORG" if key != "predicate" else "VERB",
        )
    db.execute(
        "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?)",
        (eid, page, 10, 10 + len(text), "text", "", "", text, "", 0),
    )
    db.execute(
        "INSERT INTO semantic_frame VALUES (?,?,?,?,?,?,?)",
        (eid, eid, "argument", verb, guard, None, json.dumps(proof)),
    )


def test_two_occurrences_keep_distinct_predicates_and_literal_scope() -> None:
    db = _database()
    _fact(db, 1, 11, "East Mill", "owned by", "Marble Group")
    _fact(db, 1, 12, "East Mill", "hired", "Marble Group")
    _fact(db, 1, 13, "East Mill", "hired", "Marble Group", " Only if approved.")
    assert fact_units.project(db)["fact_units"] == 3
    result = fact_units.original(db, 11)
    assert (
        result["swapped"] and result["actor"] == "marble group" and result["target"] == "east mill"
    )
    assert result["originals"][0]["text"] == "East Mill owned by Marble Group."
    assert fact_units.original(db, 13)["guard"]
    assert [
        r[0]
        for r in db.execute("select unit from fact_port where entity='marble group' order by unit")
    ] == [11, 12]
    db.execute("update events set text='Changed' where id=11")
    with pytest.raises(ValueError, match="span"):
        fact_units.original(db, 11)


def test_retrieval_swaps_only_redundant_evidence_and_rebinds_sentence() -> None:
    db = _database()
    _fact(db, 1, 11, "East Mill", "hired", "Marble Group")
    _fact(db, 2, 21, "Marble Group", "designed", "Copper Works")
    fact_units.project(db)
    rows = [
        dict(locator_id=i, locator=str(i), title=t, text=t, score=1)
        for i, t in db.execute("select id,title from locators")
    ]
    head = [rows[0], *rows[3:]]
    trace = {}
    result = fact_solver.solve(
        db, head, rows, "What did the group hired by East Mill design?", 5, trace
    )
    assert len(result) == len(head)
    assert result[-1]["event_id"] == 21 and "Copper Works" in result[-1]["text"]
    assert trace["fact_selected"][0]["units"] == [11, 21]
    assert fact_solver.solve(db, head, head, "What did East Mill design?", 5, None) == head
    assert (
        fact_solver.solve(db, head, rows, "East Mill and the maintenance schedule", 5, None) == head
    )


def test_reverse_lookup_debits_before_materializing_events() -> None:
    db = _database()
    _fact(db, 1, 11, "East Mill", "hired", "Marble Group")
    _fact(db, 2, 21, "Marble Group", "designed", "Copper Works")
    fact_units.project(db)
    keys = list(db.execute("select id page,4 degree,1 right_role from locators where id>=4"))
    trace = {}
    columns = "events.id event_id,locators.id locator_id"
    kept, found = fact_solver.reserve(db, columns, keys, [1], {1}, "design contract", trace)
    assert len(kept) + len(found) == len(keys)
    assert found == [{"event_id": 21, "locator_id": 2}]
    assert not set(trace["fact_debits"]) & {r["page"] for r in kept}
    assert fact_solver.reserve(db, columns, keys, [1], {1, 2}, "design contract", None) == (
        keys,
        [],
    )


def test_cross_sentence_proof_keeps_two_scoped_originals() -> None:
    db = _database()
    _fact(db, 1, 11, "East Mill", "hired", "Marble Group")
    text = "It recruited Copper Works."
    db.execute("insert into events values (12,1,70,?,'text','','',?,'',0)", (70 + len(text), text))

    def span(surface: str, label: str) -> dict:
        start = 70 + text.index(surface)
        return dict(event=12, start=start, end=start + len(surface), text=surface, label=label)

    proof = {
        "subject": dict(event=11, start=10, end=19, text="East Mill", label="ORG"),
        "predicate": span("recruited", "VERB"),
        "object": span("Copper Works", "ORG"),
        "pronoun": span("It", "PRON"),
    }
    db.execute(
        "insert into semantic_frame values(12,12,'coreference','recruit','',11,?)",
        (json.dumps(proof),),
    )
    fact_units.project(db)
    unit = fact_units.original(db, 12)
    assert [r["event"] for r in unit["originals"]] == [11, 12]
    assert unit["proof"]["pronoun"]["text"] == "It"
    db.execute("create temp view locators as select * from main.locators where id<>1")
    with pytest.raises(KeyError):
        fact_units.original(db, 12)


def test_only_reversible_entity_bindings_with_compatible_conditions() -> None:
    db = _database()
    _fact(db, 1, 11, "East Mill", "hired", "Marble Group")
    _fact(db, 2, 12, "Marble Group", "designed", "Copper Works", " Only if approved.")
    _fact(db, 3, 13, "Copper Works", "hired", "Marble Group")
    db.execute("insert into aliases values('marble group','another entity')")
    fact_units.project(db)
    assert not db.execute(
        "select 1 from fact_port where entity='marble group' or event=12"
    ).fetchone()
    a = fact_solver.Port("a", 1, 1, 1, "actor", frozenset(), True, "own", 2)
    b = a._replace(page=2, side="target", event=2)
    assert not fact_solver._compatible(a, b)
    assert not fact_solver._compatible(a._replace(unit=None), b._replace(unit=None))


@pytest.mark.parametrize(
    "answer", ["[0]", "[-1]", "[true]", "[3,3]", "[4]", "{}", "[1,2,3]", "junk"]
)
def test_untrusted_source_proposal_never_changes_eligible_set(answer: str) -> None:
    from scripts.fact_review import select

    rows = [dict(locator_id=i, score=1) for i in range(1, 4)]
    assert select(rows[:2], rows, answer, 2) == rows[:2]
    assert [r["locator_id"] for r in select(rows[:2], rows, "[3]", 2)] == [3, 1]


def test_fact_review_has_no_answer_or_label_channel() -> None:
    from scripts.fact_review import review

    db = _database()
    db.execute("create index events_locator on events(locator_id)")
    _fact(db, 1, 11, "East Mill", "hired", "Marble Group")
    _fact(db, 2, 21, "Marble Group", "designed", "Copper Works")
    fact_units.project(db)
    rows = [
        dict(locator_id=i, title=str(i), text=t, event_id=e)
        for i, t, e in db.execute("select locator_id,text,id from events")
    ]

    def pick(packet: dict) -> str:
        assert set(packet) == {"question", "limit", "fields", "sources"}
        assert len(packet["sources"]) == 2
        assert packet["sources"][1][2] == ["marble group", "design", "copper works"]
        return "[2]"

    result = review(db, rows[:1], rows, "Who designed Copper Works?", 1, {}, selector=pick)
    assert result[0]["locator_id"] == 2
