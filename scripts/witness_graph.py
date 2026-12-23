"""Follow named references between source passages, separately from asserted facts."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

if __package__:
    from . import directed_index, event_facts, event_links, event_routes
else:
    import directed_index
    import event_facts
    import event_links
    import event_routes

Row = dict[str, Any]
_ANAPHOR = re.compile(
    r"^\s*(?:He\b|She\b|It\b|They\b|His\b|Her\b|Its\b|Their\b|他|她|它|该机构|该公司)", re.I
)
_ORG = re.compile(r"[\u3400-\u9fff]")
_SCHEMA = """
CREATE TABLE witness_arc(
 src INTEGER REFERENCES locators(id), dst INTEGER REFERENCES locators(id),
 via TEXT, origin INTEGER REFERENCES events(id), target INTEGER REFERENCES events(id),
 strength REAL, witness TEXT,
 PRIMARY KEY(src,dst)
) WITHOUT ROWID;
CREATE TABLE witness_profile(
 page INTEGER PRIMARY KEY REFERENCES locators(id), terms TEXT, signals TEXT
);
CREATE TABLE witness_df(term TEXT PRIMARY KEY, n INTEGER) WITHOUT ROWID;
"""


@dataclass(frozen=True)
class Name:
    event: int
    start: int
    text: str
    topic: bool
    alias: str = ""
    scope: str | None = None


def _eligible(key: str) -> bool:
    if not key or key in event_facts._STOP or key.isdecimal():
        return False
    return len(key) >= (2 if _ORG.search(key) else 3)


def _span(n: Name) -> dict:
    return dict(
        event=n.event,
        start=n.start,
        end=n.start + len(n.text),
        text=n.text,
        topic=n.topic,
        alias=n.alias,
        scope=n.scope,
    )


def build(db: sqlite3.Connection, parsed: sqlite3.Connection) -> dict[str, int]:
    """Reuse the verified local parse. No prompts, QA labels or inferred triples."""
    for sql in _SCHEMA.split(";"):
        if sql.strip():
            db.execute(sql)
    current = {
        loc: (pid, title, digest, stamp)
        for pid, loc, title, digest, stamp in db.execute(
            "SELECT id,locator,title,source_digest,page_stamp FROM locators"
        )
    }
    source = {}
    for sid, loc, digest, stamp in parsed.execute(
        "SELECT id,locator,body_digest,page_stamp FROM source"
    ):
        item = current.get(loc)
        if item and item[2:] == (digest, stamp):
            source[sid] = item[:2]
    mentions = defaultdict(list)
    for sid, key, start, end, text in parsed.execute(
        "SELECT source,key,start,end,text FROM entity_mention ORDER BY source,start,end DESC"
    ):
        if sid in source and _eligible(key):
            mentions[source[sid][0]].append((start, end, key, text))
    titles = defaultdict(set)
    owners = defaultdict(set)
    for sid, key in parsed.execute("SELECT source,key FROM source_alias"):
        if sid in source and _eligible(key):
            page, title = source[sid]
            titles[page].add(key)
            owners[key].add(directed_index.key(title))
    # An acronym can be ambiguous even if only one document declares it.
    declared = defaultdict(set)
    local = defaultdict(dict)
    for sid, key, canonical, start, end, text in parsed.execute(
        "SELECT source,key,canonical,start,end,excerpt FROM attributed_alias"
    ):
        if sid in source and _eligible(key):
            declared[key].add(canonical)
            local[source[sid][0]][key] = (canonical, start, end, text)
    aliases = {k: next(iter(v)) for k, v in declared.items() if len(v) == 1 and not owners[k]}
    events = defaultdict(list)
    for page, eid, start, text, preds, section, year in db.execute(
        "SELECT locator_id,id,start,text,predicates,section,year "
        "FROM events ORDER BY locator_id,start"
    ):
        events[page].append((eid, start, text, preds, section, year))
    names = defaultdict(dict)
    frequencies = Counter()
    profiles = []
    continuations = 0
    for page, units in events.items():
        if not titles[page] or not mentions[page]:
            continue
        signals = {}
        by_event = defaultdict(set)
        cursor = 0
        for pos, end, key, raw in mentions[page]:
            while cursor < len(units) and units[cursor][1] + len(units[cursor][2]) <= pos:
                cursor += 1
            if cursor == len(units):
                break
            eid, offset, text = units[cursor][:3]
            if (
                pos < offset
                or text[pos - offset : end - offset] != raw
                or directed_index.key(raw) != key
            ):
                continue
            if event_links._NEGATION.search(text):
                continue
            # Keep an attributed alias local to the passage that states both forms.
            declaration = local[page].get(key)
            alias = ""
            if declaration and aliases.get(key) == declaration[0]:
                canonical, a, b, excerpt = declaration
                if a >= offset and text[a - offset : b - offset] == excerpt and a <= pos < end <= b:
                    key, alias = canonical, excerpt
            by_event[eid].add(key)
            topic = key in titles[page] and len(owners[key]) == 1
            old = names[key].get(page)
            if not old or topic and not old.topic:
                names[key][page] = Name(eid, pos, raw, topic, alias, event_routes.only_year(text))
        # Keep a literal antecedent alongside a possible continuation. Do not
        # equate a pronoun with a page heading, or infer a new argument.
        previous = None
        for eid, offset, text, preds, section, year in units:
            if event_links._NEGATION.search(text):
                previous = None
                continue
            antecedent = 0
            if previous and previous[1] == section and _ANAPHOR.search(text):
                antecedent = previous[0]
                continuations += 1
            keys = by_event[eid]
            previous = (eid, section) if len(keys) == 1 and keys & titles[page] else None
            cues = event_routes._features(text, preds)
            if year:
                cues |= {":date"}
            for term in sorted(cues):
                signals.setdefault(term, (eid, antecedent))
        if signals:
            frequencies.update(signals.keys())
            profiles.append(
                (page, " " + " ".join(signals) + " ", json.dumps(signals, separators=(",", ":")))
            )
    db.executemany("INSERT INTO witness_profile VALUES(?,?,?)", profiles)
    db.executemany("INSERT INTO witness_df VALUES(?,?)", frequencies.items())
    # Resolve a declared short form in another source only through its actual
    # declaration page. This also keeps the defining quote inside bundle scope.
    for page, entries in local.items():
        for key, (canonical, a, b, text) in entries.items():
            other = names.get(canonical, {}).get(page)
            if aliases.get(key) == canonical and other and key in names:
                for eid, offset, body, *_ in events[page]:
                    if (
                        a >= offset
                        and body[a - offset : b - offset] == text
                        and not event_links._NEGATION.search(body)
                    ):
                        names[key][page] = Name(
                            eid, a, text, other.topic, text, event_routes.only_year(body)
                        )
                        break
    arcs = {}
    for key, refs in names.items():
        if not 2 <= len(refs) <= 48 or len(owners[key]) > 1:
            continue
        topical = {page for page, n in refs.items() if n.topic}
        multi = " " in key or bool(_ORG.search(key))
        if not topical and (len(refs) > 5 or not multi):
            continue
        for src, first in refs.items():
            for dst, last in refs.items():
                if src == dst or (topical and first.topic == last.topic):
                    continue
                weight = 1.0 if last.topic else 0.87 if first.topic else 0.68
                weight *= (1 if multi else 0.80) / (1 + 0.21 * math.log2(len(refs) - 1))
                old = arcs.get((src, dst))
                if old is None or old[0] < weight:
                    arcs[src, dst] = (weight, key, first, last)
    db.executemany(
        "INSERT INTO witness_arc VALUES(?,?,?,?,?,?,?)",
        (
            (
                i,
                j,
                key,
                left.event,
                right.event,
                weight,
                json.dumps([_span(left), _span(right)], ensure_ascii=False, separators=(",", ":")),
            )
            for (i, j), (weight, key, left, right) in arcs.items()
        ),
    )
    return {
        "witness_arcs": len(arcs),
        "witness_profiles": len(profiles),
        "continuations": continuations,
    }


@dataclass(frozen=True)
class Trail:
    root: int
    rows: tuple[Row, ...]
    missing: frozenset[str]
    value: float
    visited: frozenset[int]
    scope: str | None


# Only index postings are scored here. Fetch one scoped source witness per
# selected destination, charging both the posting and the original row.
_SQL = """
WITH frontier AS (
    SELECT key AS idx,value AS page FROM json_each(?1)
), scored AS MATERIALIZED (
    SELECT f.idx,a.src,a.dst,a.via,a.origin,a.target,a.strength,
           a.strength*(1+coalesce((
             SELECT sum(CASE WHEN instr(p.terms,' '||cue.key||' ')>0 THEN cue.value
                 WHEN ?6 AND instr(p.terms,' ~'||cue.key||' ')>0 THEN 0.45*cue.value
                 ELSE 0 END) FROM json_each(?2,'$['||f.idx||']') cue
           ),0))/(1+0.16*f.idx) AS quality
    FROM frontier f CROSS JOIN witness_arc a ON a.src=f.page
    JOIN witness_profile p ON p.page=a.dst
    JOIN locators allowed ON allowed.id=a.dst
    WHERE a.dst NOT IN (SELECT value FROM json_each(?3))
    AND a.via NOT IN (SELECT value FROM json_each(?4,'$['||f.idx||']'))
), best AS (
    SELECT *, row_number() OVER (PARTITION BY dst ORDER BY quality DESC,idx) AS rn
    FROM scored
), chosen AS MATERIALIZED (
    SELECT * FROM best WHERE rn=1 ORDER BY quality DESC,dst LIMIT ?5
)
SELECT c.*,a.witness,p.signals FROM chosen c
JOIN witness_arc a ON a.src=c.src AND a.dst=c.dst
JOIN witness_profile p ON p.page=c.dst
ORDER BY c.quality DESC,c.dst
"""


def _stitch(
    db: sqlite3.Connection,
    roots: dict[int, Row],
    active: list[Trail],
    years: set[str],
    weights: dict[str, float],
    budget: int,
) -> tuple[list[Trail], int]:
    """An independently retrieved page can still be a missing middle step."""
    if budget < 1 or len(roots) < 2:
        return [], 0
    starts = {a.root: a for a in active}
    pages = json.dumps(list(roots))
    rows = db.execute(
        """
        SELECT a.src,a.dst,a.via,a.strength,a.witness
        FROM json_each(?) q CROSS JOIN witness_arc a ON a.src=q.value
        JOIN json_each(?) dest ON dest.value=a.dst
        WHERE q.key < dest.key
        ORDER BY q.key,a.strength DESC,dest.key LIMIT ?
    """,
        (pages, pages, min(budget, event_routes._BEAM)),
    )
    debit = 0
    prefixes = []
    for src, dst, via, strength, raw in rows:
        debit += 1
        witness = json.loads(raw)
        row = roots[dst]
        base = starts[src]
        scope = {base.scope, starts[dst].scope, *(x.get("scope") for x in witness)} - {None}
        if len(scope) > 1 or (years and scope and not years & scope):
            continue
        if any(event_links._NEGATION.search(roots[i]["text"]) for i in (src, dst)):
            continue
        # A non-topic occurrence has to be in the selected sentence itself.
        if any(
            not w["topic"] and w["event"] != roots[i]["event_id"]
            for i, w in zip((src, dst), witness, strict=True)
        ):
            continue
        novel = (base.missing - starts[dst].missing) - event_routes._features(via, "")
        gain = sum(weights.get(t, 0) for t in sorted(novel))
        step = dict(
            row,
            via=via,
            matched=sorted(novel),
            gain=gain,
            binding=dict(src=src, dst=dst, origin=witness[0], target=witness[1], antecedent=0),
        )
        prefixes.append(
            Trail(
                src,
                (step,),
                base.missing & starts[dst].missing,
                strength * (base.value + gain),
                frozenset({src, dst}),
                next(iter(scope), None),
            )
        )
    return prefixes, debit


def walk(
    db: sqlite3.Connection,
    columns: str,
    seeds: list[Row],
    question: str,
    terms: set[str],
    labels: set[str],
    date: bool,
    limit: int,
    budget: int,
) -> tuple[list[Trail], int]:
    """Carry unmet cues from a sparse named reference to its next source."""
    if (
        limit < 3
        or not seeds
        or budget < 2
        or not db.execute(
            "SELECT 1 FROM main.sqlite_master WHERE name='witness_arc' AND type='table'"
        ).fetchone()
    ):
        return [], 0
    required = event_routes._features(" ".join(sorted(terms)), " ".join(sorted(labels)))
    if date:
        required |= {":date"}
    if not required:
        return [], 0
    counts = dict(
        db.execute(
            "SELECT term,n FROM witness_df WHERE term IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(required)),),
        )
    )
    if not counts:
        return [], 0
    weights = {k: 1 / (1 + 0.09 * math.log2(n)) for k, n in counts.items()}
    years = set(event_routes._YEAR.findall(question))
    roots = {s["locator_id"]: s for s in seeds[: event_routes._BEAM]}
    active = []
    for rank, (page, r) in enumerate(roots.items()):
        found = event_routes._features(r["text"] + " " + r["title"], r["predicates"])
        active.append(
            Trail(
                page,
                (),
                required - found,
                1 / (1 + 0.32 * rank),
                frozenset({page}),
                event_routes.only_year(r["text"]),
            )
        )
    # Use the same maximum of two returned rows per beam slot. A link
    # between two known pages costs one edge and no extra source read.
    budget = min(budget, 2 * event_routes._BEAM * event_routes._DEPTH)
    prefixes, debit = _stitch(db, roots, active, years, weights, budget)
    unscoped = not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='locators'").fetchone()
    visited = set(roots)
    output = []
    for _ in range(min(limit - 1, event_routes._DEPTH)):
        slots = min(event_routes._BEAM, (budget - debit) // 2)
        if not active or not slots:
            break
        params = (
            json.dumps([a.rows[-1]["locator_id"] if a.rows else a.root for a in active]),
            json.dumps(
                [{k: weights[k] for k in sorted(a.missing) if k in weights} for a in active]
            ),
            json.dumps(sorted(visited)),
            json.dumps([[r["via"] for r in a.rows] for a in active]),
            slots,
            unscoped
            and len(active[0].rows) + 2 < limit
            and len(active[0].rows) + 1 < event_routes._DEPTH,
        )
        chosen = {}
        for hit in db.execute(_SQL, params):
            debit += 1
            parent = active[hit["idx"]]
            page = hit["dst"]
            witness = json.loads(hit["witness"])
            terms_by_event = defaultdict(set)
            context = {}
            via = event_routes._features(hit["via"], "")
            frame_cues = defaultdict(dict)
            for key, signal in json.loads(hit["signals"]).items():
                event, prev = signal[:2]
                if key in parent.missing and key not in via:
                    if event == hit["target"] or prev == hit["target"] or witness[1]["topic"]:
                        terms_by_event[event].add(key)
                        if len(signal) == 3:
                            frame_cues[event][key] = signal[2]
                        if prev or event not in context:
                            context[event] = prev
            event = max(
                terms_by_event,
                key=lambda k: (
                    sum(weights.get(t, 0) for t in sorted(terms_by_event[k])),
                    len(frame_cues.get(k, {})),
                    bool(context.get(k)),
                ),
                default=hit["target"],
            )
            chosen[event] = (parent, hit, witness, context.get(event, 0), frame_cues[event])
            visited.add(page)
        if not chosen:
            break
        wave = []
        for raw in db.execute(
            f"""SELECT {columns} FROM json_each(?) q
             JOIN events ON events.id=q.value JOIN locators ON locators.id=events.locator_id
             ORDER BY q.key""",
            (json.dumps(list(chosen)),),
        ):
            debit += 1
            row = dict(raw)
            parent, hit, witness, prev, active_frames = chosen[row["event_id"]]
            scopes = {
                event_routes.only_year(row["text"]),
                parent.scope,
                *(part.get("scope") for part in witness),
            } - {None}
            if len(scopes) > 1 or (years and scopes and not years & scopes):
                continue
            year = next(iter(scopes), None)
            seen = event_routes._features(row["text"], row["predicates"])
            if row["year"]:
                seen |= {":date"}
            via = event_routes._features(hit["via"], "")
            novel = ((seen | active_frames.keys()) & parent.missing) - via
            gain = sum(weights.get(t, 0) for t in sorted(novel))
            strength = hit["strength"]
            row.update(
                via=hit["via"],
                binding=dict(
                    src=hit["src"],
                    dst=hit["dst"],
                    origin=witness[0],
                    target=witness[1],
                    antecedent=prev,
                    frames=active_frames,
                ),
                gain=gain,
                matched=sorted(novel),
            )
            score = parent.value * (0.45 + 0.48 * strength) + strength * gain
            trail = Trail(
                parent.root,
                (*parent.rows, row),
                parent.missing - seen - novel,
                score,
                parent.visited | {row["locator_id"]},
                year or parent.scope,
            )
            if gain:
                output.append(trail)
            if trail.missing:
                wave.append(trail)
        active = sorted(wave, key=lambda t: -t.value)[: event_routes._BEAM]
    for prefix in prefixes:
        middle = prefix.rows[0]
        if middle["gain"]:
            output.append(prefix)
        for tail in tuple(output):
            if tail.root != middle["locator_id"] or len(tail.rows) + 2 > min(
                limit, event_routes._DEPTH + 1
            ):
                continue
            if prefix.root in tail.visited or any(r["via"] == middle["via"] for r in tail.rows):
                continue
            if prefix.scope and tail.scope and prefix.scope != tail.scope:
                continue
            novel = prefix.missing & set(tail.rows[-1]["matched"])
            if not novel:
                continue
            output.append(
                Trail(
                    prefix.root,
                    (*prefix.rows, *tail.rows),
                    prefix.missing & tail.missing,
                    prefix.value * 0.6 + tail.value,
                    prefix.visited | tail.visited,
                    tail.scope or prefix.scope,
                )
            )
    return sorted(output, key=lambda t: -t.value), debit


def _retention(
    db: sqlite3.Connection,
    primary: dict[int, Row],
    head: set[int],
    question: str,
) -> dict[int, float]:
    """Score only existing results. A middle page can be useful with no query words."""
    pages = json.dumps(list(primary))
    attached = defaultdict(dict)
    for src, dst, key, weight in db.execute(
        """
        SELECT a.src,a.dst,a.via,a.strength FROM json_each(?) k
        CROSS JOIN witness_arc a ON a.src=k.value
        WHERE a.dst IN (SELECT value FROM json_each(?))
    """,
        (pages, pages),
    ):
        strength = weight if dst in head else 0.48 * weight
        attached[src][key] = max(attached[src].get(key, 0.0), strength)
    tokens = event_facts.index_terms(question)
    pairs = set(zip(tokens, tokens[1:]))
    priority = {}
    for rank, (page, row) in enumerate(primary.items()):
        links = sorted(attached[page].values(), reverse=True)
        phrase = any(
            pairs.intersection(zip(seq, seq[1:]))
            for seq in (event_facts.index_terms(row[k]) for k in ("title", "text"))
        )
        # Discount repetitions of the same hub. Independent inbound and
        # outbound names carry evidence even on lexically weak pages.
        priority[page] = sum(links[:2]) + 0.45 * phrase + 1 / (1 + rank)
    return priority


def promote(
    ranked: list[Row],
    paths: list[Trail],
    question: str,
    limit: int,
    trace: dict | None,
    db: sqlite3.Connection,
) -> list[Row]:
    """Exchange only redundant evidence, keeping linked sources together."""
    if trace is not None:
        trace["witness_ids"] = sorted({r["locator_id"] for p in paths for r in p.rows})
    if not paths or not ranked:
        return ranked
    head = {r["locator_id"] for r in ranked[: max(1, limit // 3)]}
    primary = {r["locator_id"]: r for r in ranked}
    protected = {r["locator"] for r in ranked if r["locator_id"] in head}
    for row in ranked:
        for field, key in (
            ("neighborhood_path", "from"),
            ("event_path", "locator"),
            ("joint_chain", "locator"),
        ):
            if row.get(field):
                protected.add(row["locator"])
                protected.update(s[key] for s in row[field])
    required = event_routes._features(question, "")

    def covered(r: Row) -> frozenset[str]:
        return required & event_routes._features(r["title"] + " " + r["text"], "")

    signals = {i: covered(r) for i, r in primary.items()}
    priority = _retention(db, primary, head, question)
    victims = sorted(primary, key=priority.get)
    raw = event_facts.index_terms(question)
    phrases = set(zip(raw, raw[1:]))

    def exact(row: Row) -> set:
        return set().union(
            *(
                phrases.intersection(zip(seq, seq[1:]))
                for seq in (event_facts.index_terms(row[k]) for k in ("title", "text"))
            )
        )

    originals = {i: exact(r) for i, r in primary.items()}
    keep = set(primary)
    extra = {}
    satisfied = defaultdict(set)
    for path in paths:
        if path.root not in head or path.value < 0.8:
            continue
        new = path.visited - keep - extra.keys()
        if not new or len(new) + len(extra) > min(event_routes._DEPTH, limit // 3):
            continue
        # Keep evidence for distinct entities even if the same property
        # was requested for both. Block duplicate property/argument pairs.
        branch = {(r["via"], t) for r in path.rows if r["locator_id"] in new for t in r["matched"]}
        if not branch - satisfied[path.root]:
            continue
        trial = keep.copy()
        offered = set().union(
            *(covered(r) for r in path.rows), *(covered(r) for r in extra.values())
        )
        offered_pairs = set().union(
            *(exact(r) for r in path.rows), *(exact(r) for r in extra.values())
        )
        for page in victims:
            if len(trial) + len(extra) + len(new) <= limit:
                break
            if page not in trial or page in path.visited or primary[page]["locator"] in protected:
                continue
            if originals[page] - offered_pairs.union(*(originals[p] for p in trial if p != page)):
                continue
            if signals[page] <= offered.union(*(signals[p] for p in trial if p != page)):
                trial.remove(page)
        if len(trial) + len(extra) + len(new) > limit:
            continue
        keep = trial
        satisfied[path.root].update(branch)
        proof = [
            dict(
                locator=r["locator"],
                event_id=r["event_id"],
                start=r["start"],
                end=r["end"],
                text=r["text"],
                via=r["via"],
                binding=r["binding"],
            )
            for r in path.rows
        ]
        protected.add(primary[path.root]["locator"])
        for row in path.rows:
            page = row["locator_id"]
            protected.add(row["locator"])
            if page in new:
                extra[page] = dict(
                    row,
                    score=ranked[-1]["score"],
                    event_path=[],
                    witness_root=primary[path.root]["locator"],
                    witness_path=proof,
                )
    if trace is not None:
        trace["witness_selected"] = list(extra)
    return [r for page, r in primary.items() if page in keep] + list(extra.values())
