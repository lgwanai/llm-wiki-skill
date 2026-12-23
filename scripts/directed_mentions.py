"""Compile original entity mentions and explicitly attributed aliases."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING

if __package__:
    from .directed_extract import Witness
else:
    from directed_extract import Witness

if TYPE_CHECKING:
    from spacy.tokens import Doc

_NAME_LABELS = {"PERSON", "PER", "ORG", "GPE", "LOC", "FAC", "WORK_OF_ART", "PRODUCT", "EVENT"}
_ALIAS = re.compile(
    r"\b(?:also (?:known as|called)|formerly (?:known as|called)|abbreviated (?:as|to)|aka)\b"
    r"|又称|又名|亦称|旧称|曾用名|全称|简称", re.I,
)
_ACRONYM = re.compile(r"\s*[(（]([A-Z][A-Z0-9-]{1,11})[)）]")
_CUE_GAP = re.compile(r"[\s,，(（:：\"“]*(?:(?:is|was)\s+)?", re.I)
_NAME_GAP = re.compile(r"[\s:：\"“‘]*")
_PROPER = re.compile(r"\b[^\W\d_]\w*(?:[’'\-]\w+)*", re.UNICODE)
_CJK_DECLARATION = re.compile(
    r"(?:^|[。；\n])\s*[“‘]?(?P<canonical>[\u3400-\u9fff]{2,28})[”’]?"
    r"\s*[，,（(]\s*(?:又称|又名|亦称|旧称|曾用名|简称)[\s:：]*[“‘]?"
    r"(?P<alias>[\u3400-\u9fff]{2,18})[”’]?(?=[），,。；;)]|$)"
)
_ORGANIZATION_SUFFIX = (
    "中心", "学院", "研究院", "研究所", "实验室", "学校", "公司", "协会", "集团",
)


def mentions(doc: Doc, offset: int) -> list[Witness]:
    """Retain exact, offset-bearing names independently of any relation parser."""
    ranges = {(ent.start_char, ent.end_char) for ent in doc.ents if ent.label_ in _NAME_LABELS}
    start = stop = None
    for token in doc:
        if token.pos_ == "PROPN" and any(char.isalpha() for char in token.text):
            start = token.idx if start is None else start
            stop = token.idx + len(token.text)
        elif start is not None:
            ranges.add((start, stop))
            start = stop = None
    if start is not None:
        ranges.add((start, stop))
    return [
        Witness(offset + start, offset + stop, doc.text[start:stop])
        for start, stop in sorted(ranges) if 2 <= stop - start <= 120
    ]


def aliases(unit: str, offset: int, names: list[Witness]) -> Iterator[tuple[Witness, Witness]]:
    """Accept nearby explicit names or a parenthesized matching initialism."""
    for canonical in names:
        end = canonical.end - offset
        words = [word for word in _PROPER.findall(canonical.text) if word.casefold() not in {
            "a", "an", "the", "at", "of", "and", "for", "in", "to",
        }]
        if len(words) >= 2 and (short := _ACRONYM.match(unit, end)):
            if "".join(word[0].upper() for word in words) == short[1]:
                yield canonical, Witness(offset + short.start(1), offset + short.end(1), short[1])
    for cue in _ALIAS.finditer(unit):
        first, last = offset + cue.start(), offset + cue.end()
        left = [name for name in names if name.end <= first and first - name.end <= 12
                and _CUE_GAP.fullmatch(unit[name.end - offset:cue.start()])]
        right = [name for name in names if last <= name.start <= last + 5
                 and _NAME_GAP.fullmatch(unit[cue.end():name.start - offset])]
        if left and right:
            canonical = max(left, key=lambda name: (name.end, name.end - name.start))
            alternate = min(right, key=lambda name: (name.start, name.start - name.end))
            yield canonical, alternate
    # A delimited Chinese organization name can be explicit even when NER
    # recognizes only part of it. Require both complete labels to end as names.
    for match in _CJK_DECLARATION.finditer(unit):
        canonical, alternate = match["canonical"], match["alias"]
        if canonical.endswith(_ORGANIZATION_SUFFIX) and alternate.endswith(_ORGANIZATION_SUFFIX):
            yield (
                Witness(
                    offset + match.start("canonical"), offset + match.end("canonical"), canonical,
                ),
                Witness(offset + match.start("alias"), offset + match.end("alias"), alternate),
            )
