"""Local, derived first-pass search and evidence projections for an OKF Wiki."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path

_VERSION = 4
_LEGACY_VERSION = 3
_TOKENS = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")
_RAW_IDENTIFIER = re.compile(r"\b([a-z][a-z0-9]+)[-–－](\d+)\b", re.I)
_RAW_FILLERS = re.compile(
    r"有什么区别|分别|需要|怎样|什么|哪些|如何|的是|的|"
    r"\b(?:a|after|and|are|does|how|is|it|off|the|was|what|which|would)\b", re.I,
)
_RESERVED = {"index.md", "log.md"}
EvidenceRevision = tuple[Path, int, int, int, int]


def index_path(wiki_dir: Path) -> Path:
    return wiki_dir / "graph" / ".retrieval.sqlite3"


def _tokens(text: str) -> Iterable[str]:
    for match in _TOKENS.finditer(text.casefold()):
        token = match[0]
        if "一" <= token[0] <= "鿿" and len(token) > 1:
            for offset in range(len(token) - 1):
                yield token[offset : offset + 2]
        else:
            yield token


def page_revision(path: Path) -> str:
    stat = path.stat()
    return f"{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}"


def _reader(wiki_dir: Path) -> sqlite3.Connection:
    path = index_path(wiki_dir)
    if not path.is_file():
        raise FileNotFoundError(path)
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
    if db.execute("PRAGMA user_version").fetchone()[0] not in {_LEGACY_VERSION, _VERSION}:
        db.close()
        raise sqlite3.DatabaseError("Unsupported retrieval cache version")
    return db


def candidate_paths(
    wiki_dir: Path, revisions: dict[str, str], terms: list[str], limit: int,
) -> set[str] | None:
    """Return broad ranked candidates, plus files that changed since indexing."""
    tokens = list(dict.fromkeys(token for term in terms for token in _tokens(term)))[:64]
    if not tokens:
        return None
    try:
        with closing(_reader(wiki_dir)) as db:
            manifest = dict(db.execute("SELECT path, revision FROM pages"))
            changed = {
                path for path, revision in revisions.items() if manifest.get(path) != revision
            }
            if len(changed) > max(16, len(revisions) // 20):
                return None
            expression = " OR ".join(f'"{token}"' for token in tokens)
            rows = db.execute(
                """SELECT pages.path FROM page_terms JOIN pages ON page_terms.rowid = pages.id
                   WHERE page_terms MATCH ?
                   ORDER BY bm25(page_terms, 4.0, 1.0), pages.id LIMIT ?""",
                (expression, limit),
            )
            return changed | {path for (path,) in rows if path in revisions}
    except (OSError, sqlite3.Error):
        return None


def _evidence_key(revision: EvidenceRevision) -> tuple[str, int, int, int, int]:
    path, *stamp = revision
    return str(path), *stamp


def catalog_revision(wiki_dir: Path) -> str:
    directory = wiki_dir / "source" / "evidence" / ".active"
    try:
        stat = directory.stat()
    except FileNotFoundError:
        return ""
    return f"{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_ino}"


def _raw_tokens(value: str) -> Iterable[str]:
    yield from _tokens(value)
    for match in _RAW_IDENTIFIER.finditer(value):
        yield f"{match[1].casefold()}{match[2]}"


def _block_tokens(value: str) -> Iterable[str]:
    normalized = unicodedata.normalize("NFKD", value).casefold()
    folded = "".join(char for char in normalized if not unicodedata.combining(char))
    for match in re.finditer(r"[\u3400-\u9fff]+|[^\W_]+", folded):
        token = match[0]
        if "㐀" <= token[0] <= "鿿" and len(token) > 1:
            yield from (token[i:i + 2] for i in range(len(token) - 1))
        else:
            yield token
    for match in _RAW_IDENTIFIER.finditer(folded):
        yield f"{match[1]}{match[2]}"


def raw_candidates(
    wiki_dir: Path, variants: list[str], limit: int = 24, *,
    bundles: tuple[str, ...] | None = None,
) -> list[dict]:
    """Rank source locators using native postings, without walking compiled pages."""
    tokens = list(dict.fromkeys(
        token for variant in variants for token in _raw_tokens(_RAW_FILLERS.sub(" ", variant))
        if len(token) > 1
    ))[:72]
    if not tokens or bundles == ():
        return []
    expression = " OR ".join(f'"{token}"' for token in tokens)
    identifiers = [f'{m[1].casefold()}{m[2]}' for m in _RAW_IDENTIFIER.finditer(variants[0])]
    acronyms = [
        match.casefold() for match in re.findall(r"\b[A-Z][A-Z0-9]{2,}\b", variants[0])
        if match.casefold() in tokens
    ]
    anchors = identifiers or acronyms
    if anchors:
        anchors_expression = " OR ".join(f'"{anchor}"' for anchor in anchors)
        expression = f"({anchors_expression}) AND ({expression})"
    try:
        with closing(_reader(wiki_dir)) as db:
            catalog = db.execute("SELECT revision FROM raw_catalog").fetchone()
            if not catalog or catalog[0] != catalog_revision(wiki_dir):
                return []
            db.row_factory = sqlite3.Row
            scope = " AND l.bundle IN (SELECT value FROM json_each(?))" if bundles else ""
            restrict = "JOIN raw_locators l ON l.id=raw_terms.rowid" if bundles else ""
            params = (expression, json.dumps(bundles), limit) if bundles else (expression, limit)
            rows = db.execute(
                f"""WITH hits AS (
                      SELECT raw_terms.rowid AS rid, bm25(raw_terms,4.5,3.5,1.0) AS weight
                      FROM raw_terms {restrict} WHERE raw_terms MATCH ? {scope}
                      ORDER BY weight,rid LIMIT ?
                    )
                    SELECT l.bundle,l.locator,l.source_id,l.source_name,l.title,l.page_stamp,
                           hits.weight AS rank
                    FROM hits JOIN raw_locators l ON l.id=hits.rid
                    ORDER BY hits.weight,hits.rid""",
                params,
            )
            return [dict(row) for row in rows]
    except (OSError, sqlite3.Error):
        return []


def block_candidates(
    wiki_dir: Path, variants: list[str], limit: int = 24, *,
    bundles: tuple[str, ...] | None = None,
    nearby: tuple[str, ...] = (),
) -> list[dict]:
    """Rank leaf blocks and return one match per parent locator with source offsets."""
    terms = list(dict.fromkeys(
        token for variant in variants for token in _block_tokens(_RAW_FILLERS.sub(" ", variant))
        if len(token) > 1
    ))[:72]
    if not terms or bundles == ():
        return []
    try:
        with closing(_reader(wiki_dir)) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != _VERSION:
                return []
            catalog = db.execute("SELECT revision FROM raw_catalog").fetchone()
            if not catalog or catalog[0] != catalog_revision(wiki_dir):
                return []
            db.row_factory = sqlite3.Row
            scope = " AND l.bundle IN (SELECT value FROM json_each(?))" if bundles else ""
            expression = " OR ".join(f'"{term}"' for term in terms)
            if nearby:
                focus = " ".join(f'"{term}"' for term in dict.fromkeys(
                    token for word in nearby for token in _block_tokens(word)
                ))
                if focus:
                    expression = f"NEAR({focus}, 5) AND ({expression})"
            ceiling = max(limit * 12, limit)
            restrict = (
                "JOIN source_blocks b ON b.id=block_terms.rowid "
                "JOIN raw_locators l ON l.id=b.parent"
                if bundles else ""
            )
            params = (expression, json.dumps(bundles), ceiling) if bundles else (
                expression, ceiling,
            )
            rows = db.execute(
                f"""WITH hits AS (
                      SELECT block_terms.rowid AS bid, bm25(block_terms,2.4,1.4,1.0) AS weight
                      FROM block_terms {restrict} WHERE block_terms MATCH ? {scope}
                      ORDER BY weight,bid LIMIT ?
                    )
                   SELECT l.bundle, l.locator, l.source_id, l.source_name, l.title, l.page_stamp,
                          b.kind, b.start, b.end, b.section, b.context,
                          b.source_length, b.source_digest, hits.weight AS rank
                   FROM hits JOIN source_blocks b ON b.id = hits.bid
                   JOIN raw_locators l ON l.id = b.parent
                   ORDER BY hits.weight,hits.bid""",
                params,
            )
            parents = {}
            for row in rows:
                if row["locator"] not in parents:
                    parents[row["locator"]] = dict(row)
                if len(parents) >= limit:
                    break
            return list(parents.values())
    except (OSError, sqlite3.Error):
        return []


def ranked_source_locators(
    wiki_dir: Path, variants: list[str], limit: int, *,
    bundles: tuple[str, ...] | None = None,
) -> list[dict]:
    """Fuse parent and leaf indexes, keeping the strongest original source candidates."""
    scope = {} if bundles is None else {"bundles": bundles}
    leaves = block_candidates(wiki_dir, variants, limit, **scope)
    if not leaves:
        return []
    parents = raw_candidates(wiki_dir, variants, limit, **scope)
    hits = {item["locator"]: item for item in leaves}
    scores: dict[str, float] = {}
    for weight, ranked in ((1.0, parents), (1.0, leaves)):
        for rank, item in enumerate(ranked, start=1):
            key = item["locator"]
            hits.setdefault(key, item)
            scores[key] = scores.get(key, 0.0) + weight / (24 + rank)
    ordered = list(dict.fromkeys([
        *(item["locator"] for item in parents[:2]),
        *sorted(scores, key=lambda key: (-scores[key], key)),
    ]))[:limit]
    return [{**hits[key], "score": scores[key]} for key in ordered]


def source_candidates(
    wiki_dir: Path, variants: list[str], limit: int, *, guided: bool = False,
) -> list[dict]:
    """Combine event joins and direct source recall, with a revision-safe fallback."""
    if __package__:
        from .event_index import index_path as event_index_path
        from .event_query import search
    else:
        from event_index import index_path as event_index_path
        from event_query import search

    if not event_index_path(wiki_dir).is_file():
        return ranked_source_locators(wiki_dir, variants, limit)
    lexical = ranked_source_locators(wiki_dir, variants, max(30, limit * 2))
    if not lexical:
        lexical = raw_candidates(wiki_dir, variants, max(30, limit * 2))
    by_locator = {hit["locator"]: hit for hit in lexical}
    joined = search(wiki_dir, variants, list(by_locator), limit, guided=guided)
    if not joined:
        return ranked_source_locators(wiki_dir, variants, limit)
    return [{**by_locator.get(hit["locator"], {}), **hit} for hit in joined]


def read_evidence_projections(
    wiki_dir: Path, revisions: tuple[EvidenceRevision, ...]
) -> dict[Path, tuple[list[dict], dict[str, int]]]:
    """Load only verified revisions using one connection, even for a single source."""
    result = {}
    try:
        with closing(_reader(wiki_dir)) as db:
            for revision in revisions:
                row = db.execute(
                    """SELECT records, vocabulary FROM evidence WHERE path=?
                       AND modified=? AND changed=? AND size=? AND inode=?""",
                    _evidence_key(revision),
                ).fetchone()
                if row:
                    records, vocabulary = map(json.loads, row)
                    if isinstance(records, list) and isinstance(vocabulary, dict):
                        for record in records:
                            record["path"] = str(
                                revision[0].parent / "pages" / (Path(record["id"]).name + ".md")
                            )
                        result[revision[0]] = records, vocabulary
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        pass
    return result


def _write_page(db: sqlite3.Connection, path: Path, revision: str | None) -> None:
    previous = db.execute("SELECT id FROM pages WHERE path=?", (str(path),)).fetchone()
    if previous:
        db.execute("DELETE FROM page_terms WHERE rowid=?", previous)
        db.execute("DELETE FROM pages WHERE id=?", previous)
    if revision is None:
        return
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return
    title = re.search(r"(?m)^(?:title:\s*|#\s+)(.+)$", text)
    names = path.stem + " " + (title[1] if title else "")
    identifier = db.execute(
        "INSERT INTO pages (path, revision) VALUES (?, ?)", (str(path), revision)
    ).lastrowid
    db.execute(
        "INSERT INTO page_terms (rowid, names, body) VALUES (?, ?, ?)",
        (identifier, " ".join(_tokens(names)), " ".join(_tokens(text))),
    )


def _write_evidence(
    db: sqlite3.Connection, revision: EvidenceRevision, *, with_blocks: bool = True,
) -> None:
    if __package__:
        from .raw_evidence import _decode_evidence_bundle
    else:
        from raw_evidence import _decode_evidence_bundle

    records, vocabulary = _decode_evidence_bundle(revision[0])
    bundle = revision[0].parent
    _delete_raw_locators(db, "bundle", bundle.name, with_blocks=with_blocks)
    if records:
        db.execute(
            "INSERT OR REPLACE INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                *_evidence_key(revision),
                json.dumps(records, ensure_ascii=False, separators=(",", ":")),
                json.dumps(vocabulary, ensure_ascii=False, separators=(",", ":")),
            ),
        )
    for record in records:
        locator = str(record.get("id", ""))
        if not re.fullmatch(
            rf"source/evidence/{re.escape(bundle.name)}/pages/[\w.-]+", locator
        ):
            continue
        path = bundle / "pages" / f"{Path(locator).name}.md"
        try:
            stamp = page_revision(path)
        except OSError:
            continue
        headings = record.get("headings") or []
        source_name = str(record.get("source_name") or "")
        title = next(
            (str(h["title"]) for h in headings if h["level"] == 1),
            Path(source_name).stem,
        )
        rowid = db.execute(
            "INSERT INTO raw_locators (bundle, locator, source_id, source_name, title, page_stamp) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (bundle.name, locator, record.get("source_id"), source_name, title, stamp),
        ).lastrowid
        db.execute(
            "INSERT INTO raw_terms (rowid, names, headings, body) VALUES (?, ?, ?, ?)",
            (
                rowid, " ".join(_raw_tokens(f"{title} {source_name}")),
                " ".join(_raw_tokens(" ".join(str(h["title"]) for h in headings))),
                " ".join(_raw_tokens(str(record.get("text") or ""))),
            ),
        )
        if with_blocks and rowid is not None:
            _write_blocks(db, rowid, record, title or source_name)


def _write_blocks(db: sqlite3.Connection, parent: int, record: dict, title: str) -> None:
    if __package__:
        from .document_evidence import block_records
    else:
        from document_evidence import block_records

    text = record.get("text") or ""
    blocks = record.get("blocks")
    if blocks is None:
        blocks = block_records(text, code=bool(record.get("code_locator")))
    observations = record.get("reviewed_visual", "")
    leaves = [(block, text, record.get("text_sha256", "")) for block in blocks]
    if observations:
        leaves.extend(
            ({**block, "kind": "reviewed_visual"}, observations, "")
            for block in block_records(observations)
        )
    for block, source, digest in leaves:
        section = " / ".join(block["section"])
        original = source[block["start"]:block["end"]]
        row = db.execute(
            "INSERT INTO source_blocks "
            "(parent, kind, start, end, section, context, source_length, source_digest) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (parent, block["kind"], block["start"], block["end"], section,
             block["context"], len(source), digest),
        ).lastrowid
        db.execute(
            "INSERT INTO block_terms (rowid, names, headings, body) VALUES (?,?,?,?)",
            (row, " ".join(_block_tokens(title)), " ".join(_block_tokens(section)),
             " ".join(_block_tokens(f"{block['context']} {original}"))),
        )


def _delete_raw_locators(
    db: sqlite3.Connection, column: str, value: str, *, with_blocks: bool,
) -> None:
    # The two column names are fixed by the index's own publication paths.
    if column not in {"bundle", "source_id"}:
        raise ValueError("Unexpected source locator column")
    parent_ids = f"SELECT id FROM raw_locators WHERE {column} = ?"
    if with_blocks:
        db.execute(
            f"DELETE FROM block_terms WHERE rowid IN "
            f"(SELECT id FROM source_blocks WHERE parent IN ({parent_ids}))", (value,),
        )
        db.execute(f"DELETE FROM source_blocks WHERE parent IN ({parent_ids})", (value,))
    db.execute(
        f"DELETE FROM raw_terms WHERE rowid IN ({parent_ids})", (value,),
    )
    db.execute(f"DELETE FROM raw_locators WHERE {column} = ?", (value,))


def rebuild(
    wiki_dir: Path, revisions: dict[str, str], evidence: tuple[EvidenceRevision, ...],
) -> dict[str, int]:
    """Build a replacement offline, leaving the current cache intact until ready."""
    target = index_path(wiki_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".retrieval-", suffix=".sqlite3", dir=target.parent)
    os.close(fd)
    temporary = Path(filename)
    try:
        with closing(sqlite3.connect(temporary)) as db, db:
            db.executescript(
                """CREATE TABLE pages (id INTEGER PRIMARY KEY, path TEXT UNIQUE, revision TEXT);
                   CREATE VIRTUAL TABLE page_terms USING fts5(names, body);
                   CREATE TABLE evidence (
                       path TEXT PRIMARY KEY, modified INTEGER, changed INTEGER, size INTEGER,
                       inode INTEGER, records TEXT, vocabulary TEXT
                   );
                   CREATE TABLE raw_catalog (revision TEXT NOT NULL);
                   CREATE TABLE raw_locators (
                       id INTEGER PRIMARY KEY, bundle TEXT, locator TEXT, source_id TEXT,
                       source_name TEXT, title TEXT, page_stamp TEXT
                   );
                   CREATE INDEX raw_source_id ON raw_locators(source_id);
                   CREATE INDEX raw_bundle ON raw_locators(bundle);
                   CREATE VIRTUAL TABLE raw_terms USING fts5(names, headings, body);
                   CREATE TABLE source_blocks (
                       id INTEGER PRIMARY KEY, parent INTEGER NOT NULL, kind TEXT NOT NULL,
                       start INTEGER NOT NULL, end INTEGER NOT NULL, section TEXT NOT NULL,
                       context TEXT NOT NULL,
                       source_length INTEGER NOT NULL, source_digest TEXT NOT NULL
                   );
                   CREATE INDEX source_block_parent ON source_blocks(parent);
                   CREATE VIRTUAL TABLE block_terms USING fts5(names, headings, body);"""
            )
            for path, revision in revisions.items():
                _write_page(db, Path(path), revision)
            for revision in evidence:
                _write_evidence(db, revision)
            db.execute("INSERT INTO raw_catalog VALUES (?)", (catalog_revision(wiki_dir),))
            db.execute(f"PRAGMA user_version={_VERSION}")
            block_count = db.execute("SELECT count(*) FROM source_blocks").fetchone()[0]
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return {"pages": len(revisions), "source_bundles": len(evidence), "source_blocks": block_count}


def update_published(
    wiki_dir: Path, paths: Iterable[str], *, previous_catalog: str | None = None,
) -> None:
    """Refresh affected records after an authoritative publication commits."""
    if __package__:
        from .source_versions import read_json
    else:
        from source_versions import read_json

    path = index_path(wiki_dir)
    if not path.is_file():
        return
    published = tuple(paths)
    pages = [
        wiki_dir / relative for relative in published
        if relative.startswith("pages/") and relative.endswith(".md")
        and Path(relative).name not in _RESERVED
    ]
    pointer_root = "source/evidence/.active/"
    pointers = [wiki_dir / relative for relative in published if relative.startswith(pointer_root)]
    if not pages and not pointers:
        return
    try:
        with closing(sqlite3.connect(path, timeout=0.1)) as db, db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {_LEGACY_VERSION, _VERSION}:
                return
            with_blocks = version == _VERSION
            for page in pages:
                _write_page(db, page, page_revision(page) if page.is_file() else None)
            for pointer in pointers:
                key = str(read_json(pointer).get("source_key", ""))
                if re.fullmatch(r"[a-f0-9]{24}", pointer.stem):
                    _delete_raw_locators(db, "source_id", pointer.stem, with_blocks=with_blocks)
                    db.execute(
                        "DELETE FROM evidence WHERE path GLOB ? AND path != ?",
                        (
                            f"*/source/evidence/*-{pointer.stem}-*/evidence.jsonl",
                            str(pointer.parent.parent / key / "evidence.jsonl"),
                        ),
                    )
                if re.fullmatch(r"[^/\\]+-[a-f0-9]{24}-[a-f0-9]{32}", key):
                    evidence = pointer.parent.parent / key / "evidence.jsonl"
                    if evidence.is_file():
                        stat = evidence.stat()
                        revision = (
                            evidence, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino,
                        )
                        _write_evidence(db, revision, with_blocks=with_blocks)
            if pointers and previous_catalog is not None:
                db.execute(
                    "UPDATE raw_catalog SET revision=? WHERE revision=?",
                    (catalog_revision(wiki_dir), previous_catalog),
                )
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        # The next query checks authoritative file revisions and can use native search.
        return
