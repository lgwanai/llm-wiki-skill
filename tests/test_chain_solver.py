"""Synthetic, source-only chain fixtures. No benchmark data is required."""

import json
import sqlite3

import pytest

from scripts import chain_solver as solver


def role(
    name: str, eid: int, direction: str, actor: str, target: str, relation: str = "transmit"
) -> solver.Role:
    return solver.Role(name, eid, 1.8, direction, eid, actor, relation, target, ["2024"], ["bay"])


def test_bidirectional_roles_and_event_identity() -> None:
    left = role("brook", 1, "target", "alder", "brook")
    right = role("brook", 2, "actor", "brook", "cedar")
    assert solver.verify(left, right) == "forward"
    assert solver.verify(right, left) == "backward"
    assert solver.verify(left, right._replace(target="alder")) == "conflict"
    assert solver.verify(left, left._replace(event=3)) == "corroboration"
    assert solver.verify(left, left._replace(years=["2025"])) == "conflict"
    assert solver.verify(left, left._replace(places=["lake"])) == "conflict"
    assert solver.verify(left, left._replace(places=[])) == "parallel"
    assert solver.verify(left, right._replace(actor="brook port")) == "mention"
    assert solver.verify(left, right._replace(frame=None)) == "mention"
    # Distinct episodes can still be linked by a participant.
    assert solver.verify(left, right._replace(years=["2025"])) == "forward"


@pytest.mark.parametrize("exclude", ["", "scope", "negative", "missing"])
def test_whole_branch_or_nothing(exclude: str) -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
    CREATE TABLE chain_profile(page INTEGER PRIMARY KEY,title TEXT,body TEXT,roles TEXT);
    CREATE TABLE branch_df(term TEXT,n INTEGER);
    CREATE TABLE locators(id INTEGER PRIMARY KEY);
    INSERT INTO branch_df VALUES ('sensor',2), ('alarm',3), ('turbine',1);
    """)
    names = ["alder", "brook", "cedar", "delta", "ember"]
    ids = [1, 11, 12, 13]
    rows = [dict(locator_id=i, locator=str(i), text="neutral", score=1.0) for i in range(1, 14)]
    for j, i in enumerate(ids):
        a, b = names[j : j + 2]
        roles = [role(a, i, "actor", a, b), role(b, i, "target", a, b)]
        body = ["sensor brook", "brook cedar", "cedar delta", "delta turbine alarm"][j]
        conn.execute(
            "INSERT INTO chain_profile VALUES(?,?,?,?)", (i, " " + a + " ", body, json.dumps(roles))
        )
        if i != 12 or exclude != "scope":
            conn.execute("INSERT INTO locators VALUES(?)", (i,))
    if exclude == "negative":
        rows[11]["text"] = "The relay did not operate."
    if exclude == "missing":
        rows.pop(11)
    trace = {}
    result = solver.rerank(conn, rows[:10], rows, "sensor turbine alarm", 10, trace)
    assert len({r["locator_id"] for r in result}) == 10
    if exclude:
        assert result == rows[:10]
    else:
        assert set(ids) <= {r["locator_id"] for r in result}
        chain = trace["chain_selection"][0]
        assert chain["pages"] == tuple(ids)
        assert [e["kind"] for _, _, e in chain["links"]] == ["forward"] * 3
    conn.close()
