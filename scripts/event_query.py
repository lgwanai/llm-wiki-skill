"""Resolve aliases and traverse source events by bounded SQL joins."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

if __package__:
    from . import (
        chain_solver,
        event_chains,
        event_links,
        event_paths,
        event_routes,
        fact_solver,
        inverse_facts,
        participant_routes,
        witness_graph,
    )
    from . import event_facts as facts
    from .event_index import (
        ASSOCIATION_VERSION,
        SUBJECT,
        TOPIC,
        current_index,
        passage_association_enabled,
    )
    from .passage_bridges import discover
else:
    import chain_solver
    import event_chains
    import event_facts as facts
    import event_links
    import event_paths
    import event_routes
    import fact_solver
    import inverse_facts
    import participant_routes
    import witness_graph
    from event_index import (
        ASSOCIATION_VERSION,
        SUBJECT,
        TOPIC,
        current_index,
        passage_association_enabled,
    )
    from passage_bridges import discover

_DATE_INTENT = re.compile(
    r"\b(?:when|what year|which year|what date)\b|何时|哪年|哪一年|日期", re.I,
)
_PROTECTED_HEAD = 10
_ROW = """
    events.id AS event_id, locators.id AS locator_id, locators.locator, locators.bundle,
    locators.source_id, locators.source_name, locators.title, locators.page_stamp,
    locators.source_length, locators.source_digest, events.start, events.end, events.kind,
    events.section, events.context, events.text, events.predicates, events.year
