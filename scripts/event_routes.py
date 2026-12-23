"""Use cited title references to satisfy remaining terms within the event join budget."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import chain
from typing import Any

if __package__:
    from . import event_facts as facts
    from .relation_review import RelationGroup, rank_witnesses
else:
    import event_facts as facts
    from relation_review import RelationGroup, rank_witnesses

# Reserve part of the existing two 1300-row joins for three targeted steps.
_DEPTH = 3
_EDGE_ROWS = 80
_TARGET_ROWS = 144
JOIN_ROWS = 1300 - (_EDGE_ROWS + _TARGET_ROWS) * _DEPTH // 2
_BEAM = 8
_EDGES = """
SELECT e.locator_id AS parent, e.id AS event, r.target, r.surface, r.start,
       r.predicate, r.direction, r.qualifier, e.text, e.predicates,
       p.locator_id AS child, l.locator AS destination, s.locator AS origin,
       e.start AS source_start, e.end, e.kind, e.section, e.context, e.year,
       s.bundle, s.source_id, s.source_name, s.title, s.page_stamp, s.source_length, s.source_digest
FROM json_each(?) AS seeds
JOIN locators s ON s.id = seeds.value
JOIN events e ON e.locator_id = s.id
JOIN reference_edges r ON r.event_id = e.id
JOIN topic_pages p ON p.topic = r.target
JOIN locators l ON l.id = p.locator_id
WHERE r.negative = 0 AND e.locator_id != p.locator_id
ORDER BY seeds.key, e.id, r.start, p.locator_id LIMIT ?
"""
_PAIR_EDGES = """
SELECT e.locator_id AS parent, e.id AS event, a.entity AS target, a.surface, a.start,
       a.predicate, a.direction, e.text AS qualifier, e.text, e.predicates,
       b.locator_id AS child, l.locator AS destination, s.locator AS origin,
       e.start AS source_start, e.end, e.kind, e.section, e.context, e.year,
       s.bundle, s.source_id, s.source_name, s.title, s.page_stamp, s.source_length,s.source_digest,
       a.cues, b.cues AS next_cues, a.side, b.side AS next_side,
       b.event_id AS next_event, b.start AS next_start, b.surface AS next_surface
