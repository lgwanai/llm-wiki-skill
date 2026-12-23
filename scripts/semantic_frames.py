"""Compile span-backed roles and event dependencies from cached local parses.

These are proposals for finding source passages. A description is not an alias
and a resolved pronoun is never substituted into the text of a quotation.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import NamedTuple

if __package__:
    from . import directed_index, event_links
else:
    import directed_index
    import event_links

_SUBJ = {"nsubj", "nsubjpass", "nsubj:pass", "top"}
_NOM = {"NOUN", "PROPN"}
_PREFIX = {"compound", "compound:nn", "amod", "nummod", "name", "flat"}
_OWNER = {"poss", "nmod:assmod", "nmod:poss"}
_REL = {"who", "which", "that", "whom"}
_PEOPLE = {"he", "she", "his", "her", "他", "她"}
_THINGS = {"it", "its", "它", "该机构", "该公司"}
_PERSON = {"PERSON", "PER"}
_GUARD = re.compile(
    r"\b(?:unless|if|except|provided|only|before|after|until|may|might|could)\b|如果|若|除非|仅限|之前|之后|可能",
    re.I,
)
_BAD = re.compile(
    r"\b(?:neither|denied|false|alleged|rumored)\b|未能|否认|并未|不会|不是|不能|不曾", re.I
)
_MARKERS = {
    "before": ("precedes", True),
    "之前": ("precedes", True),
    "after": ("precedes", False),
    "之后": ("precedes", False),
    "because": ("causes", False),
    "因为": ("causes", False),
    "由于": ("causes", False),
    "if": ("requires", True),
    "如果": ("requires", True),
    "若": ("requires", True),
}
_FOLLOW = re.compile(
    r"^(Consequently|Therefore|As a result|Subsequently|Afterwards|"
    r"因此|由此|随后|此后)(?:\b|(?=[\u3400-\u9fff]))",
    re.I,
)


class Token(NamedTuple):
    offset: int
    length: int
    head: int
    dep: str
    pos: str
    lemma: str
    label: str
    iob: str
    begins: bool | None


class Span(NamedTuple):
    event: int
    start: int
    end: int
    text: str
    key: str
    label: str


class Frame(NamedTuple):
    kind: str
    left: Span
    predicate: Span
    right: Span
    relation: str
    pronoun: Span | None = None


@dataclass(frozen=True)
class Context:
    section: str
    subject: Span | None
    action: Span | None
    scope: str | None


class Unit:
    def __init__(self, eid: int, offset: int, text: str, section: str, tokens: str) -> None:
        self.eid, self.offset, self.text, self.section = eid, offset, text, section
        self.tokens = [Token(*row) for row in json.loads(tokens)]
        self.kids = defaultdict(list)
        for i, t in enumerate(self.tokens):
            if t.head != i:
                self.kids[t.head].append(i)

    def word(self, i: int) -> str:
        t = self.tokens[i]
        return self.text[t.offset : t.offset + t.length]

    def span(self, i: int, phrase: bool = False) -> Span:
        tokens = self.tokens
        root = tokens[i]
        start = end = i
        if phrase:
            while start > 0:
                prev = tokens[start - 1]
                if tokens[start].begins or not (
                    (prev.dep in _PREFIX and start <= prev.head <= end)
                    or (tokens[start].iob == "I" and prev.label == tokens[start].label)
                ):
                    break
                start -= 1
            while (
                end + 1 < len(tokens)
                and tokens[end + 1].iob == "I"
                and tokens[end + 1].label == root.label
            ):
                end += 1
        a = tokens[start].offset
        b = tokens[end].offset + tokens[end].length
        raw = self.text[a:b]
        return Span(
            self.eid,
            self.offset + a,
            self.offset + b,
            raw,
            directed_index.key(raw),
            root.label or root.pos,
        )

    def child(self, i: int, deps: set[str]) -> int | None:
        return next((j for j in self.kids[i] if self.tokens[j].dep in deps), None)

    def owner(self, i: int) -> int | None:
        poss = self.child(i, _OWNER)
        if poss is not None:
            return poss
        for j in self.kids[i]:
            if self.tokens[j].dep == "prep" and self.word(j).lower() == "of":
                return self.child(j, {"pobj"})
        return None

    def compile(self, previous: Context | None) -> tuple[list[Frame], Context | None]:
        ts = self.tokens
        if not ts or event_links._NEGATION.search(self.text) or _BAD.search(self.text):
            return [], None
        if previous and (previous.section != self.section or previous.scope):
            previous = None
        frames = []
        guard = self.text if _GUARD.search(self.text) else None
        roots = [i for i, t in enumerate(ts) if t.head == i]
        main = roots[0] if len(roots) == 1 else None
        topic = None
        action = None
        if main is not None:
            if ts[main].pos == "VERB":
                action = self.span(main)
            n = self.child(main, _SUBJ)
            if n is not None and ts[n].pos in _NOM:
                candidate = self.span(n, True)
                # Only carry a named grammatical subject past a boundary.
                # Reject a second possible antecedent even if it is an object.
                if (
                    (ts[n].pos == "PROPN" or ts[n].label in _PERSON | {"ORG", "GPE", "LOC"})
                    and not any(
                        (
                            t.iob == "B"
                            and t.label in _PERSON | {"ORG", "GPE", "LOC"}
                            or t.pos == "PROPN"
                        )
                        and not candidate.start <= self.offset + t.offset < candidate.end
                        for t in ts
                    )
                    and self.child(n, {"conj"}) is None
                ):
                    topic = candidate
        context = Context(self.section, topic, action, guard)

        def add(
            kind: str, left: Span, pred: Span, right: Span, relation: str, pro: Span | None = None
        ) -> None:
            if not left.key or not right.key or left.key == right.key or not relation:
                return
            if max(len(left.text), len(right.text)) > 150:
                return
            frames.append(Frame(kind, left, pred, right, relation, pro))

        def role(person: int, description: int) -> None:
            if ts[person].pos not in _NOM or ts[description].pos != "NOUN":
                return
            obj = self.span(person, True)
            desc = self.span(description, True)
            add("description", obj, self.span(description), desc, "described_as")
            owner = self.owner(description)
            if owner is not None and ts[owner].pos in _NOM:
                add(
                    "role",
                    obj,
                    self.span(description),
                    self.span(owner, True),
                    (ts[description].lemma or self.word(description)).casefold(),
                )

        if previous and previous.action and action and (cue := _FOLLOW.match(self.text)):
            if any(t.offset + t.length == cue.end(1) for t in ts):
                relation = (
                    "precedes"
                    if cue[1].lower() in {"subsequently", "afterwards", "随后", "此后"}
                    else "causes"
                )
                marker = Span(
                    self.eid,
                    self.offset,
                    self.offset + cue.end(1),
                    cue[1],
                    directed_index.key(cue[1]),
                    "MARK",
                )
                add("dependency", previous.action, marker, action, relation)
        for i, t in enumerate(ts):
            if t.pos == "NOUN" and t.dep in _SUBJ | {"dobj", "obj", "pobj"}:
                owner = self.owner(i)
                if owner is not None and ts[owner].pos in _NOM:
                    add(
                        "possessive",
                        self.span(i, True),
                        self.span(i),
                        self.span(owner, True),
                        (t.lemma or self.word(i)).casefold(),
                    )
            if t.dep == "appos":
                if t.pos == "NOUN":
                    role(t.head, i)
                else:
                    role(i, t.head)
            if t.dep == "cop" and (n := self.child(t.head, _SUBJ)) is not None:
                if self.owner(n) is not None:
                    role(t.head, n)
                else:
                    role(n, t.head)
            if t.dep in {"advcl", "nmod:prep"} and t.pos == "VERB" and ts[t.head].pos == "VERB":
                mark = self.child(i, {"mark", "case"})
                if mark is not None and (rule := _MARKERS.get(self.word(mark).casefold())):
                    relation, swap = rule
                    left, right = (t.head, i) if swap else (i, t.head)
                    add("dependency", self.span(left), self.span(mark), self.span(right), relation)
            if t.pos not in {"VERB", "AUX"}:
                continue
            subject = self.child(i, _SUBJ)
            shared = False
            if subject is None and t.dep == "conj":
                subject = self.child(t.head, _SUBJ)
                shared = True
            if subject is None:
                continue
            sub = self.span(subject, True)
            pro = None
            form = self.word(subject).casefold()
            if form in _REL and t.dep == "relcl":
                sub = self.span(t.head, True)
                shared = True
            elif form in _PEOPLE | _THINGS:
                if not previous or not previous.subject or i != main or guard:
                    continue
                prior = previous.subject
                if form in _PEOPLE and prior.label not in _PERSON:
                    continue
                if form in _THINGS and prior.label not in {"ORG", "GPE", "LOC", "PRODUCT", "FAC"}:
                    continue
                pro, sub = self.span(subject), prior
            elif ts[subject].pos not in _NOM:
                continue
            verb = (t.lemma or self.word(i)).casefold()
            passive = ts[subject].dep in {"nsubjpass", "nsubj:pass"}
            for child in self.kids[i]:
                target = child
                link = ts[child].dep
                prep = ""
                if link in {"prep", "agent"}:
                    prep = self.word(child).casefold()
                    target = self.child(child, {"pobj"})
                    if target is None:
                        continue
                elif link not in {"attr", "dobj", "obj", "iobj", "obl", "oprd", "range"}:
                    continue
                if ts[target].pos not in _NOM:
                    continue
                if link == "attr" and verb == "be" and pro is None:
                    if self.owner(subject) is not None:
                        role(target, subject)
                    else:
                        role(subject, target)
                obj = self.span(target, True)
                kind = "coreference" if pro else "inherited" if shared else "argument"
                if passive and prep in {"by", "由"}:
                    add("coreference" if pro else "passive", obj, self.span(i), sub, verb, pro)
                elif not passive or prep:
                    add(kind, sub, self.span(i), obj, (verb + " " + prep).strip(), pro)
        return list(dict.fromkeys(frames)), context
