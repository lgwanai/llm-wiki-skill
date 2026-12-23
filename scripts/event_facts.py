"""Derive source-grounded event spans, entity aliases, and lexical predicates."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import lru_cache

if __package__:
    from .document_evidence import block_records
else:
    from document_evidence import block_records

_CJK = re.compile(r"[\u3400-\u9fff]+")
_WORDS = re.compile(r"[^\W_]+", re.UNICODE)
_BOUNDARY = re.compile(r"(?<=[。！？；])|(?<=[.!?])\s+(?=[\w“\"])|\n{2,}")
_TITLE_SUFFIX = re.compile(r"\s+\([^()]{1,70}\)\s*$")
_LINK = re.compile(r"\[\[([^#|\]]{2,120})(?:[|#][^\]]*)?\]\]|《([^》]{2,120})》")
_PROPER = re.compile(
    r"\b[A-Z][\w’'-]+(?:\s+(?:(?:of|the|and|de|van|von)\s+)?[A-Z][\w’'-]+){1,6}\b"
)
_ABBREVIATION = re.compile(r"(?<!\w)(?:Mr|Mrs|Ms|Dr|Prof|St|Jr|Sr|vs|et al|e\.g|i\.e)\.$", re.I)
_EXPLICIT_ALIAS = re.compile(
    r"\b(?:also known as|also called|formerly known as|abbreviated (?:as|to)|aka|a\.k\.a\.)\s+"
    r'(?P<english>["“][^"”\n]{2,55}["”]|[^,.;\n()]{2,55}(?=[,.;\n()]|$))|'
    r'(?:又称|又名|亦称|曾用名|全称|简称)[：:\s]*(?P<chinese>["“][^"”\n]{2,32}["”]|'
    r"[^，。；\n（）()]{2,32}(?=[，。；\n（）()]|$))",
    re.I,
)
_ACRONYM = re.compile(r"[(（]([A-Z][A-Z0-9-]{1,11})[)）]")
_LEADING = re.compile(r"^(?:the|a|an)\s+", re.I)
_YEAR = re.compile(r"(?<![\d.])(?:1[0-9]{3}|20[0-9]{2})(?![\d.])")
_STOP = frozenset("""
    a an the is are be was were has have had and or but as of in from for to on by at with
    it he she they them this that than their there also if can does did do would should
    which who what where when whom whose how both between about according please answer
    tell find list compare share