FROM json_each(?) AS seeds
JOIN locators s ON s.id=seeds.value
JOIN semantic_pair p ON p.parent=s.id
JOIN semantic_end a ON a.id=p.left_id
JOIN events e ON e.id=a.event_id
JOIN semantic_end b ON b.id=p.right_id
JOIN locators l ON l.id=b.locator_id
ORDER BY seeds.key, (a.side<>b.side) DESC, p.left_id,p.right_id LIMIT ?
"""
_YEAR = re.compile(r"(?<!\d)(?:1[0-9]{3}|20[0-9]{2})(?!\d)")
_SUFFIX = re.compile(r"(?<=[a-z]{4})(?:ing|ed|ers?|es|s)$")
_IGNORE = {"would", "could", "should", "give", "name", "named", "他的", "什么", "哪个", "如何"}


@lru_cache(maxsize=8192)
def _features(text: str, predicates: str) -> frozenset[str]:
    words = {_SUFFIX.sub("", w) for w in facts.index_terms(text) if w not in _IGNORE}
    words.update(":" + p for p in predicates.split())
    return frozenset(words)


@dataclass(frozen=True)
class Route:
    pages: tuple[int, ...]
    steps: tuple[dict[str, Any], ...]
    missing: frozenset[str]
    strength: float
    originals: tuple[dict[str, Any], ...] = ()
    bound_event: int | None = None
    bound_cues: str = ""
    covered: frozenset[str] = frozenset()
    terminal: frozenset[str] = frozenset()


def _original(row: sqlite3.Row) -> dict[str, Any]:
    return {
        **{
            k: row[k]
            for k in (
                "bundle",
                "source_id",
                "source_name",
                "title",
                "page_stamp",
                "source_length",
                "source_digest",
                "end",
                "kind",
                "section",
                "context",
                "text",
                "predicates",
                "year",
            )
        },
        "locator": row["origin"],
        "locator_id": row["parent"],
        "event_id": row["event"],
        "start": row["source_start"],
    }


def _step(row: sqlite3.Row) -> dict[str, Any]:
    proof = {}
    if "next_event" in row.keys():
        proof = {
            name: row[name]
            for name in (
                "side",
                "next_side",
                "next_event",
                "next_start",
                "next_surface",
            )
        }
    return {
        **proof,
        "from": row["origin"],
        "to": row["destination"],
        "entity": row["target"],
        "event_id": row["event"],
        "text": row["text"],
        "surface": row["surface"],
        "start": row["start"],
        "predicate": row["predicate"],
        "direction": row["direction"],
        "qualifier": row["qualifier"],
    }


def only_year(text: str) -> str | None:
    if not re.search(r"\bonly (?:in|for)\b|仅限|仅在", text, re.I):
        return None
    scoped = set(_YEAR.findall(text))
    return next(iter(scoped)) if len(scoped) == 1 else None


def _conflict(text: str, years: set[str]) -> bool:
    return bool(years and (year := only_year(text)) and year not in years)


def _advance(
    db: sqlite3.Connection,
    paths: dict[int, Route],
    years: set[str],
    semantic: bool,
) -> dict[int, Route]:
    """Look beyond the winning sentence, without lifting a negation or revisiting a page."""
    proposals: dict[int, Route] = {}
    keys = json.dumps(list(paths))
    pairs = list(db.execute(_PAIR_EDGES, (keys, _EDGE_ROWS // 3))) if semantic else []
    literal = db.execute(_EDGES, (keys, _EDGE_ROWS - len(pairs)))
    for edge in chain(literal, pairs):
        parent = paths[edge["parent"]]
        child = edge["child"]
        if parent.bound_event is not None and parent.bound_event != edge["event"]:
            continue
        if child in parent.pages or any(s["entity"] == edge["target"] for s in parent.steps):
            continue
        if _conflict(edge["qualifier"], years):
            continue
        matched = parent.missing & _features(edge["text"], edge["predicates"])
        paired = "next_event" in edge.keys()
        cues = edge["cues"] if paired else edge["predicate"]
        specific = parent.missing & _features(cues, "")
        matched |= specific
        next_cues = edge["next_cues"] if paired else ""
        next_support = (parent.missing - matched) & _features(next_cues, "")
        # An explicitly oriented hand-off can bridge two relations even when
        # the user supplied a noun from the clause instead of the verb.
        if paired and not (
            specific
            or next_support
            or (matched and edge["side"] != edge["next_side"] and parent.steps)
        ):
            continue
        strength = parent.strength + min(2, len(matched)) * 0.30 + 0.24 * bool(specific)
        strength += 0.08 * bool(edge["predicate"]) + 0.04 * (" " in edge["target"]) - 0.18
        if paired:
            # A directed object-to-subject handoff supports a stronger inference
            # than two sources merely mentioning the same entity.
            strength += 0.12 * (edge["side"] != edge["next_side"]) + 0.18 * bool(next_support)
        if child not in proposals or strength > proposals[child].strength:
            proposals[child] = Route(
                (*parent.pages, child),
                (*parent.steps, _step(edge)),
                parent.missing - matched,
                strength,
                (*parent.originals, _original(edge)),
                edge["next_event"] if paired else None,
                next_cues,
            )
    return dict(sorted(proposals.items(), key=lambda pair: -pair[1].strength)[:_BEAM])


def proposals(
    db: sqlite3.Connection,
    columns: str,
    roots: list[int],
    terms: set[str],
    labels: set[str],
    date: bool,
    question: str,
) -> list[tuple[float, Route, dict[str, Any]]]:
    required = _features(" ".join(sorted(terms)), " ".join(sorted(labels)))
    if date:
        required = required | {":date"}
    if not required:
        return []
    frontier = {
        key: Route((key,), (), required, 1 / (1 + 0.23 * i)) for i, key in enumerate(roots[:_BEAM])
    }
    years = set(_YEAR.findall(question))
    matches: dict[int, tuple[float, Route, dict[str, Any]]] = {}
    semantic = (
        db.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='semantic_pair'"
        ).fetchone()
        is not None
    )
    for _ in range(_DEPTH):
        frontier = {k: v for k, v in frontier.items() if v.missing}
        if not frontier:
            break
        frontier = _advance(db, frontier, years, semantic)
        if not frontier:
            break
        rows = db.execute(
            f"""
            SELECT {columns} FROM json_each(?) AS seeds
            JOIN locators ON locators.id=seeds.value
            JOIN events ON events.locator_id=locators.id
            ORDER BY seeds.key,events.id LIMIT ?
        """,
            (json.dumps(list(frontier)), _TARGET_ROWS),
        )
        for row in rows:
            if _conflict(row["text"], years):
                continue
            key = row["locator_id"]
            path = frontier[key]
            if path.bound_event is not None and path.bound_event != row["event_id"]:
                continue
            found = _features(row["text"], row["predicates"])
            if path.bound_cues:
                found |= _features(path.bound_cues, "")
            if date and row["year"]:
                found = found | {":date"}
            novel = found & path.missing
            if not novel:
                continue
            gain = 0.35 * min(len(novel), 3) + 0.30 * (novel == path.missing)
            # A target name repeated verbatim is not evidence for a missing relation.
            # Prefer paths where both the linking clause and the endpoint contribute.
            asserted = novel - _features(row["title"], "")
            linked = required - path.missing
            if path.bound_event is not None and not linked:
                continue
            if not asserted or (not linked and len(asserted) == 1 and len(required) > 1):
                continue
            coverage = len(linked | asserted) / len(required)
            score = path.strength + gain + 0.5 * coverage
            if key not in matches or matches[key][0] < score:
                proof = replace(path, covered=linked | asserted, terminal=asserted)
                matches[key] = (score, proof, dict(row))
    return sorted(matches.values(), key=lambda item: (-item[0], item[2]["event_id"]))


def _joint_selection(
    paths: list[tuple[float, Route, dict[str, Any]]],
    head: list[str],
    primary: list[str],
    consensus: set[str],
    direct: list[str],
    room: int,
    limit: int,
) -> list[tuple[float, Route, dict[str, Any]]]:
    """Choose compatible complete routes together, including complementary branches."""
    bases = set(head)
    existing = set(primary)
    valid = []
    for candidate in paths:
        score, path, row = candidate
        if score < 1.1:
            continue
        root = path.steps[0]["from"]
        members = {step["from"] for step in path.steps} | {row["locator"]}
        if root not in bases or len(members) != len(path.steps) + 1:
            continue
        if len(existing | members) > limit and row["locator"] not in direct:
            if any(not step["predicate"] for step in path.steps):
                continue
        valid.append((candidate, members, root))

    # Each accepted route must explain a new terminal fact or an independent
    # root. The same term is credited only once across all branches.
    best: list[int] = []
    value = 0.0

    def choose(
        chosen: list[int], included: set[str], goals: frozenset[str], utility: float
    ) -> None:
        nonlocal best, value
        if utility > value:
            best, value = chosen, utility
        if len(chosen) >= len(head):
            return
        for i in range(chosen[-1] + 1 if chosen else 0, len(valid)):
            (score, path, row), members, root = valid[i]
            combined = included | members
            if len(combined) > room or len(combined | consensus) > limit:
                continue
            if any(
                row["locator"] in valid[j][1] or valid[j][0][2]["locator"] in members
                for j in chosen
            ):
                continue
            shared = [valid[j][0][1] for j in chosen if valid[j][2] == root]
            if shared and (
                not path.terminal - goals
                or any(not other.terminal - path.covered for other in shared)
            ):
                continue
            # Do not bind one intermediate to incompatible original sentences.
            if any(
                a["from"] == b["from"] and a["event_id"] != b["event_id"] and a["from"] != root
                for j in chosen
                for a in path.steps
                for b in valid[j][0][1].steps
            ):
                continue
            gain = score / (1 + len(path.covered & goals))
            gain += len(path.covered - goals) + 0.1 * len(members & existing)
            choose([*chosen, i], combined, goals | path.covered, utility + gain)

    choose([], bases, frozenset(), 0.0)
    return [valid[i][0] for i in best]


def promote(
    original: list[dict[str, Any]],
    paths: list[tuple[float, Route, dict[str, Any]]],
    limit: int,
    direct: list[str],
) -> list[dict[str, Any]]:
    """An accepted terminal must fit with all intermediates, even in a narrow result."""
    if not paths or limit < 2:
        return original[:limit]
    indexed = {hit["locator"]: hit for hit in original}
    primary = list(indexed)
    head = primary[: min(4, max(1, limit // 3))]
    # A source supported by lexical retrieval and the event ranker is an
    # independent witness. A new chain must not displace this consensus.
    consensus = set(primary) & set(direct[:3])
    room = min(limit, len(head) + max(3, limit // 3))
    accepted = set(head)
    routes: dict[str, dict[str, Any]] = {}
    for score, path, row in _joint_selection(paths, head, primary, consensus, direct, room, limit):
        accepted.update(step["from"] for step in path.steps)
        accepted.add(row["locator"])
        for i, original_hit in enumerate(path.originals):
            key = original_hit["locator"]
            if key not in indexed or key not in head:
                indexed[key] = {
                    **original_hit,
                    "score": score,
                    "event_path": [
                        dict(entity=s["entity"], event_id=s["event_id"], locator=s["from"])
                        for s in path.steps[:i]
                    ],
                }
        routes[row["locator"]] = {
            **row,
            "score": score,
            "neighborhood_path": list(path.steps),
            "event_path": [
                dict(entity=s["entity"], event_id=s["event_id"], locator=s["from"])
                for s in path.steps
            ],
        }
    groups = [
        RelationGroup(i, (*(s["from"] for s in row["neighborhood_path"]), key))
        for i, (key, row) in enumerate(routes.items())
    ]
    indexed.update(routes)
    if not routes:
        return original[:limit]
    # Evict the weakest non-consensus tail first, not the last document blindly.
    keep = set(primary).union(accepted)
    for key in reversed(primary):
        if len(keep) <= limit:
            break
        if key not in accepted and key not in consensus:
            keep.remove(key)
    order = rank_witnesses(primary, groups, available=keep, protected=head, limit=limit)
    return [indexed[k] for k in order]


def cover(
    ranked: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    question: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Recover an uncovered phrase, protecting all original steps of a selected route."""
    if limit < 4 or not ranked:
        return ranked
    tokens = facts.index_terms(question)
    phrases = set(zip(tokens, tokens[1:]))
    terms = set(tokens)
    if not phrases or len(terms) < 3:
        return ranked

    def signals(row: dict[str, Any]) -> set:
        found = set()
        for text in (row["title"], row["text"]):
            words = facts.index_terms(text)
            found.update(terms.intersection(words))
            found.update(phrases.intersection(zip(words, words[1:])))
        return found

    evidence = [signals(row) for row in ranked]
    present = set().union(*evidence)
    if terms <= present and phrases <= present:
        return ranked
    protected = {step["locator"] for row in ranked for step in row.get("event_path", ())}
    protected.update(row["locator"] for row in ranked if row.get("neighborhood_path"))
    existing = {row["locator"] for row in ranked}
    best = None
    best_gain = 0
    for row in candidates:
        if row["locator"] in existing:
            continue
        supported = signals(row)
        fresh = supported - present
        if not fresh or not supported.intersection(phrases):
            continue
        gain = len(fresh & terms) + len(fresh & phrases)
        if gain > best_gain:
            best = row
            best_gain = gain
    if best is None:
        return ranked
    for i in range(len(ranked) - 1, limit // 2 - 1, -1):
        if ranked[i]["locator"] in protected:
            continue
        if evidence[i] - set().union(*evidence[:i], *evidence[i + 1 :]):
            continue
        ranked[i] = {**best, "score": ranked[i]["score"], "event_path": []}
        break
    return ranked
