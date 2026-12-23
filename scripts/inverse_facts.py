"""Solve successive unknown arguments using source-bound inverted postings."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

if __package__:
    from . import event_facts, event_links, event_routes
else:
    import event_facts
    import event_links
    import event_routes

Row = dict[str, Any]

_SCHEMA = """
CREATE TABLE bound_fact(
 id INTEGER PRIMARY KEY, event INTEGER NOT NULL REFERENCES events(id),
 subject TEXT NOT NULL, predicate TEXT NOT NULL, object TEXT NOT NULL,
 direction TEXT NOT NULL, conditions TEXT NOT NULL, span TEXT NOT NULL, lemma TEXT NOT NULL
);
CREATE TABLE fact_posting(
 value TEXT NOT NULL, role TEXT NOT NULL, fact INTEGER NOT NULL REFERENCES bound_fact(id),
 result TEXT NOT NULL, cues TEXT NOT NULL, PRIMARY KEY(value,role,fact)
) WITHOUT ROWID;
CREATE TABLE fact_attribute(
 term TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(term,value)
) WITHOUT ROWID;
CREATE TABLE fact_frequency(
 value TEXT PRIMARY KEY, frequency INTEGER NOT NULL
) WITHOUT ROWID;
"""
_PRONOUN = re.compile(
    r"^(?:he|she|it|they|who|which|that|this|these|those|we|his|its|their|他|她|它|其|该|他们)$",
    re.I,
)


def create(db: sqlite3.Connection) -> None:
    for sql in _SCHEMA.split(";"):
        if sql.strip():
            db.execute(sql)


def record(
    db: sqlite3.Connection, event: int, claim: dict, keys: dict[str, str], cues: str
) -> None:
    """Index both arguments of the same verified assertion, never a cross product."""
    if not keys or claim["negated"]:
        return
    roles = ("subject", "object")
    raw = [claim[role]["text"] for role in roles]
    if any(_PRONOUN.fullmatch(value.strip()) for value in raw):
        return
    witness = {k: claim[k] for k in (*roles, "predicate", "clause", "conditions")}
    fact = db.execute(
        "INSERT INTO bound_fact VALUES(NULL,?,?,?,?,?,?,?,?)",
        (
            event,
            raw[0],
            claim["predicate"]["text"],
            raw[1],
            claim["direction"],
            json.dumps([c["text"] for c in claim["conditions"]], ensure_ascii=False),
            json.dumps(witness, ensure_ascii=False, separators=(",", ":")),
            claim["key"],
        ),
    ).lastrowid
    features = (
        " "
        + " ".join(sorted(event_routes._features(cues + " " + claim["predicate"]["text"], "")))
        + " "
    )
    for role, other in (roles, roles[::-1]):
        # Non-name values can be bound initially, but only a witnessed name
        # can become the entity carried into another source.
        value = keys.get(role) or " ".join(event_facts.words(claim[role]["text"]))
        if 2 <= len(value) <= 120 and value != keys.get(other):
            db.execute(
                "INSERT INTO fact_posting VALUES(?,?,?,?,?)",
                (value, role, fact, keys.get(other, ""), features),
            )


def finish(db: sqlite3.Connection) -> dict[str, int]:
    db.execute("""INSERT INTO fact_frequency
        SELECT value,count(*) FROM fact_posting GROUP BY value""")
    db.executemany(
        "INSERT INTO fact_attribute VALUES (?,?)",
        (
            (term, value)
            for (value,) in db.execute(
                "SELECT value FROM fact_frequency WHERE frequency<=64 AND instr(value,' ')>0"
            )
            for term in sorted(event_routes._features(value, ""))
            if len(term) >= 3
        ),
    )
    return {
        name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        for name in ("bound_fact", "fact_posting", "fact_attribute")
    }


# Restrict the scope before ranking and limiting. Choose the next binding
# separately for each input so a popular argument cannot occupy the beam.
_SQL = """
WITH inputs AS (
 SELECT key AS idx, value AS name FROM json_each(?)
), eligible AS (
 SELECT q.idx, p.role AS bound_role, p.value AS bound_value,p.result,p.cues,
        f.id AS fact_id, f.event AS eid, d.frequency, e.locator_id AS page,
        (SELECT count(*) FROM json_each(?2,'$['||q.idx||']') AS cue
           WHERE instr(p.cues,' '||cue.value||' ')>0) AS pred_hits,
        (SELECT count(*) FROM json_each(?2,'$['||q.idx||']') AS cue
           WHERE instr(' '||w.body||' ',' '||cue.value||' ')>0) AS text_hits
 FROM inputs q CROSS JOIN fact_frequency d ON d.value=q.name AND d.frequency<=64
 JOIN fact_posting p ON p.value=q.name
 JOIN bound_fact f ON f.id=p.fact JOIN events e ON e.id=f.event
 JOIN locators scope ON scope.id=e.locator_id
 JOIN event_terms w ON w.rowid=e.id
 WHERE e.locator_id NOT IN (SELECT value FROM json_each(?3,'$['||q.idx||']'))
), ranked AS (
 SELECT *,row_number() OVER (PARTITION BY idx ORDER BY
    pred_hits DESC,text_hits DESC,(result<>'') DESC,fact_id) AS ordinal
 FROM eligible
), chosen AS (
 SELECT * FROM ranked ORDER BY (pred_hits>0) DESC,ordinal, text_hits DESC,
     idx,frequency,fact_id LIMIT ?4
)
SELECT {columns}, c.idx, c.bound_role, c.bound_value, c.result, c.cues,
       c.pred_hits,c.text_hits,f.subject,f.object,f.predicate,f.direction,f.conditions,f.span,f.lemma