"""


@dataclass(frozen=True)
class Anchor:
    entity: str
    alias: str
    start: int
    end: int


@dataclass
class Hit:
    row: dict[str, Any]
    score: float
    path: tuple[tuple[str, int, str], ...] = ()


def _anchors(db: sqlite3.Connection, question: str) -> list[Anchor]:
    tokens = facts.entity_words(question)[:96]
    abbreviations = {w.casefold() for w in re.findall(r"\b[A-Z][A-Z0-9]{1,2}\b", question)}
    possible = {}
    for start in range(len(tokens)):
        for end in range(start + 1, min(start + 24, len(tokens)) + 1):
            if end - start > 9 and any(len(token) > 1 for token in tokens[start:end]):
                break
            alias = facts.key_for(tokens[start:end])
            possible.setdefault(alias, (start, end))
    resolved: dict[tuple[int, int, str], list[str]] = defaultdict(list)
    for alias, entity in db.execute(
        "SELECT aliases.alias,aliases.entity FROM json_each(?) AS keys "
        "JOIN aliases ON aliases.alias=keys.value JOIN entities ON entities.entity=aliases.entity "
        "WHERE entities.subject_degree > 0 OR entities.degree > 1",
        (json.dumps(list(possible), ensure_ascii=False),),
    ):
        start, end = possible[alias]
        resolved[(start, end, alias)].append(entity)
    taken: set[int] = set()
    anchors = []
    for (start, end, alias), entities in sorted(
        resolved.items(), key=lambda item: (-(item[0][1] - item[0][0]), item[0][0]),
    ):
        if len(entities) > 3 or any(offset in taken for offset in range(start, end)):
            continue
        # Bare generic words inside a longer name are treated as part of that name.
        if end - start == 1 and len(tokens[start]) < 4 and alias not in abbreviations:
            continue
        taken.update(range(start, end))
        anchors.extend(Anchor(entity, alias, start, end) for entity in sorted(entities))
        if len(anchors) >= 6:
            break
    return anchors


def _fts(
    db: sqlite3.Connection, variants: list[str], labels: tuple[str, ...], limit: int,
    *, scoped: bool = False,
) -> list[dict[str, Any]]:
    terms = list(dict.fromkeys(
        term for variant in variants[:3] for term in facts.index_terms(variant)
    ))[:72]
    expression = " OR ".join([*(f'"{term}"' for term in terms), *(
        f'predicates:"{label}"' for label in labels
    )])
    if not expression:
        return []
    # Sort integer IDs and scores first. Scoped lookups must apply their
    # temporary locator view before the limit, even for highly selective filters.
    restrict = (
        "JOIN events e ON e.id=event_terms.rowid JOIN locators l ON l.id=e.locator_id"
        if scoped else ""
    )
    rows = db.execute(
        f"""WITH ranked AS (
              SELECT event_terms.rowid AS eid, bm25(event_terms,4.0,1.1,2.0,0.4) AS value
              FROM event_terms {restrict} WHERE event_terms MATCH ?
              ORDER BY value, eid LIMIT ?
            )
            SELECT {_ROW}, ranked.value AS bm25_score FROM ranked
            JOIN events ON events.id=ranked.eid JOIN locators ON locators.id=events.locator_id
            ORDER BY ranked.value,ranked.eid""", (expression, limit * 5),
    )
    seen = {}
    for row in rows:
        seen.setdefault(row["locator"], dict(row))
        if len(seen) == limit:
            break
    return list(seen.values())


def _anchor_rows(db: sqlite3.Connection, anchors: list[Anchor]) -> list[dict[str, Any]]:
    keys = sorted({anchor.entity for anchor in anchors})
    if not keys:
        return []
    rows = db.execute(
        f"SELECT {_ROW}, roles.entity, roles.role "
        "FROM json_each(?) AS keys JOIN roles INDEXED BY roles_entity "
        "ON roles.entity=keys.value JOIN events ON events.id=roles.event_id "
        "JOIN locators ON locators.id=events.locator_id "
        "JOIN entities ON entities.entity=roles.entity "
        "WHERE roles.role=? OR entities.degree <= 32 ORDER BY roles.role DESC,events.id "
        "LIMIT 700",
        (json.dumps(keys, ensure_ascii=False), TOPIC),
    )
    return [dict(row) for row in rows]


def _matches(
    row: dict[str, Any], terms: set[str], labels: set[str], date: bool,
    indexed: tuple[str, str] | None = None,
) -> float:
    if indexed is None:
        title_terms = _terms(row["title"])
        text_terms = _terms(f"{row['context']} {row['text']}")
    else:
        title_terms, text_terms = (frozenset(field.split()) for field in indexed)
    text_hits = len(terms & text_terms)
    title_hits = len(terms & title_terms)
    lexical = (0.52 * text_hits + 0.65 * title_hits) / max(1.0, len(terms) ** 0.7)
    typed = 0.14 * len(labels & set(row["predicates"].split()))
    if date and row["year"]:
        typed += 0.05
    return min(0.85, lexical + typed)


def _event_rows(
    db: sqlite3.Connection, identifiers: list[int],
) -> Iterator[tuple[dict[str, Any], tuple[str, str] | None]]:
    """Read the original row and its precomputed lexical terms together."""
    rows = db.execute(
        f"SELECT {_ROW}, event_terms.title AS indexed_title, event_terms.body AS indexed_body "
        "FROM json_each(?) AS requested JOIN locators ON locators.id=requested.value "
        "JOIN events ON events.locator_id=locators.id "
        "LEFT JOIN event_terms ON event_terms.rowid=events.id",
        (json.dumps(identifiers),),
    )
    for raw in rows:
        row = dict(raw)
        title, body = row.pop("indexed_title"), row.pop("indexed_body")
        yield row, (title, body) if title is not None and body is not None else None


@lru_cache(maxsize=4096)
def _terms(text: str) -> frozenset[str]:
    return frozenset(facts.index_terms(text))


def _association_hits(
    db: sqlite3.Connection, seeds: list[Hit], terms: set[str], labels: set[str], date: bool,
) -> list[Hit]:
    """Find new evidence using distinctive phrases from original seed passages."""
    if not seeds or db.execute("PRAGMA user_version").fetchone()[0] != ASSOCIATION_VERSION:
        return []
    rows = db.execute(
        "SELECT rowid,body FROM passage_terms WHERE rowid IN (SELECT value FROM json_each(?))",
        (json.dumps([seed.row["locator_id"] for seed in seeds]),),
    )
    bodies = {row["rowid"]: row["body"] for row in rows}
    possible: dict[str, float] = {}

    def is_usable(term: str) -> bool:
        return term not in terms and len(term) >= 2 and not term.isdecimal()

    for seed in seeds:
        tokens = bodies.get(seed.row["locator_id"], "").split()[:600]
        counts = Counter(tokens)
        # The matching sentence provides locality. Repeated passage words cover
        # entities and terms mentioned in another sentence of the same source.
        local = _terms(seed.row["text"])
        names = sorted({
            " ".join(facts.index_terms(" ".join(name)))
            for name in facts.explicit_names(seed.row["text"])
        })
        for token, number in counts.most_common(50):
            if is_usable(token) and (number > 1 or token in local):
                weight = seed.score * (1.15 if token in local else 0.8)
                possible[token] = max(weight, possible.get(token, 0.0))
        for name in names:
            if " " in name and any(is_usable(part) for part in name.split()):
                weight = seed.score * 1.45
                possible[name] = max(weight, possible.get(name, 0.0))
    if not possible:
        return []
    keys = sorted(possible, key=lambda term: (-possible[term], term))[:96]
    frequencies = dict(db.execute(
        "SELECT term,doc FROM passage_vocab WHERE col='body' AND term IN "
        "(SELECT value FROM json_each(?))",
        (json.dumps(sorted({part for key in keys for part in key.split()})),),
    ).fetchall())
    corpus_size = db.execute("SELECT MAX(id) FROM main.locators").fetchone()[0] or 1
    ceiling = min(170, max(12, corpus_size // 35))
    ranked = []
    for key in keys:
        frequency = min(frequencies.get(part, 0) for part in key.split())
        if 2 <= frequency <= ceiling:
            ranked.append((possible[key] / math.log2(frequency + 2), key))
    bridges = [key for _, key in sorted(ranked, key=lambda row: (-row[0], row[1]))[:10]]
    if not bridges:
        return []
    query_expression = " OR ".join(f'"{term}"' for term in sorted(terms))
    expression = " OR ".join(f'"{term}"' for term in bridges)
    if query_expression:
        expression = f"({expression}) AND ({query_expression})"
    rows = db.execute(
        "SELECT passage_terms.rowid FROM passage_terms JOIN locators "
        "ON locators.id=passage_terms.rowid WHERE passage_terms MATCH ? "
        "AND NOT EXISTS(SELECT 1 FROM json_each(?) WHERE value=passage_terms.rowid) "
        "ORDER BY bm25(passage_terms,3.0,1.0),passage_terms.rowid LIMIT 16",
        (expression, json.dumps(list(bodies))),
    )
    ids = [row[0] for row in rows]
    bridge_terms = set().union(*(set(key.split()) for key in bridges))
    position = {identifier: rank for rank, identifier in enumerate(ids)}
    hits: dict[str, Hit] = {}
    for item, indexed in _event_rows(db, ids):
        if item["end"] <= item["start"]:
            continue
        title = frozenset(indexed[0].split()) if indexed is not None else _terms(item["title"])
        if indexed is not None and not (title & bridge_terms or bridge_terms.intersection(
            indexed[1].split(),
        )):
            continue
        local = _terms(item["text"]) | title
        if not (local & bridge_terms):
            continue
        support = _matches(item, terms, labels, date, indexed)
        score = 0.74 * support + 0.33 / (1 + 0.16 * position[item["locator_id"]])
        _add(hits, item, score)
    return _sort(hits)


def _join(
    db: sqlite3.Connection, frontier: list[Hit], used: set[int], anchor_keys: set[str],
    *, budget: int = 1300,
) -> list[dict[str, Any]]:
    rows = _lookup(db, frontier, used, anchor_keys, budget, False)
    return [dict(row) for row in rows]


def _lookup(
    db: sqlite3.Connection, frontier: list[Hit], used: set[int], anchor_keys: set[str],
    budget: int, keys_only: bool,
) -> list[sqlite3.Row]:
    origins = [hit.row["event_id"] for hit in frontier]
    if not origins:
        return []
    fields = "events.id AS eid,events.locator_id AS page" if keys_only else _ROW
    rows = db.execute(
        f"""WITH incoming AS (
                SELECT source.event_id AS origin, source.entity, source.role AS left_role,
                       entities.degree, entities.subject_degree
                FROM json_each(?) AS seeds
                JOIN roles AS source ON source.event_id=seeds.value
                JOIN entities ON entities.entity=source.entity
                WHERE entities.degree BETWEEN 2 AND 90
            )
            SELECT {fields}, incoming.origin, incoming.entity AS bridge, incoming.degree,
                   incoming.left_role, target.role AS right_role
            FROM incoming JOIN roles AS target INDEXED BY roles_entity
                ON target.entity=incoming.entity AND target.event_id!=incoming.origin
            JOIN events ON events.id=target.event_id
            JOIN locators ON locators.id=events.locator_id
            WHERE (target.role>=? OR incoming.left_role>=? OR incoming.degree<=5)
              AND events.locator_id NOT IN (SELECT value FROM json_each(?))
              AND incoming.entity NOT IN (SELECT value FROM json_each(?))
            ORDER BY target.role DESC, incoming.degree, incoming.origin, events.id
            LIMIT ?""",
        (
            json.dumps(origins), SUBJECT, SUBJECT, json.dumps(sorted(used)),
            json.dumps(sorted(anchor_keys), ensure_ascii=False), budget,
        ),
    )
    return list(rows)


def _load_join(db: sqlite3.Connection, keys: list[sqlite3.Row]) -> list[dict[str, Any]]:
    rows = db.execute(
        f"""SELECT {_ROW}, q.key AS pos FROM json_each(?) q
        JOIN events ON events.id=q.value JOIN locators ON locators.id=events.locator_id
        ORDER BY q.key""", (json.dumps([r["eid"] for r in keys]),),
    )
    result = []
    for row in rows:
        item = dict(row)
        key = keys[item.pop("pos")]
        item.update({k: key[k] for k in ("origin", "bridge", "degree", "left_role", "right_role")})
        result.append(item)
    return result


def _neighbor_events(
    db: sqlite3.Connection, frontier: list[Hit], anchor_keys: set[str],
    terms: set[str], labels: set[str], date: bool,
) -> list[Hit]:
    """Keep another relation from the same cited passage when it exposes new entities."""
    if not frontier:
        return []
    by_locator = {hit.row["locator_id"]: hit for hit in frontier}
    used_events = {hit.row["event_id"] for hit in frontier}
    rows = db.execute(
        f"""SELECT {_ROW}, COUNT(DISTINCT roles.entity) AS possible_bridges
        FROM json_each(?) AS seeds
        JOIN locators ON locators.id=seeds.value
        JOIN events ON events.locator_id=locators.id
        JOIN roles ON roles.event_id=events.id AND roles.role < ?
        JOIN entities ON entities.entity=roles.entity
        WHERE entities.degree BETWEEN 2 AND 45
          AND roles.entity NOT IN (SELECT value FROM json_each(?))
          AND events.id NOT IN (SELECT value FROM json_each(?))
        GROUP BY events.id ORDER BY possible_bridges DESC, events.id LIMIT 160""",
        (json.dumps(list(by_locator)), TOPIC, json.dumps(sorted(anchor_keys), ensure_ascii=False),
         json.dumps(sorted(used_events))),
    )
    siblings: dict[int, list[Hit]] = defaultdict(list)
    for item in rows:
        row = dict(item)
        seed = by_locator[row["locator_id"]]
        relation_match = _matches(row, terms, labels, date)
        score = 0.72 * seed.score + 0.24 * relation_match
        siblings[row["locator_id"]].append(Hit(row, score, seed.path))
    return [
        *frontier,
        *(max(items, key=lambda hit: (hit.score, -hit.row["event_id"]))
          for items in siblings.values()),
    ]


def _add(result: dict[str, Hit], row: dict[str, Any], score: float, via: Hit | None = None) -> None:
    locator = row["locator"]
    if locator not in result or score > result[locator].score:
        path = (
            (*via.path, (row["bridge"], via.row["event_id"], via.row["locator"]))
            if via is not None else ()
        )
        result[locator] = Hit(row, score, path)


def _sort(hits: dict[str, Hit]) -> list[Hit]:
    return sorted(hits.values(), key=lambda choice: (-choice.score, choice.row["event_id"]))


def _guided_order(
    db: sqlite3.Connection, candidates: list[Hit], final: dict[str, Hit],
    variants: list[str], terms: set[str], labels: set[str], date: bool,
    trace: dict | None,
) -> list[Hit]:
    """Retain the established shortlist and rank extra evidence for downstream selection."""
    originals = list(dict.fromkeys(hit.row["locator"] for hit in candidates))
    lexical, rounds = discover(
        db, [final[locator].row["locator_id"] for locator in originals[:12]], variants,
    )
    if trace is not None:
        trace["lexical_ids"] = lexical
        trace["round_ids"] = [[hit.locator for hit in wave] for wave in rounds]
    links = {hit.locator: hit for wave in rounds for hit in wave}
    order = {locator: rank for rank, locator in enumerate(lexical)}
    ids = sorted(set(order) | set(links))
    if not ids:
        return candidates
    additions: dict[str, Hit] = {}
    witnesses: set[int] = set()
    for row, indexed in _event_rows(db, ids):
        locator_id = row["locator_id"]
        quality = _matches(row, terms, labels, date, indexed)
        lexical_score = 0.60 / (1 + 0.10 * order[locator_id]) if locator_id in order else 0.0
        score = lexical_score + 0.29 * quality if lexical_score else 0.0
        if link := links.get(locator_id):
            phrase = f" {link.phrase} "
            title = indexed[0] if indexed is not None else " ".join(facts.index_terms(row["title"]))
            # The body includes section context. A bridge still needs a literal
            # match in the original event, so the stored body is only a prefilter.
            original_witness = phrase in f" {title} " or (
                (indexed is None or phrase in f" {indexed[1]} ")
                and phrase in " " + " ".join(facts.index_terms(row["text"])) + " "
            )
            if original_witness:
                score = max(score, 0.35 + 0.63 * link.score + 0.19 * quality)
                witnesses.add(row["event_id"])
        if score:
            _add(additions, row, score)

    by_id = {hit.row["locator_id"]: hit for hit in [*additions.values(), *final.values()]}
    fused: dict[str, Hit] = {}
    for rank, locator in enumerate(originals):
        hit = final[locator]
        quality = _matches(hit.row, terms, labels, date)
        fused[locator] = Hit(hit.row, 0.88 / (1 + 0.08 * rank) + 0.24 * quality, hit.path)
    for locator, hit in additions.items():
        if locator in fused and fused[locator].score >= hit.score:
            continue
        path = ()
        if (
            hit.row["event_id"] in witnesses and (edge := links.get(hit.row["locator_id"]))
            and (parent := by_id.get(edge.parent))
        ):
            previous = links.get(edge.parent)
            if previous and (grandparent := by_id.get(previous.parent)):
                path = ((previous.phrase, previous.parent_event, grandparent.row["locator"]),)
            path += ((edge.phrase, edge.parent_event, parent.row["locator"]),)
        fused[locator] = Hit(hit.row, hit.score, path)
    if trace is not None:
        trace["rankable_ids"] = [hit.row["locator_id"] for hit in fused.values()]
    head = originals[:_PROTECTED_HEAD]
    protected = set(head)
    extras = [hit for hit in _sort(fused) if hit.row["locator"] not in protected]
    if trace is not None:
        trace["reserve_ids"] = [hit.row["locator_id"] for hit in extras]
    final.update((hit.row["locator"], hit) for hit in extras)
    return [*(final[locator] for locator in head), *extras]


def _retrieve(
    db: sqlite3.Connection, variants: list[str], direct: list[str], limit: int,
    *, expand: bool, associate: bool, guided: bool = False, trace: dict | None = None,
    scoped: bool = False,
) -> list[dict[str, Any]]:
    question = variants[0]
    anchors = _anchors(db, question)
    anchor_keys = {anchor.entity for anchor in anchors}
    term_set = set(facts.index_terms(question))
    relation_terms = term_set - {
        word for anchor in anchors for word in facts.index_terms(anchor.alias.replace(" ", ""))
    } - {word for anchor in anchors for word in anchor.alias.split()}
    labels = set(facts.predicates(question))
    needs_date = bool(_DATE_INTENT.search(question))
    direct_scores = {locator: 1 / (1 + 0.12 * rank) for rank, locator in enumerate(direct)}
    initial: dict[str, Hit] = {}
    matches = _fts(db, variants, tuple(sorted(labels)), max(44, limit * 3), scoped=scoped)
    for rank, row in enumerate(matches):
        direct_signal = direct_scores.get(row["locator"], 0.0)
        quality = _matches(row, term_set, labels, needs_date)
        score = 0.40 / (1 + 0.13 * rank) + 0.32 * direct_signal + 0.48 * quality
        _add(initial, row, score)
    anchor_ranked: dict[str, dict[str, Hit]] = defaultdict(dict)
    for row in _anchor_rows(db, anchors):
        direct_signal = direct_scores.get(row["locator"], 0.0)
        quality = _matches(row, relation_terms or term_set, labels, needs_date)
        role = 1.0 if row["role"] == TOPIC else 0.63
        score = 0.54 * role + 0.26 * direct_signal + 0.55 * quality
        _add(initial, row, score)
        _add(anchor_ranked[row["entity"]], row, score)
    seeds = _sort(initial)
    final = dict(initial)
    routes_enabled = (
        expand and limit >= 2 and seeds and event_links.available(db)
        and (relation_terms or labels or needs_date)
    )
    join_rows = event_routes.JOIN_ROWS if routes_enabled else 1300
    trails = []
    trail_cost = 0
    solutions = []
    compiled = []
    debit = 0
    if routes_enabled:
        compiled, debit = event_paths.lookup(
            db, _ROW, [item.row for item in seeds[:44]], question, limit, join_rows,
        )
        solutions, used_facts = inverse_facts.solve(
            db, _ROW, question, anchor_keys, relation_terms, labels, needs_date,
            limit, join_rows - debit, seeds=[item.row for item in seeds[:3]],
        )
        trails, trail_cost = witness_graph.walk(
            db, _ROW, [hit.row for hit in seeds[:event_routes._BEAM]], question,
            relation_terms or term_set, labels, needs_date, limit, join_rows - used_facts,
        )
        if trace is not None:
            trace["witness_debit"] = trail_cost
            trace["compiled_debit"] = debit
            trace["fact_debit"] = used_facts
    else:
        used_facts = 0
    joins = []
    offers = []
    fact_rows = []
    paths = []
    if routes_enabled:
        anchored = sorted(
            (_sort(hits)[0] for hits in anchor_ranked.values() if hits), key=lambda hit: -hit.score,
        )
        roots = list(dict.fromkeys(
            hit.row["locator_id"] for hit in [*anchored[:3], *seeds[:8]]
        ))
        paths = event_routes.proposals(
            db, _ROW, roots, relation_terms, labels, needs_date, question,
        )

    if expand and seeds:
        per_anchor = [_sort(hits)[0] for hits in anchor_ranked.values() if hits]
        frontier = list({hit.row["event_id"]: hit for hit in [
            *per_anchor, *seeds[:max(6, limit)],
        ]}.values())[:14]
        used = {hit.row["locator_id"] for hit in frontier}
        for hop in range(2):
            active = _neighbor_events(
                db, frontier, anchor_keys, relation_terms or term_set, labels, needs_date,
            )
            by_event = {hit.row["event_id"]: hit for hit in active}
            neighbors: dict[str, Hit] = {}
            budget = join_rows - (debit if hop == 0 else used_facts + trail_cost)
            if hop and routes_enabled and participant_routes.available(db):
                # All other paths are known before any new row is admitted.
                # Only unique second-join destinations can fund a branch.
                fixed = {item.row["locator_id"] for item in final.values()}
                fixed.update(r["locator_id"] for chain, _, _ in compiled for r in chain)
                fixed.update(r["locator_id"] for path in [*solutions, *trails] for r in path.rows)
                fixed.update(r["locator_id"] for _, _, r in paths)
                fixed.update(r["locator_id"] for _, path, _ in paths for r in path.originals)
                keys = _lookup(db, active, used, anchor_keys, budget, True)
                # Allocate before loading the remaining branch witnesses. Reserve
                # each unique destination once, including any fact-bound source.
                starts = list(dict.fromkeys([*roots, *(h.row["locator_id"] for h in frontier)]))
                keys, fact_rows = fact_solver.reserve(
                    db, _ROW, keys, starts, fixed, question, trace,
                )
                fixed.update(r["locator_id"] for r in fact_rows)
                keys, offers = participant_routes.exchange(
                    db, _ROW, keys, [item.row for item in seeds[:event_routes._BEAM]],
                    fixed, question, trace, frontier=[h.row for h in frontier],
                )
                joined = _load_join(db, keys)
            else:
                joined = _join(db, active, used, anchor_keys, budget=budget)
            for row in joined:
                origin = by_event[row["origin"]]
                if routes_enabled:
                    joins.append((origin.row, row))
                selectivity = 1 / (1 + 0.22 * math.log1p(row["degree"]))
                if row["right_role"] < SUBJECT:
                    selectivity *= 0.78
                quality = _matches(row, relation_terms or term_set, labels, needs_date)
                direct_signal = direct_scores.get(row["locator"], 0.0)
                score = (0.68 - 0.10 * hop) * origin.score * selectivity
                score += 0.62 * quality + 0.22 * direct_signal
                _add(neighbors, row, score, origin)
                _add(final, row, score, origin)
            frontier = _sort(neighbors)[:8]
            if not frontier:
                break
            used.update(hit.row["locator_id"] for hit in frontier)
    # Branch witnesses also compete in ordinary event ranking. Only
    # joins with literal support contribute to the later joint proof.
    for row in offers:
        branch = row["branch"]
        quality = _matches(row, relation_terms or term_set, labels, needs_date)
        score = 0.62 * quality + 0.22 * direct_scores.get(row["locator"], 0.0)
        if branch["matched"] and branch["target"]["frame"]:
            score += 0.40 * branch["strength"] / (1 + branch["strength"])
        _add(final, row, score)
    # Preserve independently anchored evidence even when its relationship is indirect.
    selected: dict[str, Hit] = {}
    per_anchor = sorted(
        (_sort(hits)[0] for hits in anchor_ranked.values() if hits), key=lambda hit: -hit.score,
    )
    final_order = _sort(final)
    candidates = [*per_anchor[:min(3, limit // 2)], *final_order]
    if trace is not None:
        trace["event_ids"] = list(dict.fromkeys(hit.row["locator_id"] for hit in candidates))
    if associate and expand and limit >= 6:
        extra = _association_hits(db, seeds[:6], term_set, labels, needs_date)
        # Preserve strong exact/event matches and use independent recall for the tail.
        leading = list(dict.fromkeys(hit.row["locator"] for hit in candidates[:8]))
        reserved = leading[:4]
        promoted = [hit for hit in extra if hit.row["locator"] not in reserved][:3]
        for hit in promoted:
            final.setdefault(hit.row["locator"], hit)
        candidates = [*(final[locator] for locator in reserved), *promoted, *candidates]
    if (
        guided and expand and (limit > _PROTECTED_HEAD or trace is not None)
        and db.execute("PRAGMA user_version").fetchone()[0] == ASSOCIATION_VERSION
    ):
        try:
            candidates = _guided_order(
                db, candidates, final, variants, term_set, labels, needs_date, trace,
            )
        except sqlite3.Error:
            if trace is not None:
                trace["guided_unavailable"] = True
    for winner in candidates:
        locator = winner.row["locator"]
        current = final[locator]
        selected.setdefault(locator, current)
        if len(selected) == limit:
            break
    results = [
        {**hit.row, "score": hit.score, "event_path": [
            {"entity": entity, "event_id": event, "locator": locator}
            for entity, event, locator in hit.path
        ]}
        for hit in selected.values()
    ]
    if routes_enabled:
        results = event_routes.promote(results, paths, limit, direct)
        # Independent original passages sometimes express one part only. Keep
        # a first-hand witness for a missing query phrase before redundant hits.
        results = event_routes.cover(results, [item.row for item in seeds[:44]], question, limit)
        results = event_chains.rerank(
            results, [item.row for item in seeds[:44]], joins, question, anchor_keys,
            relation_terms, labels, needs_date, direct, limit, trace,
        )
        results = event_paths.select(results, compiled, question, labels, direct, limit, trace)
        results = inverse_facts.promote(results, solutions, direct, limit, trace, question)
        results = witness_graph.promote(results, trails, question, limit, trace, db)
        results = participant_routes.select(results, offers, question, limit, trace)

        def eligible() -> Iterator[dict[str, Any]]:
            for hit in candidates:
                yield hit.row
            for chain, _, _ in compiled:
                yield from chain
            for solution in [*solutions, *trails]:
                yield from solution.rows
            for _, path, row in paths:
                yield from path.originals
                yield row

        results = chain_solver.rerank(db, results, eligible(), question, limit, trace)
        frontier_rows = [*eligible(), *fact_rows]
        results = fact_solver.solve(db, results, frontier_rows, question, limit, trace)
        if os.environ.get("LLM_WIKI_FACT_REVIEW") == "1":
            if __package__:
                from . import fact_review
            else:
                import fact_review

            results = fact_review.review(db, results, frontier_rows, question, limit, trace)
        if trace is not None:
            trace["route_candidates"] = len(paths)
            trace["route_selected"] = sum("neighborhood_path" in item for item in results)
    return results


def search(
    wiki: Path, variants: list[str], direct: list[str], limit: int, *, expand: bool = True,
    bundles: tuple[str, ...] | None = None, associate: bool | None = None,
    guided: bool = False, trace: dict | None = None,
) -> list[dict[str, Any]]:
    if not variants or limit < 1 or bundles == ():
        return []
    try:
        with current_index(wiki) as db:
            if db is None:
                return []
            if bundles is not None:
                db.execute("CREATE TEMP TABLE selected_bundles(bundle TEXT PRIMARY KEY)")
                db.executemany(
                    "INSERT OR IGNORE INTO selected_bundles VALUES(?)",
                    ((bundle,) for bundle in bundles),
                )
                db.execute(
                    "CREATE TEMP VIEW locators AS SELECT original.* FROM main.locators AS original "
                    "JOIN selected_bundles USING(bundle)"
                )
            if associate is None:
                associate = passage_association_enabled(wiki)
            return _retrieve(
                db, variants, direct, limit, expand=expand, associate=associate,
                guided=guided, trace=trace, scoped=bundles is not None,
            )
    except (OSError, sqlite3.Error):
        return []
