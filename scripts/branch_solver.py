"""Optimize independent source paths against a shared, fixed result budget."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from itertools import combinations
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from .chain_solver import Edge

Row = dict[str, Any]


class Arm(NamedTuple):
    path: tuple[int, ...]
    links: tuple[tuple[int, int, Edge], ...]
    covered: frozenset[str]
    used: frozenset[str]
    score: float


def _protected(ranked: list[Row], limit: int) -> set[int]:
    head = [r["locator_id"] for r in ranked]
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
        if r.get("witness_root"):
            locked.add(r["witness_root"])
        if r.get("branch") and r["branch"].get("matched"):
            locked.add(r["branch"]["root"])
    protected = set(head[: max(2, limit // 3)])
    protected.update(r["locator_id"] for r in ranked if r["locator"] in locked)
    return protected


def solve(
    ranked: list[Row],
    pool: dict[int, Row],
    graph: dict[int, dict[int, Edge]],
    terms: dict[int, frozenset[str]],
    titles: dict[int, set[str]],
    value: Callable[[Iterable[str]], float],
    phrases: dict[int, set],
    limit: int,
    trace: dict | None,
) -> list[Row]:
    head = [r["locator_id"] for r in ranked]
    owned = set(head)
    protected = _protected(ranked, limit)
    prior = {i: 1 / (1 + k / 4) for k, i in enumerate(pool)}
    local = {i: value(s) + value(s & titles[i]) for i, s in terms.items()}
    # Give each independently supported anchor a turn. Do not require
    # disjoint branches to be related to one another.
    roots = [i for i in head[:2] if i in graph and terms[i]]
    covered = set().union(*(terms[i] for i in roots))
    for i in sorted(
        (i for i in head if i in graph and terms[i]), key=lambda i: -(local[i] + 2 * prior[i])
    ):
        if i not in roots and (terms[i] - covered or not roots):
            roots.append(i)
            covered.update(terms[i])
        if len(roots) == 4:
            break
    for i in head:
        if len(roots) >= 4:
            break
        if i not in roots and i in graph and terms[i]:
            roots.append(i)
    base = set().union(*(terms.get(i, ()) for i in owned))
    # An unrepresented relation can have a completely independent start.
    # Admit only a locally corroborated phrase, never an isolated rare word.
    known = set().union(*(phrases.get(i, ()) for i in owned))
    for i in sorted(
        (i for i in terms if i not in owned and terms[i] - base and phrases[i] - known),
        key=lambda i: -(local[i] + 2 * len(phrases[i] - known) + prior[i]),
    ):
        if terms[i] - covered:
            roots.append(i)
            covered.update(terms[i])
            if len(roots) >= 6:
                break
    costs = {}
    for i in head:
        # Preserve connected support and the only surviving literal
        # source for each anchor. Full title matches outrank mere mentions.
        if i in protected or (titles.get(i) and titles[i] <= terms[i]):
            continue
        if any(
            j in owned and e.kind in {"reference", "referenced_by", "aligned", "corroboration"}
            for j, e in graph.get(i, {}).items()
        ):
            continue
        supporting = max(
            (min(e.strength, 2) for j, e in graph.get(i, {}).items() if j in owned), default=0
        )
        costs[i] = prior[i] + 0.65 * local.get(i, 0) + supporting + len(phrases.get(i, ()))
    if not costs:
        return ranked
    budget = min(len(costs), limit // 3)
    candidates = []
    for root in roots:
        beam = [Arm((root,), (), terms[root], frozenset(), 0)]
        best = {}
        if root not in owned:
            best[frozenset({root})] = beam[0]
        for _ in range(3):
            states = {}
            for state in beam:
                i = state.path[-1]
                for j, edge in graph.get(i, {}).items():
                    if j in state.path or edge.term in state.used:
                        continue
                    if edge.kind == "mention" and edge.strength < 0.65:
                        continue
                    fresh = terms[j] - state.covered
                    # Once a cue has been accounted for it contributes no
                    # additional relevance elsewhere in this branch.
                    score = (
                        state.score
                        + value(fresh)
                        + 0.65 * value(fresh & titles[j])
                        + 0.65 * min(2, edge.strength)
                        + 0.4 * prior[j]
                        - 1.25
                    )
                    child = Arm(
                        state.path + (j,),
                        state.links + ((i, j, edge),),
                        state.covered | terms[j],
                        state.used | {edge.term},
                        score,
                    )
                    if j not in states or states[j].score < score:
                        states[j] = child
                    new = frozenset(child.path) - owned
                    if not new or len(new) > budget or not fresh:
                        continue
                    if new not in best or best[new].score < score:
                        best[new] = child
            beam = sorted(states.values(), key=lambda s: -s.score)[:4]
            if not beam:
                break
        candidates.extend(sorted(best.values(), key=lambda s: -s.score)[:4])
    plans = [(a,) for a in candidates]
    for a, b in combinations(candidates, 2):
        if not set(a.path).isdisjoint(b.path) or a.used & b.used:
            continue
        if not (a.covered - b.covered and b.covered - a.covered):
            continue
        plans.append((a, b))
    winner = None
    high = 0.0
    for arms in plans:
        members = {i for arm in arms for i in arm.path}
        additions = members - owned
        if len(additions) > budget:
            continue
        options = sorted((c, i) for i, c in costs.items() if i not in members)
        if len(options) < len(additions):
            continue
        removed = {i for _, i in options[: len(additions)]}
        remaining = owned - removed
        if not base <= set().union(*(terms.get(i, ()) for i in remaining | additions)):
            continue
        if not known <= set().union(*(phrases.get(i, ()) for i in remaining | additions)):
            continue
        new_pairs = set().union(*(phrases[i] for i in additions)) - known
        fresh = set().union(*(terms[i] for i in additions)) - base
        # When every matching cue already has a witness, require two
        # independent relations and complementary new information.
        delta = set().union(*(terms[i] for i in additions)) - set().union(
            *(terms[i] for i in roots[:2])
        )
        if not (fresh or new_pairs) and not (
            len(delta) >= 2 and sum(len(a.links) for a in arms) >= 2
        ):
            continue
        if not new_pairs and not any(
            e.strength >= 1 or e.kind in {"forward", "backward", "aligned"}
            for arm in arms
            for i, j, e in arm.links
            if j in additions
        ):
            continue
        if len(arms) == 1 and not arms[0].links:
            continue
        if len(arms) == 1:
            # A single branch must contribute new paired context or
            # verify a relation at both ends of an intermediate.
            path = arms[0].links
            if not new_pairs and not (
                len(path) >= 2 and all(e.kind not in {"mention", "parallel"} for _, _, e in path)
            ):
                continue
        explained = set().union(
            *(terms[i] for i in roots[:2]), *(terms[arm.path[0]] for arm in arms)
        )
        gain = 1.5 * len(new_pairs)
        for a in arms:
            if a.path[0] in additions:
                gain += value(terms[a.path[0]] - base)
        for arm in arms:
            for i, j, e in arm.links:
                if j in additions:
                    extra = terms[j] - explained
                    gain += value(extra) * (0.5 + min(e.strength, 1.8)) + value(extra & titles[j])
                    gain += min(e.strength, 2) + prior[j] - 1.35
                explained.update(terms[j])
        if any(terms.get(i) for i in removed) and not (new_pairs or len(arms) > 1):
            continue
        margin = (gain - sum(costs[i] for i in removed)) / math.sqrt(len(additions))
        if margin > high:
            high = margin
            winner = arms, removed
    if not winner:
        return ranked
    arms, removed = winner
    if trace is not None:
        trace["chain_selection"] = [
            dict(
                pages=arm.path,
                links=[(i, j, e._asdict()) for i, j, e in arm.links],
                score=arm.score,
                margin=high,
                removed=sorted(removed),
            )
            for arm in arms
        ]
    result = [r for r in ranked if r["locator_id"] not in removed]
    for arm in arms:
        for i in arm.path:
            if i not in owned:
                result.append({"event_path": [], **pool[i], "score": result[-1].get("score", 0)})
    return result


def complete(
    ranked: list[Row],
    pool: dict[int, Row],
    references: dict[int, dict[int, Edge]],
    graph: dict[int, dict[int, Edge]],
    terms: dict[int, frozenset[str]],
    titles: dict[int, set[str]],
    value: Callable[[Iterable[str]], float],
    phrases: dict[int, set],
    limit: int,
    trace: dict | None,
    *,
    original: set[int],
) -> list[Row]:
    """Cover missing *bindings*, even if every word already occurs somewhere.

    A source naming a page and an independent cue on that page form a retrieval
    hypothesis, never a fact. Only the original sentences can prove the answer.
    Protect earlier paths and require a redundant slot for every exchange.
    """
    head = [r["locator_id"] for r in ranked]
    active = set(head)
    protected = _protected(ranked, limit) | (active - original)
    budget = limit // 3 - len(active - original)
    if budget <= 0 or not references:
        return ranked
    # A relation cue on an unrelated page does not answer a question about
    # this particular entity. Track what each anchor's neighbours establish.
    proposals = []
    for i in head:
        if not terms.get(i):
            continue
        links = references.get(i, {})
        represented = terms[i].union(*(terms[j] for j in links if j in active))
        for j, edge in links.items():
            if j in active or edge.strength < 0.9:
                continue
            extra = terms[j] - represented
            anchor = terms[i] - terms[j]
            if not extra or not anchor:
                continue
            # Exclude the shared title itself from both sides of the binding.
            topic = titles[j if edge.kind == "reference" else i]
            extra = extra - topic
            if not extra or not (anchor - topic or topic <= terms[i] and len(topic) >= 2):
                continue
            strength = edge.strength * (value(extra) + min(value(anchor), 2))
            proposals.append((strength, i, j, edge, extra))
    if not proposals:
        return ranked
    # Track sole sources of terms and ordered phrases after each swap.
    result = list(ranked)
    seen = set()
    for gain, i, j, edge, extra in sorted(proposals, key=lambda x: -x[0]):
        if i not in active or j in active or (i, extra) in seen:
            continue
        options = []
        for k, old in enumerate(head):
            if old not in active or old == i or old in protected or old not in terms:
                continue
            if titles[old] and titles[old] <= terms[old]:
                continue
            if any(v in active for v in references.get(old, {})):
                continue
            if any(
                v in active and e.kind not in {"mention", "parallel"}
                for v, e in graph.get(old, {}).items()
            ):
                continue
            others = (active - {old}) | {j}
            if not terms[old] <= set().union(*(terms.get(v, ()) for v in others)):
                continue
            if not phrases[old] <= set().union(*(phrases.get(v, ()) for v in others)):
                continue
            cost = value(terms[old]) + len(phrases[old]) + 1 / (1 + k / 4)
            if gain > cost:
                options.append((cost, old))
        if not options:
            continue
        cost, old = min(options)
        active.remove(old)
        active.add(j)
        protected.update((i, j))
        seen.add((i, extra))
        result = [r for r in result if r["locator_id"] != old]
        result.append({"event_path": [], **pool[j], "score": result[-1].get("score", 0)})
        if trace is not None:
            trace.setdefault("completion", []).append(
                dict(
                    anchor=i,
                    added=j,
                    removed=old,
                    edge=edge._asdict(),
                    cues=sorted(extra),
                    margin=gain - cost,
                )
            )
        budget -= 1
        if not budget:
            break
    return result
