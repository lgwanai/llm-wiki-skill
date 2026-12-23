"""Rank bounded neighborhoods of original sources while preserving alternate paths."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

if __package__:
    from .directed_extract import relation_families
    from .directed_index import current, index_path, key
    from .directed_query import _RESTRICTIVE, _tokens
    from .retrieval_index import catalog_revision
    from .source_versions import publication_view
else:
    from directed_extract import relation_families
    from directed_index import current, index_path, key
    from directed_query import _RESTRICTIVE, _tokens
    from retrieval_index import catalog_revision
    from source_versions import publication_view

_MAX_NAME_SOURCES = 48
_SLOTS_PER_SEED = 18
_GENERIC = {"here", "there", "he", "she", "it", "him", "her", "they", "them", "who", "this",
            "that", "when", "其", "他", "她", "该", "他们", "这个", "项目", "公司", "客户"}
_FORMAT = 1
_SCHEMA = """
CREATE TABLE snapshot(version INTEGER, inode INTEGER, modified INTEGER, catalog TEXT, size INTEGER);
CREATE TABLE source(id INTEGER PRIMARY KEY, locator TEXT UNIQUE, record TEXT, terms TEXT,
                    predicates TEXT, families TEXT, title_terms TEXT);
CREATE TABLE frequency(term TEXT PRIMARY KEY, count INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE neighbor(origin INTEGER, position INTEGER, target INTEGER, name TEXT, first INTEGER,
                      last INTEGER, origin_first INTEGER, origin_last INTEGER, strength REAL,
                      PRIMARY KEY(origin,position)) WITHOUT ROWID;
"""


@dataclass(frozen=True)
class Occurrence:
    name: str
    start: int | None
    end: int | None
    role: int


@dataclass(frozen=True)
class Neighbor:
    source: int
    origin: int
    link: str
    span: tuple[int | None, int | None]
    origin_span: tuple[int | None, int | None]
    strength: float


@dataclass(frozen=True)
class Route:
    links: tuple[Neighbor, ...]
    score: float


class Neighborhood:
    """Use a current relation index as an original-source graph for bounded walks."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.sources = {row["id"]: dict(row) for row in db.execute(
            "SELECT id,locator,bundle,source_id,source_name,title,page_stamp FROM source",
        )}
        self.locators = {row["locator"]: i for i, row in self.sources.items()}
        self.terms = {i: set(_tokens(row["title"])) for i, row in self.sources.items()}
        self.predicates = defaultdict(set)
        self.families = defaultdict(set)
        self._neighbors: dict[int, tuple[Neighbor, ...]] = {}
        occurrences: dict[int, dict[str, Occurrence]] = defaultdict(dict)

        def add(source: int, name: str, start: int | None, end: int | None, role: int) -> None:
            if len(name) < 3 or name in _GENERIC or name.isdecimal():
                return
            previous = occurrences[source].get(name)
            if previous is None or previous.role < role:
                occurrences[source][name] = Occurrence(name, start, end, role)

        for source, name in db.execute("SELECT source,key FROM source_alias ORDER BY source,key"):
            add(source, name, None, None, 3)
        for source, name, start, end in db.execute(
            "SELECT source,key,start,end FROM entity_mention ORDER BY source,start,key",
        ):
            add(source, name, start, end, 1)
        for row in db.execute(
            """SELECT source,subject,subject_key,object,object_key,predicate_key,
                      family,start,end,excerpt,negated FROM relation ORDER BY id""",
        ):
            (source, subject, left, obj, right, predicate,
             family, start, end, excerpt, negated) = row
            self.terms[source].update(_tokens(excerpt))
            if negated or _RESTRICTIVE.search(excerpt):
                continue
            self.predicates[source].update(_tokens(predicate))
            if family:
                self.families[source].add(family)
            for value, atom in ((subject, left), (obj, right)):
                if key(value) == atom:
                    add(source, atom, start, end, 2)
        # A name collision remains a citation, but does not create an identity edge.
        for source, alias, canonical, start, end in db.execute(
            """SELECT a.source,a.key,a.canonical,a.start,a.end FROM attributed_alias a
               WHERE NOT EXISTS (SELECT 1 FROM attributed_alias b
                   WHERE a.key=b.key AND a.canonical!=b.canonical)
               ORDER BY a.source,a.start,a.key""",
        ):
            add(source, alias, start, end, 3)
            add(source, canonical, start, end, 3)
        inverse = defaultdict(dict)
        for source, names in occurrences.items():
            for name, occurrence in names.items():
                inverse[name][source] = occurrence
        self.postings = {name: docs for name, docs in inverse.items()
                         if 2 <= len(docs) <= _MAX_NAME_SOURCES}
        self.source_names = {source: tuple(sorted(
            (record for name, record in names.items() if name in self.postings),
            key=lambda item: (len(self.postings[item.name]) ** 0.55 / (1 + 0.35 * item.role),
                              -len(item.name), item.name),
        )[:_SLOTS_PER_SEED]) for source, names in occurrences.items()}
        self.frequency = Counter(word for words in self.terms.values() for word in words)
        self.title_terms = {i: _tokens(row["title"]) for i, row in self.sources.items()}
        self.size = len(self.sources)

    def neighbors(self, source: int) -> tuple[Neighbor, ...]:
        """Look up exact original name occurrences from this one source."""
        if source in self._neighbors:
            return self._neighbors[source]
        best: dict[int, Neighbor] = {}
        for occurrence in self.source_names.get(source, ()):
            matches = self.postings[occurrence.name]
            rarity = len(matches) ** -0.42
            for target, witness in matches.items():
                if target == source:
                    continue
                value = rarity * (0.49 + 0.12 * occurrence.role + 0.14 * witness.role)
                if target not in best or value > best[target].strength:
                    best[target] = Neighbor(target, source, occurrence.name,
                                            (witness.start, witness.end),
                                            (occurrence.start, occurrence.end), value)
        result = tuple(best.values())
        self._neighbors[source] = result
        return result

    def _lookup(self, locator: str) -> int | None:
        return self.locators.get(locator)

    def _source(self, number: int) -> dict:
        return self.sources[number]

    def _vocabulary(self, number: int) -> tuple[set[str], set[str], set[str], frozenset[str]]:
        return (self.terms[number], self.predicates[number], self.families[number],
                self.title_terms[number])

    def _count(self, word: str) -> int:
        return self.frequency[word]

    def _prefetch(self, numbers: Iterable[int]) -> None:
        """The in-memory view already has the requested source records."""

    def walk(self, question: str, seeds: list[str], *, limit: int,
             exclude: set[str] | None = None) -> list[dict]:
        given = list(dict.fromkeys(
            number for locator in seeds if (number := self._lookup(locator)) is not None
        ))[:32]
        if not given or limit < 1:
            return []
        excluded = set(given) | {number for locator in exclude or ()
                                if (number := self._lookup(locator)) is not None}
        words = _tokens(question)
        head_names = frozenset().union(*(self._vocabulary(s)[3] for s in given[:3]))
        predicates = words - head_names
        families = relation_families(set(predicates))
        idf = {word: math.log1p(self.size / (1 + self._count(word))) for word in words}
        grades = {}

        def grade(source: int) -> float:
            if source not in grades:
                source_terms, source_predicates, source_families, _ = self._vocabulary(source)
                match = source_terms & words
                relation = source_predicates.intersection(predicates)
                # Compound questions can require a passage with no entity from the
                # question. Relation words help without making overlap mandatory.
                lexical = sum(idf[word] for word in sorted(match)) / max(4.0, len(words) ** 0.64)
                grades[source] = (0.14 * min(2.4, lexical) + 0.09 * min(3, len(relation))
                                  + 0.08 * min(2, len(source_families & families)))
            return grades[source]

        found: dict[int, dict[int, Route]] = defaultdict(dict)
        second_steps = []
        roots = {source: 1 / (1 + 0.075 * rank) for rank, source in enumerate(given)}
        self._prefetch(edge.source for source in roots for edge in self.neighbors(source))
        for source, prior in roots.items():
            options = []
            for edge in self.neighbors(source):
                strength = 0.74 * prior * edge.strength + grade(edge.source)
                path = Route((edge,), strength)
                found[edge.source][source] = path
                options.append(path)
            # Retain a separate frontier per original source instead of capping
            # all first hops together, which favors several copies of one entity.
            second_steps.extend(sorted(options, key=lambda path: (
                -path.score, path.links[0].source,
            ))[:2])
        self._prefetch(edge.source for path in second_steps
                       for edge in self.neighbors(path.links[0].source))
        for choice in second_steps:
            first = choice.links[0]
            for edge in self.neighbors(first.source):
                if edge.source == first.origin or edge.link == first.link:
                    continue
                strength = 0.63 * choice.score * edge.strength + 0.80 * grade(edge.source)
                earlier = found[edge.source].get(first.origin)
                if earlier is None or strength > earlier.score:
                    found[edge.source][first.origin] = Route((first, edge), strength)
        eligible = []
        for source, routes in found.items():
            if source in excluded:
                continue
            paths = sorted(routes.values(), key=lambda route: (-route.score, route.links[0].origin))
            distinct = len({path.links[-1].link for path in paths})
            independent = 0.055 * min(3, distinct - 1)
            eligible.append((paths[0].score + independent, source, paths[0]))
        ranked = sorted(eligible, key=lambda row: (-row[0], row[1]))[:limit]
        return [{**self._source(source), "path_score": score, "neighborhood_path": [
            {"from": self._source(edge.origin)["locator"],
             "to": self._source(edge.source)["locator"],
             "name": edge.link, "origin_span": edge.origin_span, "destination_span": edge.span}
            for edge in route.links],
        } for score, source, route in ranked]


