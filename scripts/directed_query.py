"""Retrieve original evidence by composing verified directional bindings."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

if __package__:
    from .directed_extract import relation_families
    from .directed_index import current, key
    from .event_facts import index_terms
else:
    from directed_extract import relation_families
    from directed_index import current, key
    from event_facts import index_terms

_QUESTION_PLACE = re.compile(
    r"\bwhere\b|\b(?:which|what) (?:city|country|state|county|region)\b|哪里|位于哪", re.I,
)
_QUESTION_TIME = re.compile(
    r"\bwhen\b|\b(?:which|what) (?:year|date|decade)\b|何时|哪年|哪一年", re.I,
)
_QUESTION_PERSON = re.compile(r"\b(?:who|whom|whose)\b|是谁|由谁|谁是", re.I)
_QUESTION_AMOUNT = re.compile(r"\bhow (?:many|much|long)\b|多少|几个", re.I)
_CJK = re.compile(r"[\u3400-\u9fff]+")
_RESTRICTIVE = re.compile(r"\b(?:if|unless|only|except|provided)\b|如果|除非|仅限|例外", re.I)
_IRREGULAR = {
    "written": "write", "wrote": "write", "born": "born", "died": "die",
    "known": "know", "made": "make", "began": "begin", "became": "become",
}
_ROW = """
    r.id,r.source,r.subject_key,r.predicate_key,r.object_key,r.subject_type,r.object_type,
    r.subject,r.object,r.family,r.direction,r.witness,r.scope,r.negated,r.excerpt,r.start,r.end,r.digest,
    s.locator,s.bundle,s.source_id,s.source_name,s.title,s.page_stamp
