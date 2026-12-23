"""Project verified dependency arguments onto the original event IDs at index time."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

if __package__:
    from . import (
        chain_index,
        directed_index,
        episode_index,
        fact_units,
        frame_index,
        inverse_facts,
        participant_index,
        predicate_vocabulary,
        witness_graph,
    )
else:
    import chain_index
    import directed_index
    import episode_index
    import fact_units
    import frame_index
    import inverse_facts
    import participant_index
    import predicate_vocabulary
    import witness_graph

_SCHEMA = """
CREATE TABLE semantic_end (
    id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES events(id),
    locator_id INTEGER NOT NULL REFERENCES locators(id), entity TEXT NOT NULL,
    start INTEGER NOT NULL, surface TEXT NOT NULL, side TEXT NOT NULL,
    predicate TEXT NOT NULL, predicate_key TEXT NOT NULL, direction TEXT NOT NULL,
    conditions TEXT NOT NULL, cues TEXT NOT NULL,
    UNIQUE(event_id,entity,start,side,predicate_key)
);
CREATE INDEX sem_event ON semantic_end(event_id);
CREATE INDEX sem_entity ON semantic_end(entity,locator_id);
CREATE TABLE semantic_pair (
    parent INTEGER NOT NULL, left_id INTEGER NOT NULL REFERENCES semantic_end(id),
    right_id INTEGER NOT NULL REFERENCES semantic_end(id),
    PRIMARY KEY(parent,left_id,right_id)
) WITHOUT ROWID;
"""
_ENTITY_TYPES = {"PERSON", "PER", "ORG", "GPE", "LOC", "FAC", "WORK_OF_ART", "EVENT", "PRODUCT"}
_NAME = re.compile(r"\b[A-Z][\w’-]+(?:\s+[A-Z][\w’-]+)+|\b[A-Z]{2,}\b")
_NEGATION = re.compile(
    r"\b(?:not|never|neither|without|no longer)\b|n['’]t\b|不得|并非|不再|不能|不由|禁止", re.I
)


def _verified(row: sqlite3.Row, event: sqlite3.Row) -> dict:
    claim = json.loads(row["witness"])
    text = event["text"]
    origin = event["start"]
    for part in (
        claim["subject"],
        claim["predicate"],
        claim["object"],
        claim["clause"],
        *claim["conditions"],
    ):
        a, b = part["start"] - origin, part["end"] - origin
        if not 0 <= a < b <= len(text) or text[a:b] != part["text"]:
            raise ValueError("Relation span does not match its source event")
    if (
        hashlib.sha256(claim["clause"]["text"].encode()).hexdigest() != row["digest"]
        or claim["key"] != row["predicate_key"]
        or claim["direction"] != row["direction"]
    ):
        raise ValueError("Inconsistent directed relation")
    return claim


def _aliases(db: sqlite3.Connection) -> dict[tuple[int, str], str]:
    # Both names must be attested in the same sentence used for the path.
    by_name = defaultdict(set)
    for source, key, canonical in db.execute("SELECT source,key,canonical FROM attributed_alias"):
        by_name[key].add(canonical)
    return {
        (source, key): canonical
        for source, key, canonical in db.execute(
            "SELECT source,key,canonical FROM attributed_alias"
        )
        if len(by_name[key]) == 1
    }


def project(db: sqlite3.Connection, wiki: Path) -> dict[str, int]:
    with directed_index.current(wiki) as parsed:
        if parsed is None:
            return {}
        return _compile(db, parsed, predicate_vocabulary.load(wiki))


def _compile(
    db: sqlite3.Connection, parsed: sqlite3.Connection, vocab: dict[str, list[str]]
) -> dict[str, int]:
    for sql in _SCHEMA.split(";"):
        if sql.strip():
            db.execute(sql)
    inverse_facts.create(db)
    aliases = _aliases(parsed)
    source_key = None
    events = []
    index = 0
    rows = parsed.execute("""SELECT r.*, s.locator,s.body_digest,s.page_stamp
        FROM relation r JOIN source s ON s.id=r.source
        WHERE r.negated=0 ORDER BY r.source,r.start,r.id""")
    for row in rows:
        if row["source"] != source_key:
            source_key = row["source"]
            index = 0
            cursor = db.execute(
                """SELECT e.id,e.locator_id,e.start,e.end,e.text FROM locators l
                JOIN events e ON e.locator_id=l.id WHERE l.locator=? AND l.source_digest=?
                AND l.page_stamp=? ORDER BY e.start""",
                (row["locator"], row["body_digest"], row["page_stamp"]),
            )
            cursor.row_factory = sqlite3.Row
            events = cursor.fetchall()
        while index < len(events) and events[index]["end"] <= row["start"]:
            index += 1
        if (
            index >= len(events)
            or row["start"] < events[index]["start"]
            or row["end"] > events[index]["end"]
        ):
            continue
        event = events[index]
        claim = _verified(row, event)
        if claim["negated"] or _NEGATION.search(event["text"]):
            continue
        predicate = claim["predicate"]["text"]
        cues = " ".join([claim["key"], *vocab.get(claim["key"], ())])
        conditions = json.dumps([c["text"] for c in claim["conditions"]], ensure_ascii=False)
        named = {}
        for side in ("subject", "object"):
            part = claim[side]
            surface = part["text"]
            # Never collapse a free pronoun to the document title.
            literal = directed_index.key(surface)
            if literal != row[side + "_key"] or len(literal) < 2:
                continue
            canonical = aliases.get((source_key, literal))
            if canonical and canonical in directed_index.key(event["text"]):
                literal = canonical
            if not (claim[side + "_type"] in _ENTITY_TYPES or _NAME.fullmatch(surface)):
                continue
            named[side] = literal
            db.execute(
                """INSERT OR IGNORE INTO semantic_end
                VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    event["id"],
                    event["locator_id"],
                    literal,
                    part["start"],
                    surface,
                    side,
                    predicate,
                    claim["key"],
                    claim["direction"],
                    conditions,
                    cues,
                ),
            )
        inverse_facts.record(db, event["id"], claim, named, cues)
    # Materialize sparse two-sided joins. Hubs and same-page loops provide
    # little disambiguation and stay available to ordinary lexical search.
    db.execute("""INSERT INTO semantic_pair
        WITH sparse AS (
            SELECT entity FROM semantic_end GROUP BY entity
            HAVING count(DISTINCT locator_id) BETWEEN 2 AND 8 AND count(*)<=18
        )
        SELECT a.locator_id,a.id,b.id FROM sparse k
        JOIN semantic_end a ON a.entity=k.entity
        JOIN semantic_end b ON b.entity=k.entity AND a.locator_id<>b.locator_id
        WHERE a.predicate_key<>b.predicate_key""")
    return {
        **inverse_facts.finish(db),
        **witness_graph.build(db, parsed),
        **frame_index.project(db, parsed),
        **participant_index.project(db, vocab),
        **chain_index.project(db),
        **episode_index.project(db),
        **fact_units.project(db),
        "semantic_ends": db.execute("SELECT count(*) FROM semantic_end").fetchone()[0],
        "semantic_pairs": db.execute("SELECT count(*) FROM semantic_pair").fetchone()[0],
        "predicate_variants": sum(map(len, vocab.values())),
    }