class IndexedNeighborhood(Neighborhood):
    """Read only the compiled original sources visited by this query."""

    def __init__(self, db: sqlite3.Connection, size: int) -> None:
        self.db = db
        self.size = size
        self._records: dict[int, tuple] = {}
        self._neighbors: dict[int, tuple[Neighbor, ...]] = {}

    def _prefetch(self, numbers: Iterable[int]) -> None:
        missing = sorted(set(numbers) - self._records.keys())
        for start in range(0, len(missing), 500):
            batch = missing[start:start + 500]
            placeholders = ",".join("?" for _ in batch)
            for number, *fields in self.db.execute(
                "SELECT id,record,terms,predicates,families,title_terms FROM source "
                f"WHERE id IN ({placeholders})",
                batch,
            ):
                record, terms, predicates, families, title = map(json.loads, fields)
                self._records[number] = (record, set(terms), set(predicates), set(families),
                                         frozenset(title))

    def _get(self, number: int) -> tuple:
        if number not in self._records:
            self._prefetch({number})
        if number not in self._records:
            raise sqlite3.DatabaseError("Neighborhood source is missing")
        return self._records[number]

    def _lookup(self, locator: str) -> int | None:
        row = self.db.execute("SELECT id FROM source WHERE locator=?", (locator,)).fetchone()
        return row[0] if row is not None else None

    def _source(self, number: int) -> dict:
        return self._get(number)[0]

    def _vocabulary(self, number: int) -> tuple[set[str], set[str], set[str], frozenset[str]]:
        return self._get(number)[1:]

    def _count(self, word: str) -> int:
        row = self.db.execute("SELECT count FROM frequency WHERE term=?", (word,)).fetchone()
        return row[0] if row is not None else 0

    def neighbors(self, source: int) -> tuple[Neighbor, ...]:
        if source not in self._neighbors:
            rows = self.db.execute(
                """SELECT target,name,first,last,origin_first,origin_last,strength
                   FROM neighbor WHERE origin=? ORDER BY position""",
                (source,),
            )
            self._neighbors[source] = tuple(
                Neighbor(target, source, name, (first, last), (origin_first, origin_last), score)
                for target, name, first, last, origin_first, origin_last, score in rows
            )
        return self._neighbors[source]


