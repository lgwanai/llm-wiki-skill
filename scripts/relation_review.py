"""Find uncovered evidence obligations and reserve entire supporting groups."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TypeVar

_Key = TypeVar("_Key")
_Relation = TypeVar("_Relation")


def missing_relations(
    obligations: Mapping[_Relation, Iterable[tuple[_Key, ...]]],
    selected: Iterable[_Key],
) -> dict[_Relation, tuple[tuple[_Key, ...], ...]]:
    """A relationship is covered when every witness in one alternative is present."""
    present = set(selected)
    missing = {}
    for relation, alternatives in obligations.items():
        groups = tuple(group for group in alternatives if group)
        if not any(present.issuperset(group) for group in groups):
            missing[relation] = groups
    return missing


@dataclass(frozen=True)
class RelationGroup:
    """Original-source IDs that support the same relationship."""

    relation: int
    sources: tuple[str, ...]


def rank_witnesses(
    primary: list[str], selected: Iterable[RelationGroup], *,
    available: set[str], protected: Iterable[str] = (), limit: int = 10,
) -> list[str]:
    """Admit relationship groups without evicting protected evidence or splitting a group."""
    if limit < 1:
        return []
    result = list(dict.fromkeys(doc for doc in protected if doc in available))[:limit]
    seen = set(result)
    for group in selected:
        members = tuple(dict.fromkeys(group.sources))
        if not members or not available.issuperset(members):
            continue
        extra = [doc for doc in members if doc not in seen]
        if len(result) + len(extra) <= limit:
            result.extend(extra)
            seen.update(extra)
    return list(dict.fromkeys([*result, *(doc for doc in primary if doc in available)]))[:limit]


def rank_complete_chain(
    primary: list[str], groups: Iterable[RelationGroup], *,
    available: set[str], protected: Iterable[str] = (), limit: int = 10,
) -> list[str]:
    """Reserve room for all of a chain's originals before preserving other sources."""
    chain = tuple(dict.fromkeys(doc for group in groups for doc in group.sources))
    if not chain or len(chain) > limit or not available.issuperset(chain):
        return rank_witnesses(primary, (), available=available, protected=protected, limit=limit)
    required = set(chain)
    older = list(dict.fromkeys(
        doc for doc in protected if doc in available and doc not in required
    ))
    prefix = older[:limit - len(chain)]
    return rank_witnesses(primary, [RelationGroup(0, chain)], available=available,
                          protected=prefix, limit=limit)