"""


@dataclass(frozen=True)
class PathState:
    entity: str
    root: str
    nodes: frozenset[str]
    sources: tuple[int, ...]
    score: float
    matched: frozenset[str]


@lru_cache(maxsize=8192)
def _stem(token: str) -> str:
    if token in _IRREGULAR:
        return _IRREGULAR[token]
    if token.isascii():
        if token.endswith("ing") and len(token) > 5:
            return token[:-3]
        if token.endswith("ed") and len(token) > 4:
            return token[:-2]
        if token.endswith("s") and len(token) > 4:
            return token[:-1]
    return token


@lru_cache(maxsize=16384)
def _tokens(text: str) -> frozenset[str]:
    return frozenset(_stem(term) for term in index_terms(text))


def _anchors(db: sqlite3.Connection, question: str) -> list[str]:
    normalized = key(question)
    split = re.findall(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+", normalized)
    proposals = {}
    for i, word in enumerate(split[:64]):
        if _CJK.fullmatch(word):
            for start in range(min(len(word), 48)):
                for end in range(start + 3, min(start + 22, len(word)) + 1):
                    proposals[word[start:end]] = len(word[start:end])
        else:
            for end in range(i+1, min(i+9, len(split))+1):
                phrase = " ".join(split[i:end])
                if len(phrase) >= 4:
                    proposals[phrase] = len(phrase)
    for match in re.findall(r"\b[A-Z][A-Z0-9-]{1,8}\b", question):
        proposals.setdefault(key(match), len(match))
    rows = db.execute(
        """SELECT e.key,e.degree,e.title_degree FROM json_each(?) AS selected
            JOIN entity AS e ON e.key=selected.value
            WHERE e.degree<=160 OR e.title_degree BETWEEN 1 AND 5
            ORDER BY length(e.key) DESC,e.title_degree DESC,e.degree,e.key""",
        (json.dumps(list(proposals), ensure_ascii=False),),
    )
    exact = []
    for value, degree, titles in rows:
        if not titles and (degree > 25 or (" " not in value and not _CJK.search(value))):
            continue
        if any(value in other for other in exact):
            continue
        exact.append(value)
        if len(exact) == 5:
            break
    return exact


def _targets(question: str) -> frozenset[str]:
    if _QUESTION_TIME.search(question):
        return frozenset({"DATE", "TIME"})
    if _QUESTION_PLACE.search(question):
        return frozenset({"GPE", "LOC", "FAC"})
    if _QUESTION_PERSON.search(question):
        return frozenset({"PERSON", "PER", "ORG"})
    if _QUESTION_AMOUNT.search(question):
        return frozenset({"CARDINAL", "QUANTITY", "MONEY", "PERCENT"})
    return frozenset()


def _initial(db: sqlite3.Connection, variants: list[str], limit: int) -> list[sqlite3.Row]:
    tokens = list(dict.fromkeys(
        token for variant in variants[:3] for token in index_terms(variant)
    ))[:64]
    if not tokens:
        return []
    expression = " OR ".join(f'"{token}"' for token in tokens)
    return list(db.execute(
        f"""SELECT {_ROW} FROM edge_terms JOIN relation AS r ON r.id=edge_terms.rowid
            JOIN source AS s ON s.id=r.source WHERE edge_terms MATCH ?
            ORDER BY bm25(edge_terms,3.4,3.0,1.8,3.8,0.7),r.id LIMIT ?""",
        (expression, limit),
    ))


def _outgoing(db: sqlite3.Connection, nodes: list[str]) -> dict[str, list[sqlite3.Row]]:
    payload = json.dumps(nodes, ensure_ascii=False)
    rows = db.execute(
        f"""WITH endpoints AS (
                SELECT q.value AS node,r.id FROM json_each(?) AS q
                JOIN entity AS n ON n.key=q.value AND n.degree<=120
                JOIN relation AS r ON r.subject_key=q.value
                UNION
                SELECT q.value AS node,r.id FROM json_each(?) AS q
                JOIN entity AS n ON n.key=q.value AND n.degree<=120
                JOIN relation AS r ON r.object_key=q.value
            )
            SELECT {_ROW},e.node FROM endpoints AS e JOIN relation AS r ON r.id=e.id
            JOIN source AS s ON s.id=r.source ORDER BY e.node,r.id""",
        (payload, payload),
    )
    options: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        options[row["node"]].append(row)
    return options


def _titles(db: sqlite3.Connection, nodes: set[str]) -> dict[str, list[sqlite3.Row]]:
    rows = db.execute(
        """SELECT a.key,s.* FROM json_each(?) AS q JOIN source_alias AS a ON a.key=q.value
            JOIN source AS s ON a.source=s.id ORDER BY a.key,s.id""",
        (json.dumps(sorted(nodes), ensure_ascii=False),),
    )
    matches: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        matches[row["key"]].append(row)
    return matches


def _grade(
    edge: sqlite3.Row, terms: frozenset[str], predicate_terms: frozenset[str], families: set[str],
    targets: frozenset[str], opposite_type: str, anchored: bool,
) -> tuple[float, frozenset[str]]:
    predicate = _tokens(edge["predicate_key"])
    relation = predicate & predicate_terms
    semantic = edge["family"] in families
    lexical = len(_tokens(edge["excerpt"]) & terms) / max(1.0, len(terms) ** 0.7)
    score = (
        0.25 * min(1.0, lexical) + 0.22 * min(len(relation), 2)
        + 0.27 * semantic + 0.15 * bool(opposite_type and opposite_type in targets)
        + 0.23 * anchored
    )
    if edge["negated"]:
        score *= 0.45
    matched = frozenset(rel for rel in relation if len(rel) >= 3)
    if semantic:
        matched |= {edge["family"]}
    return score, matched


def _metadata(row: sqlite3.Row) -> dict:
    return {field: row[field] for field in (
        "locator", "bundle", "source_id", "source_name", "title", "page_stamp",
    )}


def _retrieve(
    db: sqlite3.Connection, variants: list[str], baseline: list[dict], limit: int, *,
    closed: bool,
) -> tuple[list[dict], list[str]]:
    question = variants[0]
    terms = frozenset().union(*(_tokens(value) for value in variants[:3]))
    anchors = _anchors(db, question)
    anchor_set = set(anchors)
    predicate_terms = terms - frozenset().union(*(_tokens(name) for name in anchors))
    families = relation_families(set(predicate_terms))
    targets = _targets(question)
    original = {row["locator"]: (i, row) for i, row in enumerate(baseline)}
    scored: dict[str, tuple[float, dict]] = {}
    explored: set[str] = set(original)

    def nominate(row: sqlite3.Row, score: float, path: tuple[int, ...] = ()) -> None:
        locator = row["locator"]
        explored.add(locator)
        if locator not in scored or score > scored[locator][0]:
            details = _metadata(row)
            if path:
                details["relation_path"] = list(path)
            scored[locator] = (score, details)

    found = _initial(db, variants, 125)
    edges = {edge["id"]: edge for edge in found}
    completed: list[tuple[float, tuple[int, ...]]] = []
    root_states: dict[str, PathState] = {
        anchor: PathState(anchor, anchor, frozenset({anchor}), (), 0.74, frozenset())
        for anchor in anchors
    }
    for rank, edge in enumerate(found):
        source_key = key(edge["title"])
        anchored = source_key in anchor_set or edge["subject_key"] in anchor_set
        score, matched = _grade(
            edge, terms, predicate_terms, families, targets, edge["object_type"], anchored,
        )
        lexical_prior = 0.45 / (1 + 0.065 * rank)
        nominate(edge, lexical_prior + score)
        if anchored or rank < 8:
            for name in (edge["subject_key"], edge["object_key"]):
                if len(name) >= 4 and (_CJK.search(name) or " " in name or name == source_key):
                    start = PathState(
                        name, source_key, frozenset({source_key, name}), (edge["id"],),
                        0.30 + score, matched,
                    )
                    if name not in root_states or start.score > root_states[name].score:
                        root_states[name] = start

    frontier = sorted(root_states.values(), key=lambda item: (-item.score, item.entity))[:16]
    visited = {(node.entity, node.root) for node in frontier}
    expanded = {}
    for hop in range(3):
        if not frontier:
            break
        nodes = list(dict.fromkeys(state.entity for state in frontier))
        expanded.update(_outgoing(db, [node for node in nodes if node not in expanded]))
        edges.update({edge["id"]: edge for node in nodes for edge in expanded.get(node, ())})
        pending: dict[tuple[str, str], PathState] = {}
        title_routes: dict[str, tuple[float, tuple[int, ...]]] = {}
        for state in frontier:
            ranked = []
            for edge in expanded.get(state.entity, ()):
                reverse = edge["object_key"] == state.entity
                other = edge["subject_key"] if reverse else edge["object_key"]
                other_type = edge["subject_type"] if reverse else edge["object_type"]
                if other in state.nodes or edge["id"] in state.sources:
                    continue
                strength, matches = _grade(
                    edge, terms, predicate_terms, families, targets, other_type, hop == 0,
                )
                if edge["negated"]:
                    continue
                # Keep conditional text citable, while preventing an unmatched
                # condition from becoming an asserted relation in a proof chain.
                if _RESTRICTIVE.search(edge["excerpt"]):
                    restrictions = [
                        span["text"] for span in json.loads(edge["witness"])["conditions"]
                        if _RESTRICTIVE.search(span["text"])
                    ]
                    if restrictions and not all(_tokens(span) & predicate_terms
                                                for span in restrictions):
                        nominate(edge, 0.40 * strength)
                        continue
                coverage = state.matched | matches
                gain = len(coverage - state.matched)
                value = 0.46 * state.score + strength + 0.09 * min(gain, 2)
                if targets and other_type in targets and coverage:
                    value += 0.07
                ranked.append((value, edge, other, coverage))
            ranked.sort(key=lambda item: (-item[0], item[1]["id"]))
            for position, (value, edge, other, coverage) in enumerate(ranked[:6]):
                path = (*state.sources, edge["id"])
                value -= 0.018 * position
                nominate(edge, value, path)
                terminal = edge["subject_type"] if edge["object_key"] == state.entity else (
                    edge["object_type"]
                )
                if (
                    closed and state.root in anchor_set and len(path) >= 2 and coverage
                    and (terminal in targets or other in anchor_set - {state.root})
                ):
                    witnesses = {edges[identifier]["locator"] for identifier in path}
                    if len(witnesses) >= 2:
                        completed.append((value + 0.08 * min(2, len(coverage)), path))
                if len(other) >= 4 and not other.isdecimal() and (other, state.root) not in visited:
                    proposal = PathState(
                        other, state.root, state.nodes | {other}, path, value, coverage,
                    )
                    route_key = (other, state.root)
                    if route_key not in pending or value > pending[route_key].score:
                        pending[route_key] = proposal
                    if other not in title_routes or value > title_routes[other][0]:
                        title_routes[other] = (value, path)
        title_hits = _titles(db, set(title_routes))
        for name, rows in title_hits.items():
            value, path = title_routes[name]
            if len(rows) <= 5:
                for row in rows:
                    nominate(row, value*0.80, path)
        frontier = sorted(pending.values(), key=lambda item: (-item.score, item.entity))[:12]
        visited.update((item.entity, item.root) for item in frontier)

    ranked: dict[str, tuple[float, dict]] = {}
    for locator, (i, item) in original.items():
        evidence = scored.get(locator, (0.0, item))
        event_score = 0.73 / (1.0 + 0.10 * i)
        ranked[locator] = (event_score + 0.48 * min(1.0, evidence[0]), item)
    for locator, (value, item) in scored.items():
        if locator not in ranked:
            ranked[locator] = (0.84 * min(1.22, value), item)
    order = sorted(ranked, key=lambda locator: (-ranked[locator][0], locator))
    if closed and completed:
        known_head = set(list(original)[:6])
        for _, path in sorted(completed, key=lambda item: (-item[0], item[1])):
            proof = list(dict.fromkeys(edges[identifier]["locator"] for identifier in path))
            # Advance a complete chain only when one of its original witnesses
            # was independently found near the top of the initial lookup.
            if not known_head.intersection(proof) and baseline:
                continue
            order = list(dict.fromkeys([*list(original)[:6], *proof, *original, *order]))
            group = []
            for locator in order[:limit]:
                item = dict(ranked[locator][1])
                if locator in proof:
                    item["relation_path"] = list(path)
                group.append(item)
            return group, sorted(explored)
    if closed and baseline:
        return baseline[:limit], sorted(explored)
    first = list(original)[:2]
    items = [ranked[locator][1] for locator in dict.fromkeys([*first, *order])][:limit]
    return items, sorted(explored)


def search(
    wiki: Path, variants: list[str], baseline: list[dict], limit: int = 10,
    *, trace: dict | None = None, closed: bool = False,
) -> list[dict]:
    """Use current-source directional paths or leave the caller's evidence intact."""
    if not variants or limit < 1:
        return []
    try:
        with current(wiki) as db:
            if db is None:
                return baseline[:limit]
            results, explored = _retrieve(db, variants, baseline, limit, closed=closed)
            if trace is not None:
                trace["candidate_locators"] = explored
                trace["directed"] = True
            return results or baseline[:limit]
    except (OSError, sqlite3.Error):
        return baseline[:limit]
