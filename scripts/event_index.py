"""SQLite projection of published source sentences, entities, and their incidence."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import perf_counter
from typing import Any

if __package__:
    from . import event_facts as facts
    from . import event_links, event_paths
    from .raw_evidence import evidence_revisions
    from .retrieval_index import catalog_revision, page_revision
    from .source_versions import publication_view
else:
    import event_facts as facts
    import event_links
    import event_paths
    from raw_evidence import evidence_revisions
    from retrieval_index import catalog_revision, page_revision
    from source_versions import publication_view

_VERSION = 2
ASSOCIATION_VERSION = 3
_READABLE_VERSIONS = {_VERSION, ASSOCIATION_VERSION}
_SCHEMA = """
CREATE TABLE metadata(catalog TEXT NOT NULL);
CREATE TABLE locators(
    id INTEGER PRIMARY KEY, locator TEXT NOT NULL UNIQUE, bundle TEXT NOT NULL,
    source_id TEXT NOT NULL, source_name TEXT NOT NULL, title TEXT NOT NULL,
    page_stamp TEXT NOT NULL, source_length INTEGER NOT NULL, source_digest TEXT NOT NULL
);
CREATE TABLE events(
    id INTEGER PRIMARY KEY, locator_id INTEGER NOT NULL REFERENCES locators(id),
    start INTEGER NOT NULL, end INTEGER NOT NULL, kind TEXT NOT NULL,
    section TEXT NOT NULL, context TEXT NOT NULL, text TEXT NOT NULL,
    predicates TEXT NOT NULL, year INTEGER NOT NULL
);
CREATE INDEX events_locator ON events(locator_id);
CREATE TABLE aliases(
    alias TEXT NOT NULL, entity TEXT NOT NULL, PRIMARY KEY(alias, entity)
) WITHOUT ROWID;
CREATE TABLE roles(
    event_id INTEGER NOT NULL REFERENCES events(id), entity TEXT NOT NULL,
    role INTEGER NOT NULL, position INTEGER NOT NULL, PRIMARY KEY(event_id, entity)
) WITHOUT ROWID;
CREATE INDEX roles_entity ON roles(entity, role DESC, event_id);
CREATE TABLE entities(
    entity TEXT PRIMARY KEY, degree INTEGER NOT NULL, subject_degree INTEGER NOT NULL
) WITHOUT ROWID;
CREATE VIRTUAL TABLE event_terms USING fts5(
    title, section, body, predicates, tokenize='porter unicode61'
);
"""
_ASSOCIATION_SCHEMA = """
CREATE VIRTUAL TABLE passage_terms USING fts5(title, body);
CREATE VIRTUAL TABLE passage_vocab USING fts5vocab(passage_terms, 'col');
"""

MENTION = 1
SUBJECT = 2
TOPIC = 3


def index_path(wiki: Path) -> Path:
    return wiki / "graph" / ".events.sqlite3"


def passage_association_enabled(wiki: Path) -> bool:
    override = os.environ.get("LLM_WIKI_PASSAGE_ASSOCIATION")
    if override is not None:
        return override == "1"
    return (wiki / "graph" / ".passage-association").is_file()


def _published_records(wiki: Path) -> Iterator[dict[str, Any]]:
    for path, *_ in evidence_revisions(wiki):
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                record = json.loads(line)
                identifier = record["id"]
                directory = f"source/evidence/{path.parent.name}/pages"
                if str(Path(identifier).parent) != directory:
                    continue
                source_page = wiki / f"{identifier}.md"
                try:
                    stamp = page_revision(source_page)
                except FileNotFoundError:
                    continue
                source_name = str(record.get("source_name") or "")
                title = next(
                    (heading["title"] for heading in record.get("headings", [])
                     if heading["level"] == 1),
                    Path(source_name).stem,
                )
                yield {**record, "bundle": path.parent.name, "title": title, "page_stamp": stamp}


def _insert(
    db: sqlite3.Connection, records: list[dict[str, Any]], *, passage_association: bool,
) -> None:
    aliases: dict[tuple[str, ...], set[str]] = defaultdict(set)
    for record in records:
        subject = facts.name_words(record["title"])
        if subject:
            title = record["title"]
            for alias in facts.title_aliases(title) | facts.witnessed_aliases(
                title, record.get("text") or "",
            ):
                aliases[alias].add(facts.key_for(subject))
    matcher = facts.AliasMatcher(aliases)
    seen_names = {}
    for record in records:
        source = record.get("text") or ""
        if not source:
            continue
        name = facts.name_words(record["title"])
        primary = facts.key_for(name) if name else ""
        locator = db.execute(
            "INSERT INTO locators (locator,bundle,source_id,source_name,title,page_stamp,"
            "source_length,source_digest) VALUES (?,?,?,?,?,?,?,?)",
            (record["id"], record["bundle"], str(record.get("source_id") or ""),
             str(record.get("source_name") or ""), record["title"], record["page_stamp"],
             len(source), record.get("text_sha256") or hashlib.sha256(source.encode()).hexdigest()),
        ).lastrowid
        if primary:
            db.execute("INSERT INTO topic_pages VALUES (?,?)", (primary, locator))
        title_terms = " ".join(facts.index_terms(record["title"]))
        if passage_association:
            db.execute(
                "INSERT INTO passage_terms(rowid,title,body) VALUES(?,?,?)",
                (locator, title_terms, " ".join(facts.index_terms(source))),
            )
        for span in facts.event_spans(source, record.get("blocks")):
            text = source[span.start:span.end]
            labels = facts.predicates(f"{span.context}\n{text}")
            keys: dict[str, tuple[int, int]] = {primary: (TOPIC, -1)} if primary else {}
            found = matcher.find(text)
            for parts, position in found.items():
                # Ambiguous short labels are useful query aliases, but weak join keys.
                if len(aliases[parts]) == 1:
                    key = next(iter(aliases[parts]))
                    role = SUBJECT if position < 2 else MENTION
                    keys.setdefault(key, (role, position))
            for parts in facts.explicit_names(text):
                if parts not in aliases:
                    key = facts.key_for(parts)
                    keys.setdefault(key, (MENTION, -1))
                    seen_names[key] = None
            event = db.execute(
                "INSERT INTO events "
                "(locator_id,start,end,kind,section,context,text,predicates,year)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (locator, span.start, span.end, span.kind, span.section, span.context, text,
                 " ".join(labels), facts.has_year(text)),
            ).lastrowid
            db.execute(
                "INSERT INTO event_terms (rowid,title,section,body,predicates) VALUES (?,?,?,?,?)",
                (event, title_terms, " ".join(facts.index_terms(span.section)),
                 " ".join(facts.index_terms(f"{span.context}\n{text}")), " ".join(labels)),
            )
            if primary:
                db.executemany(
                    "INSERT OR IGNORE INTO reference_edges VALUES (?,?,?,?,?,?,?,?)",
                    ((event, *edge) for edge in event_links.references(
                        text, span.start, primary, found, aliases,
                    )),
                )
            db.executemany(
                "INSERT INTO roles VALUES (?,?,?,?)",
                ((event, key, role, position) for key, (role, position) in keys.items()),
            )
    db.executemany(
        "INSERT INTO aliases VALUES (?,?)",
        ((facts.key_for(parts), key) for parts, keys in aliases.items() for key in keys),
    )
    db.executemany("INSERT OR IGNORE INTO aliases VALUES (?,?)", ((key, key) for key in seen_names))
    db.execute(
        "INSERT INTO entities SELECT entity,COUNT(DISTINCT locator_id),"
        "COUNT(DISTINCT CASE WHEN role=? THEN locator_id END) "
        "FROM roles JOIN events ON events.id=roles.event_id GROUP BY entity",
        (TOPIC,),
    )


def rebuild(wiki: Path, *, passage_association: bool | None = None) -> dict[str, int | float]:
    """Publish a complete relational projection after checking its source revision."""
    if __package__:
        from .semantic_links import project
    else:
        from semantic_links import project

    started = perf_counter()
    wiki = wiki.resolve()
    if passage_association is None:
        passage_association = passage_association_enabled(wiki)
    with publication_view(wiki):
        catalog = catalog_revision(wiki)
        records = list(_published_records(wiki))
    destination = index_path(wiki)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".events-", suffix=".sqlite3", dir=destination.parent)
    os.close(fd)
    temporary = Path(filename)
    counts = {}
    try:
        with closing(sqlite3.connect(temporary)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(_SCHEMA + event_links.SCHEMA)
            if passage_association:
                db.executescript(_ASSOCIATION_SCHEMA)
            _insert(db, records, passage_association=passage_association)
            db.execute("INSERT INTO metadata VALUES (?)", (catalog,))
            version = ASSOCIATION_VERSION if passage_association else _VERSION
            db.execute(f"PRAGMA user_version={version}")
            counts = {
                **project(db, wiki),
                **event_paths.build(db),
                "locators": db.execute("SELECT COUNT(*) FROM locators").fetchone()[0],
                "references": db.execute("SELECT COUNT(*) FROM reference_edges").fetchone()[0],
                "events": db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                "entities": db.execute("SELECT COUNT(*) FROM entities").fetchone()[0],
            }
        with publication_view(wiki):
            if catalog_revision(wiki) != catalog:
                raise ValueError("Sources changed while building the event index.")
            os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return {**counts, "seconds": round(perf_counter() - started, 3)}


@contextmanager
def current_index(wiki: Path) -> Iterator[sqlite3.Connection | None]:
    path = index_path(wiki.resolve())
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] not in _READABLE_VERSIONS:
            yield None
            return
        stamp = db.execute("SELECT catalog FROM metadata").fetchone()
        if not stamp or stamp[0] != catalog_revision(wiki):
            yield None
            return
        db.row_factory = sqlite3.Row
        yield db
