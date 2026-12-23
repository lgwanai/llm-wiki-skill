"""Recover literal routing gaps and align source episodes at index time."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from itertools import combinations
from typing import NamedTuple

if __package__:
    from . import event_facts, event_links, event_routes, semantic_frames
else:
    import event_facts
    import event_links
    import event_routes
    import semantic_frames


class Occurrence(NamedTuple):
    page: int
    event: int
    frame: int
    years: tuple[str, ...]
    places: tuple[str, ...]


def compatible(a: Occurrence, b: Occurrence) -> bool:
    """Require a shared discriminator in addition to the ordered triple."""
    if a.page == b.page:
        return False
    common = False
    for x, y in ((a.years, b.years), (a.places, b.places)):
        if x and y:
            if x != y:
                return False
            common |= len(x) == 1
    return common


def available(db: sqlite3.Connection) -> bool:
    return bool(db.execute("SELECT 1 FROM main.sqlite_master WHERE name='episode_map'").fetchone())


def project(db: sqlite3.Connection) -> dict[str, int]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='chain_profile'").fetchone():
        return {}
    db.execute("""CREATE TABLE relation_gap(
      event INTEGER REFERENCES events(id), start INTEGER, stop INTEGER, surface TEXT,
      topic TEXT, reason TEXT, PRIMARY KEY(event,start,topic)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE episode_map(
      page INTEGER PRIMARY KEY REFERENCES locators(id), routes TEXT NOT NULL)""")
    # Detect unbound mentions by comparing independently tokenized literal
    # headings with the original argument spans, not the model's output text.
    headings = defaultdict(list)
    for page, title in db.execute("SELECT id,title FROM locators"):
        key = event_facts.entity_words(event_facts._TITLE_SUFFIX.sub("", title))
        if not key or len(key) > 12 or all(w in event_facts._STOP or w.isdigit() for w in key):
            continue
        if len(key) == 1 and (len(key[0]) < 3 or key[0] in event_facts._GENERIC):
            continue
        headings[key].append(page)
    lengths = defaultdict(set)
    for key, ids in headings.items():
        if len(ids) <= 8:
            lengths[key[0]].add(len(key))
    frames = defaultdict(list)
    for f, e, a, r, b, proof in db.execute(
        """SELECT s.frame,f.event,s.actor,s.relation,s.target,f.proof
        FROM relation_slot s JOIN semantic_frame f ON f.id=s.frame
        WHERE f.guard='' AND f.kind!='dependency' ORDER BY s.frame"""
    ):
        frames[e].append((f, a, r, b, proof))
    claims = defaultdict(list)
    mentions = defaultdict(dict)
    first = {}
    gaps = []
    for eid, page, start, text in db.execute(
        "SELECT id,locator_id,start,text FROM events ORDER BY id"
    ):
        if (
            event_links._NEGATION.search(text)
            or semantic_frames._BAD.search(text)
            or semantic_frames._GUARD.search(text)
        ):
            continue
        first.setdefault(page, eid)
        arguments = []
        years = tuple(sorted(set(event_routes._YEAR.findall(text))))
        parsed = frames.pop(eid, [])
        for fid, a, r, b, proof in parsed:
            data = json.loads(proof)
            parts = (data["subject"], data["object"])
            places = tuple(
                sorted(part["key"] for part in parts if part["label"] in {"LOC", "FAC", "GPE"})
            )
            arguments.extend(
                (part["start"], part["end"], fid) for part in parts if part["event"] == eid
            )
            if (places or years) and a and b and r and a != b:
                claims[a, r, b].append(Occurrence(page, eid, fid, years, places))
        tokens = []
        offsets = []
        for m in event_links._TOKEN.finditer(text):
            for word in event_facts.entity_words(m[0]):
                tokens.append(word)
                offsets.append(m.span())
        for pos, word in enumerate(tokens):
            for n in sorted(lengths.get(word, ()), reverse=True):
                key = tuple(tokens[pos : pos + n])
                if len(key) != n or key not in headings or len(headings[key]) > 8:
                    continue
                i, j = offsets[pos][0], offsets[pos + n - 1][1]
                surface = text[i:j]
                if n == 1 and surface.isascii() and not surface[0].isupper():
                    continue
                if event_facts.entity_words(surface) != key:
                    continue
                frame = next(
                    (f for lo, hi, f in arguments if lo <= start + i and start + j <= hi), None
                )
                if page not in headings[key] and not frame:
                    gaps.append(
                        (
                            eid,
                            start + i,
                            start + j,
                            surface,
                            " ".join(key),
                            "unbound" if parsed else "no_frame",
                        )
                    )
                old = mentions[key].get(page)
                if not old or (frame and not old[1]):
                    mentions[key][page] = (eid, frame)
                break
    db.executemany("INSERT OR IGNORE INTO relation_gap VALUES(?,?,?,?,?,?)", gaps)
    graph = defaultdict(dict)

    def put(
        src: int,
        dst: int,
        kind: str,
        key: str,
        left: int,
        right: int,
        lf: int | None,
        rf: int | None,
        weight: float,
    ) -> None:
        old = graph[src].get(dst)
        if old is None or old[-1] < weight:
            graph[src][dst] = [dst, kind, key, left, right, lf, rf, weight]

    for key, group in mentions.items():
        if len(group) > 64:
            continue
        for dst in headings[key]:
            if dst not in first:
                continue
            right, rf = group.get(dst, (first[dst], None))
            for src, (left, lf) in group.items():
                if src in headings[key]:
                    continue
                # Heading is context, never a substitute subject. A literal
                # reference without a frame is only a route to another page.
                w = (1.35 if len(key) > 1 else 0.9) + 0.25 * bool(lf) + 0.2 * bool(rf)
                if len(headings[key]) > 1 or len(group) > 16:
                    w *= 0.65
                term = " ".join(key)
                put(src, dst, "reference", term, left, right, lf, rf, w)
                put(dst, src, "referenced_by", term, right, left, rf, lf, w)
    for (actor, rel, target), group in claims.items():
        if len(group) > 24:
            continue
        for a, b in combinations(group, 2):
            if compatible(a, b):
                for x, y in ((a, b), (b, a)):
                    put(
                        x.page,
                        y.page,
                        "aligned",
                        f"{actor} {rel} {target}",
                        x.event,
                        y.event,
                        x.frame,
                        y.frame,
                        2.0,
                    )
    db.executemany(
        "INSERT INTO episode_map VALUES(?,?)",
        (
            (pid, json.dumps(list(edges.values()), ensure_ascii=False, separators=(",", ":")))
            for pid, edges in graph.items()
        ),
    )
    return dict(
        relation_gaps=len(gaps),
        episode_routes=sum(map(len, graph.values())),
        aligned_routes=sum(e[1] == "aligned" for edges in graph.values() for e in edges.values()),
    )
