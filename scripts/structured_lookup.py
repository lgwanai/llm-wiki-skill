"""Extract bounded, source-local answers from explicit worksheet and record structure."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

try:
    from .query_display import plain_text
except ImportError:
    from query_display import plain_text


_HEADING = re.compile(r"^(#{2,6})\s+(.+?)\s*$")
_RECORD = re.compile(r"(?<![a-zA-Z0-9])([A-Z][A-Z0-9]{1,12})-([0-9]{1,3})(?![a-zA-Z0-9])")
_ENUMERATION = re.compile(r"([两二三四五六七八2-8])\s*(?:版|份|套|种|张|个)\s*([^\s]{2,18})$")
_COMPARISON = re.compile(r"区别|差异|对比|比较|\b(?:compare|versus|difference)\b", re.I)
_SUBMISSION = re.compile(r"交付物|产出物|提交什么|\bdeliverables?\b", re.I)
_EVIDENCE = re.compile(r"证据|证明材料|\b(?:evidence|supporting documents)\b", re.I)
_EVIDENCE_FIELD = re.compile(
    r"交什么|提交材料|所需材料|证明材料|证据(?:要求|材料)?|what to submit|required evidence"
    r"|supporting documents", re.I,
)
_NAME_FIELD = re.compile(r"(?:建议|显示|正式)?(?:名称|称谓|标题)|(?:display )?(?:label|name)", re.I)
_EMPTY = re.compile(r"(?:nan|unnamed:\s*\d+)?", re.I)
_RULE = re.compile(r"[\s|:-]+")
WORKBOOK_SUFFIXES = frozenset({".xls", ".xlsx", ".xlsm", ".ods"})


@dataclass(frozen=True)
class Excerpt:
    section: str
    text: str
    line: int
    original: str


def _cells(line: str) -> list[str]:
    line = line.strip()
    return ([plain_text(value) for value in re.split(r"(?<!\\)\|", line[1:-1])]
            if line.startswith("|") and line.endswith("|") and not _RULE.fullmatch(line) else [])


def _key(text: str) -> str:
    return "".join(character for character in text.casefold() if character.isalnum())


def _short_title_match(term: str, title: str) -> bool:
    key = _key(term)
    return len(key) >= 2 and bool(re.search(r".{0,2}".join(map(re.escape, key)), _key(title)))


def _headers(lines: list[str]) -> list[tuple[int, int, str, str]]:
    stack: list[tuple[int, str]] = []
    headings = []
    for index, line in enumerate(lines):
        if match := _HEADING.fullmatch(line):
            depth = len(match[1])
            while stack and stack[-1][0] >= depth:
                stack.pop()
            title = plain_text(match[2])
            headings.append((index, depth, title, " / ".join(name for _, name in stack)))
            stack.append((depth, title))
    return headings


def _record_names(lines: list[str], start: int, end: int, title: str) -> list[Excerpt]:
    for index in range(start + 1, end):
        cells = _cells(lines[index])
        if len(cells) < 2 or not _NAME_FIELD.fullmatch(cells[1]):
            continue
        header = cells
        records = []
        identities = []
        for row in range(index + 1, end):
            if _RULE.fullmatch(lines[row]):
                continue
            cells = _cells(lines[row])
            if (len(cells) < 2 or not (identity := _RECORD.fullmatch(cells[0]))
                    or _EMPTY.fullmatch(cells[1]) or len(cells[1]) > 45):
                break
            identities.append((identity[1], int(identity[2])))
            text = f"{cells[0]}：{cells[1]}"
            # A label is not a definition. Keep a complete descriptive field
            # with its own header and row identity, never a neighbour's cells.
            if len(header) == len(cells):
                details = [
                    (column, value)
                    for column, value in zip(header[2:], cells[2:])
                    if not _EMPTY.fullmatch(column) and header.count(column) == 1
                    and not _EMPTY.fullmatch(value) and 2 <= len(value) <= 180
                    and not re.fullmatch(r"备注|序号|标识|notes?|id", column, re.I)
                ]
                if details:
                    label, value = max(details, key=lambda pair: (
                        bool(re.search(r"定义|说明|要求|标准|条件|描述|definition|criteria|description",
                                       pair[0], re.I)), len(pair[1]) >= 8,
                    ))
                    text += f"｜{label}：{value}"
            records.append(Excerpt(title, text, row, lines[row]))
        if 2 <= len(records) <= 8 and identities == [
            (identities[0][0], number) for number in range(1, len(records) + 1)
        ]:
            return records
    return []


def _sheet_rows(lines: list[str], start: int, end: int, title: str) -> list[Excerpt]:
    """Find the first coherent table after metadata, respecting column positions."""
    for index in range(start + 1, end):
        header = _cells(lines[index])
        keys = [i for i, h in enumerate(header) if not _EMPTY.fullmatch(h)]
        if len(keys) < 2 or len({header[i] for i in keys}) != len(keys):
            continue
        if any(len(header[i]) > 36 for i in keys):
            continue
        result = []
        for row in range(index + 1, end):
            if _RULE.fullmatch(lines[row]):
                continue
            cells = _cells(lines[row])
            if len(cells) != len(header) or cells == header:
                break
            fields = [
                f"{header[i]}：{cells[i]}" for i in keys if not _EMPTY.fullmatch(cells[i])
            ]
            if len(fields) < 2 or _EMPTY.fullmatch(cells[keys[0]]):
                continue
            text = "｜".join(fields)
            if len(text) <= 300:
                result.append(Excerpt(title, text, row, lines[row]))
        # Do not reinterpret unrecognised data rows as another header.
        return result
    return []


def _workbook_overview(goals: list[str], lines: list[str]) -> list[Excerpt]:
    sheets = [(row, title) for row, depth, title, _ in _headers(lines) if depth == 2]
    result = []
    covered = set()
    for goal in goals:
        count = _ENUMERATION.fullmatch(goal.strip())
        if count:
            digit = count[1].replace("两", "二")
            expected = int(digit) if digit.isascii() else "零一二三四五六七八".index(digit)
            matched = [i for i, (_, title) in enumerate(sheets)
                       if _short_title_match(count[2], title)]
        else:
            expected = 1
            matched = [i for i, (_, title) in enumerate(sheets) if _key(title) in _key(goal)]
        if len(matched) != expected or covered.intersection(matched):
            return []
        covered.update(matched)
        tables = {}
        if count:
            for sheet in matched:
                start, title = sheets[sheet]
                end = sheets[sheet + 1][0] if sheet + 1 < len(sheets) else len(lines)
                tables[sheet] = _sheet_rows(lines, start, end, title)
        for sheet in matched:
            start, title = sheets[sheet]
            end = sheets[sheet + 1][0] if sheet + 1 < len(sheets) else len(lines)
            if not count:
                # A named matrix can answer with its declared record names.
                # Other sheets require a normal evidence selection or synthesis.
                if not (rows := _record_names(lines, start, end, title)):
                    return []
                result.extend(rows)
                continue
            result.append(Excerpt(title, title, start, lines[start]))
            # Spreadsheet exports place leading metadata in single-cell rows.
            # Preserve that metadata separately from version-specific rows.
            for row in range(start + 3, min(end, start + 8)):
                values = [cell for cell in _cells(lines[row]) if not _EMPTY.fullmatch(cell)]
                if len(values) != 1 or len(values[0]) > 180:
                    break
                result.append(Excerpt(title, values[0], row, lines[row]))
            # Prefer distinguishing rows to boilerplate repeated across sheets.
            # A sample is an example, never a claim that the list is exhaustive.
            if len(tables[sheet]) >= 2:
                other = {row.text for i, rows in tables.items() if i != sheet for row in rows}
                rows = sorted(tables[sheet], key=lambda row: row.text in other)
                for row in sorted(rows[:2], key=lambda row: row.line):
                    result.append(Excerpt(title, "示例行 · " + row.text, row.line, row.original))
    return result


def request_kind(question: str, goals: list[str]) -> str:
    """Recognize structural lookups whose requested parts can be checked locally."""
    if 1 < len(goals) <= 3 and any(_ENUMERATION.fullmatch(goal.strip()) for goal in goals):
        return "worksheet_overview"
    ids = {match[0] for match in _RECORD.finditer(question)}
    clauses = [part.strip() for part in re.split(r"[?？;；]", question) if part.strip()]
    if (2 <= len(ids) <= 4 and _COMPARISON.search(question)
            and _SUBMISSION.search(question) and _EVIDENCE.search(question)
            and len(clauses) <= 2
            and all(_SUBMISSION.search(part) or _EVIDENCE.search(part) for part in clauses)):
        return "record_submission_comparison"
    return ""


def structured_excerpts(
    kind: str, question: str, goals: list[str], source_name: str, body: str,
) -> list[Excerpt]:
    lines = body.splitlines()
    if kind == "worksheet_overview":
        if Path(source_name).suffix.casefold() in WORKBOOK_SUFFIXES:
            return _workbook_overview(goals, lines)
        return []
    if kind != "record_submission_comparison":
        return []
    wanted = list(dict.fromkeys(match[0] for match in _RECORD.finditer(question)))
    records: dict[str, tuple[str, str, Excerpt]] = {}
    headings = _headers(lines)
    for index, (start, depth, title, parent) in enumerate(headings):
        ids = {match[0] for match in _RECORD.finditer(title)}
        if len(ids) != 1 or not ids.intersection(wanted) or not parent:
            continue
        identity = next(iter(ids))
        end = headings[index + 1][0] if index + 1 < len(headings) else len(lines)
        fields = []
        for cursor in range(start + 1, end):
            cells = _cells(lines[cursor])
            if (len(cells) == 2 and _EVIDENCE_FIELD.fullmatch(cells[0])
                    and 0 < len(cells[1]) <= 480):
                fields.append((cells[0], Excerpt(title, cells[1], cursor, lines[cursor])))
        if not fields:
            continue
        if len(fields) != 1 or identity in records:
            return []
        label, quote = fields[0]
        records[identity] = f"{depth}:{parent}", label.casefold(), quote
    if set(wanted) != records.keys() or len({row[:2] for row in records.values()}) != 1:
        return []
    return [records[identity][2] for identity in wanted]


def missing_declarations(
    source_name: str, body: str, goals: list[str], answer: str,
) -> list[Excerpt]:
    """Preserve verified record identities and preambles lost during synthesis.

    Only declarations already bound by the original structured lookup are
    eligible. Resolve them again by source row, not by searching for values.
    """
    if Path(source_name).suffix.casefold() not in WORKBOOK_SUFFIXES:
        return []
    lines = body.splitlines()
    excerpts = _workbook_overview(goals, lines)
    titles = {row.line for row in excerpts if row.text == row.section}
    normalized = _key(answer)
    result = []
    for row in excerpts:
        cells = _cells(row.original)
        # A keyed record must keep its ID and human-readable name together.
        # It was already uniquely resolved by _record_names. Preserve its
        # checked excerpt whenever either field was lost in the prose.
        if (len(cells) >= 2 and _RECORD.fullmatch(cells[0])
                and row.text.startswith(f"{cells[0]}：{cells[1]}")):
            if not any(all(_key(cell) in _key(line) for cell in cells[:2])
                       for line in answer.splitlines()):
                result.append(row)
            continue
        values = [v for v in cells if not _EMPTY.fullmatch(v)]
        if (any(start < row.line < start + 8 for start in titles)
                and values == [row.text] and _key(row.text) and _key(row.text) not in normalized):
            result.append(row)
    return result
