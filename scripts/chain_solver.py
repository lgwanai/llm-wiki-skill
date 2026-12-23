"""Jointly rank connected source passages without generating documents."""

from __future__ import annotations

import json
import math
import os
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable
from functools import lru_cache
from itertools import combinations
from typing import Any, NamedTuple

if __package__:
    from . import (
        branch_solver,
        chain_index,
        episode_index,
        event_links,
        event_routes,
        participant_index,
        semantic_frames,
    )
else:
    import branch_solver
    import chain_index
    import episode_index
    import event_links
    import event_routes
    import participant_index
    import semantic_frames

Row = dict[str, Any]


class Role(NamedTuple):
    term: str
    event: int
    weight: float
    role: str
    frame: int | None
    actor: str | None
    relation: str | None
    target: str | None
    years: list[str]
    places: list[str]


def verify(a: Role, b: Role) -> str:
    """Check the original normalized arguments from both ends of a join."""
    if a.term != b.term:
        return "conflict"
    if not a.frame or not b.frame:
        return "mention"
    exact = all(r.term == (r.actor if r.role == "actor" else r.target) for r in (a, b))
    if a.relation == b.relation:
        if a.actor == b.target and a.target == b.actor and a.actor != a.target:
            return "conflict"
        if (a.actor, a.target) == (b.actor, b.target):
            if (a.years and b.years and a.years != b.years) or (
                a.places and b.places and a.places != b.places
            ):
                return "conflict"
            return (
                "corroboration"
                if exact and a.years and a.places and a.years == b.years and a.places == b.places
                else "parallel"
            )
    if not exact:
        return "mention"
    if a.role != b.role:
        return "forward" if a.role == "target" else "backward"
    return "shared"


class Edge(NamedTuple):
    strength: float
    term: str
    kind: str
    left: int
    right: int
    frames: tuple[int | None, int | None]


@lru_cache(maxsize=4096)
def _decode(raw: str) -> tuple[Role, ...]:
    return tuple(Role(*r) for r in json.loads(raw))


def _links(
    postings: dict[str, list[tuple[int, Role]]], titles: dict[int, set[str]]
) -> dict[int, dict[int, Edge]]:
    graph = defaultdict(dict)
    for key, entries in postings.items():
        if len(entries) < 2 or len(entries) > 24:
            continue
        for (i, a), (j, b) in combinations(entries, 2):
            kind = verify(a, b)
            if kind == "conflict":
                continue
            strength = math.sqrt(a.weight * b.weight)
            if kind in ("forward", "backward", "corroboration"):
                strength *= 1.35
            if key in titles[i] or key in titles[j]:
                strength += 0.35
            if strength < 0.26:
                continue
            prev = graph[i].get(j)
            if prev and prev.strength >= strength:
                continue
            graph[i][j] = Edge(strength, key, kind, a.event, b.event, (a.frame, b.frame))
            inverse = {"forward": "backward", "backward": "forward"}.get(kind, kind)
            graph[j][i] = Edge(strength, key, inverse, b.event, a.event, (b.frame, a.frame))
    return graph


