"""Precompute sparse, two-link paths between exact source events.

Both lookup directions point to the same source sentence. A join is a
retrieval hint and does not entitle the caller to infer a predicate.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from itertools import combinations
from typing import Any

if __package__:
    from . import event_links, event_routes
else:
    import event_links
    import event_routes

Row = dict[str, Any]

_SCHEMA = """
CREATE TABLE path_arc(
    id INTEGER PRIMARY KEY, origin INTEGER NOT NULL REFERENCES events(id),
    target INTEGER NOT NULL REFERENCES events(id), bridge TEXT NOT NULL,
    strength REAL NOT NULL, UNIQUE(origin,target,bridge)
);
CREATE TABLE path_pair(
    origin INTEGER NOT NULL, target INTEGER NOT NULL,
    first INTEGER NOT NULL REFERENCES path_arc(id),
    second INTEGER NOT NULL REFERENCES path_arc(id),
    strength REAL NOT NULL, PRIMARY KEY(origin,target,first,second)
) WITHOUT ROWID;
"""


def _table(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def build(db: sqlite3.Connection) -> dict[str, int]:
    """Materialize paths through a single witness containing both pivot names."""
    for sql in _SCHEMA.split(";"):
        if sql.strip():
            db.execute(sql)
    # A title alone is not evidence of two names in the same sentence.
    mentions: dict[str, dict[int, tuple[int, str]]] = defaultdict(dict)
    pages = {}
    for i, page, text in db.execute("SELECT id,locator_id,text FROM events"):
        if not event_links._NEGATION.search(text):
            pages[i] = page
    for i, key, role in db.execute("""
        SELECT r.event_id,r.entity,r.role FROM roles r JOIN entities e USING(entity)
        WHERE e.degree BETWEEN 2 AND 12 AND (r.role < 3 OR
             EXISTS (SELECT 1 FROM reference_edges x WHERE x.event_id=r.event_id
                     AND x.predicate<>'' AND x.negative=0))
        ORDER BY r.event_id"""):
        if i in pages and len(key) >= 3 and not key.isdecimal():
            mentions[key][i] = (role, "")
    if _table(db, "semantic_end"):
        for i, key, side in db.execute("SELECT event_id,entity,side FROM semantic_end ORDER BY id"):
            if i in pages and len(key) >= 3 and not key.isdecimal():
                mentions[key][i] = (mentions[key].get(i, (1, ""))[0], side)

    # Bound fan-out before composing paths. The same document cannot
    # corroborate itself and frequently repeated names are poor pivots.
    links: dict[int, list[tuple[float, int, str]]] = defaultdict(list)
    for key, occurrences in mentions.items():
        if len(occurrences) > 18:
            continue
        degree = len({pages[i] for i in occurrences})
        if not 2 <= degree <= 12:
            continue
        for left, right in combinations(occurrences, 2):
            if pages[left] == pages[right]:
                continue
            (a, x), (b, y) = occurrences[left], occurrences[right]
            handoff = bool(x and y and x != y)
            if not handoff and max(a, b) < 3 and (" " not in key or degree > 5):
                continue
            strength = (1 + 0.5 * handoff + 0.3 * (max(a, b) == 3)) / degree**0.5
            links[left].append((strength, right, key))
            links[right].append((strength, left, key))
    db.executemany(
        "INSERT INTO path_arc(origin,target,bridge,strength) VALUES (?,?,?,?)",
        (
            (i, j, key, value)
            for i, arcs in links.items()
            for value, j, key in sorted(arcs, key=lambda x: (-x[0], x[1], x[2]))[:8]
        ),
    )
    db.execute("""INSERT INTO path_pair
        SELECT a.origin,b.target,a.id,b.id,min(a.strength,b.strength)
        FROM path_arc a JOIN path_arc b ON a.target=b.origin AND a.bridge<>b.bridge
        JOIN events s ON s.id=a.origin JOIN events t ON t.id=b.target
        WHERE s.locator_id<>t.locator_id""")
    return {
        name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        for name in ("path_arc", "path_pair")
    }


# Restrict both ends to the caller's current seed events. The two inner
# locators must also survive any temporary bundle view before taking LIMIT.
_LOOKUP = """
WITH roots AS MATERIALIZED (
    SELECT CAST(value AS INTEGER) AS event, key AS pos FROM json_each(?)
), ends AS MATERIALIZED (
    SELECT CAST(value AS INTEGER) AS event, key AS pos FROM json_each(?)
), routes AS (
    SELECT r.event AS start, a.target AS mid, NULL AS extra, t.event AS stop,
           a.bridge AS left_key, b.bridge AS right_key, NULL AS last_key,
           p.strength AS strength, r.pos + t.pos AS cost
    FROM roots r CROSS JOIN path_pair p ON p.origin=r.event
    JOIN ends t ON t.event=p.target
    JOIN path_arc a ON a.id=p.first JOIN path_arc b ON b.id=p.second
    UNION ALL
    SELECT r.event,a.target,b.target,t.event,a.bridge,b.bridge,c.bridge,
           min(p.strength,c.strength),r.pos+t.pos
    FROM roots r CROSS JOIN path_pair p ON p.origin=r.event
    JOIN path_arc c ON c.origin=p.target
    JOIN ends t ON t.event=c.target AND t.event<>r.event
    JOIN path_arc a ON a.id=p.first JOIN path_arc b ON b.id=p.second
    WHERE c.bridge NOT IN (a.bridge,b.bridge) AND ? >= 4
)
SELECT routes.* FROM routes
CROSS JOIN events m ON m.id=mid JOIN locators lm ON lm.id=m.locator_id
LEFT JOIN events x ON x.id=extra LEFT JOIN locators lx ON lx.id=x.locator_id
JOIN events s ON s.id=routes.start JOIN events t ON t.id=routes.stop
WHERE (extra IS NULL OR lx.id IS NOT NULL)
  AND s.locator_id<>t.locator_id AND t.locator_id<>m.locator_id
