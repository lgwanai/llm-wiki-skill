"""Render a small set of language-neutral fields from verified original passages."""

from __future__ import annotations

import re

try:
    from .query_language import cross_language_variants
except ImportError:
    from query_language import cross_language_variants

_COUNT_REQUEST = re.compile(r"(?:几|多少)([位个项台名条份种])?([\u4e00-\u9fff]{2,12})$")
_CODE_REQUEST = re.compile(r"返回(?:哪[个种]|什么)(?:错误|状态|结果)(?:码|代码)?$")
_SYMBOL = re.compile(r"\b[a-zA-Z][a-zA-Z0-9]*(?:_[a-zA-Z0-9]+)+\b")
_NUMERALS = {
    word: number
    for number, word in enumerate("zero one two three four five six seven eight nine ten".split())
}
_BOUND = (r"(?:\b(?:can|may)\s+(?:(?:be|have|support)\s+)?only\s+(?:be\s+)?"
          r"|\b(?:supports?|permits?|allows?)\s+only\s+|\b(?:at most|up to)\s+)")
_RESTRICTION = re.compile(r"\b(?:if|unless|except|provided|when|without)\b", re.I)


def zh_evidence_field(goal: str, quotation: str, *, compact: bool = False) -> str:
    """Localize a unique bound or a return symbol, leaving conditions in the quote."""
    goal = goal.rstrip("？?。 ")
    quotation = quotation.replace("\\_", "_")
    if count := _COUNT_REQUEST.search(goal):
        measure, label = count.groups()
        equivalents = cross_language_variants(label, None, include_keywords=False)
        if not equivalents or not re.fullmatch(r"[a-z]+(?: [a-z]+)*", equivalents[0], re.I):
            return ""
        noun = re.escape(equivalents[0])
        numbers = "|".join(_NUMERALS)
        hits = list(re.finditer(rf"{_BOUND}([0-9]+|{numbers})\s+{noun}s?\b",
                                quotation, flags=re.I))
        if len(hits) == 1:
            value = hits[0][1]
            number = value if value.isdigit() else _NUMERALS[value.casefold()]
            if compact:
                if (re.search(r"同时|同一时刻", goal)
                        and not _RESTRICTION.search(quotation)
                        and re.match(r"\s+(?:at a time|at once|simultaneously)\b",
                                     quotation[hits[0].end():], flags=re.I)):
                    return f"同一时刻最多允许 {number} {measure or '个'}{label}"
                return ""
            return f"在原文所述条件下，{label}上限为 {number}"
    if _CODE_REQUEST.search(goal):
        symbols = _SYMBOL.findall(goal)
        if len(symbols) == 1:
            symbol = symbols[0]
            calls = list(re.finditer(
                rf"\b{re.escape(symbol)}\b(?:\([^()\n]{{0,80}}\))?\s+"
                r"(?:to\s+|will\s+)?return(?:s)?\s+([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\b",
                quotation,
            ))
            codes = {call[1] for call in calls}
            if len(codes) == 1:
                code = next(iter(codes))
                if compact:
                    timed = re.match(r"^([\u4e00-\u9fff]{2,12}(?:到期时|超时后))\s*", goal)
                    if timed and all(re.search(
                        r"(?:^|[.!?]\s+)after\b[^.!?]{0,90}\b(?:milliseconds?|seconds?|minutes?|timeout)\b"
                        r"[^.!?]{0,140}$", quotation[: call.start()], flags=re.I,
                    ) and not _RESTRICTION.search(
                        re.split(r"[.!?]\s+", quotation[:call.start()])[-1],
                    ) for call in calls):
                        return f"{timed[1]}，`{symbol}()` 返回 `{code}`"
                    return ""
                return f"在原文所述情况下，{symbol} 返回 {code}"
    return ""