def rerank(
    db: sqlite3.Connection,
    ranked: list[Row],
    rows: Iterable[Row],
    question: str,
    limit: int,
    trace: dict | None,
) -> list[Row]:
    if limit < 4 or len(ranked) < 4 or not chain_index.available(db):
        return ranked
    query = participant_index.cues(question)
    years = set(event_routes._YEAR.findall(question))
    if len(query) < 2:
        return ranked
    pool = {r["locator_id"]: r for r in ranked}
    head = list(pool)
    for r in rows:
        pool.setdefault(r["locator_id"], r)
    if len(head) != len(ranked) or len(pool) <= limit:
        return ranked
    weights = {
        term: 1 / math.sqrt(1 + math.log2(freq))
        for term, freq in db.execute(
            "SELECT term,n FROM branch_df WHERE term IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(query)),),
        )
    }
    if len(weights) < 2:
        return ranked
    terms = {}
    titles = {}
    postings = defaultdict(list)
    text = {}
    topics = {}
    for pid, title, body, raw in db.execute(
        """SELECT p.* FROM json_each(?) q
        JOIN chain_profile p ON p.page=q.value JOIN locators l ON l.id=p.page ORDER BY q.key""",
        (json.dumps(list(pool)),),
    ):
        row_text = pool[pid].get("text", "")
        if (
            event_links._NEGATION.search(row_text)
            or semantic_frames._BAD.search(row_text)
            or event_routes._conflict(row_text, years)
        ):
            continue
        titles[pid] = set(title.split())
        text[pid] = " " + body + " "
        topics[pid] = title
        terms[pid] = query.intersection(body.split()) | (titles[pid] & query)
        for item in _decode(raw):
            if item[0] not in query:
                postings[item[0]].append((pid, item))
    graph = _links(postings, titles)
    for i, edges in graph.items():
        for j, e in list(edges.items()):
            if j <= i:
                continue
            if any(titles[a] - query and topics[a] in text[b] for a, b in ((i, j), (j, i))):
                for a, b in ((i, j), (j, i)):
                    edge = graph[a][b]
                    graph[a][b] = edge._replace(strength=edge.strength + 1.1)
    # Experimental exchanges can introduce distractors even when the
    # previous sources all survive. Keep the measured default ranking.
    exchange = os.environ.get("LLM_WIKI_EXPERIMENTAL_REFERENCE_EXCHANGE") == "1"
    references = defaultdict(dict)
    independent = episode_index.available(db)
    if independent:
        for i, raw in db.execute(
            """SELECT m.page,m.routes FROM json_each(?) q
              JOIN episode_map m ON m.page=q.value ORDER BY q.key""",
            (json.dumps(list(terms)),),
        ):
            for j, kind, key, left, right, lf, rf, w in json.loads(raw):
                if j not in terms:
                    continue
                # Retain literal routes separately. A stronger participant edge between
                # the same pages must not obscure the underlying source reference.
                if exchange and kind in {"reference", "referenced_by"}:
                    references[i][j] = Edge(w, key, kind, left, right, (lf, rf))
                if not set(chain_index.sequence(key)) - query:
                    continue
                prev = graph[i].get(j)
                if not prev or prev.kind == "mention" or prev.strength < w:
                    graph[i][j] = Edge(w, key, kind, left, right, (lf, rf))
    if not independent and not graph:
        return ranked
    freq = Counter(w for s in terms.values() for w in s)
    mass = {w: weights.get(w, 0.25) * math.log(2 + len(terms) / n) for w, n in freq.items()}
    scale = math.fsum(mass.values()) / max(len(mass), 1)
    if not scale:
        return ranked
    mass = {w: v / scale for w, v in mass.items()}

    def value(ws: Iterable[str]) -> float:
        return math.fsum(mass[w] for w in sorted(ws))

    if independent:
        seq = chain_index.sequence(question)
        pairs = {f" {a} {b} " for a, b in zip(seq, seq[1:])}
        phrases = {i: {p for p in pairs if p in text[i] or p in topics[i]} for i in terms}
        solved = branch_solver.solve(
            ranked, pool, graph, terms, titles, value, phrases, limit, trace
        )
        if not references:
            return solved
        return branch_solver.complete(
            solved,
            pool,
            references,
            graph,
            terms,
            titles,
            value,
            phrases,
            limit,
            trace,
            original=set(head),
        )
    local = {i: value(s) + 0.55 * value(s & titles[i]) for i, s in terms.items()}
    prior = {i: 1 / (1 + k / 4) for k, i in enumerate(pool)}
    # One state represents a connected tree, so a bridge with no query
    # terms may survive when its other end resolves an outstanding cue.
    beam = [((i,), terms[i], frozenset(), (), 0.0) for i in head[:4] if i in graph and terms[i]]
    proposals = {}
    for _ in range(3):
        next_states = {}
        for path, covered, used, links, total in beam:
            for i in path:
                for j, edge in graph[i].items():
                    if j in path or edge.term in used:
                        continue
                    novel = terms[j] - covered
                    gain = value(novel) + 0.45 * value(novel & titles[j])
                    increment = gain + 0.85 * min(edge.strength, 2) + 0.35 * prior[j] - 1.12
                    score = total + increment
                    new = path + (j,)
                    key = frozenset(new)
                    if key in next_states and next_states[key][-1] >= score:
                        continue
                    state = (
                        new,
                        covered | terms[j],
                        used | {edge.term},
                        links + ((i, j, edge),),
                        score,
                    )
                    next_states[key] = state
                    if gain and score > 0:
                        proposals[key] = state
        beam = sorted(next_states.values(), key=lambda s: -s[-1])[:16]
        if not beam:
            break
    if not proposals:
        return ranked
    # Give both incumbent and proposed arms credit for complementary
    # evidence. Removing a bridge also loses the support it provided.
    protected = set(head[: max(2, limit // 3)])
    selected = set(head)
    # Keep the partners of an explicit proof together. Ordinary search
    # trails remain replaceable: a visit is not a proved dependency.
    locked = set()
    for r in ranked:
        for field, key in (
            ("joint_chain", "locator"),
            ("witness_path", "locator"),
            ("neighborhood_path", "from"),
        ):
            if r.get(field):
                locked.add(r["locator"])
                locked.update(s[key] for s in r[field])
        if r.get("branch") and r["branch"].get("matched"):
            locked.add(r["branch"]["root"])
        if r.get("witness_root"):
            locked.add(r["witness_root"])
    protected.update(r["locator_id"] for r in ranked if r.get("locator") in locked)
    missing = set(weights) - set().union(*(terms.get(i, ()) for i in head))
    anchors = set().union(*(terms.get(j, ()) for j in head[: max(2, limit // 3)]))

    def support(i: int, j: int, e: Edge) -> float:
        return (0.45 + min(e.strength, 1.8)) * (0.45 + min(value(terms[j] - terms[i]), 2))

    costs = {}
    for i in head:
        if i in protected:
            continue
        others = set().union(*(terms.get(j, ()) for j in selected - {i}))
        link = max(
            (support(j, i, e) for j, e in graph.get(i, {}).items() if j in selected), default=0
        )
        costs[i] = prior[i] + 0.35 * local.get(i, 0) + value(terms.get(i, set()) - others) + link
        if i in titles:
            costs[i] += value(terms[i] & titles[i])
    swaps = []
    for path, _, _, links, total in proposals.values():
        add = set(path) - selected
        if not add or len(add) > limit // 3:
            continue
        covered = set(anchors)
        gain = 0.0
        for i, j, e in links:
            covered.update(terms[i])
            if j in add:
                fresh = terms[j] - covered
                gain += (0.45 + min(e.strength, 1.8)) * (0.45 + min(value(fresh), 2))
                gain += 0.35 * local[j] + prior[j] + value(fresh & titles[j])
            covered.update(terms[j])
        if not missing.intersection(covered) and not (
            len(links) >= 2 and len(covered - anchors) >= 2
        ):
            continue
        choices = sorted((c, i) for i, c in costs.items() if i not in path)
        if len(choices) < len(add):
            continue
        # Multiple removals must not jointly erase the last occurrence
        # of a cue that looked redundant in each single-page audit.
        kept = (selected | add) - {i for _, i in choices[: len(add)]}
        surviving = set().union(*(terms.get(i, ()) for i in kept))
        if set(weights) - missing - surviving:
            continue
        margin = gain - sum(c for c, _ in choices[: len(add)]) - len(add)
        if margin > 0:
            swaps.append((margin / len(add) ** 0.5, path, links, total, choices))
    if not swaps:
        return ranked
    margin, path, links, total, choices = max(swaps, key=lambda s: s[0])
    removed = {i for _, i in choices[: len(set(path) - selected)]}
    if trace is not None:
        trace["chain_selection"] = [
            dict(
                pages=path,
                links=[(i, j, e._asdict()) for i, j, e in links],
                score=total,
                margin=margin,
                removed=sorted(removed),
            )
        ]
    result = [r for r in ranked if r["locator_id"] not in removed]
    for i in path:
        if i not in selected:
            result.append({"event_path": [], **pool[i], "score": result[-1].get("score", 0)})
    return result