FROM chosen c JOIN bound_fact f ON f.id=c.fact_id
JOIN events ON events.id=c.eid JOIN locators ON locators.id=events.locator_id
ORDER BY (c.pred_hits>0) DESC,c.ordinal,c.text_hits DESC,c.idx,c.frequency,c.fact_id
"""


@dataclass(frozen=True)
class Solution:
    name: str
    rows: tuple[Row, ...]
    missing: frozenset[str]
    score: float
    scope: str | None = None


def _arguments(question: str, anchors: set[str]) -> list[str]:
    words = event_facts.words(question)[:64]
    spans = {
        " ".join(words[i : i + n])
        for n in range(1, min(7, len(words)) + 1)
        for i in range(len(words) - n + 1)
        if (n > 1 or len(words[i]) >= 4)
        and words[i] not in event_facts._STOP
        and words[i + n - 1] not in event_facts._STOP
    }
    # A Chinese noun and its neighboring verbs often form one tokenizer run.
    # Probe compact names as dictionary keys without loading source passages.
    compact = {re.sub(r"(?<=[一-鿿]) +(?=[一-鿿])", "", a) for a in anchors}
    for segment in re.findall(r"[一-鿿]{2,}", question[:96]):
        for length in range(2, min(len(segment), 12) + 1):
            spans.update(segment[i : i + length] for i in range(len(segment) - length + 1))
    return sorted(compact | spans, key=lambda a: (a not in compact, -len(a), a))


def _complete(
    db: sqlite3.Connection, columns: str, pending: list[Solution], years: set[str], budget: int
) -> tuple[list[Solution], int]:
    """A solved name may lead to an attribute in prose with no parsed triple."""
    choices = []
    used = 0
    for state in pending:
        if used >= budget:
            break
        name = event_facts.index_terms(state.name)
        if not name or (len(name) == 1 and len(name[0]) < 5):
            continue
        clues = sorted(t for t in state.missing if not t.startswith(":") and t not in name)
        if not clues:
            continue
        phrase = " ".join(name)
        match = f'"{phrase}" AND (' + " OR ".join(f'"{t}"' for t in clues) + ")"
        excluded = json.dumps([r["locator_id"] for r in state.rows])
        rows = db.execute(
            f"""SELECT {columns} FROM event_terms
            JOIN events ON event_terms.rowid=events.id
            JOIN locators ON locators.id=events.locator_id
            WHERE event_terms MATCH ? AND locators.id NOT IN (SELECT value FROM json_each(?))
            ORDER BY bm25(event_terms,4,1,2,0.4),events.id LIMIT ?""",
            (match, excluded, min(2, budget - used)),
        )
        for hit in rows:
            used += 1
            r = dict(hit)
            year = event_routes.only_year(r["text"])
            if (
                event_links._NEGATION.search(r["text"])
                or year
                and (years and year not in years or state.scope and year != state.scope)
            ):
                continue
            # FTS includes context, so require the literal name in a source
            # sentence or its title and the requested property in the body.
            fields = [
                " " + " ".join(event_facts.index_terms(r[k])) + " " for k in ("title", "text")
            ]
            if not any(f" {phrase} " in field for field in fields):
                continue
            novel = state.missing & event_routes._features(r["text"], r["predicates"])
            if not novel:
                continue
            r.update(
                bound_role="mention",
                bound_value=state.name,
                result="",
                subject="",
                predicate="",
                lemma="",
                object="",
                direction="mention",
                conditions="[]",
                span="{}",
            )
            choices.append(
                Solution(
                    "",
                    (*state.rows, r),
                    state.missing - novel,
                    state.score + len(novel) - 0.25,
                    year or state.scope,
                )
            )
    return choices, used


def _roots(
    db: sqlite3.Connection,
    seeds: list[Row],
    required: frozenset[str],
    known: set[str],
    years: set[str],
) -> list[Solution]:
    """Bind literal references already present in the leading evidence.

    A list item or apposition may have no SVO parse. Carry the explicitly
    cited name into the next predicate lookup without asserting a triple.
    """
    if not seeds:
        return []
    refs = db.execute(
        """SELECT q.key, r.target, r.start, r.surface, r.qualifier
        FROM json_each(?) q JOIN reference_edges r ON r.event_id=q.value
        JOIN fact_frequency d ON d.value=r.target AND d.frequency<=64
        WHERE r.negative=0 AND r.target NOT IN (SELECT value FROM json_each(?))
        ORDER BY q.key, d.frequency, r.start, r.target LIMIT ?""",
        (json.dumps([r["event_id"] for r in seeds]), json.dumps(sorted(known)), event_routes._BEAM),
    )
    options = []
    for idx, target, start, surface, qualifier in refs:
        seed = seeds[idx]
        text = seed["text"]
        pos = start - seed["start"]
        if (
            pos < 0
            or text[pos : pos + len(surface)] != surface
            or event_links._NEGATION.search(text)
        ):
            continue
        year = event_routes.only_year(text)
        if year and years and year not in years:
            continue
        found = event_routes._features(text, seed["predicates"]) - event_routes._features(
            surface, ""
        )
        novel = found & required
        if not novel or novel == required:
            continue
        witness = dict(
            seed,
            bound_role="mention",
            bound_value=event_facts.key_for(event_facts.name_words(seed["title"])),
            result=target,
            subject="",
            predicate="",
            lemma="",
            object="",
            direction="mention",
            conditions=json.dumps([qualifier] if qualifier else [], ensure_ascii=False),
            span=json.dumps(
                {"mention": dict(start=start, end=start + len(surface), text=surface)},
                ensure_ascii=False,
            ),
        )
        options.append(
            Solution(target, (witness,), required - novel, len(novel) - 0.35 - 0.1 * idx, year)
        )
    return options


def _meet(left: Solution, right: Solution, limit: int) -> Solution | None:
    """Join two independent bindings without inventing a directed edge."""
    if (
        not left.name
        or left.name != right.name
        or len(left.rows) + len(right.rows) > min(limit, event_routes._DEPTH + 1)
        or left.scope
        and right.scope
        and left.scope != right.scope
        or left.missing <= right.missing
        or right.missing <= left.missing
        or left.rows[0]["bound_value"] == right.rows[0]["bound_value"]
    ):
        return None
    if {r["locator_id"] for r in left.rows} & {r["locator_id"] for r in right.rows}:
        return None
    if not all(any(r.get("pred_hits") for r in arm.rows) for arm in (left, right)):
        return None
    rows = tuple(dict(r, arm=i) for i, arm in enumerate((left, right)) for r in arm.rows)
    return Solution(
        left.name,
        rows,
        left.missing & right.missing,
        max(left.score, right.score)
        + min(len(left.missing - right.missing), len(right.missing - left.missing)),
        left.scope or right.scope,
    )


def solve(
    db: sqlite3.Connection,
    columns: str,
    question: str,
    anchors: set[str],
    terms: set[str],
    labels: set[str],
    date: bool,
    limit: int,
    budget: int,
    seeds: list[Row] | None = None,
) -> tuple[list[Solution], int]:
    required = event_routes._features(" ".join(sorted(terms)), " ".join(sorted(labels)))
    if date:
        required |= {":date"}
    if (
        limit < 2
        or len(required) < 2
        or not db.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='fact_posting'"
        ).fetchone()
    ):
        return [], 0
    args = _arguments(question, anchors)
    if not args:
        return [], 0
    # Probe only dictionary keys here, without materializing source candidates.
    names = [
        r[0]
        for r in db.execute(
            """SELECT d.value FROM json_each(?) q
        JOIN fact_frequency d ON d.value=q.value
        WHERE d.frequency<=64 ORDER BY q.key LIMIT ?""",
            (json.dumps(args), event_routes._BEAM),
        )
    ]
    # A description may identify the stored argument without spelling its full
    # name. At least two distinct lexical clues must agree on the same value.
    if len(names) < event_routes._BEAM and len(required) >= 3:
        hints = sorted(t for t in required if len(t) >= 3 and not t.startswith(":"))
        extra = db.execute(
            """SELECT a.value FROM json_each(?) q CROSS JOIN fact_attribute a ON a.term=q.value
               WHERE a.value NOT IN (SELECT value FROM json_each(?))
               GROUP BY a.value HAVING COUNT(*)>=2
               ORDER BY COUNT(*) DESC,length(a.value),a.value LIMIT ?""",
            (json.dumps(hints), json.dumps(names), event_routes._BEAM - len(names)),
        )
        names.extend(r[0] for r in extra)
    active = [Solution(name, (), required, 0.0) for name in names]
    years = set(event_routes._YEAR.findall(question))
    used = 0
    options = []
    bindings: dict[str, list[Solution]] = {}
    for hop in range(min(limit, event_routes._DEPTH + 1)):
        if hop == 1 and not active and seeds and used < budget:
            # A mention is a fallback only. Never evict a parsed binding
            # to make room for an ambiguous apposition or list item.
            by_name = {a.name: a for a in active}
            for a in _roots(db, seeds[:3], required, set(args), years):
                if a.name not in by_name or a.score > by_name[a.name].score:
                    by_name[a.name] = a
            active = sorted(by_name.values(), key=lambda a: -a.score)[: event_routes._BEAM]
        if not active and not hop and seeds:
            continue
        if not active or used >= budget:
            break
        params = (
            json.dumps([a.name for a in active]),
            json.dumps([sorted(a.missing) for a in active]),
            json.dumps([[r["locator_id"] for r in a.rows] for a in active]),
            min(event_routes._BEAM, budget - used),
        )
        next_round = {}
        wave_count = 0
        for candidate in db.execute(_SQL.format(columns=columns), params):
            used += 1
            wave_count += 1
            row = dict(candidate)
            prev = active[row["idx"]]
            year = event_routes.only_year(row["text"])
            if year and ((years and year not in years) or prev.scope and year != prev.scope):
                continue
            value = row["result"]
            if value and any(r["bound_value"] == value for r in prev.rows):
                continue
            # Only source terms can satisfy a goal. The paraphrase dictionary
            # can prioritize a fact but never closes a missing proof.
            words = event_routes._features(row["text"], row["predicates"])
            words |= event_routes._features(row["lemma"], "")
            if date and row["year"]:
                words |= {":date"}
            bound = event_routes._features(row["bound_value"], "")
            novel = (prev.missing & words) - bound
            if not hop and not (novel or row["pred_hits"]):
                continue
            score = prev.score + len(novel) + 0.35 * bool(row["pred_hits"]) - 0.20
            state = Solution(
                value, (*prev.rows, row), prev.missing - novel - bound, score, year or prev.scope
            )
            if novel and value and value not in names:
                # Match a second, independently derived value before pruning
                # the beam. Both arms come from already charged rows.
                same = bindings.setdefault(value, [])
                for earlier in same:
                    if joined := _meet(earlier, state, limit):
                        options.append(joined)
                same.append(state)
            if hop and novel and prev.missing != required:
                options.append(state)
            if (
                value
                and state.missing
                and (value not in next_round or score > next_round[value].score)
            ):
                next_round[value] = state
        if hop and used < budget:
            # Spend unused beam slots on literal terminal clauses only.
            spare = min(budget - used, event_routes._BEAM - wave_count)
            if spare > 0:
                completed, cost = _complete(db, columns, active, years, spare)
                options.extend(completed)
                used += cost
        active = sorted(next_round.values(), key=lambda a: -a.score)[: event_routes._BEAM]
    return sorted(options, key=lambda s: (len(s.missing), -s.score)), used


def promote(
    ranked: list[Row],
    choices: list[Solution],
    direct: list[str],
    limit: int,
    trace: dict | None,
    question: str,
) -> list[Row]:
    if trace is not None:
        trace["inverse_ids"] = sorted({r["locator_id"] for c in choices for r in c.rows})
    if not choices or not ranked:
        return ranked
    present = {r["locator"] for r in ranked}
    protected = set(direct[:3]) | {r["locator"] for r in ranked[: max(1, limit // 3)]}
    for row in ranked:
        if row.get("joint_chain") or row.get("neighborhood_path"):
            protected.add(row["locator"])
            protected.update(step["locator"] for step in row.get("joint_chain", ()))
            protected.update(step["from"] for step in row.get("neighborhood_path", ()))
    tokens = event_facts.index_terms(question)
    must = set(tokens) | set(zip(tokens, tokens[1:]))

    def coverage(r: Row) -> set:
        found = set()
        for text in (r["title"], r["text"]):
            seq = event_facts.index_terms(text)
            found.update(must.intersection(seq))
            found.update(must.intersection(zip(seq, seq[1:])))
        return found

    support = {r["locator"]: coverage(r) for r in ranked}
    for choice in choices:
        members = {r["locator"] for r in choice.rows}
        if members <= present or len(members | (protected & present)) > limit:
            continue
        # Discovery by a mention lacks a parsed first predicate. It may
        # fill free slots, but cannot displace ranked evidence. A converging
        # proof must account for the whole request before replacing anything.
        if choice.rows[0]["bound_role"] == "mention" and len(present | members) > limit:
            continue
        if "arm" in choice.rows[0] and choice.missing:
            continue
        starts = {
            r["locator"]
            for i, r in enumerate(choice.rows)
            if i == 0 or r.get("arm") != choice.rows[i - 1].get("arm")
        }
        if not starts & protected & present:
            continue
        if choice.missing and len(choice.rows) < 3:
            continue
        # Demand an independently grounded predicate. Generic entity co-occurrence
        # cannot override direct evidence. Avoid attaching an unrelated endpoint.
        if not any(r.get("pred_hits") for r in choice.rows):
            continue
        keep = set(present)
        offered = set().union(*(coverage(r) for r in choice.rows))
        if not offered - support.get(choice.rows[0]["locator"], set()) and not (
            not choice.missing
            and all(r.get("pred_hits") and r.get("lemma") for r in choice.rows)
            and any(
                event_routes._features(r.get("lemma", ""), "")
                & event_routes._features(question, "")
                for r in choice.rows[1:]
                if r["locator"] not in present
            )
        ):
            continue
        for r in reversed(ranked):
            if len(keep | members) <= limit:
                break
            key = r["locator"]
            if key in protected | members or r.get("event_path"):
                continue
            if support[key] <= offered.union(*(support[k] for k in keep if k != key)):
                keep.remove(key)
        if len(keep | members) > limit:
            continue
        proof = [
            {
                key: r[key]
                for key in (
                    "locator",
                    "event_id",
                    "text",
                    "start",
                    "end",
                    "bound_role",
                    "bound_value",
                    "result",
                    "subject",
                    "predicate",
                    "lemma",
                    "object",
                    "direction",
                    "conditions",
                    "span",
                )
            }
            for r in choice.rows
        ]
        for step, row in zip(proof, choice.rows, strict=True):
            if "arm" in row:
                step["arm"] = row["arm"]
        result = [r for r in ranked if r["locator"] in keep]
        for r in choice.rows:
            if r["locator"] not in keep:
                result.append(
                    {**r, "joint_chain": proof, "event_path": [], "score": result[-1]["score"]}
                )
        if trace is not None:
            trace["inverse_selected"] = [r["locator_id"] for r in choice.rows]
        return result
    return ranked