""".split())
_GENERIC = frozenset({
    "abstract", "background", "chapter", "contents", "document", "figure", "history",
    "index", "introduction", "overview", "references", "results", "source", "table",
    "概述", "引言", "背景", "目录", "概要", "附录", "范围", "说明",
})
_PREDICATES = {
    "birth": r"\bborn\b|\bbirth\b|出生|诞生",
    "death": r"\bdied\b|\bdeath\b|passed away|去世|逝世|死亡",
    "location": r"\blocat\w*\b|\bsituat\w*\b|headquarter|位于|所在地|坐落",
    "origin": r"\boriginat\w*\b|founded|established|成立|创办|发源",
    "family": r"\b(?:father|mother|parents?|son|daughter|spouse|married|wife|husband)\b"
              r"|父亲|母亲|儿子|女儿|配偶|结婚",
    "participation": r"\b(?:member|joined|participated|represented)\b|成员|加入|参加|代表",
    "direction": r"\bdirect(?:ed|or|s)\b|导演|执导",
    "authorship": r"\b(?:wrote|written|author|composer|composed|painted)\b|作者|撰写|创作",
    "employment": r"\bserved\b|worked for|employ\w*|担任|任职|负责",
    "education": r"\b(?:studied|attended|graduated|educated|university)\b|就读|毕业|学历",
    "sequence": r"\b(?:predecessor|successor|replaced|followed|preceded)\b|继任|前任|接替",
    "payment": r"\b(?:paid|payment|price|cost|fee)\b|付款|支付|收费|价格",
    "requirement": r"\b(?:requires?|required|must|prerequisite)\b|要求|前提|必须",
    "approval": r"\b(?:approves?|approved|approval|authorized)\b|批准|核准|审批",
}
_FAMILIES = tuple((name, re.compile(pattern, re.I)) for name, pattern in _PREDICATES.items())


def words(text: str) -> tuple[str, ...]:
    if text.isascii():
        return tuple(_WORDS.findall(text.lower()))
    folded = unicodedata.normalize("NFKD", text).casefold()
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    return tuple(_WORDS.findall(_CJK.sub(lambda match: f" {match[0]} ", folded)))


def index_terms(text: str) -> tuple[str, ...]:
    """Reuse tokenization across event, path and coverage scoring in the same worker."""
    if len(text) > 1024:
        return _index_terms(text)
    return _short_terms(text.strip())


def _index_terms(text: str) -> tuple[str, ...]:
    if text.isascii():
        return tuple(
            word for word in _WORDS.findall(text.lower())
            if word not in _STOP and 1 < len(word) <= 60
        )
    tokens = []
    for word in words(text):
        if _CJK.fullmatch(word):
            tokens.extend(word[i:i + 2] for i in range(max(1, len(word) - 1)))
        elif word not in _STOP and 1 < len(word) <= 60:
            tokens.append(word)
    return tuple(tokens)


_short_terms = lru_cache(maxsize=2048)(_index_terms)


def entity_words(text: str) -> tuple[str, ...]:
    return tuple(part for word in words(text) for part in (
        tuple(word) if _CJK.fullmatch(word) else (word,)
    ))


def key_for(parts: tuple[str, ...]) -> str:
    return " ".join(parts)


def name_words(value: str) -> tuple[str, ...]:
    parts = entity_words(value)
    if not parts or len(parts) > 24 or key_for(parts) in _GENERIC or "".join(parts) in _GENERIC:
        return ()
    if all(part in _STOP or part.isdecimal() for part in parts):
        return ()
    return parts


def title_aliases(title: str) -> set[tuple[str, ...]]:
    root = _TITLE_SUFFIX.sub("", title).strip()
    variants = (title, root, _LEADING.sub("", root), root.replace("&", "and"))
    return {parts for value in variants if (parts := name_words(value))}


def witnessed_aliases(title: str, text: str) -> set[tuple[str, ...]]:
    """Learn aliases from local attribution to the titled entity."""
    accepted = set()
    titled = title_aliases(title)
    if not titled:
        return accepted
    initials = "".join(part[0] for part in min(titled, key=lambda item: (len(item), item))
                       if part not in _STOP)

    def attributed(prefix: str) -> bool:
        # The named subject must be adjacent to the alias declaration.
        tokens = entity_words(re.sub(r"\b(?:is|was)\s*$", "", prefix, flags=re.I))
        return any(tokens[-len(name):] == name for name in titled)

    for match in _EXPLICIT_ALIAS.finditer(text[:300]):
        subject = re.split(r"[.。;；\n]", text[:match.start()])[-1]
        if attributed(subject):
            value = (match["english"] or match["chinese"]).strip(' ”“"')
            if tokenized := name_words(value):
                accepted.add(tokenized)
    for match in _ACRONYM.finditer(text[:240]):
        abbreviation = match[1]
        subject = re.split(r"[.。;；\n]", text[:match.start()])[-1]
        if initials == abbreviation.casefold() and attributed(subject):
            accepted.add(entity_words(abbreviation))
    return accepted


def explicit_names(text: str) -> Iterator[tuple[str, ...]]:
    for first, second in _LINK.findall(text):
        if parts := name_words(first or second):
            yield parts
    for value in _PROPER.findall(text):
        if parts := name_words(_LEADING.sub("", value)):
            yield parts


def predicates(text: str) -> tuple[str, ...]:
    return tuple(name for name, pattern in _FAMILIES if pattern.search(text))


class AliasMatcher:
    """Match registered names in a sentence or an input question."""

    def __init__(self, aliases: Iterable[tuple[str, ...]]) -> None:
        self.starts: dict[str, dict[int, set[tuple[str, ...]]]] = {}
        for alias in aliases:
            self.starts.setdefault(alias[0], {}).setdefault(len(alias), set()).add(alias)

    def find(self, text: str) -> dict[tuple[str, ...], int]:
        tokens = entity_words(text)
        found = {}
        for first, word in enumerate(tokens):
            for length, names in self.starts.get(word, {}).items():
                parts = tokens[first:first + length]
                if parts in names:
                    found.setdefault(parts, first)
        return found


@dataclass(frozen=True)
class EventSpan:
    start: int
    end: int
    kind: str
    context: str
    section: str


def event_spans(source: str, blocks: list[dict] | None = None) -> Iterator[EventSpan]:
    for block in blocks if blocks is not None else block_records(source):
        kind = block["kind"]
        if kind in {"heading", "table_header", "code", "figure"}:
            continue
        start, end = int(block["start"]), int(block["end"])
        section = " / ".join(block["section"])
        body = source[start:end]
        boundaries = [0, *[
            match.end() for match in _BOUNDARY.finditer(body)
            if not _ABBREVIATION.search(body[max(0, match.start() - 12):match.start()])
        ], len(body)]
        ranges = zip(boundaries, boundaries[1:]) if kind == "paragraph" else [(0, len(body))]
        for left, right in ranges:
            raw = body[left:right]
            if raw.strip():
                yield EventSpan(
                    start + left + len(raw) - len(raw.lstrip()),
                    start + left + len(raw.rstrip()), kind, block["context"], section,
                )


def has_year(text: str) -> bool:
    return bool(_YEAR.search(text))
