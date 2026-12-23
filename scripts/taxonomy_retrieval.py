"""Retrieve from a source-bound lightweight taxonomy index in compiled Wikis."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

if __package__:
    from .event_facts import index_terms, name_words
    from .event_index import _published_records
    from .event_query import search as search_events
    from .retrieval_index import catalog_revision, ranked_source_locators
    from .source_versions import publication_read_memo, publication_view
    from .wiki_taxonomy import VERSION, route
else:
    from event_facts import index_terms, name_words
    from event_index import _published_records
    from event_query import search as search_events
    from retrieval_index import catalog_revision, ranked_source_locators
    from source_versions import publication_read_memo, publication_view
    from wiki_taxonomy import VERSION, route

_SCHEMA = """
CREATE TABLE metadata(catalog TEXT NOT NULL, version INTEGER NOT NULL);
CREATE TABLE cards(id INTEGER PRIMARY KEY,bundle TEXT NOT NULL UNIQUE,categories TEXT NOT NULL);
CREATE VIRTUAL TABLE card_terms USING fts5(title, body, names, scope);
CREATE TABLE names(name TEXT NOT NULL,bundle TEXT NOT NULL,priority INTEGER NOT NULL,
                   PRIMARY KEY(name,bundle)) WITHOUT ROWID;
CREATE TABLE relations(bundle TEXT NOT NULL,left_name TEXT NOT NULL,right_name TEXT NOT NULL,
                       predicate TEXT NOT NULL,locator TEXT NOT NULL,start INTEGER NOT NULL,
                       end INTEGER NOT NULL,digest TEXT NOT NULL,
                       PRIMARY KEY(bundle,left_name,right_name,predicate,locator,start))
                       WITHOUT ROWID;
