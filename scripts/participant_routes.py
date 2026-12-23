"""Find complementary branches by exchanging slots before loading original rows."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from itertools import combinations
from typing import Any

if __package__:
    from . import chain_index, event_facts, event_links, event_routes
    from . import participant_index as index
    from .event_index import TOPIC
else:
    import chain_index
    import event_facts
    import event_links
    import event_routes
    import participant_index as index
    from event_index import TOPIC

Row = dict[str, Any]

# A role creates a search lead, not a license to concatenate two facts.
# Restrict destination permissions and discard existing pages before LIMIT.
_LOOKUP = """
WITH reach AS MATERIALIZED (
 SELECT r.key AS arm, a.page AS src,b.page AS dst, a.term,
        sum(a.strength*b.strength) AS total,
        max(a.strength*b.strength*
          CASE WHEN a.role<>b.role AND 'mention' NOT IN (a.role,b.role) THEN 1.3 ELSE 1 END) AS link
 FROM json_each(?1) r CROSS JOIN participant a ON a.page=r.value
 CROSS JOIN participant b INDEXED BY participant_reverse ON b.term=a.term
 JOIN locators allowed ON allowed.id=b.page
 WHERE b.page NOT IN (SELECT value FROM json_each(?2))
 AND a.term NOT IN (SELECT key FROM json_each(?3))
 GROUP BY r.key,a.page,b.page
), scores AS MATERIALIZED (
 SELECT reach.*,
        (SELECT sum(c.value) FROM json_each(?3) c
          WHERE instr(t.terms,' '||c.key||' ')>0
          AND instr(s.terms,' '||c.key||' ')=0) AS gain
 FROM reach JOIN branch_terms t ON t.page=reach.dst JOIN branch_terms s ON s.page=reach.src
), best AS (
 SELECT *, (0.4+link+min(total,1.5))*gain/(1+arm*0.20) AS score
 FROM scores WHERE gain>0
), unique_pages AS (
 SELECT *, row_number() OVER(PARTITION BY dst ORDER BY score DESC,arm) AS pick FROM best
), diverse AS (
 SELECT *,row_number() OVER(PARTITION BY arm ORDER BY score DESC,dst) AS priority
 FROM unique_pages WHERE pick=1
), selected AS MATERIALIZED (
 SELECT * FROM diverse ORDER BY score/(1+0.25*(priority-1)) DESC,dst
 LIMIT (SELECT min(?4,count(DISTINCT dst)) FROM best WHERE arm<?5)
)
SELECT h.src,h.dst,h.term,h.score,h.link,h.gain,a.event AS origin,b.event AS target,
 a.start AS os,a.end AS oe,a.surface AS ot,a.role AS lrole,a.frame AS lf,
 b.start AS ts,b.end AS te,b.surface AS tt,b.role AS rrole,b.frame AS rf,
 f.relation AS relation,g.relation AS prior_relation
