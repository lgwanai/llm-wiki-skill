"""Structure-preserving evidence blocks over normalized, immutable source text."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

BLOCK_VERSION = 1
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?\s*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_RULE = re.compile(r"^\s*\|[\s:|\-]+\|\s*$")
_LIST = re.compile(r"^\s*(?:[-+*]|\d+[.)]|[①-⑳])\s+")
_FIGURE = re.compile(r"^\s*(?:!\[|<img\b)")
_HTML_TABLE = re.compile(r"^\s*<table\b", re.I)
_SENTENCE_END = re.compile(r"[。！？]+|[.!?][ \t]+|\r?\n")
_MAX_PARAGRAPH_CHARS = 1600


@dataclass(frozen=True)
class EvidenceBlock:
    """A reference to an original slice, with context kept in separate fields."""

    kind: str
    start: int
    end: int
    section: tuple[str, ...]
    context: str = ""

    def original(self, source: str) -> str:
        return source[self.start:self.end]


def parse_blocks(source: str, *, code: bool = False) -> list[EvidenceBlock]:
    """Preserve exact character ranges and keep table and code boundaries intact."""
    if not source.strip():
        return []
    if code:
        return [EvidenceBlock("code", 0, len(source), ())]

    lines = source.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    sections: list[tuple[int, str]] = []
    blocks: list[EvidenceBlock] = []

    def add(kind: str, first: int, stop: int, context: str = "") -> None:
        begin, end = offsets[first], offsets[stop]
        while end > begin and source[end - 1] in "\r\n":
            end -= 1
        trail = tuple(name for _, name in sections)
        if kind == "paragraph":
            while end - begin > _MAX_PARAGRAPH_CHARS:
                ceiling = begin + _MAX_PARAGRAPH_CHARS
                floor = begin + _MAX_PARAGRAPH_CHARS // 2
                local = source[floor:ceiling]
                stops = [match.end() for match in _SENTENCE_END.finditer(local)]
                if not stops:
                    stops = [match.end() for match in re.finditer(r"\s+", local)]
                boundary = floor + stops[-1] if stops else ceiling
                blocks.append(EvidenceBlock(kind, begin, boundary, trail, context))
                begin = boundary
        if end > begin:
            blocks.append(EvidenceBlock(kind, begin, end, trail, context))

    def special(line: str) -> bool:
        return bool(any(expr.match(line.rstrip("\r\n")) for expr in (
            _HEADING, _FENCE, _TABLE_ROW, _LIST, _FIGURE, _HTML_TABLE,
        )))

    i = 0
    while i < len(lines):
        current = lines[i].rstrip("\r\n")
        if not current.strip():
            i += 1
            continue
        if heading := _HEADING.match(current):
            level = len(heading[1])
            while sections and sections[-1][0] >= level:
                sections.pop()
            sections.append((level, heading[2].strip()))
            add("heading", i, i + 1)
            i += 1
        elif fence := _FENCE.match(current):
            stop = i + 1
            while stop < len(lines):
                marker = _FENCE.match(lines[stop].rstrip("\r\n"))
                stop += 1
                if marker and marker[1].startswith(fence[1]) and not marker[2].strip():
                    break
            add("code", i, stop)
            i = stop
        elif _HTML_TABLE.match(current):
            stop = i + 1
            while stop < len(lines) and "</table" not in lines[stop - 1].casefold():
                stop += 1
            add("table", i, stop)
            i = stop
        elif _TABLE_ROW.match(current):
            header = ""
            if i + 1 < len(lines) and _TABLE_RULE.match(lines[i + 1]):
                header = current.strip()
                add("table_header", i, i + 2)
                i += 2
            while i < len(lines) and _TABLE_ROW.match(lines[i]):
                add("table_row", i, i + 1, header)
                i += 1
        elif _FIGURE.match(current):
            add("figure", i, i + 1)
            i += 1
        else:
            is_list = bool(_LIST.match(current))
            stop = i + 1
            while stop < len(lines) and lines[stop].strip() and not special(lines[stop]):
                if is_list and not lines[stop].startswith(("  ", "\t")):
                    break
                stop += 1
            add("list_item" if is_list else "paragraph", i, stop)
            i = stop
    return blocks


def block_records(source: str, *, code: bool = False) -> list[dict]:
    """Serialize the same structural projection used during publication verification."""
    return [
        {**asdict(block), "section": list(block.section)}
        for block in parse_blocks(source, code=code)
    ]