"""


def enabled(wiki: Path) -> bool:
    override = os.environ.get("LLM_WIKI_TAXONOMY")
    return index_path(wiki).is_file() if override is None else override == "1"


def index_path(wiki: Path) -> Path:
    return wiki / "graph" / ".taxonomy.sqlite3"


def _name(value: str) -> str:
    return " ".join(name_words(value))


def _terms(value: str) -> str:
    return " ".join(index_terms(value))


def _verify_excerpt(reference: dict, records: dict[str, dict], bundle: str) -> None:
    record = records.get(reference["locator"])
    if not record or record["bundle"] != bundle:
        raise ValueError("Card cites a different source revision")
    original = record["text"]
    start, end = reference["start"], reference["end"]
    if not 0 <= start < end <= len(original):
        raise ValueError("Card excerpt is out of bounds")
    text = original[start:end]
    digest = hashlib.sha256(text.encode()).hexdigest()
    if text != reference["text"] or digest != reference["digest"]:
        raise ValueError("Card excerpt no longer matches original source")


def rebuild(wiki: Path, cards_file: Path) -> dict:
    wiki = wiki.resolve()
    assembled = json.loads(cards_file.read_bytes())
    with publication_view(wiki):
        catalog = catalog_revision(wiki)
        if (assembled["catalog"] != catalog or assembled["taxonomy_version"] != VERSION
                or assembled["wiki"] != str(wiki)):
            raise ValueError("Card file belongs to a different source catalogue")
        evidence = {row["id"]: row for row in _published_records(wiki)}
    cards = assembled["cards"]
    if sorted(card["bundle"] for card in cards) != sorted({r["bundle"] for r in evidence.values()}):
        raise ValueError("Cards do not cover the full active source catalogue")
    destination = index_path(wiki)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".taxonomy-", suffix=".sqlite3", dir=destination.parent)
    os.close(fd)
    temporary = Path(filename)
    try:
        with closing(sqlite3.connect(temporary)) as db, db:
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO metadata VALUES(?,?)", (catalog, VERSION))
            for card in cards:
                bundle = card["bundle"]
                for reference in card["references"]:
                    _verify_excerpt(reference, evidence, bundle)
                cursor = db.execute(
                    "INSERT INTO cards(bundle,categories) VALUES(?,?)",
                    (bundle, json.dumps(card["categories"])),
                )
                title = " ".join([card["name"], *card["titles"]])
                quotes = " ".join(part["text"] for part in card["references"])
                db.execute(
                    "INSERT INTO card_terms(rowid,title,body,names,scope) VALUES(?,?,?,?,?)",
                    (cursor.lastrowid, _terms(title), _terms(card["summary"] + " " + quotes),
                     _terms(" ".join(card["entities"])), " ".join(card["categories"])),
                )
                with_priority = [(entry, 2) for entry in card["titles"]]
                with_priority.extend((entry, 1) for entry in card["entities"])
                for relation in card["relationships"]:
                    excerpt = relation["evidence"]
                    _verify_excerpt(excerpt, evidence, bundle)
                    left, right = _name(relation["left"]), _name(relation["right"])
                    if left and right and left != right:
                        db.execute(
                            "INSERT OR IGNORE INTO relations VALUES(?,?,?,?,?,?,?,?)",
                            (bundle, left, right, relation["predicate"], excerpt["locator"],
                             excerpt["start"], excerpt["end"], excerpt["digest"]),
                        )
                db.executemany(
                    "INSERT OR IGNORE INTO names VALUES(?,?,?)",
                    ((name, bundle, priority) for text, priority in with_priority
                     if (name := _name(text))),
                )
            relationships = db.execute("SELECT COUNT(*) FROM relations").fetchone()[0]
        with publication_view(wiki):
            if catalog != catalog_revision(wiki):
                raise ValueError("Source catalogue changed while building the taxonomy index")
            os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return {"cards": len(cards), "relationships": relationships, "catalog": catalog}


def _rank_cards(db: sqlite3.Connection, variants: list[str], tags: tuple[str, ...]) -> list[dict]:
    words = list(dict.fromkeys(
        term for variant in variants[:3] for term in index_terms(variant)
    ))[:55]
    expression = " OR ".join(f'"{word}"' for word in words)
    if not expression:
        return []
    expression = "{title body names}: (" + expression + ")"
    if tags:
        expression += " AND scope:(" + " OR ".join(f'"{tag}"' for tag in tags) + ")"
    return [dict(row) for row in db.execute(
        "SELECT cards.bundle,cards.categories FROM card_terms JOIN cards "
        "ON cards.id=card_terms.rowid WHERE card_terms MATCH ? "
        "ORDER BY bm25(card_terms,4.2,1.0,2.1,0),cards.id LIMIT 18",
        (expression,),
    )]


def _related(db: sqlite3.Connection, seeds: tuple[str, ...], limit: int) -> tuple[str, ...]:
    rows = db.execute(
        """WITH seeds AS (SELECT value AS bundle FROM json_each(?)),
           endpoints AS (
               SELECT left_name AS name FROM relations JOIN seeds USING(bundle)
               UNION
               SELECT right_name AS name FROM relations JOIN seeds USING(bundle)
           )
           SELECT names.bundle,MAX(names.priority) FROM endpoints JOIN names USING(name)
           WHERE names.bundle NOT IN (SELECT bundle FROM seeds)
           AND (SELECT COUNT(*) FROM names AS n WHERE n.name=names.name) <= 18
           GROUP BY names.bundle ORDER BY MAX(names.priority) DESC,names.bundle LIMIT ?""",
        (json.dumps(seeds), limit),
    )
    return tuple(row[0] for row in rows)


@dataclass
class TaxonomyRoute:
    wiki: Path
    variants: list[str]
    categories: tuple[str, ...]
    primary_bundles: tuple[str, ...]
    extra_bundles: tuple[str, ...] = ()
    linked_bundles: int = 0
    expanded: bool = False

    def bundles(self, *, expand: bool = False) -> tuple[str, ...]:
        if not expand:
            return self.primary_bundles
        if not self.expanded:
            self.expanded = True
            path = index_path(self.wiki.resolve())
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    db.row_factory = sqlite3.Row
                    if not _current(db, self.wiki):
                        return ()
                    related = _related(db, self.primary_bundles[:6], 12)
                    global_cards = _rank_cards(db, self.variants, ())
                    self.linked_bundles = len(set(related) - set(self.primary_bundles))
                    self.extra_bundles = tuple(dict.fromkeys([
                        *related, *(row["bundle"] for row in global_cards[:10]),
                    ]))
            except (OSError, sqlite3.Error, ValueError, TypeError):
                pass
        return tuple(dict.fromkeys([*self.primary_bundles, *self.extra_bundles]))

    def search(self, limit: int, *, expand: bool = False) -> list[dict]:
        bundles = self.bundles(expand=expand)
        memo = publication_read_memo(self.wiki)
        key = ("taxonomy_hits", tuple(self.variants), bundles, expand, limit)
        if memo is not None and key in memo:
            return memo[key]
        lexical = ranked_source_locators(self.wiki, self.variants, limit, bundles=bundles)
        by_locator = {hit["locator"]: hit for hit in lexical}
        joined = search_events(
            self.wiki, self.variants, list(by_locator), limit, expand=expand, bundles=bundles,
        )
        hits = dict(by_locator)
        hits.update((hit["locator"], {**by_locator.get(hit["locator"], {}), **hit})
                    for hit in joined)
        # Keep a direct title match alongside separately anchored events.
        order = dict.fromkeys([
            *list(by_locator)[:1], *(hit["locator"] for hit in joined), *by_locator,
        ])
        result = [hits[locator] for locator in list(order)[:limit]]
        if memo is not None:
            memo[key] = result
        return result


def _current(db: sqlite3.Connection, wiki: Path) -> bool:
    row = db.execute("SELECT catalog,version FROM metadata").fetchone()
    return row is not None and tuple(row) == (catalog_revision(wiki), VERSION)


def prepare(wiki: Path, variants: list[str]) -> TaxonomyRoute | None:
    if not enabled(wiki) or not variants:
        return None
    memo = publication_read_memo(wiki)
    key = ("taxonomy_route", tuple(variants))
    if memo is not None and key in memo:
        return memo[key]
    path = index_path(wiki.resolve())
    if not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if not _current(db, wiki):
                return None
            categories = route(variants[0])
            if not categories and (global_cards := _rank_cards(db, variants, ())):
                categories = tuple(
                    tag for tag in json.loads(global_cards[0]["categories"])
                    if tag != "unclassified"
                )
            if not categories:
                return None
            scoped = _rank_cards(db, variants, categories)
            seeds = tuple(row["bundle"] for row in scoped)
            result = TaxonomyRoute(wiki, variants, categories, seeds)
            if memo is not None:
                memo[key] = result
            return result
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None


def trace(
    question: str, route_plan: TaxonomyRoute, outcome: str, started: float, *, direct_only: bool,
) -> None:
    """Write local experiment timings when the caller supplied an explicit trace path."""
    override = os.getenv("LLM_WIKI_TAXONOMY_TRACE")
    path = Path(override) if override else route_plan.wiki / "graph" / ".taxonomy-trace.jsonl"
    if not override and not path.is_file():
        return
    row = {
        "query_sha256": hashlib.sha256(question.encode()).hexdigest(),
        "categories": route_plan.categories, "primary_bundles": len(route_plan.primary_bundles),
        "extra_bundles": len(route_plan.extra_bundles),
        "linked_bundles": route_plan.linked_bundles, "outcome": outcome,
        "expanded": route_plan.expanded, "ms": round((perf_counter() - started) * 1000, 2),
        "stage": "prefetch" if direct_only else "dialogue",
    }
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wiki", type=Path)
    parser.add_argument("cards", type=Path)
    args = parser.parse_args()
    print(json.dumps(rebuild(args.wiki, args.cards), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
