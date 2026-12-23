"""Isolated regression checks for literal gaps, event identity and independent arms."""

from __future__ import annotations

import json
import sqlite3

from scripts import branch_solver, chain_index, episode_index
from scripts.chain_solver import Edge


def test_unbound_reference_and_missing_argument_profile() -> None:
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE locators(id INTEGER PRIMARY KEY,title TEXT);
        CREATE TABLE events(id INTEGER PRIMARY KEY,locator_id INTEGER,start INTEGER,text TEXT);
        CREATE TABLE participant(page,term,event,strength,role,frame);
        CREATE TABLE relation_slot(frame,actor,relation,target);
        CREATE TABLE semantic_frame(id,event,kind,guard,proof);
        INSERT INTO locators VALUES (1,'Origin'),(2,'Cloud Gate'),(3,'Rejected');
        INSERT INTO events VALUES (10,1,100,'The route crosses Cloud Gate.'),
            (20,2,0,'Cloud Gate spans the valley.'),
            (30,3,0,'The route does not cross Cloud Gate.'),
            (31,3,50,'The route crosses Cloud Gate only in spring.');
    """)
    chain_index.project(db)
    assert db.execute("SELECT roles FROM chain_profile WHERE page=2").fetchone() == ("[]",)
    report = episode_index.project(db)
    assert report["relation_gaps"] == 1
    assert report["episode_routes"] == 2
    event, start, stop, surface, _, reason = db.execute("SELECT * FROM relation_gap").fetchone()
    assert reason == "no_frame"
    offset, text = db.execute("SELECT start,text FROM events WHERE id=?", (event,)).fetchone()
    assert text[start - offset : stop - offset] == surface == "Cloud Gate"
    edges = {i: json.loads(raw) for i, raw in db.execute("SELECT * FROM episode_map")}
    assert edges[1][0][:5] == [2, "reference", "cloud gate", 10, 20]
    assert edges[2][0][:5] == [1, "referenced_by", "cloud gate", 20, 10]
    assert not db.execute("SELECT 1 FROM relation_slot").fetchone()
    db.close()


def test_matching_roles_need_independent_context() -> None:
    a = episode_index.Occurrence(1, 11, 1, ("2018",), ("west",))
    b = episode_index.Occurrence(2, 21, 2, ("2018",), ())
    assert episode_index.compatible(a, b)
    assert not episode_index.compatible(a, b._replace(places=("east",)))
    assert not episode_index.compatible(a, b._replace(years=("2021",)))
    assert not episode_index.compatible(a, b._replace(years=()))
    assert not episode_index.compatible(a, b._replace(page=1))


def test_two_roots_without_inventing_a_link() -> None:
    pool = {i: dict(locator_id=i, locator=str(i), score=1.0) for i in range(1, 13)}
    terms = {i: frozenset() for i in pool}
    terms.update(
        {
            1: frozenset(["red"]),
            2: frozenset(["blue"]),
            11: frozenset(["alarm", "cause"]),
            12: frozenset(["repair", "team"]),
        }
    )
    phrases = {i: set() for i in pool}
    phrases[11] = {"alarm cause"}
    phrases[12] = {"repair team"}
    graph = {
        1: {11: Edge(1.8, "pump", "forward", 101, 111, (1, 2))},
        2: {12: Edge(1.8, "sensor", "backward", 102, 112, (3, 4))},
    }
    trace = {}
    result = branch_solver.solve(
        list(pool.values())[:10],
        pool,
        graph,
        terms,
        {i: set() for i in pool},
        len,
        phrases,
        10,
        trace,
    )
    assert len(result) == len(set(r["locator_id"] for r in result)) == 10
    assert {tuple(plan["pages"]) for plan in trace["chain_selection"]} == {(1, 11), (2, 12)}
    assert all(len(plan["links"]) == 1 for plan in trace["chain_selection"])
