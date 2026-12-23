"""Resolve open arguments against source facts, without widening the document frontier."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from itertools import combinations
from typing import Any, NamedTuple

if __package__:
    from . import branch_solver, event_routes, fact_units, participant_index
else:
    import branch_solver
    import event_routes
    import fact_units
    import participant_index

Row = dict[str, Any]

# Compute a constrained inverse lookup against postings only. No new source
# body is read until the second join has surrendered a unique destination.
_INVERSE = """
WITH bindings AS (
 SELECT a.page AS src, b.page AS dst, b.event, a.unit AS left_id, b.unit AS right_id,
        a.entity, q.key AS arm, f.n, a.side AS lhs,b.side AS rhs, b.anchored,
        (SELECT sum(w.value) FROM json_each(?3) w
         WHERE instr(b.cues,' '||w.key||' ') AND NOT instr(a.cues,' '||w.key||' ')) gain
 FROM json_each(?1) q CROSS JOIN fact_port a INDEXED BY fact_page ON a.page=q.value
 CROSS JOIN fact_port_frequency f ON f.entity=a.entity
 CROSS JOIN fact_port b ON b.entity=a.entity AND b.page<>a.page
 JOIN locators allowed ON allowed.id=b.page
 WHERE b.page NOT IN (SELECT value FROM json_each(?2))
 AND b.unit IS NOT NULL AND (a.unit IS NOT NULL OR b.anchored)
 AND (b.anchored OR a.anchored OR (a.side<>b.side AND f.n<=4))
), best AS (
 SELECT *, gain*(1+anchored+(lhs<>rhs)*0.5)/(1+0.1*arm+0.05*n) AS score
 FROM bindings WHERE gain>0
), winners AS (
 SELECT *,row_number() OVER (PARTITION BY dst ORDER BY score DESC,src,event,
                 left_id,right_id,entity) AS pick FROM best
)
SELECT src,dst,event,left_id,right_id,entity FROM winners
WHERE pick=1 ORDER BY score DESC,dst LIMIT ?4
"""


def reserve(
    db: sqlite3.Connection,
    columns: str,
    keys: list[sqlite3.Row],
    roots: list[int],
    fixed: set[int],
    question: str,
    trace: dict | None,
) -> tuple[list[sqlite3.Row], list[Row]]:
    if not keys or not roots or not fact_units.available(db):
        return keys, []
    cues = participant_index.cues(question)
    if len(cues) < 2:
        return keys, []
    destinations = dict.fromkeys(k["page"] for k in keys if k["page"] not in fixed)
    protected = {k["page"] for k in keys if k["degree"] <= 3 or k["right_role"] >= 3}
    protected.update(
        i
        for i, raw in db.execute(
            "SELECT page,terms FROM branch_terms WHERE page IN (SELECT value FROM json_each(?))",
            (json.dumps(list(destinations)),),
        )
        if not cues.isdisjoint(raw.split())
    )
    spare = [i for i in reversed(destinations) if i not in protected]
    slots = min(len(spare), len(destinations) // 3, len(roots))
    if not slots:
        return keys, []
    weights = {
        word: 1 / math.sqrt(count)
        for word, count in db.execute(
            "SELECT term,n FROM branch_df WHERE term IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(cues)),),
        )
    }
    chosen = list(
        db.execute(
            _INVERSE,
            (
                json.dumps(roots),
                json.dumps(sorted(fixed.union(destinations))),
                json.dumps(weights),
                slots,
            ),
        )
    )
    if not chosen:
        return keys, []
    debit = set(spare[: len(chosen)])
    kept = [k for k in keys if k["page"] not in debit]
    rows = [
        dict(r)
        for r in db.execute(
            f"""SELECT {columns} FROM json_each(?) x JOIN events ON events.id=x.value
        JOIN locators ON locators.id=events.locator_id ORDER BY x.key""",
            (json.dumps([c[2] for c in chosen]),),
        )
    ]
    if len(rows) + len(kept) > len(keys) or len(rows) > len(debit):
        raise ValueError("Unfunded fact lookup")
    if trace is not None:
        trace["fact_debits"] = sorted(debit)
        trace["fact_candidates"] = [r["locator_id"] for r in rows]
        trace["fact_join_reads"] = len(rows) + len(kept)
        trace["fact_join_budget"] = len(keys)
    return kept, rows


class Port(NamedTuple):
    entity: str
    page: int
    event: int
    unit: int | None
    side: str
    cues: frozenset[str]
    topic: bool
    predicate: str
    degree: int


def _index(
    db: sqlite3.Connection, pages: list[int], query: frozenset[str]
) -> dict[str, list[Port]]:
    groups = defaultdict(list)
    for entity, page, event, unit, side, signal, topic, predicate, n in db.execute(
        """
        SELECT p.entity,p.page,p.event,p.unit,p.side,p.cues,p.anchored,u.predicate,f.n
        FROM json_each(?) r CROSS JOIN fact_port p INDEXED BY fact_page ON p.page=r.value
        JOIN fact_port_frequency f ON f.entity=p.entity
        LEFT JOIN fact_unit u ON u.id=p.unit
        ORDER BY r.key,p.event,p.unit,p.side,p.entity""",
        (json.dumps(pages),),
    ):
        cues = query.intersection(signal.split())
        groups[entity].append(
            Port(entity, page, event, unit, side, cues, bool(topic), predicate or "", n)
        )
    return groups


def _compatible(a: Port, b: Port) -> bool:
    if a.page == b.page or not (a.unit or b.unit):
        return False
    # A repeated predicate with opposite roles may be the inverse
    # claim; don't let it silently satisfy an unanswered relation.
    if a.predicate and a.predicate == b.predicate and a.side != b.side:
        return False
    if not a.topic and not b.topic:
        return bool(a.unit and b.unit and a.side != b.side and a.degree <= 4)
    return True


def solve(
    db: sqlite3.Connection,
    ranked: list[Row],
    eligible: Iterable[Row],
    question: str,
    limit: int,
    trace: dict | None,
) -> list[Row]:
    """Bind each pending predicate to a specific entity and original argument pair."""
    if len(ranked) < 4 or not fact_units.available(db):
        return ranked
    query = participant_index.cues(question)
    if len(query) < 2:
        return ranked
    pool = {r["locator_id"]: r for r in ranked}
    head = list(pool)
    for r in eligible:
        pool.setdefault(r["locator_id"], r)
    if len(head) != len(ranked) or len(pool) <= len(ranked):
        return ranked
    owned = set(head)
    locked = branch_solver._protected(ranked, limit)
    concepts = {i: participant_index.cues(r["title"]) & query for i, r in pool.items()}
    signals = {
        i: concepts[i] | (participant_index.cues(r["text"]) & query) for i, r in pool.items()
    }
    for i in head:
        if r := pool[i].get("branch"):
            if r.get("matched"):
                locked.add(i)
        if any(
            pool[i].get(k)
            for k in ("witness_root", "joint_chain", "neighborhood_path", "witness_path")
        ):
            locked.add(i)
        if concepts[i] and participant_index.cues(pool[i]["title"]) <= query:
            locked.add(i)
    groups = _index(db, list(pool), query)
    costs = {i: 1 / (1 + k / 4) + len(signals[i]) + len(concepts[i]) for k, i in enumerate(head)}
    proposals = []
    joins = defaultdict(list)
    for name, ports in groups.items():
        # The same global word in an unrelated statement discharges no
        # obligation. Require a fact binding to this exact entity instead.
        shared = participant_index.cues(name)
        bound = frozenset().union(*(p.cues for p in ports if p.page in owned and p.unit))
        for a in ports:
            if a.page not in owned:
                continue
            left = (a.cues | concepts[a.page]) - shared
            if not left and not (a.topic and shared and shared <= query):
                continue
            for b in ports:
                if not _compatible(a, b):
                    continue
                if b.page in owned:
                    if b.cues and left:
                        locked.update((a.page, b.page))
                    continue
                # Two independent end facts can bind opposite arguments
                # of one intermediate fact, even with no new literal words.
                if a.unit and b.unit and left and a.side != b.side:
                    joins[b.unit].append((a, b, left))
                fresh = b.cues - bound - shared - a.cues
                if not fresh or not b.unit:
                    continue
                # Topic-only roots need a literal, fully named subject.
                if not left and (len(shared) < 2 or not a.unit):
                    continue
                if not a.unit and not (b.topic and a.cues):
                    continue
                predicate = participant_index.cues(b.predicate) & fresh
                if not (predicate or len(fresh) >= 2 or b.topic and a.unit):
                    continue
                strength = len(fresh) + bool(predicate) + b.topic + 0.5 * (a.side != b.side)
                score = strength * (1 + min(len(left), 2) / 2) / (1 + math.log2(b.degree) / 2)
                proposals.append((score, a, b, fresh, None))
    for bindings in joins.values():
        for (a, b, left), (d, c, right) in combinations(bindings, 2):
            if a.page == d.page or b.side == c.side or a.entity == d.entity:
                continue
            if not (left - right and right - left):
                continue
            if not (a.topic or d.topic or b.topic or c.topic):
                continue
            proposals.append((2 + len(left | right), a, b, right - left, d))
    if not proposals:
        return ranked
    result = ranked
    replaced = set()
    resolved = defaultdict(set)
    years = set(event_routes._YEAR.findall(question))
    for score, a, b, fresh, end in sorted(proposals, key=lambda x: -x[0]):
        if a.page not in owned or b.page in owned or b.page in replaced:
            continue
        endpoints = {a.page}
        facts = [a, b]
        if end:
            if end.page not in owned:
                continue
            endpoints.add(end.page)
            facts.append(end)
        if not (fresh - resolved[a.entity]):
            continue
        options = []
        for i in head:
            if i not in owned or i in endpoints or i in locked or costs[i] >= score:
                continue
            if not signals[i] <= frozenset().union(*(signals[j] for j in owned - {i})):
                continue
            options.append((costs[i], i))
        if not options:
            continue
        # Check both events, not arbitrary representative rows for these pages.
        events = [p.event for p in facts]
        units = [p.unit for p in facts if p.unit]
        texts = dict(
            db.execute(
                "SELECT id,text FROM events WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(events),),
            )
        )
        if len(texts) != len(events) or any(
            event_routes._conflict(t, years) for t in texts.values()
        ):
            continue
        proof = [fact_units.original(db, u) for u in units]
        if any(unit["guard"] for unit in proof):
            continue
        _, old = min(options)
        swapped = [r for r in result if r["locator_id"] != old]
        binding = dict(
            root=pool[a.page]["locator"],
            entity=a.entity,
            roles=[p.side for p in facts],
            entities=[p.entity for p in facts],
            events=events,
            units=proof,
            matched=sorted(fresh),
        )
        # Bind the displayed excerpt to the matching event as well.
        event_row = db.execute(
            "SELECT start,end,kind,section,context,text,predicates,year FROM events "
            "WHERE id=? AND locator_id=?",
            (b.event, b.page),
        ).fetchone()
        if event_row is None:
            continue
        fields = "start end kind section context text predicates year".split()
        swapped.append(
            {
                "event_path": [],
                **pool[b.page],
                **dict(zip(fields, event_row, strict=True)),
                "event_id": b.event,
                "fact_binding": binding,
                "score": swapped[-1].get("score", 0),
            }
        )
        result = swapped
        replaced.add(old)
        owned.remove(old)
        owned.add(b.page)
        locked.update(endpoints | {b.page})
        resolved[a.entity].update(fresh)
        if trace is not None:
            trace.setdefault("fact_selected", []).append(
                dict(
                    added=b.page,
                    removed=old,
                    root=a.page,
                    events=events,
                    units=units,
                    matched=sorted(fresh),
                )
            )
        if len(replaced) >= limit // 3:
            break
    return result
