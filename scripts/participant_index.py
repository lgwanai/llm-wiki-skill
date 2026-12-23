"""Compile bidirectional role lookups and original participant mentions.

The same normalized spelling can be a clue in two documents. It is never
an assertion that the documents describe the same person or occurrence.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from functools import lru_cache
from typing import NamedTuple

if __package__:
    from . import event_facts, event_links, event_routes, semantic_frames
else:
    import event_facts
    import event_links
    import event_routes
    import semantic_frames

_SCHEMA = """
CREATE TABLE participant(
 page INTEGER REFERENCES locators(id), term TEXT, event INTEGER REFERENCES events(id),
 start INTEGER, end INTEGER, surface TEXT, role TEXT, frame INTEGER REFERENCES semantic_frame(id),
 strength REAL, PRIMARY KEY(page,term)
) WITHOUT ROWID;
CREATE INDEX participant_reverse ON participant(term,page);
CREATE TABLE relation_slot(
 frame INTEGER PRIMARY KEY REFERENCES semantic_frame(id), relation TEXT,
 actor TEXT, target TEXT, reversed INTEGER
);
CREATE INDEX actor_slot ON relation_slot(actor,relation);
CREATE INDEX target_slot ON relation_slot(target,relation);
CREATE TABLE branch_terms(page INTEGER PRIMARY KEY REFERENCES locators(id), terms TEXT);
CREATE TABLE branch_df(term TEXT PRIMARY KEY, n INTEGER) WITHOUT ROWID;
"""

# Direction is normalized only for explicit inverses. Never put the two
# participants of a symmetric or ambiguous event into arbitrary roles.
_EQUIVALENT = (
    ("create", "create creates creating created creator creation 创造 创建 创建者"),
    ("found", "founded founding founder establish established establishment 创立 创办 成立 创始人"),
    ("write", "write writes written wrote writing author authored 撰写 作者 编写"),
    ("design", "design designs designed designing designer 设计 设计者"),
    ("invent", "invent inventor invention invented 发明 发明者"),
    ("direct", "direct directs directed directing director 执导 导演"),
    ("own", "own owns owned owner ownership 拥有 持有 所有者"),
    ("manage", "manage managed managing management manager 管理 管理者"),
    ("lead", "lead leads led leading leader leadership 领导 负责人"),
    ("approve", "approve approves approved approval 审批 批准 核准"),
    ("require", "require requires required requirement prerequisite 前提 需要 要求"),
    ("employ", "employ employs employed employer hire hired 雇用 雇主 招聘"),
    ("acquire", "acquire acquired acquisition purchase purchased buy bought 收购 购买"),
    ("cause", "cause caused causes causing 导致 引起"),
    ("precede", "precede precedes preceded predecessor 前任 早于"),
    ("locate", "location located situated locate 位于 所在地 坐落"),
    ("birth", "birth born 出生 诞生"),
    ("die", "die died death 去世 逝世"),
)
_EQUIVALENT_KEYS = {k for k, _ in _EQUIVALENT}
_WORDS = {v: key for key, group in _EQUIVALENT for v in group.split()}
_INVERSE = {
    "owned by": "own",
    "belong to": "own",
    "属于": "own",
    "work for": "employ",
    "employed by": "employ",
    "任职于": "employ",
    "follow": "precede",
    "succeed": "precede",
    "successor": "precede",
    "继任": "precede",
    "result from": "cause",
    "源于": "cause",
}
_TOKEN = re.compile(r"[\u3400-\u9fff]{2,}|[^\W\d_]+", re.UNICODE)


def normalize(relation: str) -> tuple[str, bool]:
    value = " ".join(relation.casefold().split())
    if value in _INVERSE:
        return _INVERSE[value], True
    return _WORDS.get(value, value), False


@lru_cache(maxsize=16384)
def cues(text: str) -> frozenset[str]:
    terms = set(event_routes._features(text, ""))
    for w in event_facts.words(text):
        if w in _WORDS:
            terms.add("@" + _WORDS[w])
        elif w in _INVERSE:
            terms.add("@" + _INVERSE[w])
    if " " in text or not text.isascii():
        value = " " + text.casefold() + " "
        for phrase, rel in _INVERSE.items():
            if " " in phrase and " " + phrase + " " in value:
                terms.add("@" + rel)
        if not text.isascii():
            for phrase, rel in _WORDS.items():
                if not phrase.isascii() and phrase in text:
                    terms.add("@" + rel)
    return frozenset(terms)


class Mention(NamedTuple):
    event: int
    start: int
    end: int
    surface: str
    role: str
    frame: int | None
    weight: float


def project(db: sqlite3.Connection, vocabulary: dict[str, list[str]]) -> dict[str, int]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='semantic_frame'").fetchone():
        return {}
    for sql in _SCHEMA.split(";"):
        if sql.strip():
            db.execute(sql)
    by_page = defaultdict(dict)
    terms = defaultdict(set)
    freq = Counter()
    slots = []
    titles = {i: cues(t) for i, t in db.execute("SELECT id,title FROM locators")}

    def put(page: int, key: str, mention: Mention) -> None:
        if not key or key.isdecimal() or len(key) < 2 or key in event_facts._STOP:
            return
        old = by_page[page].get(key)
        if not old:
            freq[key] += 1
        if not old or old.weight < mention.weight:
            by_page[page][key] = mention

    for fid, eid, pid, rel, kind, raw, guard in db.execute("""
        SELECT f.id,f.event,e.locator_id,f.relation,f.kind,f.proof,f.guard
        FROM semantic_frame f JOIN events e ON e.id=f.event ORDER BY f.id
    """):
        proof = json.loads(raw)
        a, b = proof["subject"], proof["object"]
        canonical, reverse = normalize(rel)
        if reverse:
            a, b = b, a
        slots.append((fid, canonical, a["key"], b["key"], int(reverse)))
        if guard:
            continue
        terms[pid].update(cues(canonical))
        if canonical in _EQUIVALENT_KEYS:
            terms[pid].add("@" + canonical)
        for alt in vocabulary.get(rel, ()):
            terms[pid].update(cues(alt))
        if kind == "dependency":
            continue
        for role, part in (("actor", a), ("target", b)):
            if part["event"] != eid or part["label"] in {
                "DATE",
                "TIME",
                "ORDINAL",
                "CARDINAL",
                "PRON",
            }:
                continue
            key = part["key"]
            weight = 1.5 if " " in key else 1.0
            if part["label"] != "NOUN":
                weight += 0.35
            proof_span = Mention(
                part["event"], part["start"], part["end"], part["text"], role, fid, weight
            )
            put(pid, key, proof_span)
            for token in cues(key):
                if len(token) >= 3 and not token.startswith("@"):
                    put(pid, token, proof_span._replace(weight=weight * 0.78))
    db.executemany("INSERT INTO relation_slot VALUES (?,?,?,?,?)", slots)
    # Mentions outside a parsed argument remain weaker, literal routing clues.
    for eid, pid, start, text in db.execute(
        "SELECT id,locator_id,start,text FROM events ORDER BY id"
    ):
        if event_links._NEGATION.search(text) or semantic_frames._BAD.search(text):
            continue
        terms[pid].update(cues(text))
        if semantic_frames._GUARD.search(text):
            continue
        for match in _TOKEN.finditer(text):
            word = match[0]
            if len(word) < 3 or word.lower() in event_facts._STOP:
                continue
            for key in cues(word):
                if len(key) < 3 or key.startswith("@"):
                    continue
                strength = 0.85 if word[0].isupper() else 0.45
                put(
                    pid,
                    key,
                    Mention(
                        eid,
                        start + match.start(),
                        start + match.end(),
                        word,
                        "mention",
                        None,
                        strength,
                    ),
                )
    histogram = Counter()
    for pid, words in terms.items():
        histogram.update(words)
    db.executemany("INSERT INTO branch_df VALUES(?,?)", histogram.items())
    db.executemany(
        "INSERT INTO branch_terms VALUES(?,?)",
        ((pid, " " + " ".join(sorted(words)) + " ") for pid, words in terms.items()),
    )
    n = 0
    for pid, group in by_page.items():
        records = []
        for key, m in group.items():
            if not 2 <= freq[key] <= 64:
                continue
            weight = (m.weight + (0.65 if key in titles[pid] else 0)) / math.sqrt(
                math.log2(freq[key] + 1)
            )
            records.append((pid, key, *m[:-1], weight))
        db.executemany("INSERT INTO participant VALUES(?,?,?,?,?,?,?,?,?)", records)
        n += len(records)
    return {"participant_mentions": n, "relation_slots": len(slots)}
