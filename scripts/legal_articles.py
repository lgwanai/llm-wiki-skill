"""Recognize Chinese article boundaries and normalize article references."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator

_DIGITS = dict(zip("零一二三四五六七八九", range(10)))
_DIGITS.update({"〇": 0, "两": 2})
_UNITS = {"十": 10, "百": 100, "千": 1000}
_NUMBER = r"(?:[0-9０-９]{1,5}|[零〇一二两三四五六七八九十百千]{1,12})"
_LABEL = rf"第[ \t\u3000]*(?P<number>{_NUMBER})[ \t\u3000]*条"
_ARTICLE_START = re.compile(
    rf"^[^\S\n]*?(?:#{{1,6}}[ \t]+)?(?:\*\*|__)?(?P<label>{_LABEL})"
    r"(?=$|[^\S\n]|[:：.．、*]|__(?!_)|(?!(?:规定|所|是|的|中|至|及|和|与))[\u3400-\u9fff])",
    re.MULTILINE,
)
_HIERARCHY = re.compile(
    rf"^[^\S\n]*?(?:#{{1,6}}[ \t]+)?(?:\*\*|__)?"
    rf"(?:第[ \t\u3000]*{_NUMBER}[ \t\u3000]*(?:分编|[编章节])|附[ \t\u3000]*则)"
    r"(?=$|[^\S\n]|[:：*]|__|(?!(?:规定|所|是|的|中|至|及|和|与))[\u3400-\u9fff])[^\n]*$",
    re.MULTILINE,
)
_LIST_REFERENCE = re.compile(
    rf"第\s*(?P<numbers>{_NUMBER}(?:\s*条?\s*[、,，及和与]\s*第?\s*{_NUMBER})*)\s*条"
)
_STATUTE_TITLE = re.compile(
    r"\A\s*#[ \t]+(?P<title>[^\r\n]+(?:法典|法|条例|规定|办法|规则|规章|细则))[ \t]*\r?$",
    re.MULTILINE,
)
_STATUTE_DIVISION = re.compile(
    rf"^#{{2,6}}[ \t]+(?P<title>(?:第[ \t\u3000]*{_NUMBER}[ \t\u3000]*"
    r"(?P<kind>分编|编|章)|(?P<appendix>附[ \t\u3000]*则))[^\r\n]*)",
    re.MULTILINE,
)
_DIVISION_RANK = {"编": 1, "分编": 2, "章": 3, "附则": 1}


def statute_outline(content: str) -> tuple[list[tuple[str, int, int | None]], int] | None:
    """Recognize full, structured statutes and return title, start, and parent per page."""
    title = _STATUTE_TITLE.match(content)
    if not title:
        return None
    spans = list(article_spans(content))
    if len(spans) < 2 or any(span[0] != i for i, span in enumerate(spans, 1)):
        return None
    divisions = list(_STATUTE_DIVISION.finditer(content))
    if not divisions or divisions[0].start() > spans[0][2]:
        return None
    declared_total = re.search(rf"共[ \t]*({_NUMBER})[ \t]*条", content[: divisions[0].start()])
    if declared_total and _article_number(declared_total[1]) != len(spans):
        return None
    outline: list[tuple[str, int, int | None]] = [(title["title"], 0, None)]
    parents = [(0, 0)]
    for match in divisions:
        rank = _DIVISION_RANK[match["kind"] or "附则"]
        while parents[-1][0] >= rank:
            parents.pop()
        outline.append((match["title"].strip(), match.start(), parents[-1][1]))
        parents.append((rank, len(outline) - 1))
    return outline, len(spans)


def _article_number(value: str) -> int:
    value = unicodedata.normalize("NFKC", value)
    if value.isdecimal():
        return int(value)
    if all(digit in _DIGITS for digit in value):
        return int("".join(str(_DIGITS[digit]) for digit in value))
    total = 0
    digit = None
    for character in value:
        if character in _UNITS:
            total += (1 if digit is None else digit) * _UNITS[character]
            digit = None
        else:
            digit = _DIGITS[character]
    return total + (digit or 0)


def requested_articles(query: str) -> tuple[int, ...]:
    """Return article numbers in the order they appear in the question."""
    return tuple(
        dict.fromkeys(
            number
            for match in _LIST_REFERENCE.finditer(query)
            for value in re.findall(_NUMBER, match["numbers"])
            if (number := _article_number(value)) > 0
        )
    )


def article_spans(content: str) -> Iterator[tuple[int, str, int, int]]:
    """Yield a source span for each line-leading article, including continuations."""
    boundaries = [(match.start(), None) for match in _HIERARCHY.finditer(content)]
    boundaries.extend((match.start(), match) for match in _ARTICLE_START.finditer(content))
    boundaries.sort(key=lambda item: item[0])
    for index, (start, match) in enumerate(boundaries):
        if match is not None and (number := _article_number(match["number"])) > 0:
            end = boundaries[index + 1][0] if index + 1 < len(boundaries) else len(content)
            yield number, match["label"], start, end
