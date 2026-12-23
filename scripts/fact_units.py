"""Lossless event-local facts and reverse bindings over the published source index."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from typing import Any

if __package__:
    from . import event_facts, event_links, participant_index, semantic_frames
else:
    import event_facts
    import event_links
    import participant_index
    import semantic_frames

_SCHEMA = """
CREATE TABLE fact_unit(
 id INTEGER PRIMARY KEY REFERENCES semantic_frame(id),
 event INTEGER NOT NULL REFERENCES events(id),
 page INTEGER NOT NULL REFERENCES locators(id),
 actor TEXT NOT NULL, predicate TEXT NOT NULL, target TEXT NOT NULL,
 swapped INTEGER NOT NULL, guard TEXT NOT NULL,
 antecedent INTEGER REFERENCES events(id), kind TEXT NOT NULL
);
CREATE INDEX fact_actor ON fact_unit(actor,predicate);
CREATE INDEX fact_target ON fact_unit(target,predicate);
CREATE INDEX fact_event ON fact_unit(event);
CREATE TABLE fact_port(
 entity TEXT, page INTEGER, event INTEGER REFERENCES events(id),
 unit INTEGER REFERENCES fact_unit(id),
 side TEXT, cues TEXT, anchored INTEGER, PRIMARY KEY(entity,page,event,unit,side)
);
CREATE INDEX fact_page ON fact_port(page);
CREATE TABLE fact_port_frequency(entity TEXT PRIMARY KEY, n INTEGER) WITHOUT ROWID;
"""
_BAD = re.compile(
    r"\b(?:unknown|unconfirmed|disputed|formerly|allegedly)\b|未经证实|尚不确定", re.I
)
_NAMED = {
    "PERSON",
    "PER",
    "ORG",
    "GPE",
    "LOC",
    "FAC",
    "WORK_OF_ART",
    "PRODUCT",
    "EVENT",
    "NORP",
    "PROPN",
}


def available(db: sqlite3.Connection) -> bool:
    return bool(
        db.execute("SELECT 1 FROM sqlite_master WHERE name='fact_port_frequency'").fetchone()
    )


def _checked(part: dict[str, Any], events: dict[int, tuple[int, str]]) -> None:
    offset, text = events[part["event"]]
    left, right = part["start"] - offset, part["end"] - offset
    if not (0 <= left < right <= len(text) and text[left:right] == part["text"]):
        raise ValueError("Fact span differs from published original")


def _key(text: str) -> str:
    return event_facts.key_for(event_facts.entity_words(text))


def _predicate(rel: str, surface: str) -> tuple[str, bool]:
    if rel == "described_as":
        rel = "described_as " + _key(surface)
    predicate, swapped = participant_index.normalize(rel)
    if not swapped and " " in predicate:
        verb, suffix = predicate.split(" ", 1)
        normal, reverse = participant_index.normalize(verb)
        if not reverse:
            predicate = normal + " " + suffix
    return predicate, swapped


def _guard(text: str) -> bool:
    return bool(
        event_links._NEGATION.search(text)
        or semantic_frames._BAD.search(text)
        or semantic_frames._GUARD.search(text)
        or _BAD.search(text)
    )


def project(db: sqlite3.Connection) -> dict[str, int]:
    """Compile once from verified parses. All original fields remain addressable by ID."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='semantic_frame'").fetchone():
        return {}
    for stmt in _SCHEMA.split(";"):
        if stmt.strip():
            db.execute(stmt)
    aliases = defaultdict(set)
    for alias, entity in db.execute("SELECT alias,entity FROM aliases"):
        aliases[alias].add(entity)
    topics = {pid: _key(t) for pid, t in db.execute("SELECT id,title FROM locators")}
    canonical = {k: next(iter(v)) for k, v in aliases.items() if len(v) == 1}
    events = {}
    owners = {}
    for eid, page, offset, text in db.execute("SELECT id,locator_id,start,text FROM events"):
        events[eid] = (offset, text)
        owners[eid] = page
    ports = []
    count = 0
    for fid, event, kind, relation, guard, antecedent, raw in db.execute(
        "SELECT id,event,kind,relation,guard,antecedent,proof FROM semantic_frame ORDER BY id"
    ):
        proof = json.loads(raw)
        for part in proof.values():
            if owners.get(part["event"]) != owners[event] or part["event"] not in (
                event,
                antecedent,
            ):
                raise ValueError("Fact crosses the recorded source boundary")
            _checked(part, events)
        page = owners[event]
        text = events[event][1]
        left, right = proof["subject"], proof["object"]
        predicate, swapped = _predicate(relation, proof["predicate"]["text"])
        if swapped:
            left, right = right, left
        a, b = (_key(x["text"]) for x in (left, right))
        if not guard and _guard(text):
            guard = text
        if antecedent and not guard and _guard(events[antecedent][1]):
            guard = events[antecedent][1]
        db.execute(
            "INSERT INTO fact_unit VALUES (?,?,?,?,?,?,?,?,?,?)",
            (fid, event, page, a, predicate, b, int(swapped), guard, antecedent, kind),
        )
        count += 1
        if guard or kind == "dependency" or a == b:
            continue
        # An endpoint can participate in many relations, even in one sentence.
        # Only exact, unambiguous name bindings are eligible as join variables.
        for key, part, other, side in ((a, left, right, "actor"), (b, right, left, "target")):
            if not key or len(key) < 3 or key in event_facts._GENERIC or key.isdecimal():
                continue
            if key in aliases and key not in canonical:
                continue
            if key not in canonical and not (part["label"] in _NAMED and " " in key):
                continue
            entity = canonical.get(key, key)
            if entity in event_facts._STOP or part["label"] in {
                "DATE",
                "CARDINAL",
                "ORDINAL",
                "TIME",
                "PRON",
            }:
                continue
            words = participant_index.cues(predicate) | participant_index.cues(other["text"])
            signal = words - participant_index.cues(part["text"]) - {"described", "as", "describ"}
            ports.append(
                (
                    entity,
                    page,
                    event,
                    fid,
                    side,
                    " " + " ".join(sorted(signal)) + " ",
                    int(entity == topics[page]),
                )
            )
    # A literal name in an unparsed clause is a lookup key, not a
    # predicate. It may lead to a verified argument but never to another
    # bare mention. Do not infer that every sentence is about its heading.
    bound = {(item[0], item[2]) for item in ports}
    names = set(topics.values())
    literal = {
        tuple(alias.split()): entity
        for alias, entity in canonical.items()
        if entity in names
        and len(alias) >= 3
        and alias not in event_facts._GENERIC
        and alias not in event_facts._STOP
        and not alias.isdecimal()
    }
    matcher = event_facts.AliasMatcher(literal)
    for event, (_, text) in events.items():
        if _guard(text):
            continue
        page = owners[event]
        for parts in matcher.find(text):
            entity = literal[parts]
            if (entity, event) in bound:
                continue
            if (
                len(parts) == 1
                and parts[0].isascii()
                and not re.search(r"\b" + re.escape(parts[0].capitalize()) + r"\b", text)
            ):
                continue
            signal = participant_index.cues(text) - participant_index.cues(" ".join(parts))
            if not signal:
                continue
            bound.add((entity, event))
            ports.append(
                (
                    entity,
                    page,
                    event,
                    None,
                    "mention",
                    " " + " ".join(sorted(signal)) + " ",
                    int(entity == topics[page]),
                )
            )
    db.executemany("INSERT INTO fact_port VALUES (?,?,?,?,?,?,?)", ports)
    db.execute("""INSERT INTO fact_port_frequency
        SELECT entity,count(DISTINCT page) FROM fact_port GROUP BY entity
        HAVING count(DISTINCT page) BETWEEN 2 AND 24 AND count(unit)>0 AND count(*)<=100""")
    return {
        "fact_units": count,
        "fact_ports": len(ports),
        "fact_keys": db.execute("SELECT count(*) FROM fact_port_frequency").fetchone()[0],
    }


