"""Build a lexical evidence pool by following witnessed terms in two rounds."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass

if __package__:
    from . import event_facts as facts
    from .evidence_hops import interleave
else:
    import event_facts as facts
    from evidence_hops import interleave

_SEEDS = 6
_BRIDGES = 12
_PER_BRIDGE = 6
_ROUND_POOL = 36


@dataclass(frozen=True)
class PassageLink:
    locator: int
    parent: int
    parent_event: int
    phrase: str
    score: float
    hop: int


def _expression(terms: list[str]) -> str:
    return " OR ".join(f'"{term}"' for term in terms)


def _passages(
    db: sqlite3.Connection, expression: str, omit: set[int], limit: int,
) -> list[tuple[int, str]]:
    return [(row[0], row[1]) for row in db.execute(
        """SELECT p.rowid,p.title FROM passage_terms AS p
        JOIN locators AS l ON l.id=p.rowid
        WHERE passage_terms MATCH ?
        AND p.rowid NOT IN (SELECT value FROM json_each(?))
        ORDER BY bm25(passage_terms,4.0,1.0),p.rowid LIMIT ?""",
        (expression, json.dumps(sorted(omit)), limit),
    )]


def _propose(
    db: sqlite3.Connection, seeds: list[tuple[int, str]], question: frozenset[str],
    degrees: dict[str, int], count: int,
) -> list[tuple[str, int, int, float]]:
    """Choose bridge terms by their source sentence and collection frequency."""
    locations = {locator: incoming for locator, incoming in seeds}
    opportunities: dict[int, dict[str, tuple[float, int]]] = {
        locator: {} for locator in locations
    }
    incoming_terms = {locator: set(phrase.split()) for locator, phrase in locations.items()}
    witnesses: dict[int, list[tuple[float, int, str]]] = defaultdict(list)
    for row in db.execute(
        """SELECT events.locator_id,events.id,events.text FROM json_each(?) AS seed
        JOIN events ON events.locator_id=seed.value ORDER BY events.id""",
        (json.dumps(list(locations)),),
    ):
        locator, event, text = row
        terms = set(facts.index_terms(text))
        connected = sum(1 / math.log2(2 + degrees.get(word, 0)) for word in terms & question)
        score = connected + 0.45 * len(terms & incoming_terms[locator])
        witnesses[locator].append((score, event, text))
    for locator, rows in witnesses.items():
        ranked = sorted(rows, key=lambda item: (-item[0], item[1]))[:8]
        counts: Counter[str] = Counter()
        locality: dict[str, tuple[float, int]] = {}
        for related, event, text in ranked:
            tokens = facts.index_terms(text)
            names = {
                " ".join(facts.index_terms(" ".join(name)))
                for name in facts.explicit_names(text)
            }
            parts = {token for name in names if " " in name for token in name.split()}
            units = [*(token for token in tokens if token not in parts), *sorted(names)]
            for value in units:
                words = set(value.split())
                if (
                    not (words - question) or words <= incoming_terms[locator]
                    or all(word.isdecimal() for word in words)
                ):
                    continue
                counts[value] += 1
                locality.setdefault(value, (related, event))
        candidates = sorted(
            counts, key=lambda key: (-(1 + locality[key][0]) * (1 + math.log(counts[key])), key),
        )[:36]
        opportunities[locator] = {
            key: ((1 + locality[key][0]) * (1 + math.log(counts[key])), locality[key][1])
            for key in candidates
        }
    words = sorted({
        word for row in opportunities.values() for phrase in row for word in phrase.split()
        if word not in degrees
    })
    if words:
        found = dict(db.execute(
            "SELECT term,max(doc) FROM passage_vocab "
            "WHERE term IN (SELECT value FROM json_each(?)) GROUP BY term",
            (json.dumps(words),),
        ).fetchall())
        degrees.update((word, found.get(word, 0)) for word in words)

    groups = []
    provenance = {}
    for seed_rank, (locator, _) in enumerate(seeds):
        candidates = []
        for phrase, (local, event) in opportunities[locator].items():
            frequency = min(degrees[word] for word in phrase.split())
            # A mention in a seed can connect to a title-only occurrence.
            if not 1 <= frequency <= max(16, count // 15):
                continue
            rare = math.log1p(count / (1 + frequency))
            weight = local * rare * (1.35 if " " in phrase else 1.0) / (1 + 0.12 * seed_rank)
            candidates.append((weight, phrase))
            if phrase not in provenance or weight > provenance[phrase][-1]:
                provenance[phrase] = (locator, event, weight)
        groups.append([phrase for _, phrase in sorted(candidates, key=lambda x: (-x[0], x[1]))])
    return [(phrase, *provenance[phrase]) for phrase in interleave(groups, 2 * _BRIDGES)]


def discover(
    db: sqlite3.Connection, event_seeds: list[int], variants: list[str],
) -> tuple[list[int], list[list[PassageLink]]]:
    """Return lexical seed IDs and the retained results of each expansion."""
    tokens = list(dict.fromkeys(
        token for variant in variants[:3] for token in facts.index_terms(variant)
    ))[:64]
    if not tokens:
        return [], []
    question = frozenset(tokens)
    lexical = [row[0] for row in _passages(db, _expression(tokens), set(), _ROUND_POOL)]
    seed_ids = list(dict.fromkeys(
        token for pair in zip(event_seeds[:_SEEDS], lexical[:_SEEDS], strict=False)
        for token in pair
    ))
    seed_ids = list(dict.fromkeys([*seed_ids, *event_seeds, *lexical]))[:_SEEDS]
    seeds = [(locator, "") for locator in seed_ids]
    seen = set(seed_ids)
    # Frequencies are reused across rounds and include title occurrences.
    degrees = dict(db.execute(
        "SELECT term,max(doc) FROM passage_vocab "
        "WHERE term IN (SELECT value FROM json_each(?)) GROUP BY term",
        (json.dumps(tokens),),
    ).fetchall())
    count = db.execute("SELECT max(id) FROM main.locators").fetchone()[0] or 1
    rounds = []
    for hop in (1, 2):
        proposed = _propose(db, seeds, question, degrees, count)
        if not proposed:
            break
        found: dict[int, PassageLink] = {}
        lists: list[list[int]] = []
        highest = max(weight for _, _, _, weight in proposed)
        for phrase, parent, event, priority in proposed:
            entries = _passages(db, _expression([phrase]), seen, _PER_BRIDGE)
            if not entries:
                continue
            lists.append([locator for locator, _ in entries])
            for rank, (locator, title) in enumerate(entries):
                at_title = f" {phrase} " in f" {title} "
                score = (
                    0.38 * (priority / highest) + 0.30 / (1 + 0.30 * rank)
                    + 0.26 * at_title - 0.05 * (hop - 1)
                )
                if locator not in found or score > found[locator].score:
                    found[locator] = PassageLink(locator, parent, event, phrase, score, hop)
            if len(lists) == _BRIDGES:
                break
        if not found:
            break
        # Round-robin budgets avoid a common bridge consuming every slot.
        ordered_ids = interleave(lists, _ROUND_POOL)
        candidates = [found[locator] for locator in ordered_ids]
        rounds.append(candidates)
        seen.update(candidate.locator for candidate in candidates)
        seeds = [(candidate.locator, candidate.phrase) for candidate in sorted(
            candidates, key=lambda candidate: (-candidate.score, candidate.locator),
        )[:_SEEDS]]
    return lexical, rounds
