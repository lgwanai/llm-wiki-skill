"""Decode a bounded retrieval plan with variables shared by original witnesses."""

from __future__ import annotations

import re
from dataclasses import dataclass

if __package__:
    from .directed_index import key
else:
    from directed_index import key

_VARIABLE = re.compile(r"\$[1-5]")
_REFERENCE = re.compile(r"\$[0-9]+")
_CJK = re.compile(r"[\u3400-\u9fff]")
_FINAL = "answer"
PLAN_INSTRUCTIONS = """Decompose the question into the facts a researcher must look up.
Use a shared variable for each unknown that connects source documents. Give two to five
lines, with the first lookup anchored in a named subject from the question. Order lines
so each lookup can use a prior result. Each line has three fields:
anchor | search question containing that exact anchor or variable | output
Use $1, $2, etc. for the successive intermediate outputs. The last output must be answer.
Keep the original question's direction, filters, date or scope, and requested value.
Write the literal anchor or variable in the second field. Do not replace it with
an expression such as "that person", "these countries", or "该机构". Carry forward
other already bound variables when needed. Never guess a name, answer, or source.
When one lookup is sufficient or there is no named anchor, output SINGLE.

Example question: What country is the company that published The Blue Lantern based in?
The Blue Lantern | Which company published The Blue Lantern? | $1
$1 | What country is $1 based in? | answer

Example question: Which year was the architect of Old Cedar Hall born?
Old Cedar Hall | Who was the architect of Old Cedar Hall? | $1
$1 | In what year was $1 born? | answer
"""


@dataclass(frozen=True)
class Slot:
    """One relationship to establish before the dependent slot can execute."""

    anchor: str
    question: str
    output: str

    def bind(self, values: dict[str, str]) -> str:
        return _VARIABLE.sub(lambda match: values[match[0]], self.question)


def decode_plan(question: str, output: str) -> list[Slot]:
    """Reject invented anchors, forward references, and dead intermediate values."""
    fields = [line.strip().strip("•").strip() for line in output.strip().splitlines()]
    if not 2 <= len(fields) <= 5:
        return []
    normalized = key(question)
    seen = set()
    used = set()
    slots = []
    for offset, line in enumerate(fields, 1):
        parts = [field.strip() for field in line.split("|")]
        if len(parts) != 3:
            return []
        anchor, task, target = parts
        refs = set(_REFERENCE.findall(task))
        expected = _FINAL if offset == len(fields) else f"${offset}"
        if len(anchor) > 85 or not 8 <= len(task) <= 210 or target != expected or refs - seen:
            return []
        anchor_key = key(anchor)
        if _VARIABLE.fullmatch(anchor):
            if anchor not in refs:
                return []
        elif (len(anchor_key) < 2 or not _contains(anchor_key, normalized)
              or not _contains(anchor_key, key(task))):
            return []
        slots.append(Slot(anchor, task, target))
        used.update(refs)
        seen.add(target)
    if seen - used != {_FINAL}:
        return []
    return slots


def _contains(anchor: str, text: str) -> bool:
    return anchor in text if _CJK.search(anchor) else f" {anchor} " in f" {text} "