FROM selected h JOIN participant a ON a.page=h.src AND a.term=h.term
JOIN participant b ON b.page=h.dst AND b.term=h.term
LEFT JOIN relation_slot f ON f.frame=b.frame LEFT JOIN relation_slot g ON g.frame=a.frame
ORDER BY h.score DESC,h.dst
"""


def available(db: sqlite3.Connection) -> bool:
    return bool(db.execute("SELECT 1 FROM main.sqlite_master WHERE name='participant'").fetchone())


def exchange(
    db: sqlite3.Connection,
    columns: str,
    keys: list[sqlite3.Row],
    roots: list[Row],
    occupied: set[int],
    question: str,
    trace: dict | None,
    *,
    frontier: list[Row] | None = None,
) -> tuple[list[sqlite3.Row], list[Row]]:
    """Each new document must displace a distinct, otherwise unused destination."""
    destinations = dict.fromkeys(k["page"] for k in keys if k["page"] not in occupied)
    # Keep the majority of the second join, even for very small collections.
    slots = min(2 * event_routes._BEAM, len(destinations) // 3)
    if not slots or not roots:
        return keys, []
    terms = index.cues(question)
    if len(terms) < 2:
        return keys, []
    weights = {
        term: 1 / math.sqrt(1 + math.log2(n))
        for term, n in db.execute(
            "SELECT term,n FROM branch_df WHERE term IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(terms)),),
        )
    }
    seen = occupied.union(destinations)
    roots_by_id = {r["locator_id"]: r for r in roots[: event_routes._BEAM]}
    if not weights:
        return keys, []
    # Never trade an actual query cue for a forecast. Protect the only
    # topic and destinations that multiple independent entities corroborate.
    backed = {
        pid
        for pid, body in db.execute(
            "SELECT page,terms FROM branch_terms WHERE page IN (SELECT value FROM json_each(?))",
            (json.dumps(list(destinations)),),
        )
        if not terms.isdisjoint(body.split())
    }
    first = {}
    for k in keys:
        if k["page"] not in destinations:
            continue
        if (
            first.setdefault(k["page"], k["bridge"]) != k["bridge"]
            or k["right_role"] == TOPIC
            or k["degree"] <= 3
        ):
            backed.add(k["page"])
    spare = [pid for pid in reversed(destinations) if pid not in backed]
    slots = min(slots, len(spare))
    if not slots:
        return keys, []
    # Keep direct roots first in the arm discount.
    # A reached intermediate can supply a second arm, but it cannot
    # create a new destination slot. Debit only the original eligible
    # count. Fall back to the old order for roots with restrictive scopes.
    primary = len(roots_by_id)
    if (
        frontier
        and chain_index.available(db)
        and all(
            not event_links._NEGATION.search(r["text"]) and not event_routes.only_year(r["text"])
            for r in roots_by_id.values()
        )
    ):
        for r in frontier:
            if r["locator_id"] in occupied:
                roots_by_id.setdefault(r["locator_id"], r)
    choices = list(
        db.execute(
            _LOOKUP,
            (
                json.dumps(list(roots_by_id)),
                json.dumps(sorted(seen)),
                json.dumps(weights),
                slots,
                primary,
            ),
        )
    )
    if not choices:
        return keys, []
    # Charge even a rejected proposal. Never fill a conflict with extra reads.
    drop = set(spare[: len(choices)])
    kept = [k for k in keys if k["page"] not in drop]
    targets = {c["target"]: c for c in choices}
    years = set(event_routes._YEAR.findall(question))
    offers = []
    for raw in db.execute(
        f"""SELECT {columns} FROM json_each(?) q
        JOIN events ON events.id=q.value JOIN locators ON locators.id=events.locator_id
        ORDER BY q.key""",
        (json.dumps(list(targets)),),
    ):
        row = dict(raw)
        c = targets[row["event_id"]]
        root = roots_by_id[c["src"]]
        scope = {event_routes.only_year(r["text"]) for r in (root, row)} - {None}
        if len(scope) > 1 or (years and scope and not scope & years):
            continue
        if any(event_links._NEGATION.search(r["text"]) for r in (root, row)):
            continue
        if row["text"][c["ts"] - row["start"] : c["te"] - row["start"]] != c["tt"]:
            raise ValueError("Participant no longer matches source")
        matched = (index.cues(row["text"]) | index.cues(c["relation"] or "")) & terms
        matched -= index.cues(root["text"]) | index.cues(c["term"])
        row.update(
            branch=dict(
                root=root["locator"],
                term=c["term"],
                strength=c["link"],
                score=c["score"],
                origin=dict(
                    event=c["origin"],
                    start=c["os"],
                    end=c["oe"],
                    text=c["ot"],
                    role=c["lrole"],
                    frame=c["lf"],
                    relation=c["prior_relation"],
                ),
                target=dict(
                    event=c["target"],
                    start=c["ts"],
                    end=c["te"],
                    text=c["tt"],
                    role=c["rrole"],
                    frame=c["rf"],
                    relation=c["relation"],
                ),
                matched=sorted(matched),
            )
        )
        offers.append(row)
    if trace is not None:
        trace.update(
            branch_swaps=len(drop),
            branch_ids=[r["locator_id"] for r in offers],
            join_keys=len(keys),
            join_reads=len(kept) + len(choices),
        )
    return kept, offers


def select(
    ranked: list[Row], offers: list[Row], question: str, limit: int, trace: dict | None
) -> list[Row]:
    """Solve disjoint residuals jointly, without inventing an edge between arms."""
    if not offers or len(ranked) < 4:
        return ranked
    protected = {r["locator"] for r in ranked[: max(1, limit // 3)]}
    for row in ranked:
        if row.get("branch"):
            protected.add(row["branch"]["root"])
        for field, key in (
            ("witness_path", "locator"),
            ("joint_chain", "locator"),
            ("neighborhood_path", "from"),
            ("event_path", "locator"),
        ):
            if row.get(field):
                protected.add(row["locator"])
                protected.update(p[key] for p in row[field])
        if row.get("witness_root"):
            protected.add(row["witness_root"])
    # A phrase supplied by only one witness cannot be traded for
    # isolated words found elsewhere.
    seq = event_facts.index_terms(question)
    pairs = set(zip(seq, seq[1:]))

    def phrases(row: Row) -> set[tuple[str, str]]:
        result = set()
        for field in ("title", "text"):
            words = event_facts.index_terms(row[field])
            result.update(pairs.intersection(zip(words, words[1:])))
        return result

    paired = {r["locator"]: phrases(r) for r in ranked}
    required = index.cues(question)
    signals = {r["locator"]: required & index.cues(r["title"] + " " + r["text"]) for r in ranked}
    freq = Counter(w for terms in signals.values() for w in terms)
    candidates = []
    existing = set().union(*paired.values())
    for r in offers:
        branch = r["branch"]
        if not branch["matched"] or branch["root"] not in signals:
            continue
        if not signals[branch["root"]] or r["locator"] in signals:
            continue
        # Neither a common verb nor a single partial-name match can
        # justify evicting an existing passage. Require independent support.
        bound = branch["target"]["frame"] and branch["origin"]["frame"]
        missing = set(branch["matched"]) - freq.keys()
        named = " " in branch["term"] and branch["strength"] >= 1
        anchored = branch["root"] in protected
        if not missing or not anchored:
            continue
        # A self-contained branch needs both relation arguments, or a
        # distinctive name plus a new phrase. Two independent arms may
        # corroborate a shared decision without sharing a document.
        if not (bound or (named and phrases(r) - existing)):
            continue
        candidates.append(r)
    if not candidates:
        return ranked
    winner = None
    best = 0.0
    for n in (1, 2):
        for plan in combinations(candidates, n):
            roots = {r["branch"]["root"] for r in plan}
            parts = [set(r["branch"]["matched"]) for r in plan]
            if n == 2 and (len(roots) < 2 or parts[0] <= parts[1] or parts[1] <= parts[0]):
                continue
            if n == 1:
                r = plan[0]
                branch = r["branch"]
                if not phrases(r) - existing and (
                    branch["origin"]["role"] == branch["target"]["role"]
                    or not any(k.startswith("@") for k in parts[0])
                ):
                    continue
            provided = set.union(*parts)
            gain = sum(1 / (1 + freq[w]) for w in sorted(provided))
            if gain < 0.5 * n:
                continue
            supplied = set().union(*(phrases(r) for r in plan))
            keep = set(signals)
            for r in reversed(ranked):
                loc = r["locator"]
                if len(keep) + n <= limit:
                    break
                if loc in protected or loc in roots or paired[loc]:
                    continue
                if paired[loc] - supplied.union(*(paired[p] for p in keep if p != loc)):
                    continue
                if signals[loc] <= provided.union(*(signals[p] for p in keep if p != loc)):
                    keep.remove(loc)
            if len(keep) + n > limit:
                continue
            score = gain + sum(math.log1p(r["branch"]["score"]) for r in plan)
            if score > best:
                best = score
                winner = keep, plan
    if winner is None:
        return ranked
    keep, plan = winner
    if trace is not None:
        trace["branch_selected"] = [r["locator_id"] for r in plan]
    return [r for r in ranked if r["locator"] in keep] + [
        dict(r, score=ranked[-1]["score"], event_path=[]) for r in plan
    ]
