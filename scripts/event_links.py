"""Compile literal cross-document references, retaining the sentence and its scope."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from typing import NamedTuple

if __package__:
    from . import event_facts as facts
else:
    import event_facts as facts

SCHEMA = """
CREATE TABLE reference_edges(
    event_id INTEGER NOT NULL REFERENCES events(id),
    target TEXT NOT NULL, surface TEXT NOT NULL, start INTEGER NOT NULL,
    predicate TEXT NOT NULL, direction TEXT NOT NULL, qualifier TEXT NOT NULL,
    negative INTEGER NOT NULL,
    PRIMARY KEY(event_id, target, start)
) WITHOUT ROWID;
CREATE TABLE topic_pages(
    topic TEXT NOT NULL, locator_id INTEGER NOT NULL REFERENCES locators(id),
    PRIMARY KEY(topic,locator_id)
) WITHOUT ROWID;
CREATE INDEX topic_page ON topic_pages(locator_id);
"""
_TOKEN = re.compile(r"[\u3400-\u9fff]|(?:(?![\u3400-\u9fff])[^\W_])+")
_SCOPE = re.compile(
    r"\b(?:if|unless|except|only|provided that|before|after|until|since|when|during)\b"
    r"|如果|除非|仅限|仅在|若|截至|自(?=\d)|在[^，。；]{1,30}时",
    re.I,
)
_NEGATION = re.compile(
    r"\b(?:not|never|without|neither|no longer)\b|n['’]t\b|禁止|不得|没有|不再|并非|未曾|不由", re.I
)
_PASSIVE = re.compile(r"\b(?:is|was|were|are|been|being)\s+(.{1,46}?)\s+by\s*$", re.I)
_CLAUSE = re.compile(r"[。！？；;!?\n]")
_GAP = re.compile(
    r"^\s*(?:[,，:：-]|\b(?:is|was|are|were|the|a|an)\b|是|为|的|由|被|《|\[)+\s*", re.I
)
_NOMINAL = re.compile(r"(?:^|[,;])\s*(?:the\s+)?([\w -]{2,45})\s+of\s*$", re.I)


class Edge(NamedTuple):
    target: str
    surface: str
    start: int
    predicate: str
    direction: str
    qualifier: str
    negative: bool


def _relation(text: str, left: tuple[int, int] | None, right: tuple[int, int]) -> tuple[str, str]:
    """Only orient literal mentions. Never invent a subject from a page heading."""
    if not left:
        return "", "mention"
    reverse = left[0] > right[0]
    a, b = (right, left) if reverse else (left, right)
    gap = text[a[1] : b[0]]
    if len(gap) > 85 or _CLAUSE.search(gap):
        return "", "mention"
    value = gap.strip(" ,，.\t《》[]“”")
    if match := _PASSIVE.search(value):
        reverse = not reverse
        value = match[1]
    elif re.search(r"[由被]\s*$", value):
        reverse = not reverse
        value = re.split(r"[，。；,;]", text[b[1] :].lstrip("》]"))[0][:24]
    elif match := _NOMINAL.search(text[: a[0]]):
        if value.lower() in {"is", "was", "are", "were"}:
            value = match[1]
    value = _GAP.sub("", value).strip()
    return (value, "reverse" if reverse else "forward") if value else ("", "mention")


def references(
    text: str,
    offset: int,
    topic: str,
    found: dict[tuple[str, ...], int],
    aliases: dict[tuple[str, ...], set[str]],
) -> Iterator[Edge]:
    if not any(len(aliases[name]) == 1 and topic not in aliases[name] for name in found):
        return
    # Match positions in the original, even for accents and compatibility characters.
    spans = [(m.start(), m.end()) for m in _TOKEN.finditer(text) for _ in facts.entity_words(m[0])]
    names = []
    occupied: set[int] = set()
    for parts, start in sorted(found.items(), key=lambda pair: (-len(pair[0]), pair[1])):
        end = start + len(parts)
        if end > len(spans) or occupied.intersection(range(start, end)):
            continue
        occupied.update(range(start, end))
        if len(aliases[parts]) != 1:
            continue
        first, last = spans[start][0], spans[end - 1][1]
        surface = text[first:last]
        if facts.entity_words(surface) != parts:
            continue
        if len(parts) == 1 and not (surface[:1].isupper() or surface.isnumeric()):
            continue
        names.append((next(iter(aliases[parts])), (first, last)))
    subject = next((span for key, span in names if key == topic), None)
    for target, span in names:
        if target == topic:
            continue
        first, last = span
        predicate, direction = _relation(text, subject, span)
        qualifier = text if _SCOPE.search(text) else ""
        yield Edge(
            target,
            text[first:last],
            offset + first,
            predicate,
            direction,
            qualifier,
            bool(_NEGATION.search(text)),
        )


def available(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='reference_edges'"
        ).fetchone()
        is not None
    )
