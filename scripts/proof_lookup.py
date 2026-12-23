"""Execute individual proof slots against source-bound predicate and event postings."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from .directed_extract import relation_families
    from .directed_index import current, key
    from .directed_query import _RESTRICTIVE, _anchors, _metadata, _outgoing, _targets, _tokens
    from .event_facts import entity_words, index_terms
    from .event_index import current_index
else:
    from directed_extract import relation_families
    from directed_index import current, key
    from directed_query import _RESTRICTIVE, _anchors, _metadata, _outgoing, _targets, _tokens
    from event_facts import entity_words, index_terms
    from event_index import current_index

_CJK = re.compile(r"[\u3400-\u9fff]")
_PRONOUNS = {"it", "he", "him", "his", "her", "she", "they", "them", "this", "the", "its",
             "their", "there", "who", "which", "其", "该", "他", "她", "它", "他们"}
_NEGATIVE = re.compile(r"\b(?:never|not|no longer|failed to)\b|从未|并非|未曾|不再", re.I)
_WORD_SPANS = re.compile(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+")


@dataclass(frozen=True)
class Binding:
    value: str
    span: tuple[int, int]
    typed: bool


@dataclass(frozen=True)
class Proof:
    source: dict
    excerpt: str
    span: tuple[int, int]
    grade: float
    options: tuple[Binding, ...]
    constrained: bool
    predicate: str = ""
    direction: str = ""
    exact_role: bool = False


def contains(anchor: str, value: str) -> bool:
    return anchor in value if _CJK.search(anchor) else f" {anchor} " in f" {value} "


def _useful(value: str) -> bool:
    return value not in _PRONOUNS and 2 <= len(value) <= 84 and len(value.split()) <= 11


class ProofLookup:
    """Source offsets come from current index snapshots bound by the caller."""

    def __init__(self, relations: sqlite3.Connection, events: sqlite3.Connection) -> None:
        self.relations = relations
        self.events = events
        self._event_aliases: dict[str, str] | None = None
        self._event_spellings: dict[str, tuple[str, ...]] = {}

    def _event_names(self) -> dict[str, str]:
        if self._event_aliases is None:
            labels: dict[str, list[str]] = defaultdict(list)
            self._event_aliases = dict(self.events.execute(
                """SELECT alias,min(entity) FROM aliases
                   GROUP BY alias HAVING count(*)=1 ORDER BY length(alias) DESC,alias""",
            ))
            for alias, entity in self._event_aliases.items():
                labels[entity].append(alias)
            self._event_spellings = {entity: tuple(aliases) for entity, aliases in labels.items()}
        return self._event_aliases

    def aliases(self, anchor: str, *, include_event_aliases: bool = True) -> tuple[str, ...]:
        """Expand solely through locally attributed, unambiguous aliases."""
        rows = self.relations.execute(
            """SELECT DISTINCT a.key,a.canonical FROM attributed_alias a
               WHERE (a.key=? OR a.canonical=?) AND NOT EXISTS (
                   SELECT 1 FROM attributed_alias b WHERE b.key=a.key AND b.canonical!=a.canonical
               ) ORDER BY a.key,a.canonical LIMIT 8""", (anchor, anchor),
        )
        values = dict.fromkeys((
            anchor, *(right if left == anchor else left for left, right in rows),
        ))
        if include_event_aliases:
            event_key = " ".join(entity_words(anchor))
            entity = self._event_names().get(event_key, "")
            for alias in self._event_spellings.get(entity, ())[:8]:
                translated = re.sub(r"(?<=[\u3400-\u9fff]) (?=[\u3400-\u9fff])", "", alias)
                values.setdefault(translated, None)
        return tuple(values)

    def _events(self, names: tuple[str, ...], terms: list[str], limit: int) -> list[sqlite3.Row]:
        words = [f'"{" ".join(parts)}"' for name in names
                 if (parts := list(index_terms(name)))]
        if not words:
            return []
        anchor = " OR ".join(words)
        predicates = " OR ".join(f'"{word}"' for word in terms)
        expression = f"({anchor}) AND ({predicates})" if predicates else f"({anchor})"
        return list(self.events.execute(
            """SELECT e.id AS event_id,l.locator,l.bundle,l.source_id,l.source_name,l.title,
                      l.page_stamp,
                      e.start,e.end,e.text FROM event_terms JOIN events e ON e.id=event_terms.rowid
               JOIN locators l ON l.id=e.locator_id WHERE event_terms MATCH ?
               ORDER BY bm25(event_terms,3.8,0.25,1.0,0.4),e.id LIMIT ?""",
            (expression, limit),
        ))

    def _title_bindings(self, events: list[sqlite3.Row]) -> dict[int, tuple[Binding, ...]]:
        if not events:
            return {}
        originals = {row["event_id"]: (row["text"], row["start"]) for row in events}
        located = defaultdict(dict)
        tokens = {}
        self._event_names()
        for number, position, entity in self.events.execute(
            """SELECT roles.event_id,roles.position,roles.entity FROM json_each(?) j
               JOIN roles ON roles.event_id=j.value AND roles.position>=0
               JOIN entities ON entities.entity=roles.entity AND entities.degree<=112
               ORDER BY roles.event_id,roles.position,roles.entity""",
            (json.dumps(list(originals)),),
        ):
            text, start = originals[number]
            if number not in tokens:
                tokens[number] = [
                    (word, match.start(), match.end())
                    for match in _WORD_SPANS.finditer(text) for word in entity_words(match[0])
                ]
            for alias in self._event_spellings.get(entity, ()):
                parts = alias.split()
                selected = tokens[number][position:position + len(parts)]
                if selected and [word for word, _, _ in selected] == parts:
                    first, last = selected[0][1], selected[-1][2]
                    claim = text[first:last]
                    if _useful(key(claim)):
                        located[number].setdefault(
                            key(claim), Binding(claim, (start + first, start + last), False),
                        )
        return {number: tuple(values.values()) for number, values in located.items()}

    def _mentions(self, locators: list[str]) -> dict[str, list[tuple[str, int, int]]]:
        names = defaultdict(list)
        for locator, value, first, last in self.relations.execute(
            """SELECT s.locator,m.text,m.start,m.end FROM json_each(?) j
               JOIN source s ON j.value=s.locator JOIN entity_mention m ON m.source=s.id
               JOIN mention_stats p ON m.key=p.key AND p.degree <= 160
               ORDER BY s.locator,m.start,m.end DESC""",
            (json.dumps(locators, ensure_ascii=False),),
        ):
            names[locator].append((value, first, last))
        return names

    def find(
        self, subject: str, question: str, limit: int = 12, *, exact_roles: bool = False,
    ) -> list[Proof]:
        """Rank one open slot by matched roles and actual local predicates."""
        subject_key = key(subject)
        if not _useful(subject_key) or limit < 1:
            return []
        names = self.aliases(subject_key, include_event_aliases=not exact_roles)
        anchor_words = frozenset().union(*(_tokens(name) for name in names))
        terms = _tokens(question) - anchor_words
        families = relation_families(set(terms))
        targets = _targets(question)
        edges = _outgoing(self.relations, list(names))
        candidates = []
        for name, bound in edges.items():
            for row in bound:
                excerpt = row["excerpt"]
                left = row["subject_key"] == name
                other = "object" if left else "subject"
                value = row[other]
                predicate = _tokens(row["predicate_key"])
                shared = predicate & terms
                family = row["family"] in families
                parsed = json.loads(row["witness"])
                constrained = bool(row["negated"] or parsed["conditions"]
                                   or _RESTRICTIVE.search(excerpt))
                qualifier = 0.20 * bool(targets and row[f"{other}_type"] in targets)
                score = (0.52 + 0.29 * min(2, len(shared)) + 0.18 * family + qualifier
                         + 0.09 * min(4, len(_tokens(excerpt) & terms)) - 0.35 * constrained)
                coordinates = parsed[other]
                begin, end = coordinates["start"], coordinates["end"]
                exact = (row["start"] <= begin < end <= row["end"]
                         and excerpt[begin-row["start"]:end-row["start"]] == value
                         and key(value) == row[f"{other}_key"])
                opts = ()
                if exact and not constrained and _useful(key(value)) and key(value) not in names:
                    opts = (Binding(value, (begin, end), True),)
                role_match = bool(shared and opts)
                if exact_roles and not role_match:
                    continue
                if not (shared or family or _tokens(excerpt) & terms):
                    continue
                candidates.append(Proof(_metadata(row), excerpt, (row["start"], row["end"]),
                                        score, opts, constrained, row["predicate_key"],
                                        row["direction"], role_match))
        if exact_roles:
            return _rank(candidates, limit)
        search_words = list(dict.fromkeys(word for word in index_terms(question)
                                          if _tokens(word) & terms))[:18]
        events = self._events(names, search_words, min(96, 5 * limit))
        locators = sorted({row["locator"] for row in events})
        mentions = self._mentions(locators)
        titles = self._title_bindings(events)
        for rank, event in enumerate(events):
            first, last = event["start"], event["end"]
            excerpt = event["text"]
            title = key(event["title"])
            raw = key(excerpt)
            anchor_title = title in names
            if not anchor_title and not any(contains(name, raw) for name in names):
                continue
            constrained = bool(_RESTRICTIVE.search(excerpt) or _NEGATIVE.search(excerpt))
            if "[" in excerpt and len(excerpt) > 700:
                continue
            matches = len(_tokens(excerpt) & terms)
            grade = (0.45 + 0.19 * anchor_title + 0.09 * min(4, matches)
                     + 0.30 / (1.0 + rank / 14) - 0.29 * constrained)
            bindings = {}
            if not constrained:
                for option in titles.get(event["event_id"], ()):
                    if key(option.value) not in names:
                        bindings.setdefault(key(option.value), option)
                for value, begin, end in mentions[event["locator"]]:
                    value_key = key(value)
                    if (first <= begin < end <= last and _useful(value_key)
                            and value_key not in names
                            and excerpt[begin-first:end-first] == value):
                        bindings.setdefault(value_key, Binding(value, (begin, end), False))
            candidates.append(Proof(_metadata(event), excerpt, (first, last), grade,
                                    tuple(list(bindings.values())[:8]), constrained))
        originals: dict[tuple[str, tuple[int, int]], Proof] = {}
        for witness in candidates:
            marker = witness.source["locator"], witness.span
            previous = originals.get(marker)
            if previous is not None:
                constrained = previous.constrained or witness.constrained
                by_value = {}
                for item in sorted((*previous.options, *witness.options),
                                   key=lambda option: not option.typed):
                    by_value.setdefault(key(item.value), item)
                witness = Proof(
                    previous.source, previous.excerpt, previous.span,
                    max(previous.grade, witness.grade),
                    () if constrained else tuple(by_value.values()), constrained,
                    previous.predicate or witness.predicate,
                    previous.direction or witness.direction,
                    (previous.exact_role or witness.exact_role) and not constrained,
                )
            originals[marker] = witness
        return _rank(originals.values(), limit)


def _rank(candidates: Iterable[Proof], limit: int) -> list[Proof]:
    return sorted(candidates, key=lambda x: (
        -x.grade, -any(value.typed for value in x.options), x.source["locator"], x.span,
    ))[:limit]


def anchored_sources(
    wiki: Path, goals: list[str], *, limit: int, exclude: set[str],
) -> list[dict]:
    """Offer current source candidates for independently stated query goals."""
    if limit < 1:
        return []
    offered = {}
    try:
        with current(wiki) as relations, current_index(wiki) as events:
            if relations is None or events is None:
                return []
            search = ProofLookup(relations, events)
            for goal in goals:
                for anchor in _anchors(relations, goal)[:2]:
                    for proof in search.find(anchor, goal, limit=5, exact_roles=True):
                        locator = proof.source["locator"]
                        if locator not in exclude:
                            offered.setdefault(locator, proof.source)
                            break
                    if len(offered) == limit:
                        return list(offered.values())
    except (OSError, sqlite3.Error, json.JSONDecodeError):
        return []
    return list(offered.values())
