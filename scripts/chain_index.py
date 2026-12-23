"""Source-only projections for checking predicate orientation and event identity."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from itertools import groupby

if __package__:
    from . import event_facts, event_links, event_routes, semantic_frames
else:
    import event_facts
    import event_links
    import event_routes
    import semantic_frames


def sequence(text: str) -> list[str]:
    return [
        event_routes._SUFFIX.sub("", w)
        for w in event_facts.index_terms(text)
        if w not in event_routes._IGNORE
    ]


def available(db: sqlite3.Connection) -> bool:
    return bool(
        db.execute("SELECT 1 FROM main.sqlite_master WHERE name='chain_profile'").fetchone()
    )


def project(db: sqlite3.Connection) -> dict[str, int]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='participant'").fetchone():
        return {}
    db.execute("""CREATE TABLE chain_profile(
        page INTEGER PRIMARY KEY REFERENCES locators(id), title TEXT, body TEXT, roles TEXT)""")
    # Keep frame IDs, not rewritten quotes. A partial surname can route a
    # search but cannot be used to verify an argument in either direction.
    rows = db.execute("""
        SELECT p.page,p.term,p.event,p.strength,p.role,p.frame,s.actor,s.relation,s.target,
               e.text,f.proof
        FROM participant p JOIN events e ON e.id=p.event
        LEFT JOIN relation_slot s ON s.frame=p.frame
        LEFT JOIN semantic_frame f ON f.id=p.frame
        ORDER BY p.page,p.term""")
    titles = dict(db.execute("SELECT id,title FROM locators"))
    bodies = defaultdict(list)
    for pid, text in db.execute("SELECT locator_id,text FROM events ORDER BY id"):
        if (
            event_links._NEGATION.search(text)
            or semantic_frames._BAD.search(text)
            or semantic_frames._GUARD.search(text)
        ):
            continue
        # A title phrase cannot straddle unrelated sentences.
        if bodies[pid]:
            bodies[pid].append("|")
        bodies[pid].extend(sequence(text))
    for pid, group in groupby(rows, key=lambda r: r[0]):
        roles = []
        places = {}
        for _, term, eid, weight, role, fid, actor, rel, target, text, proof in group:
            if eid not in places:
                places[eid] = set()
            if proof:
                frame = json.loads(proof)
                for arg in (frame["subject"], frame["object"]):
                    if arg["label"] in {"GPE", "LOC", "FAC"}:
                        places[eid].add(arg["key"])
            years = sorted(set(event_routes._YEAR.findall(text)))
            roles.append([term, eid, round(weight, 4), role, fid, actor, rel, target, years])
        for r in roles:
            r.append(sorted(places[r[1]]))
        title = " " + " ".join(sequence(titles[pid])) + " "
        db.execute(
            "INSERT INTO chain_profile VALUES(?,?,?,?)",
            (
                pid,
                title,
                " ".join(bodies[pid]),
                json.dumps(roles, ensure_ascii=False, separators=(",", ":")),
            ),
        )
    # A page without a shared parsed argument can still be reached by
    # literal references, or be the start of an independent branch.
    indexed = {row[0] for row in db.execute("SELECT page FROM chain_profile")}
    db.executemany(
        "INSERT INTO chain_profile VALUES(?,?,?,?)",
        (
            (pid, " " + " ".join(sequence(title)) + " ", " ".join(bodies[pid]), "[]")
            for pid, title in titles.items()
            if pid not in indexed and bodies[pid]
        ),
    )
    return {"chain_profiles": db.execute("SELECT count(*) FROM chain_profile").fetchone()[0]}