def _compiled_path(wiki: Path) -> Path:
    return wiki / "graph" / ".proof-neighborhood.sqlite3"


def _signature(wiki: Path) -> tuple[int, int, str]:
    relation = index_path(wiki).stat()
    return relation.st_ino, relation.st_mtime_ns, catalog_revision(wiki)


def compile_neighborhood(wiki: Path) -> bool:
    """Publish a sparse neighborhood derived from one current relation snapshot."""
    wiki = wiki.resolve()
    with publication_view(wiki), current(wiki) as source:
        if source is None:
            return False
        signature = _signature(wiki)
        destination = _compiled_path(wiki)
        if destination.is_file():
            try:
                with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as db:
                    if _snapshot_size(db, signature) is not None:
                        return True
            except sqlite3.Error:
                pass
        index = Neighborhood(source)
    descriptor, path = tempfile.mkstemp(prefix=".neighborhood-", dir=destination.parent)
    os.close(descriptor)
    temporary = Path(path)
    try:
        with closing(sqlite3.connect(temporary)) as db, db:
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO snapshot VALUES(?,?,?,?,?)", (_FORMAT, *signature, index.size))
            db.executemany(
                "INSERT INTO source VALUES(?,?,?,?,?,?,?)",
                (
                    (number, row["locator"], json.dumps(row, ensure_ascii=False),
                     *(json.dumps(sorted(group), ensure_ascii=False)
                       for group in index._vocabulary(number)))
                    for number, row in index.sources.items()
                ),
            )
            db.executemany("INSERT INTO frequency VALUES(?,?)", index.frequency.items())
            db.executemany(
                "INSERT INTO neighbor VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    (number, order, edge.source, edge.link, *edge.span, *edge.origin_span,
                     edge.strength)
                    for number in index.sources
                    for order, edge in enumerate(index.neighbors(number))
                ),
            )
        with publication_view(wiki):
            if _signature(wiki) != signature:
                return False
            os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def _snapshot_size(db: sqlite3.Connection, signature: tuple[int, int, str]) -> int | None:
    row = db.execute("SELECT * FROM snapshot").fetchone()
    return row[-1] if row is not None and row[:-1] == (_FORMAT, *signature) else None


@lru_cache(maxsize=2)
def _load(wiki: Path, signature: tuple[int, int, str]) -> Neighborhood | None:
    with current(wiki) as db:
        return Neighborhood(db) if db is not None else None


def expand(
    wiki: Path, question: str, sources: list[dict], limit: int, *, exclude: set[str] | None = None,
) -> list[dict]:
    """Use the current snapshot when the normal dialogue needs another source."""
    wiki = wiki.resolve()
    locators = [source["locator"] for source in sources]
    try:
        signature = _signature(wiki)
    except (OSError, sqlite3.Error):
        return []
    path = _compiled_path(wiki)
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                if (size := _snapshot_size(db, signature)) is not None:
                    search = IndexedNeighborhood(db, size)
                    return search.walk(question, locators, limit=limit, exclude=exclude)
        except (OSError, sqlite3.Error, json.JSONDecodeError):
            pass
    try:
        if (search := _load(wiki, signature)) is not None:
            return search.walk(question, locators, limit=limit, exclude=exclude)
    except (OSError, sqlite3.Error):
        pass
    return []
