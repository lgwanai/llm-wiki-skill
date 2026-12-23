"""Bounded, local evidence expansion for questions about several facts."""

from __future__ import annotations

import re
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass
from itertools import zip_longest
from typing import TypeVar

_Key = TypeVar("_Key", bound=Hashable)

_FIELDS = r"步骤|退出条件|进入条件|验收条件|通过标准|前置条件|责任人|维护人|所需材料|交付物"
_FIELD_LIST = re.compile(
    rf"(?P<subject>[\u4e00-\u9fffA-Za-z0-9_-]{{2,24}}?)的"
    rf"(?P<fields>(?:{_FIELDS})(?:(?:和|以及|及|、|与)(?:{_FIELDS}))+)(?:是什么|有哪些|有哪些要求)?[？?。\s]*$"
)
_ENGLISH_FIELDS = re.compile(
    r"(?:what (?:is|are)|show me) (?:the )?(?P<fields>[\w][\w ,/-]{1,78}?) "
    r"(?:for|of) (?:the )?(?P<subject>[\w][\w ./()'’/-]{1,82})[?!.]?\s*$",
    re.I,
)
_FIELD_NAME = re.compile(r"[\w][\w /-]{1,32}")
_PROCEDURE = re.compile(r"第[一二三四五六七八九十123456789]+[级步阶段]|(?:^|\n)\s*[1-9][.、)]")
_ADDITIONAL_QUESTION = re.compile(
    r"[?？；;]|什么|哪些|如何|怎么|是否|多少|分别|同时|以及|并且|为什么|哪[几个]|请(?:列|说明|解释)"
)
_CONNECTORS = re.compile(r"(?i)\b(?:and|of|the|in|at|for|to|a|an|by|on)\b")
_NAMES = re.compile(r"\b(?:[A-Z][a-z\w’'-]+(?:\s+(?:(?:of|the|and)\s+)?)){1,3}[A-Z][\w’'-]+\b")
_WORDS = re.compile(r"[a-z0-9][a-z0-9_-]{2,}", re.I)
_REFERENCE = re.compile(r"《([^》]{2,64})》|\[\[([^\]|#]{2,64})(?:[|#][^\]]*)?\]\]")


@dataclass(frozen=True)
class EvidenceGoal:
    subject: str
    field: str

    @property
    def query(self) -> str:
        return f"{self.subject} {self.field}"

    def witnessed(self, text: str) -> bool:
        """Require the field or, for steps, an actual sequence in the source."""
        if self.field == "步骤":
            return len(_PROCEDURE.findall(text)) >= 2
        label = re.escape(self.field)
        return bool(re.search(rf"(?:{label}[：:]|\|\s*{label}\s*\|)\s*\S", text, re.I))


def explicit_goals(
    question: str, *, require_entire_question: bool = False
) -> tuple[EvidenceGoal, ...]:
    """Split explicit coordinated fields while retaining their shared subject."""
    if require_entire_question and (match := _ENGLISH_FIELDS.fullmatch(question.strip())):
        subject = match["subject"].rstrip(".").strip()
        fields = tuple(dict.fromkeys(field.strip() for field in re.split(
            r",\s*(?:and\s+)?|\s+and\s+", match["fields"], flags=re.I,
        )))
        if 1 <= len(fields) <= 3 and all(_FIELD_NAME.fullmatch(label) for label in fields):
            return tuple(EvidenceGoal(subject, field) for field in fields)
        return ()
    match = _FIELD_LIST.search(question)
    if match is None or (
        require_entire_question and _ADDITIONAL_QUESTION.search(question[: match.start()])
    ):
        return ()
    return tuple(
        EvidenceGoal(match["subject"], field)
        for field in dict.fromkeys(re.findall(_FIELDS, match["fields"]))
    )


def referenced_titles(goal: EvidenceGoal, excerpts: Iterable[str], limit: int = 3) -> list[str]:
    """Follow a document named in a sentence about the subject."""
    titles: dict[str, None] = {}
    for excerpt in excerpts:
        for line in excerpt.splitlines():
            if goal.subject not in line:
                continue
            for match in _REFERENCE.finditer(line):
                title = (match[1] or match[2]).strip()
                if title and title not in goal.query:
                    titles[title] = None
                    if len(titles) == limit:
                        return list(titles)
    return list(titles)


def interleave(results: Iterable[list[_Key]], limit: int) -> list[_Key]:
    """Give each search a share of the unique results."""
    selected: dict[_Key, None] = {}
    for row in zip_longest(*results):
        for item in row:
            if item is not None:
                selected[item] = None
                if len(selected) >= limit:
                    return list(selected)
    return list(selected)


def bridge_terms(
    question: str,
    seeds: Iterable[tuple[str, str]],
    frequency: Callable[[str], int],
    *,
    limit: int = 4,
) -> list[str]:
    """Prefer specific new names from the title and question-related seed sentences."""
    question_words = set(_WORDS.findall(_CONNECTORS.sub(" ", question.casefold())))
    ranked: dict[str, tuple[int, int, int]] = {}
    for position, (title, text) in enumerate(seeds):
        sentences = sorted(
            re.split(r"[.!?]\s+|[。！？\n]+", text)[:40],
            key=lambda line: -len(question_words.intersection(_WORDS.findall(line.casefold()))),
        )
        for phrase in dict.fromkeys([title, *_NAMES.findall("\n".join(sentences[:2]))]):
            words = set(_WORDS.findall(_CONNECTORS.sub(" ", phrase.casefold())))
            if not words - question_words or len(phrase) > 90 or not 1 <= len(words) <= 6:
                continue
            count = frequency(phrase)
            if count >= 2:
                score = (position, count, -len(words))
                previous = ranked.get(phrase)
                if previous is None or score < previous:
                    ranked[phrase] = score
    return sorted(ranked, key=ranked.__getitem__)[:limit]