ORDER BY strength/(1+0.05*cost) DESC, cost, routes.start,routes.stop,mid,extra,
         left_key,right_key,last_key
LIMIT ?
"""


def lookup(
    db: sqlite3.Connection,
    columns: str,
    seeds: list[Row],
    question: str,
    limit: int,
    budget: int,
) -> tuple[list[tuple[list[Row], list[str], float]], int]:
    """Debit every path proposal and each loaded intermediate against join capacity."""
    if limit < 3 or len(seeds) < 2 or not _table(db, "path_pair"):
        return [], 0
    ends = {row["event_id"]: row for row in seeds}
    beam = min(event_routes._BEAM, budget // 3)
    routes = list(
        db.execute(
            _LOOKUP,
            (
                json.dumps(list(ends)[:beam]),
                json.dumps(list(ends)),
                limit,
                beam,
            ),
        )
    )
    if not routes:
        return [], 0
    years = set(event_routes._YEAR.findall(question))
    ids = sorted({p[key] for p in routes for key in ("mid", "extra") if p[key]} - ends.keys())
    for row in db.execute(
        f"""SELECT {columns} FROM json_each(?) AS ids JOIN events ON events.id=ids.value
            JOIN locators ON locators.id=events.locator_id""",
        (json.dumps(ids),),
    ):
        ends[row["event_id"]] = dict(row)
    result = []
    for p in routes:
        members = [ends[p[k]] for k in ("start", "mid", "extra", "stop") if p[k]]
        keys = [p[k] for k in ("left_key", "right_key", "last_key") if p[k]]
        if len({m["locator"] for m in members}) != len(members):
            continue
        # An unqualified question cannot make mutually exclusive windows overlap.
        scopes = {year for m in members if (year := event_routes.only_year(m["text"]))}
        if len(scopes) > 1 or (years and scopes and years.isdisjoint(scopes)):
            continue
        result.append((members, keys, p["strength"]))
    return result, len(routes) + len(ids)


def select(
    current: list[Row],
    routes: list[tuple[list[Row], list[str], float]],
    question: str,
    labels: set[str],
    direct: list[str],
    limit: int,
    trace: dict | None,
) -> list[Row]:
    """Choose the strongest feasible whole path with two independent endpoints."""
    if trace is not None:
        trace["compiled_ids"] = sorted({m["locator_id"] for path, _, _ in routes for m in path})
    if not routes or not current:
        return current
    required = event_routes._features(question, " ".join(sorted(labels)))
    if len(required) < 3:
        return current

    def terms(r: Row) -> frozenset[str]:
        return required & event_routes._features(r["title"] + " " + r["text"], r["predicates"])

    ranked = {r["locator"]: r for r in current}
    head = set(list(ranked)[: min(4, max(1, limit // 3))])
    protected = head.union(direct[:3])
    for r in current:
        if r.get("neighborhood_path") or r.get("joint_chain"):
            protected.add(r["locator"])
            protected.update(step["from"] for step in r.get("neighborhood_path", ()))
            protected.update(step["locator"] for step in r.get("joint_chain", ()))
    previous = {k: terms(r) for k, r in ranked.items()}
    best = None
    best_score = 0.0
    for path, keys, strength in routes:
        members = {r["locator"] for r in path}
        if members <= ranked.keys() or not head.intersection(
            {path[0]["locator"], path[-1]["locator"]}
        ):
            continue
        parts = [terms(r) for r in path]
        # A repeated entity alone is not independent support for either end.
        repeated = event_routes._features(" ".join(keys), "")
        if not (parts[0] - parts[-1] - repeated and parts[-1] - parts[0] - repeated):
            continue
        coverage = frozenset().union(*parts)
        interior = frozenset().union(*parts[1:-1]) - repeated
        if not interior and (
            strength < 0.6 or not all(r["locator"] in ranked for r in (path[0], path[-1]))
        ):
            continue
        keep = set(ranked)
        for key in reversed(ranked):
            if len(keep | members) <= limit:
                break
            if key in protected or key in members:
                continue
            if previous[key] <= coverage.union(*(previous[k] for k in keep if k != key)):
                keep.remove(key)
        if len(keep | members) > limit:
            continue
        score = len(coverage) + strength + len(interior - parts[0] - parts[-1])
        score -= 0.25 * len(members - keep)
        if score > best_score:
            best = path, keys, keep
            best_score = score
    if not best:
        return current
    path, keys, keep = best
    chain = [
        {
            "locator": r["locator"],
            "event_id": r["event_id"],
            "text": r["text"],
            "start": r["start"],
            "end": r["end"],
            "via": keys[i - 1] if i else "",
        }
        for i, r in enumerate(path)
    ]
    if trace is not None:
        trace["compiled_chain"] = [r["locator_id"] for r in path]
    result = [r for r in current if r["locator"] in keep]
    for r in path:
        if r["locator"] not in keep:
            result.append(
                {**r, "joint_chain": chain, "score": result[-1]["score"], "event_path": []}
            )
    return result
