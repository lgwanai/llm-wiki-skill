"""Extract directional assertions with source offsets from dependency parses."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from spacy.tokens import Doc, Span, Token

_SUBJECTS = {"nsubj", "nsubjpass", "nsubj:pass", "top"}
_OBJECTS = {"dobj", "obj", "iobj", "attr", "oprd", "obl", "pobj", "range"}
_CONDITION = re.compile(
    r"\b(?:if|unless|provided|except|only|before|after|until|since|when)\b"
    r"|如果|若|除非|仅限|例外|在.+?时|之后|之前|截至",
    re.I,
)
_NEGATIVE = re.compile(r"\b(?:not|never|neither|without)\b|不得|禁止|未曾|没有|不再", re.I)
_PRONOUN = {"he", "she", "it", "they", "him", "her", "this", "其", "他", "她", "它", "该"}
_RELATIVE = {"who", "whom", "which", "that"}
_COPULA = {"be", "是", "为"}
_EMPTY = {"be", "have", "do", "say", "include", "contain", "是", "有", "为", "包括"}
_VERBAL_FAMILIES = {
    "birth": {"bear", "born", "birth", "native", "出生", "诞生"},
    "death": {"die", "dead", "death", "去世", "逝世"},
    "place": {"locate", "situate", "base", "headquarter", "location", "位于", "坐落"},
    "creation": {"create", "found", "establish", "launch", "成立", "创办", "发布"},
    "work": {"write", "author", "compose", "produce", "direct", "design", "撰写", "创作", "执导"},
    "people": {"play", "act", "actor", "star", "cast", "perform", "扮演", "出演"},
    "education": {"attend", "graduate", "study", "educate", "毕业", "就读"},
    "employment": {
        "employ", "serve", "appoint", "chair", "lead", "founder", "任职", "担任", "负责",
    },
    "family": {"marry", "daughter", "son", "parent", "father", "mother", "wife", "husband",
               "brother", "sister", "spouse", "母亲", "父亲", "配偶"},
    "membership": {"member", "join", "part", "belong", "associate", "加入", "成员"},
    "publication": {"release", "publish", "premiere", "出版", "上映"},
    "requirement": {"require", "need", "accept", "allow", "approve", "验收", "批准", "要求"},
    "transfer": {"deliver", "transfer", "handoff", "maintain", "交付", "移交", "维护"},
}
_FAMILY = {word: label for label, words in _VERBAL_FAMILIES.items() for word in words}


@dataclass(frozen=True)
class Witness:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Assertion:
    subject: Witness
    predicate: Witness
    object: Witness
    clause: Witness
    key: str
    family: str
    direction: str
    conditions: tuple[Witness, ...]
    negated: bool
    subject_hint: str
    object_hint: str
    subject_type: str
    object_type: str


def relation_families(words: set[str]) -> set[str]:
    return {_FAMILY[word] for word in words if word in _FAMILY}


def _span(doc: Doc, first: int, last: int, offset: int) -> Witness:
    return Witness(offset + first, offset + last, doc.text[first:last])


def _token_span(token: Token, offset: int) -> Witness:
    return _span(token.doc, token.idx, token.idx + len(token.text), offset)


def _phrase(token: Token, chunks: dict[int, Span], offset: int) -> Witness:
    named = next((mention for mention in token.doc.ents if mention.start <= token.i < mention.end),
                 None)
    if named is not None and named.label_ not in {"DATE", "TIME"}:
        return _span(token.doc, named.start_char, named.end_char, offset)
    if (chunk := chunks.get(token.i)) is not None:
        left = chunk[0]
        if left.dep_ == "det" and len(chunk) > 1:
            left = chunk[1]
        return _span(token.doc, left.idx, chunk.end_char, offset)
    modifiers = [t for t in token.lefts if t.dep_ in {"compound", "nn", "amod", "nummod"}]
    left = min(modifiers, key=lambda item: item.i, default=token)
    return _span(token.doc, left.idx, token.idx + len(token.text), offset)


def _attachments(verb: Token) -> Iterator[tuple[Token, Token | None, Token | None]]:
    """Yield object, original link word, and any relational noun."""
    for child in verb.children:
        if child.dep_ in _OBJECTS:
            yield child, None, None
            if verb.lemma_.casefold() in _EMPTY:
                for prep in child.children:
                    if prep.dep_ in {"prep", "case"}:
                        for obj in prep.children:
                            if obj.dep_ in _OBJECTS:
                                yield obj, prep, child
        if child.dep_ in {"prep", "agent", "dative", "case"}:
            for obj in child.children:
                if obj.dep_ in _OBJECTS:
                    yield obj, child, None
                    if obj.lower_ in {"city", "town", "county", "state", "province", "region"}:
                        for of in obj.children:
                            if of.dep_ == "prep" and of.lower_ == "of":
                                for name in of.children:
                                    if name.dep_ in _OBJECTS:
                                        yield name, child, None


def _owner(role: Token) -> Token | None:
    if role.pos_ != "NOUN":
        return None
    owner = next((
        owner for prep in role.children if prep.dep_ == "prep" and prep.lower_ == "of"
        for owner in prep.children if owner.dep_ in _OBJECTS
    ), None)
    if owner is not None:
        return owner
    return next((
        child for child in role.children
        if child.dep_ in {"poss", "nmod:poss"} and child.pos_ in {"NOUN", "PROPN"}
    ), None)


def _exact_clause(verb: Token, offset: int) -> tuple[Witness, tuple[Witness, ...], bool]:
    sentence = verb.sent
    clause = _span(verb.doc, sentence.start_char, sentence.end_char, offset)
    conditions = []
    for token in sentence:
        if token.dep_ not in {"advcl", "prep", "obl", "mark"}:
            continue
        left, right = token.left_edge, token.right_edge
        value = _span(verb.doc, left.idx, right.idx + len(right.text), offset)
        if _CONDITION.search(value.text) and value != clause:
            conditions.append(value)
    if _CONDITION.search(clause.text) and not conditions:
        conditions.append(clause)
    negated = bool(_NEGATIVE.search(clause.text) or any(t.dep_ == "neg" for t in verb.children))
    return clause, tuple(dict.fromkeys(conditions)), negated


def _appositions(doc: Doc, chunks: dict[int, Span], offset: int) -> Iterator[Assertion]:
    """Keep a named subject's explicit role and complement, even without a verb."""
    for role in doc:
        subject = role.head
        if role.dep_ != "appos" or role.pos_ != "NOUN" or subject.pos_ not in {"NOUN", "PROPN"}:
            continue
        for target, prep, _ in _attachments(role):
            if prep is None or prep.lower_ not in {"at", "of", "in", "for", "from"}:
                continue
            if target.pos_ not in {"NOUN", "PROPN"}:
                continue
            first = _phrase(subject, chunks, offset)
            second = _phrase(target, chunks, offset)
            if first == second or max(len(first.text), len(second.text)) > 180:
                continue
            lemma = (role.lemma_ or role.text).casefold()
            clause, conditions, negated = _exact_clause(role, offset)
            family = _FAMILY.get(lemma, "")
            if (
                not family and target.ent_type_ in {"GPE", "LOC", "FAC"}
                and prep.lower_ in {"at", "in"}
            ):
                family = "place"
            yield Assertion(
                first, _token_span(role, offset), second, clause, f"{lemma} {prep.lower_}", family,
                "apposition_subject_to_complement", conditions, negated,
                first.text, second.text, subject.ent_type_, target.ent_type_,
            )


