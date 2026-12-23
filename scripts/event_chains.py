"""Rank connected sets of original events already read by the bounded joins.

An entity match is a retrieval signal, not a predicate. Keep the two original
event IDs and their order; never turn a reverse traversal into an assertion.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

if __package__:
    from . import event_facts, event_links, event_routes
else:
    import event_facts
    import event_links
    import event_routes

Row = dict[str, Any]


@dataclass(frozen=True)
class Link:
    target: int
    entity: str
    weight: float


@dataclass(frozen=True)
class Chain:
    nodes: tuple[int, ...]
    links: tuple[Link, ...]
    covered: frozenset[str]
    score: float


def _graph(
    seeds: list[Row], joins: list[tuple[Row, Row]], anchors: set[str], years: set[str]
) -> tuple[dict[int, Row], dict[int, list[Link]]]:
    """Use event identity, not page identity, at the meeting point of two arms."""
    nodes = {}
    edges: dict[int, dict[int, Link]] = defaultdict(dict)

    def connect(left: Row, right: Row, entity: str, weight: float) -> None:
        if left["locator"] == right["locator"] or entity in anchors:
            return
        for source, target in ((left, right), (right, left)):
            i, j = source["event_id"], target["event_id"]
            nodes[i] = source
            if j not in edges[i] or edges[i][j].weight < weight:
                edges[i][j] = Link(j, entity, weight)

    for left, right in joins:
        degree = right["degree"]
        if degree > 32 or (degree > 5 and max(right["left_role"], right["right_role"]) < 3):
            continue
        weight = 1 / (1 + degree**0.5)
        connect(left, right, right["bridge"], weight)

    # The SQL join excludes other seeds. Recover those connections from
    # literal multiword names without reading another document or event.
    by_name: dict[str, dict[int, Row]] = defaultdict(dict)
    for row in seeds:
        for name in event_facts.explicit_names(row["text"]):
            key = event_facts.key_for(name)
            if len(name) >= 2 and key not in anchors:
                by_name[key][row["event_id"]] = row
    for key, group in by_name.items():
        if 2 <= len(group) <= 4:
            members = list(group.values())
            for i, left in enumerate(members):
                for right in members[:i]:
                    connect(left, right, key, 1 / len(group))

    allowed = {
        i
        for i, r in nodes.items()
        if not event_links._NEGATION.search(r["text"])
        and not event_routes._conflict(r["text"], years)
    }
    graph = {
        i: sorted(
            (e for e in edges[i].values() if e.target in allowed),
            key=lambda e: (-e.weight, e.target),
        )
        for i in allowed
    }
    return nodes, graph


def rerank(
    ranked: list[Row],
    seeds: list[Row],
    joins: list[tuple[Row, Row]],
    question: str,
    anchors: set[str],
    relation_terms: set[str],
    labels: set[str],
    date: bool,
    direct: list[str],
    limit: int,
    trace: dict | None,
) -> list[Row]:
    """Reserve a complete path only when both ends explain different query terms."""
    required = event_routes._features(" ".join(sorted(relation_terms)), " ".join(sorted(labels)))
    if date:
        required |= {":date"}
    if len(required) < 2 or len(ranked) < 3 or limit < 3:
        return ranked
    nodes, graph = _graph(seeds, joins, anchors, set(event_routes._YEAR.findall(question)))
    if not graph:
        return ranked
    primary = {r["locator"]: r for r in ranked}
    head = set(list(primary)[: min(4, max(1, limit // 3))])
    protected = head.union(direct[:3])
    for row in ranked:
        if row.get("neighborhood_path"):
            protected.add(row["locator"])
            protected.update(s["from"] for s in row["neighborhood_path"])

    def support(row: Row) -> frozenset[str]:
        terms = event_routes._features(row["text"], row["predicates"])
        if date and row["year"]:
            terms |= {":date"}
        return required & terms

    signals = {i: support(nodes[i]) for i in graph}
    freq = Counter(t for words in signals.values() for t in words)
    weights = {t: 1 / count**0.5 for t, count in freq.items()}
    active = [
        Chain((i,), (), signals[i], sum(weights[t] for t in sorted(signals[i])))
        for i in graph
        if nodes[i]["locator"] in head and signals[i]
    ]
    if not active:
        return ranked
    # Distinct events from one page cannot silently substitute for one another.
    # Allow a connector with no question words when it links two separate goals.
    beam = event_routes._BEAM
    active.sort(key=lambda c: (-c.score, c.nodes))
    best = None
    for _ in range(event_routes._DEPTH):
        wave = []
        for path in active[:beam]:
            seen = {nodes[i]["locator"] for i in path.nodes}
            for edge in graph[path.nodes[-1]]:
                j = edge.target
                if nodes[j]["locator"] in seen or any(e.entity == edge.entity for e in path.links):
                    continue
                novel = signals[j] - path.covered
                utility = sum(weights[t] for t in sorted(novel))
                candidate = Chain(
                    (*path.nodes, j),
                    (*path.links, edge),
                    path.covered | novel,
                    path.score + utility + edge.weight - 0.3,
                )
                if len(candidate.nodes) < min(event_routes._DEPTH + 1, limit):
                    wave.append(candidate)
                if len(candidate.nodes) < 3 or not novel:
                    continue
                others = frozenset().union(*(signals[k] for k in candidate.nodes[1:]))
                if not (signals[path.nodes[0]] - others):
                    continue
                if not (novel - event_routes._features(nodes[j]["title"], "")):
                    continue
                members = seen | {nodes[j]["locator"]}
                if len(members | (protected & primary.keys())) > limit:
                    continue
                if members <= primary.keys():
                    continue
                # Avoid long ungrounded detours with no evidence in the middle.
                if not any(signals[i] for i in path.nodes[1:]) and not (
                    nodes[j]["locator"] in primary
                    and all(e.weight >= 0.30 for e in candidate.links)
                ):
                    continue
                if best is None or candidate.score > best.score:
                    best = candidate
        active = sorted(wave, key=lambda c: (-c.score, c.nodes))[:beam]
        if not active:
            break
    if best is None:
        return ranked

    members = {nodes[i]["locator"] for i in best.nodes}
    additions = members - primary.keys()
    # A chain is indivisible. Never make room by dropping the only evidence
    # for another relation, or detaching an existing verified route.
    keep = set(primary)
    needed = len(keep | members) - limit
    if needed > 0:
        covered = {key: support(row) for key, row in primary.items()}
        for key in reversed(primary):
            if key in members or key in protected:
                continue
            remaining = best.covered.union(*(covered[k] for k in keep if k != key))
            if covered[key] <= remaining:
                keep.remove(key)
                needed -= 1
                if not needed:
                    break
        if needed:
            return ranked
    chain = [
        {
            "locator": nodes[i]["locator"],
            "event_id": i,
            "text": nodes[i]["text"],
            "start": nodes[i]["start"],
            "end": nodes[i]["end"],
            "via": best.links[pos - 1].entity if pos else "",
        }
        for pos, i in enumerate(best.nodes)
    ]
    if trace is not None:
        trace["joint_chain"] = [step["event_id"] for step in chain]
    result = [row for row in ranked if row["locator"] in keep]
    for i in best.nodes:
        row = nodes[i]
        if row["locator"] in additions:
            result.append(
                {**row, "score": result[-1]["score"], "event_path": [], "joint_chain": chain}
            )
    return result
