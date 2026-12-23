"""Compile a multilingual, source-bound directed relation index."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import unicodedata
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
from time import perf_counter

if __package__:
    from .directed_extract import extract
    from .directed_mentions import aliases, mentions
    from .event_facts import event_spans, index_terms, title_aliases
    from .event_index import _published_records
    from .retrieval_index import catalog_revision
    from .source_versions import publication_view
else:
    from directed_extract import extract
    from directed_mentions import aliases, mentions
    from event_facts import event_spans, index_terms, title_aliases
    from event_index import _published_records
    from retrieval_index import catalog_revision
    from source_versions import publication_view

_VERSION = 2
_SCHEMA = """
CREATE TABLE metadata(
    catalog TEXT NOT NULL, version INTEGER NOT NULL, compiler TEXT NOT NULL, languages TEXT NOT NULL
);
CREATE TABLE source (
    id INTEGER PRIMARY KEY, locator TEXT NOT NULL UNIQUE,bundle TEXT NOT NULL,
    source_id TEXT NOT NULL,source_name TEXT NOT NULL,title TEXT NOT NULL,
    page_stamp TEXT NOT NULL, body_digest TEXT NOT NULL, input_digest TEXT NOT NULL
);
CREATE TABLE syntax_unit(
    source INTEGER NOT NULL REFERENCES source(id), start INTEGER NOT NULL,
    lang TEXT NOT NULL, digest TEXT NOT NULL, tokens TEXT NOT NULL,
    PRIMARY KEY(source,start)
) WITHOUT ROWID;
CREATE TABLE relation(
    id INTEGER PRIMARY KEY, source INTEGER NOT NULL REFERENCES source(id),
    subject TEXT NOT NULL, subject_key TEXT NOT NULL,
    predicate TEXT NOT NULL, predicate_key TEXT NOT NULL, family TEXT NOT NULL,
    object TEXT NOT NULL, object_key TEXT NOT NULL,
    subject_type TEXT NOT NULL, object_type TEXT NOT NULL, direction TEXT NOT NULL,
    scope TEXT NOT NULL, negated INTEGER NOT NULL, start INTEGER NOT NULL,end INTEGER NOT NULL,
    excerpt TEXT NOT NULL,digest TEXT NOT NULL, witness TEXT NOT NULL
);
CREATE INDEX edges_source ON relation(source);
CREATE INDEX edges_subject ON relation(subject_key,source);
CREATE INDEX edges_object ON relation(object_key,source);
CREATE TABLE entity(key TEXT PRIMARY KEY, degree INTEGER NOT NULL, title_degree INTEGER NOT NULL);
CREATE TABLE source_alias(key TEXT NOT NULL, source INTEGER NOT NULL, PRIMARY KEY(key,source));
CREATE TABLE entity_mention(
    source INTEGER NOT NULL REFERENCES source(id), key TEXT NOT NULL,
    start INTEGER NOT NULL,end INTEGER NOT NULL,text TEXT NOT NULL,
    PRIMARY KEY(source,key,start,end)
) WITHOUT ROWID;
CREATE INDEX mentions_key ON entity_mention(key,source);
CREATE TABLE mention_stats(key TEXT PRIMARY KEY, degree INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE attributed_alias(
    source INTEGER NOT NULL REFERENCES source(id), key TEXT NOT NULL, canonical TEXT NOT NULL,
    start INTEGER NOT NULL,end INTEGER NOT NULL,excerpt TEXT NOT NULL,
    PRIMARY KEY(source,key,canonical,start,end)
) WITHOUT ROWID;
CREATE INDEX attributed_alias_key ON attributed_alias(key,canonical,source);
CREATE INDEX attributed_alias_canonical ON attributed_alias(canonical,key,source);
CREATE VIRTUAL TABLE edge_terms USING fts5(
    subject,predicate,object,title,excerpt,tokenize='porter unicode61'
);
"""
_CJK = re.compile(r"[\u3400-\u9fff]")


def key(value: str) -> str:
    text = "".join(
        char for char in unicodedata.normalize("NFKD", value).casefold()
        if not unicodedata.combining(char)
    )
    text = re.sub(r"^(?:the|a|an)\s+", "", text.strip())
    text = re.sub(r"'s\b|’s\b", "", text)
    return " ".join(re.findall(r"[^\W_]+", text))


def index_path(wiki: Path) -> Path:
    return wiki / "graph" / ".directed-relations.sqlite3"


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _language(text: str) -> str:
    return "zh" if len(_CJK.findall(text)) >= max(3, len(text) // 8) else "en"


def _source_units(
    changed: list[tuple[int, dict]], language: str,
) -> Iterator[tuple[str, tuple[int, int, str]]]:
    for number, row in changed:
        text = row["text"]
        for span in event_spans(text, row.get("blocks")):
            body = text[span.start:span.end]
            if _language(body) == language:
                yield body, (number, span.start, span.section)


def _reuse(db: sqlite3.Connection, path: Path, compiler: str) -> set[int]:
    if not path.is_file():
        return set()
    db.execute("ATTACH DATABASE ? AS previous", (path.as_uri() + "?mode=ro",))
    columns = {col[1] for col in db.execute("PRAGMA previous.table_info(metadata)")}
    if "compiler" not in columns or db.execute(
        "SELECT version,compiler FROM previous.metadata",
    ).fetchone() != (_VERSION, compiler):
        return set()
    db.execute("CREATE TEMP TABLE reused(new_id INTEGER PRIMARY KEY, old_id INTEGER UNIQUE)")
    db.execute(
        """INSERT INTO reused
           SELECT n.id,p.id FROM main.source AS n JOIN previous.source AS p ON p.locator=n.locator
           WHERE p.input_digest=n.input_digest AND p.title=n.title""",
    )
    db.execute(
        """INSERT INTO main.relation
           SELECT NULL,m.new_id,r.subject,r.subject_key,r.predicate,r.predicate_key,r.family,
                  r.object,r.object_key,r.subject_type,r.object_type,r.direction,r.scope,r.negated,
                  r.start,r.end,r.excerpt,r.digest,r.witness
           FROM previous.relation AS r JOIN reused AS m ON m.old_id=r.source ORDER BY r.id""",
    )
    db.execute(
        """INSERT INTO main.edge_terms
           SELECT t.subject,t.predicate,t.object,t.title,t.excerpt FROM previous.relation AS r
           JOIN reused AS m ON m.old_id=r.source
           JOIN previous.edge_terms AS t ON t.rowid=r.id ORDER BY r.id""",
    )
    db.execute(
        """INSERT INTO entity_mention
           SELECT m.new_id,t.key,t.start,t.end,t.text FROM previous.entity_mention AS t
           JOIN reused AS m ON m.old_id=t.source""",
    )
    db.execute(
        """INSERT INTO attributed_alias
           SELECT m.new_id,t.key,t.canonical,t.start,t.end,t.excerpt
           FROM previous.attributed_alias AS t JOIN reused AS m ON m.old_id=t.source""",
    )
    db.execute(
        """INSERT INTO syntax_unit
           SELECT m.new_id,t.start,t.lang,t.digest,t.tokens
           FROM previous.syntax_unit AS t JOIN reused AS m ON m.old_id=t.source""",
    )
    return {row[0] for row in db.execute("SELECT new_id FROM reused")}


def rebuild(wiki: Path, languages: tuple[str, ...] = ("en", "zh")) -> dict:
    """Process every published locator and atomically publish its verified predicates."""
    import spacy

    wiki = wiki.resolve()
    started = perf_counter()
    with publication_view(wiki):
        catalog = catalog_revision(wiki)
        records = list(_published_records(wiki))
    model_names = {"en": "en_core_web_sm", "zh": "zh_core_web_sm"}
    models = {
        language: f"{model_names[language]} {version(model_names[language])}"
        for language in languages
    }
    digest = hashlib.sha256(json.dumps([version("spacy"), models], sort_keys=True).encode())
    for filename in (
        "directed_extract.py", "directed_index.py", "directed_mentions.py", "event_facts.py",
    ):
        digest.update(Path(__file__).with_name(filename).read_bytes())
    compiler = digest.hexdigest()
    destination = index_path(wiki)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, pending = tempfile.mkstemp(prefix=".directed-", suffix=".sqlite3", dir=destination.parent)
    os.close(fd)
    temporary = Path(pending)
    total = 0
    units = 0
    try:
        with closing(sqlite3.connect(temporary.as_uri(), uri=True)) as db, db:
            db.executescript(_SCHEMA)
            db.execute(
                "INSERT INTO metadata VALUES(?,?,?,?)",
                (catalog, _VERSION, compiler, json.dumps(languages)),
            )
            for number, row in enumerate(records, 1):
                body_digest = _sha(row["text"])
                input_digest = _sha(json.dumps([body_digest, row.get("blocks")], sort_keys=True))
                db.execute("INSERT INTO source VALUES (?,?,?,?,?,?,?,?,?)", (
                    number, row["id"], row["bundle"], row["source_id"], row["source_name"],
                    row["title"], row["page_stamp"], body_digest, input_digest,
                ))
                title_keys = {key(row["title"])}
                if _language(row["title"]) == "en":
                    title_keys.update(key(" ".join(parts)) for parts in title_aliases(row["title"]))
                db.executemany("INSERT INTO source_alias VALUES (?,?)",
                               ((alias, number) for alias in sorted(title_keys) if alias))
            reused = _reuse(db, destination, compiler)
            changed = [(i, row) for i, row in enumerate(records, 1) if i not in reused]
            total = db.execute("SELECT count(*) FROM relation").fetchone()[0]
            for language in languages:
                if not changed:
                    break
                model = spacy.load(model_names[language])
                largest = max((len(row["text"]) for row in records), default=0)
                model.max_length = max(1_000_000, largest)
                stage = total
                print(f"{language}: parsing source units", file=sys.stderr, flush=True)
                for doc, (number, start, scope) in model.pipe(
                    _source_units(changed, language), as_tuples=True, batch_size=128,
                ):
                    units += 1
                    row = records[number - 1]
                    original = row["text"]
                    # Preserve the small model's dependency tree once. The source digest
                    # and relative offsets make later projections independently verifiable.
                    tokens = [
                        (t.idx, len(t.text), t.head.i, t.dep_, t.pos_, t.lemma_, t.ent_type_,
                         t.ent_iob_, t.is_sent_start)
                        for t in doc
                    ]
                    db.execute(
                        "INSERT INTO syntax_unit VALUES (?,?,?,?,?)",
                        (number, start, language, _sha(doc.text),
                         json.dumps(tokens, ensure_ascii=False, separators=(",", ":"))),
                    )
                    names = mentions(doc, start)
                    db.executemany(
                        "INSERT OR IGNORE INTO entity_mention VALUES (?,?,?,?,?)",
                        ((number, name_key, name.start, name.end, name.text)
                         for name in names if (name_key := key(name.text))),
                    )
                    for canonical, alias in aliases(doc.text, start, names):
                        left, right = key(canonical.text), key(alias.text)
                        if left and right and left != right:
                            db.execute(
                                "INSERT OR IGNORE INTO attributed_alias VALUES (?,?,?,?,?,?)",
                                (number, right, left, canonical.start, alias.end,
                                 original[canonical.start:alias.end]),
                            )
                    for claim in extract(doc, start, row["title"]):
                        parts = (
                            claim.subject, claim.predicate, claim.object, claim.clause,
                            *claim.conditions,
                        )
                        if any(
                            not 0 <= part.start < part.end <= len(original)
                            or original[part.start:part.end] != part.text for part in parts
                        ):
                            raise ValueError("Parser emitted a span outside the source")
                        subject, target = key(claim.subject_hint), key(claim.object_hint)
                        if not subject or not target or subject == target:
                            continue
                        values = (
                            number, claim.subject.text, subject, claim.predicate.text,
                            claim.key, claim.family, claim.object.text, target,
                            claim.subject_type, claim.object_type, claim.direction, scope,
                            claim.negated, claim.clause.start, claim.clause.end,
                            claim.clause.text, _sha(claim.clause.text),
                            json.dumps(asdict(claim), ensure_ascii=False),
                        )
                        cursor = db.execute(
                            "INSERT INTO relation VALUES (NULL," + ",".join("?" for _ in values)
                            + ")", values,
                        )
                        fields = (
                            claim.subject_hint, claim.key + " " + claim.predicate.text,
                            claim.object_hint, row["title"], claim.clause.text,
                        )
                        db.execute("INSERT INTO edge_terms VALUES (?,?,?,?,?)",
                                   tuple(" ".join(index_terms(value)) for value in fields))
                        if cursor.lastrowid != total + 1:
                            raise ValueError("Unaligned lexical relation index")
                        total += 1
                    if units % 8000 == 0:
                        print(f"{units} units, {total} directional relations",
                              file=sys.stderr, flush=True)
                print(f"{language}: {total-stage} new relations", file=sys.stderr, flush=True)
            db.execute(
                """INSERT INTO entity
                   WITH occurrences AS (
                       SELECT subject_key AS key,source,0 AS title FROM relation
                       UNION ALL SELECT object_key,source,0 FROM relation
                       UNION ALL SELECT key,source,1 FROM source_alias
                   )
                   SELECT key,count(DISTINCT source),sum(title) FROM occurrences GROUP BY key"""
            )
            db.execute("INSERT INTO mention_stats SELECT key,count(DISTINCT source) "
                       "FROM entity_mention GROUP BY key")
            represented = db.execute("SELECT count(DISTINCT source) FROM relation").fetchone()[0]
            mention_count = db.execute("SELECT count(*) FROM entity_mention").fetchone()[0]
            alias_count = db.execute("SELECT count(*) FROM attributed_alias").fetchone()[0]
        with publication_view(wiki):
            if catalog != catalog_revision(wiki):
                raise ValueError("Sources changed before publication of relation index")
            os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return {
        "locators": len(records), "participating_locators": represented,
        "reused_locators": len(reused),
        "source_units": units, "relations": total, "mentions": mention_count,
        "explicit_aliases": alias_count, "models": models,
        "seconds": round(perf_counter() - started, 3), "bytes": destination.stat().st_size,
    }


def refresh_enabled(wiki: Path) -> dict | None:
    """Refresh the relation index during normal index maintenance once enabled."""
    path = index_path(wiki.resolve())
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        columns = {column[1] for column in db.execute("PRAGMA table_info(metadata)")}
        languages = tuple(json.loads(db.execute("SELECT languages FROM metadata").fetchone()[0])) \
            if "languages" in columns else ("en", "zh")
    return rebuild(wiki, languages)


@contextmanager
def current(wiki: Path) -> Iterator[sqlite3.Connection | None]:
    path = index_path(wiki.resolve())
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        metadata = db.execute("SELECT catalog,version FROM metadata").fetchone()
        if metadata != (catalog_revision(wiki), _VERSION):
            yield None
            return
        db.row_factory = sqlite3.Row
        yield db


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wiki", type=Path)
    parser.add_argument("--language", choices=("en", "zh"), action="append")
    args = parser.parse_args()
    print(json.dumps(rebuild(args.wiki, tuple(args.language or ("en", "zh"))),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
