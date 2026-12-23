"""Compose original witnesses by binding names through ordered proof slots."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache

if __package__:
    from .directed_index import key
    from .proof_lookup import Proof, ProofLookup, contains
    from .proof_planner import Slot
else:
    from directed_index import key
    from proof_lookup import Proof, ProofLookup, contains
    from proof_planner import Slot


@dataclass(frozen=True)
class Step:
    slot: Slot
    anchor: str
    proof: Proof
    bound: str


@dataclass(frozen=True)
class Path:
    steps: tuple[Step, ...]
    grade: float

    def bindings(self) -> dict[str, str]:
        return {step.slot.output: step.bound for step in self.steps if step.bound}


def compose(
    lookup: ProofLookup, slots: list[Slot], *, width: int = 9, per_slot: int = 10,
) -> list[Path]:
    """Retain complete bindings and a separate frontier for unproved slots."""
    if not slots or width < 1:
        return []
    search = lru_cache(maxsize=160)(lookup.find)
    prior = [Path((), 0.0)]
    unresolved: list[Path] = []
    for slot in slots:
        paths = []
        last = slot.output == "answer"
        for path in prior:
            previously_found = len(paths)
            values = path.bindings()
            anchor = values.get(slot.anchor, slot.anchor)
            question = slot.bind(values)
            witnesses = search(anchor, question, per_slot)
            for witness in witnesses:
                if last:
                    step = Step(slot, anchor, witness, "")
                    paths.append(Path((*path.steps, step), path.grade + witness.grade))
                    continue
                for value in witness.options:
                    # Keep complete source evidence and entity bindings even when
                    # multiple sources share a name or the final value is unknown.
                    score = path.grade + witness.grade + 0.17 * value.typed
                    step = Step(slot, anchor, witness, value.value)
                    paths.append(Path((*path.steps, step), score))
            if path.steps and len(paths) == previously_found:
                unresolved.append(path)
        if not paths:
            prior = []
            break
        found = defaultdict(int)
        selected = []
        for path in sorted(paths, key=lambda item: (
            -item.grade, tuple(step.proof.source["locator"] for step in item.steps),
        )):
            step = path.steps[-1]
            marker = key(step.bound) if not last else step.proof.source["locator"]
            if found[marker] >= (2 if not last else 1):
                continue
            found[marker] += 1
            selected.append(path)
            if len(selected) == width:
                break
        prior = selected
    # A complete alternative must not erase a better-supported partial proof.
    # Leave its last bound value available for a later attempt at the missing slot.
    unresolved.sort(key=lambda item: (-len(item.steps), -item.grade))
    return [*prior, *unresolved[:width]]


def close_from_value(
    lookup: ProofLookup, slots: list[Slot], value: str, *, width: int = 6,
) -> list[Path]:
    """Test a witnessed value backwards until its path reaches the literal question anchor."""
    if (
        not 2 <= len(slots) <= 5 or width < 1 or len(value) > 76
        or not re.search(r"[^\W\d_]", value)
        or any(next_slot.anchor != current.output
               or set(re.findall(r"\$\d+", next_slot.question)) != {current.output}
               for current, next_slot in zip(slots, slots[1:]))
    ):
        return []
    search = lru_cache(maxsize=128)(lookup.find)
    active = [(value, Path((), 0.0))]
    for position, slot in reversed(list(enumerate(slots))):
        found = {}
        for bound, path in active:
            question = slot.question.replace(slot.anchor, "the entity")
            for proof in search(bound, f"{question} {bound}", 8):
                if proof.constrained:
                    continue
                for bind in proof.options:
                    anchor = bind.value
                    if position == 0 and key(anchor) != key(slot.anchor):
                        continue
                    if position and contains(key(anchor), key(bound)):
                        continue
                    step = Step(slot, anchor, proof, bound)
                    grade = path.grade + proof.grade + 0.15 * bind.typed
                    candidate = Path((step, *path.steps), grade)
                    marker = key(anchor), proof.source["locator"]
                    previous = found.get(marker)
                    if previous is None or candidate.grade > previous[1].grade:
                        found[marker] = anchor, candidate
        if not found:
            return []
        active = sorted(found.values(), key=lambda item: (-item[1].grade, item[0]))[:width]
    return [path for _, path in active]