def original(db: sqlite3.Connection, unit: int) -> dict[str, Any]:
    """Resolve a unit to its argument spans, including the literal antecedent if present."""
    row = db.execute(
        """SELECT u.event,u.page,u.actor,u.predicate,u.target,u.swapped,u.guard,
        u.antecedent,u.kind,f.proof,l.locator,l.source_digest FROM fact_unit u
        JOIN semantic_frame f ON u.id=f.id JOIN locators l ON l.id=u.page WHERE u.id=?""",
        (unit,),
    ).fetchone()
    if not row:
        raise KeyError(unit)
    event, page, actor, predicate, target, swapped, guard, prior, kind, raw, locator, digest = row
    events = {
        i: (start, text)
        for i, start, text in db.execute(
            "SELECT id,start,text FROM events WHERE id IN (?,?) AND locator_id=? ORDER BY start",
            (event, prior, page),
        )
    }
    proof = json.loads(raw)
    for part in proof.values():
        _checked(part, events)
    if swapped:
        proof["subject"], proof["object"] = proof["object"], proof["subject"]
    return dict(
        id=unit,
        actor=actor,
        predicate=predicate,
        target=target,
        kind=kind,
        swapped=bool(swapped),
        guard=guard,
        locator=locator,
        digest=digest,
        proof=proof,
        originals=[
            dict(event=i, start=offset, end=offset + len(t), text=t)
            for i, (offset, t) in events.items()
        ],
    )