def extract(doc: Doc, offset: int, title: str) -> list[Assertion]:
    """Keep the wording and the grammatical direction independently."""
    chunks = {chunk.root.i: chunk for chunk in doc.noun_chunks} if doc.lang_ == "en" else {}
    output = []
    for verb in doc:
        if verb.pos_ not in {"VERB", "AUX"} or verb.dep_ in {"aux", "auxpass", "aux:pass"}:
            continue
        subjects = [child for child in verb.children if child.dep_ in _SUBJECTS]
        if not subjects and verb.dep_ in {"conj", "relcl"}:
            subjects = [child for child in verb.head.children if child.dep_ in _SUBJECTS]
        if not subjects:
            continue
        for target, prep, role in _attachments(verb):
            if target.pos_ in {"VERB", "AUX", "PUNCT", "SPACE"}:
                continue
            for subject in subjects:
                passive = subject.dep_ in {"nsubjpass", "nsubj:pass"}
                if verb.dep_ == "relcl" and subject.lower_ in _RELATIVE:
                    subject = verb.head
                agent = prep is not None and prep.lower_ in {"by", "由", "被"}
                owner = _owner(subject)
                root = role if role is not None else verb
                if passive and agent:
                    first, second = target, subject
                    direction = "passive_agent_to_patient"
                else:
                    first, second = subject, target
                    direction = "subject_to_object"
                    if owner is not None and (verb.lemma_ or verb.text).casefold() in _EMPTY:
                        first, root = owner, subject
                        direction = "role_owner_to_value"
                left = _phrase(first, chunks, offset)
                right = _phrase(second, chunks, offset)
                if left == right or len(left.text) > 180 or len(right.text) > 180:
                    continue
                lemma = (root.lemma_ or root.text).casefold()
                marker = prep.lower_ if prep is not None and not agent else ""
                predicate = _token_span(root, offset)
                if lemma in _EMPTY and not marker:
                    if lemma not in _COPULA or target.dep_ != "attr" or target.pos_ != "NOUN":
                        continue
                    if root.idx < target.idx:
                        predicate = _span(doc, root.idx, target.idx + len(target.text), offset)
                    lemma = f"{lemma} {target.lemma_.casefold()}"
                    direction = "subject_to_type"
                key = " ".join(word for word in (lemma, marker) if word)
                family = _FAMILY.get(lemma, "")
                if not family and marker in {"in", "at", "within", "在", "于"}:
                    family = "place" if second.ent_type_ not in {"DATE", "TIME"} else "time"
                clause, conditions, negated = _exact_clause(verb, offset)
                if not (clause.start <= left.start <= left.end <= clause.end
                        and clause.start <= right.start <= right.end <= clause.end):
                    continue
                output.append(Assertion(
                    left, predicate, right, clause, key, family, direction,
                    conditions, negated,
                    title if left.text.casefold() in _PRONOUN else left.text,
                    title if right.text.casefold() in _PRONOUN else right.text,
                    first.ent_type_, second.ent_type_,
                ))
    return list(dict.fromkeys([*output, *_appositions(doc, chunks, offset)]))
