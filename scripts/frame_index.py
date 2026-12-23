"""Bind source-backed semantic frames into the existing fixed-width passage walk."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections import Counter, defaultdict
from typing import NamedTuple

if __package__:
    from . import event_facts, event_routes, semantic_frames
else:
    import event_facts
    import event_routes
    import semantic_frames

_SCHEMA = """
CREATE TABLE semantic_frame(
 id INTEGER PRIMARY KEY, event INTEGER NOT NULL REFERENCES events(id),
 kind TEXT NOT NULL, subject TEXT NOT NULL, relation TEXT NOT NULL, object TEXT NOT NULL,
 antecedent INTEGER REFERENCES events(id), guard TEXT NOT NULL, proof TEXT NOT NULL
);
CREATE INDEX frame_event ON semantic_frame(event);
CREATE INDEX frame_reverse ON semantic_frame(object,relation);
CREATE INDEX frame_forward ON semantic_frame(subject,relation);
"""


class Posting(NamedTuple):
    frame: int | None
    part: semantic_frames.Span
    topic: bool
    kind: str
    scope: str | None
    heading: str = ""


def _proof(p: Posting) -> dict:
    return dict(
        event=p.part.event,
        start=p.part.start,
        end=p.part.end,
        text=p.part.text,
        topic=p.topic,
        alias="",
        scope=p.scope,
        frame=p.frame,
        kind=p.kind,
        heading=p.heading,
    )


def _key(value: str) -> str:
    return " ".join(event_facts.index_terms(value))


def _arcs(db: sqlite3.Connection, groups: dict[str, dict[int, Posting]]) -> int:
    extra = {}
    for phrase, pages in groups.items():
        if len(pages) < 2 or len(pages) > 16:
            continue
        topics = {pid for pid, p in pages.items() if p.topic}
        role = phrase.startswith("role ")
        if role and sum(p.kind == "role" for p in pages.values()) != 1:
            continue
        if not topics and not role and (len(pages) > 4 or " " not in phrase):
            continue
        if len(topics) > 3:
            continue
        for src, a in pages.items():
            for dst, b in pages.items():
                if (
                    src == dst
                    or (topics and a.topic == b.topic)
                    or (a.scope and b.scope and a.scope != b.scope)
                ):
                    continue
                if role and {a.kind, b.kind} != {"role", "possessive"}:
                    continue
                if (
                    not topics
                    and not role
                    and (a.kind == b.kind or "description" not in {a.kind, b.kind})
                ):
                    continue
                value = 0.99 if role else 0.92 if b.topic else 0.80 if a.topic else 0.64
                if a.heading or b.heading:
                    # A title gives context, never an identity assertion.
                    value *= 0.85
                value /= 1 + 0.25 * math.log2(len(pages) - 1)
                if (src, dst) not in extra or extra[src, dst][0] < value:
                    extra[src, dst] = (value, phrase, a, b)
    before = db.total_changes
    db.executemany(
        """INSERT INTO witness_arc VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(src,dst) DO UPDATE SET via=excluded.via,origin=excluded.origin,
        target=excluded.target,strength=excluded.strength,witness=excluded.witness
        WHERE excluded.via LIKE 'role %' AND excluded.strength>witness_arc.strength""",
        (
            (
                i,
                j,
                key,
                a.part.event,
                b.part.event,
                score,
                json.dumps([_proof(a), _proof(b)], ensure_ascii=False, separators=(",", ":")),
            )
            for (i, j), (score, key, a, b) in extra.items()
        ),
    )
    return db.total_changes - before


def _topics(
    groups: dict[str, dict[int, Posting]],
    definitions: dict[str, dict[int, str]],
    subjects: dict[int, Posting],
) -> None:
    """Connect a literal argument to a uniquely titled document.

    Keep the heading separate from the clause. The clause may be about
    another subject within that document. Ambiguous titles are dropped.
    """
    for name, targets in definitions.items():
        if len(set(targets.values())) > 1 or len(targets) > 3:
            continue
        refs = groups.get(name)
        if not refs or not (refs.keys() - targets.keys()):
            continue
        for page, title in targets.items():
            if page not in refs and page in subjects:
                refs[page] = subjects[page]._replace(topic=True, heading=title)


def project(db: sqlite3.Connection, parsed: sqlite3.Connection) -> dict:
    if not parsed.execute("SELECT 1 FROM sqlite_master WHERE name='syntax_unit'").fetchone():
        return {}
    for ddl in _SCHEMA.split(";"):
        if ddl.strip():
            db.execute(ddl)
    sources = {
        loc: (pid, digest, stamp, title)
        for pid, loc, digest, stamp, title in db.execute(
            "SELECT id,locator,source_digest,page_stamp,title FROM locators"
        )
    }
    profiles = {i: json.loads(s) for i, s in db.execute("SELECT page,signals FROM witness_profile")}
    groups = defaultdict(dict)
    holders = defaultdict(set)
    owners = defaultdict(set)
    local_cues = defaultdict(set)
    counts = Counter()
    pages = {}
    for sid, loc, digest, stamp in parsed.execute(
        "SELECT id,locator,body_digest,page_stamp FROM source"
    ):
        if loc in sources and sources[loc][1:3] == (digest, stamp):
            pages[sid] = sources[loc][0]
    definitions = defaultdict(dict)
    subjects = {}
    headings = {pid: title for pid, _, _, title in sources.values()}
    for sid, key in parsed.execute("SELECT source,key FROM source_alias"):
        if sid in pages and len(key) >= 3 and not key.isdecimal():
            pid = pages[sid]
            definitions[key][pid] = headings[pid]
    ambiguous = {k for k, refs in definitions.items() if len(set(refs.values())) > 1}
    for key in ambiguous:
        del definitions[key]
    titles = defaultdict(set)
    for key, refs in definitions.items():
        for pid in refs:
            titles[pid].add(_key(key))
    previous = None
    active = None
    rows = parsed.execute(
        "SELECT source,start,digest,tokens FROM syntax_unit ORDER BY source,start"
    )
    for sid, start, digest, raw in rows:
        page = pages.get(sid)
        if not page:
            continue
        if page != active:
            active = page
            previous = None
            events = {
                offset: (n, eid, text, section)
                for n, (eid, offset, text, section) in enumerate(
                    db.execute(
                        "SELECT id,start,text,section FROM events "
                        "WHERE locator_id=? ORDER BY start",
                        (page,),
                    )
                )
            }
            last = -1
        if start not in events:
            previous = None
            continue
        n, eid, text, section = events[start]
        if hashlib.sha256(text.encode()).hexdigest() != digest:
            raise ValueError("Stale source in semantic frame projection")
        unit = semantic_frames.Unit(eid, start, text, section, raw)
        frames, previous = unit.compile(previous if n == last + 1 else None)
        last = n
        if previous is None:
            continue
        scope = event_routes.only_year(text)
        guard = text if previous.scope else ""
        # Retain exact named mentions even when the dependency parser missed
        # their role. A mention contributes no predicate and no identity.
        if not guard:
            for i, tok in enumerate(unit.tokens):
                if tok.iob != "B" or tok.label in {"DATE", "TIME", "CARDINAL", "ORDINAL"}:
                    continue
                part = unit.span(i, True)
                if part.key in definitions:
                    groups[part.key].setdefault(
                        page, Posting(None, part, page in definitions[part.key], "mention", scope)
                    )
        if not frames:
            continue
        signals = profiles.setdefault(page, {})
        for f in frames:
            proof = {
                k: v._asdict()
                for k, v in (
                    ("subject", f.left),
                    ("predicate", f.predicate),
                    ("object", f.right),
                    ("pronoun", f.pronoun),
                )
                if v
            }
            before = next((part.event for part in (f.left, f.right) if part.event != eid), None)
            fid = db.execute(
                "INSERT INTO semantic_frame VALUES (NULL,?,?,?,?,?,?,?,?)",
                (
                    eid,
                    f.kind,
                    f.left.key,
                    f.relation,
                    f.right.key,
                    before,
                    guard,
                    json.dumps(proof, ensure_ascii=False, separators=(",", ":")),
                ),
            ).lastrowid
            counts[f.kind] += 1
            if (
                not guard
                and f.left.event == eid
                and f.kind in {"argument", "description", "passive"}
            ):
                subjects.setdefault(page, Posting(fid, f.left, False, "context", scope))
            # Only the model's observed lexical lemma can contribute a
            # predicate cue. Do not equate a guessed synonym with a fact.
            cues = event_routes._features(f.relation + " " + f.predicate.text, "")
            for cue in sorted(cues):
                if cue in {"as", "described", "have", "do", "be", "say"}:
                    continue
                local_cues[page].add(cue)
                existing = signals.get(cue)
                if not existing or existing[0] == eid or f.kind == "coreference":
                    signals[cue] = (eid, before or 0, fid)
            if f.kind in {"role", "possessive"}:
                name = _key(f.relation + " " + f.right.key)
                if name and " " in name:
                    key = "role " + name
                    if f.kind == "role":
                        holders[key].add(f.left.key)
                    if page not in groups[key] or f.kind == "role":
                        groups[key][page] = Posting(fid, f.predicate, False, f.kind, scope)
            if f.kind == "dependency":
                continue
            for part in (f.left, f.right):
                if (
                    part.key in definitions
                    and not guard
                    and (part.label != "NOUN" or " " in part.key)
                ):
                    groups[part.key].setdefault(
                        page, Posting(fid, part, page in definitions[part.key], f.kind, scope)
                    )
                key = _key(part.key)
                if (
                    len(key) < 3
                    or key.isnumeric()
                    or part.label in {"DATE", "TIME", "CARDINAL", "ORDINAL"}
                ):
                    continue
                topic = key in titles[page]
                if not topic and " " not in key and part.label == "NOUN":
                    continue
                if f.kind == "description" and part == f.right:
                    owners[key].add(f.left.key)
                old = groups[key].get(page)
                if not old or (f.kind == "description" and old.kind != "description"):
                    groups[key][page] = Posting(fid, part, topic, f.kind, scope)
    _topics(groups, definitions, subjects)
    for key in ambiguous:
        groups.pop(_key(key), None)
    for mapping in (owners, holders):
        for key, values in mapping.items():
            if len(values) > 1:
                groups.pop(key, None)
    changed = _arcs(db, groups)
    # Compile a one-step predicate forecast. A forecast can order the
    # existing beam, but it can never count as a satisfied requirement.
    forecast = defaultdict(set)
    frequencies = Counter()
    for signals in profiles.values():
        frequencies.update(signals.keys())

    for src, dst in db.execute("SELECT src,dst FROM witness_arc WHERE strength>=0.6"):
        # A frequent verb has little power to discriminate continuations.
        forecast[src].update(
            k for k in local_cues[dst] if frequencies[k] <= math.sqrt(len(profiles))
        )

    def packed(page: int, signals: dict) -> str:
        hop = sorted(forecast.get(page, set()) - signals.keys(), key=lambda k: (frequencies[k], k))
        return " " + " ".join([*signals, *("~" + term for term in hop[:64])]) + " "

    db.executemany(
        "INSERT OR REPLACE INTO witness_profile VALUES (?,?,?)",
        (
            (pid, packed(pid, s), json.dumps(s, separators=(",", ":")))
            for pid, s in profiles.items()
        ),
    )
    db.executemany("INSERT OR REPLACE INTO witness_df VALUES (?,?)", frequencies.items())
    return {
        "semantic_frames": sum(counts.values()),
        "frame_kinds": dict(counts),
        "frame_arcs": changed,
        "witness_arcs": db.execute("SELECT COUNT(*) FROM witness_arc").fetchone()[0],
        "witness_profiles": len(profiles),
    }
