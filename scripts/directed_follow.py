"""Find additional originals by following witnessed names across sources."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path

if __package__:
    from .directed_extract import relation_families
    from .directed_index import current, key
    from .directed_query import _RESTRICTIVE, _anchors, _metadata, _outgoing, _targets, _tokens
    from .event_facts import index_terms
    from .event_index import current_index as current_events
else:
    from directed_extract import relation_families
    from directed_index import current, key
    from directed_query import _RESTRICTIVE, _anchors, _metadata, _outgoing, _targets, _tokens
    from event_facts import index_terms
    from event_index import current_index as current_events

_GENERIC = {"he", "she", "it", "they", "his", "her", "them", "this", "that", "who", "which",
            "the company", "其", "其公司", "公司", "项目", "客户"}
_CJK = re.compile(r"[\u3400-\u9fff]")


@dataclass(frozen=True)
class Lead:
    source: int
    name: str
    start: int | None
    end: int | None
    strength: float


def _usable(name: str) -> bool:
    return 2 <= len(name) <= 110 and name not in _GENERIC and any(c.isalpha() for c in name)


def _bindings(db: sqlite3.Connection, source_ids: list[int]) -> dict[int, list[sqlite3.Row]]:
    rows = db.execute(
        """SELECT r.* FROM json_each(?) AS q JOIN relation AS r ON r.source=q.value
           ORDER BY r.source,r.start,r.id""", (json.dumps(source_ids),),
    )
    groups = defaultdict(list)
    for row in rows:
        groups[row["source"]].append(row)
    return groups


def _source_leads(
    db: sqlite3.Connection, sources: list[sqlite3.Row], terms: frozenset[str],
    families: set[str], *, strength: float = 1.0,
) -> list[Lead]:
    ids = [row["id"] for row in sources]
    scale = {number: strength / (1 + 0.13 * i) for i, number in enumerate(ids)}
    bindings = _bindings(db, ids)
    leads: dict[tuple[int, str], Lead] = {}

    def add(source: int, name: str, start: int | None, end: int | None, score: float) -> None:
        value = scale[source] * score
        if _usable(name) and ((source, name) not in leads or value > leads[source, name].strength):
            leads[source, name] = Lead(source, name, start, end, value)

    for row in sources:
        number = row["id"]
        add(number, key(row["title"]), None, None, 0.76)
        for fact in bindings[number]:
            if fact["negated"] or _RESTRICTIVE.search(fact["excerpt"]):
                continue
            predicate = _tokens(fact["predicate_key"])
            factor = min(2, len(predicate & terms)) * 0.16 + 0.14 * (fact["family"] in families)
            for field, weight in (("subject", 0.70), ("object", 0.88)):
                name = fact[field + "_key"]
                if key(fact[field]) == name:
                    add(number, name, fact["start"], fact["end"], weight + factor)
    rows = db.execute(
        """SELECT m.* FROM json_each(?) AS q JOIN entity_mention AS m ON m.source=q.value
           JOIN mention_stats AS stats ON stats.key=m.key AND stats.degree BETWEEN 1 AND 48
           ORDER BY m.source,m.start""", (json.dumps(ids),),
    )
    for row in rows:
        number, name = row["source"], row["key"]
        add(number, name, row["start"], row["end"], 0.64 + (0.09 if " " in name else 0))
    for row in db.execute(
        """SELECT a.* FROM json_each(?) AS q JOIN attributed_alias AS a ON a.source=q.value
           ORDER BY a.source,a.start,a.key""", (json.dumps(ids),),
    ):
        number, name = row["source"], row["canonical"]
        if _CJK.search(name) and (number, name) not in leads:
            add(number, name, row["start"], row["end"], 0.79)
    return sorted(leads.values(), key=lambda lead: (-lead.strength, lead.source, lead.name))


def _expand_aliases(
    db: sqlite3.Connection, leads: list[Lead],
) -> dict[str, tuple[Lead, int | None]]:
    terms = json.dumps(sorted({lead.name for lead in leads}), ensure_ascii=False)
    rows = db.execute(
        """WITH matched AS (
               SELECT a.* FROM json_each(?) AS q JOIN attributed_alias AS a ON a.key=q.value
               UNION SELECT a.* FROM json_each(?) AS q
                   JOIN attributed_alias AS a ON a.canonical=q.value
           ) SELECT * FROM matched AS m WHERE NOT EXISTS (
               SELECT 1 FROM attributed_alias AS other
               WHERE other.key=m.key AND other.canonical!=m.canonical
           ) ORDER BY m.source,m.start""", (terms, terms),
    )
    aliases = defaultdict(dict)
    for row in rows:
        aliases[row["key"]].setdefault(row["canonical"], row["source"])
        aliases[row["canonical"]].setdefault(row["key"], row["source"])
    result: dict[str, tuple[Lead, int | None]] = {}
    for lead in leads:
        result.setdefault(lead.name, (lead, None))
    for lead in leads:
        for alt, witness in aliases[lead.name].items():
            if not _usable(alt):
                continue
            prior = result.get(alt)
            if prior is None or (
                prior[1] is None and prior[0].source == lead.source == witness
                and len(lead.name) > len(alt) and lead.strength >= prior[0].strength
            ):
                result[alt] = (lead, witness)
    return result


def _destinations(
    db: sqlite3.Connection, leads: dict[str, tuple[Lead, int | None]],
) -> dict[str, dict[int, tuple[sqlite3.Row, str, int | None, int | None]]]:
    values = json.dumps(list(leads), ensure_ascii=False)
    rows = db.execute(
        """WITH posts AS (
               SELECT a.key,a.source,'title' AS kind,NULL AS start,NULL AS end
               FROM json_each(?) q JOIN source_alias AS a ON a.key=q.value
               WHERE (SELECT count(*) FROM source_alias AS v WHERE v.key=a.key) <= 12
               UNION ALL
               SELECT m.key,m.source,'mention',min(m.start),NULL
               FROM json_each(?) q JOIN mention_stats AS d ON d.key=q.value AND d.degree<=48
               JOIN entity_mention AS m ON m.key=q.value GROUP BY m.key,m.source
           ) SELECT s.*,p.key,p.kind,p.start,coalesce(p.end,m.end) AS end
             FROM posts p JOIN source s ON s.id=p.source
             LEFT JOIN entity_mention m ON m.source=p.source AND m.key=p.key AND m.start=p.start
             ORDER BY p.key,p.kind DESC,s.id,m.end DESC""", (values, values),
    )
    candidates = defaultdict(dict)
    for row in rows:
        candidates[row["key"]].setdefault(row["id"], (row, row["kind"], row["start"], row["end"]))
    return candidates


def _wave(
    db: sqlite3.Connection, leads: list[Lead], blocked: set[int], terms: frozenset[str],
    families: set[str], targets: frozenset[str],
) -> list[tuple[float, int, dict]]:
    names = _expand_aliases(db, leads)
    destinations = _destinations(db, names)
    outgoing = _outgoing(db, list(names))
    best: dict[int, tuple[float, int, dict]] = {}

    def add(row: sqlite3.Row, source: int, name: str, role: str, score: float,
            start: int | None, end: int | None, *, matched_relation: bool = False) -> None:
        if source in blocked:
            return
        lead, alias = names[name]
        value = lead.strength * score
        if source in best and value <= best[source][0]:
            return
        path = {
            "name": name, "origin": lead.source, "origin_span": (lead.start, lead.end),
            "destination_span": (start, end), "matched_role": role,
            "alias_source": alias,
        }
        if matched_relation:
            path.update(
                relation=row["id"], predicate=row["predicate_key"], direction=row["direction"],
                conditions=json.loads(row["witness"])["conditions"], section=row["scope"],
            )
        best[source] = (value, source, {**_metadata(row), "source_bridge": path})

    for name in names:
        routes = destinations[name]
        rarity = 1 / math.sqrt(max(1, len(routes)))
        for source, (row, role, start, end) in routes.items():
            weight = 0.81 if role == "title" else 0.25
            add(row, source, name, role, weight + 0.20 * rarity, start, end)
        for row in outgoing.get(name, ()):
            if row["negated"]:
                continue
            role = "subject" if row["subject_key"] == name else "object"
            if key(row[role]) != name:
                continue
            opposite = "object" if role == "subject" else "subject"
            predicate = _tokens(row["predicate_key"])
            weight = (0.53 + 0.18 * min(2, len(predicate & terms))
                      + 0.19 * (row["family"] in families)
                      + 0.13 * (row[opposite + "_type"] in targets) + 0.10 * rarity)
            if _RESTRICTIVE.search(row["excerpt"]):
                weight *= 0.55
            add(row, row["source"], name, role, weight, row["start"], row["end"],
                matched_relation=True)
    return sorted(best.values(), key=lambda item: (-item[0], item[1]))


def _literal_follow(
    db: sqlite3.Connection, events: sqlite3.Connection, leads: list[Lead], question: str,
    roots: list[str], blocked: set[str], limit: int,
) -> list[dict]:
    """Look up a witnessed entity with the relation words in a single original event."""
    stop = {word for name in roots for word in index_terms(name)}
    clues = list(dict.fromkeys(word for word in index_terms(question) if word not in stop))[:18]
    if not clues:
        return []
    requested = " OR ".join(f'"{term}"' for term in clues)
    names = _expand_aliases(db, leads)
    question_terms = _tokens(question)
    best: dict[str, tuple[float, dict]] = {}
    ordered_names = sorted(names.items(), key=lambda item: (-item[1][0].strength, item[0]))
    for name, (lead, alias) in ordered_names[:30]:
        tokens = index_terms(name)
        if not tokens:
            continue
        expression = f'"{" ".join(tokens)}" AND ({requested})'
        matches = events.execute(
            """SELECT l.locator,l.bundle,l.source_id,l.source_name,l.title,l.page_stamp,
                      e.start,e.end,e.text
               FROM event_terms JOIN events e ON e.id=event_terms.rowid
               JOIN locators l ON l.id=e.locator_id WHERE event_terms MATCH ?
               ORDER BY bm25(event_terms,2.5,0.0,1.0,0.0),e.id LIMIT 18""", (expression,),
        )
        for position, row in enumerate(matches):
            destination = row["locator"]
            normalized = key(row["text"])
            seen = name in normalized if _CJK.search(name) else f" {name} " in f" {normalized} "
            if destination in blocked or not seen:
                continue
            text_tokens = _tokens(row["text"])
            relevant = len(text_tokens & (question_terms - _tokens(name)))
            score = lead.strength * (0.68 + 0.12 * min(3, relevant)) / (1 + 0.15 * position)
            if destination in best and score <= best[destination][0]:
                continue
            witness = {"name": name, "origin": lead.source, "origin_span": (lead.start, lead.end),
                       "destination_span": (row["start"], row["end"]), "matched_role": "clause",
                       "alias_source": alias}
            best[destination] = (score, {**_metadata(row), "source_bridge": witness})
    return [item for _, item in sorted(best.values(), key=lambda pair: (
        -pair[0], pair[1]["locator"],
    ))[:limit]]


def follow_in_index(
    db: sqlite3.Connection, question: str, seeds: list[str], limit: int, *,
    exclude: set[str] | None = None, events: sqlite3.Connection | None = None,
) -> list[dict]:
    """Return candidate originals alongside the specific connections used to find them."""
    if not question or not seeds or limit < 1:
        return []
    sources = list(db.execute(
        "SELECT s.* FROM json_each(?) AS q JOIN source AS s ON s.locator=q.value ORDER BY q.key",
        (json.dumps(list(dict.fromkeys(seeds))[:12]),),
    ))
    blocked = {row["id"] for row in sources}
    forbidden = set(seeds) | (exclude or set())
    roots = _anchors(db, question)
    terms = _tokens(question) - frozenset().union(*(_tokens(name) for name in roots))
    families, targets = relation_families(set(terms)), _targets(question)
    leads = _source_leads(db, sources, terms, families)[:60]
    first = _wave(db, leads, blocked, terms, families, targets)
    # Continue from a few independently strong original passages. Keep those
    # passages in the route when the subsequent candidate gets reviewed.
    frontier = [number for weight, number, item in first[:9] if weight >= 0.42
                and item["source_bridge"]["matched_role"] != "mention"]
    next_rows = list(db.execute(
        "SELECT s.* FROM json_each(?) q JOIN source s ON s.id=q.value ORDER BY q.key",
        (json.dumps(frontier),),
    ))
    second = _wave(db, _source_leads(db, next_rows, terms, families, strength=0.64)[:40],
                   blocked | set(frontier), terms, families, targets) if frontier else []
    ranked: dict[str, dict] = {}
    initial_paths = {number: item["source_bridge"] for _, number, item in first}
    for _, _, item in sorted([*first, *second], key=lambda item: (-item[0], item[1])):
        locator = item["locator"]
        if locator in forbidden or locator in ranked:
            continue
        if item["source_bridge"]["origin"] in initial_paths:
            item["source_bridge"]["previous"] = initial_paths[item["source_bridge"]["origin"]]
        ranked[locator] = item
        if len(ranked) == limit:
            break
    if events is None:
        return list(ranked.values())
    try:
        literal = _literal_follow(db, events, leads, question, roots, forbidden, limit)
    except sqlite3.Error:
        return list(ranked.values())
    by_literal = {row["locator"]: row for row in literal}
    # Preserve the strongest typed witness, then alternate the two kinds of
    # original-source connections to cover parses with missing endpoints.
    merged = dict(list(ranked.items())[:1])
    for literal_key, relation_key in zip_longest(by_literal, ranked):
        for name in (literal_key, relation_key):
            if name is not None and name not in merged:
                merged[name] = ranked[name] if name in ranked else by_literal[name]
            if len(merged) == limit:
                return list(merged.values())
    return list(merged.values())


def follow(
    wiki: Path, question: str, seeds: list[dict], limit: int, *, exclude: set[str] | None = None,
) -> list[dict]:
    try:
        with current(wiki) as db:
            if db is not None:
                with current_events(wiki) as events:
                    return follow_in_index(db, question, [item["locator"] for item in seeds], limit,
                                           exclude=exclude, events=events)
    except (OSError, sqlite3.Error):
        return []
    return []
