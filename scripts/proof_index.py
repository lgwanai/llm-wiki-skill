"""Index compiled evidence fields and verify exact, fully bound lookups."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from collections.abc import Iterator
from contextlib import closing, contextmanager
from html import escape
from pathlib import Path

if __package__:
    from .event_facts import index_terms
    from .event_index import _published_records
    from .evidence_hops import explicit_goals
    from .proof_schema import FIELDS, VERSION
    from .query_display import local_citation_targets, source_link
    from .retrieval_index import catalog_revision, page_revision
    from .source_versions import active_source, publication_view
else:
    from event_facts import index_terms
    from event_index import _published_records
    from evidence_hops import explicit_goals
    from proof_schema import FIELDS, VERSION
    from query_display import local_citation_targets, source_link
    from retrieval_index import catalog_revision, page_revision
    from source_versions import active_source, publication_view

_LABELS = {
    "责任人": "owner", "维护人": "owner", "前置条件": "requirement", "进入条件": "requirement",
    "所需材料": "requirement", "验收条件": "acceptance", "通过标准": "acceptance",
    "退出条件": "acceptance", "交付物": "deliverable",
}
_QUESTION = re.compile(
    rf"^([^？！。?;；]+?)的({'|'.join(_LABELS)})(?:是什么|是谁|有哪些)[？?。]?$",
)
_CONDITIONAL = re.compile(
    r"如果|除非|仅限|例外|不得|禁止|必须|前提|条件|"
    r"\b(?:unless|only|except|required|must|cannot|if)\b", re.I,
)
_SCHEMA = """
CREATE TABLE metadata(catalog TEXT NOT NULL, version INTEGER NOT NULL);
CREATE TABLE source(
    locator TEXT PRIMARY KEY,bundle TEXT NOT NULL,source_id TEXT NOT NULL,
    source_name TEXT NOT NULL,title TEXT NOT NULL,page_stamp TEXT NOT NULL,
    length INTEGER NOT NULL,digest TEXT NOT NULL
);
CREATE TABLE proof(
    id INTEGER PRIMARY KEY,locator TEXT NOT NULL REFERENCES source(locator),
    subject TEXT NOT NULL,subject_key TEXT NOT NULL,field TEXT NOT NULL,
    value TEXT NOT NULL,value_key TEXT NOT NULL,qualifier TEXT NOT NULL,
    start INTEGER NOT NULL,end INTEGER NOT NULL,digest TEXT NOT NULL,text TEXT NOT NULL
);
CREATE INDEX proof_binding ON proof(subject_key,field);
CREATE VIRTUAL TABLE proof_terms USING fts5(subject,predicate,body);
"""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _key(text: str) -> str:
    return re.sub(r"[^\w]", "", unicodedata.normalize("NFKC", text).casefold())


def index_path(wiki: Path) -> Path:
    return wiki / "graph" / ".compiled-proofs.sqlite3"


def _verified(fact: dict, original: dict) -> None:
    if fact["bundle"] != original["bundle"] or fact["field"] not in FIELDS:
        raise ValueError("Invalid proof source or field")
    start, end = fact["start"], fact["end"]
    if not 0 <= start < end <= len(original["text"]):
        raise ValueError("Proof offsets are outside their original source")
    witness = original["text"][start:end]
    if witness != fact["text"] or _sha(witness) != fact["digest"]:
        raise ValueError("Proof text differs from its original source")
    if (fact["subject"] != original["title"] and fact["subject"] not in witness
            or not fact["value"] or fact["value"] not in witness
            or fact["qualifier"] not in witness):
        raise ValueError("Proof fields lack original witnesses")


def rebuild(wiki: Path, compiled: Path) -> dict:
    wiki = wiki.resolve()
    data = json.loads(compiled.read_bytes())
    with publication_view(wiki):
        catalog = catalog_revision(wiki)
        if (data["wiki"], data["catalog"], data["version"]) != (str(wiki), catalog, VERSION):
            raise ValueError("Proof file does not match the active source catalogue")
        records = {row["id"]: row for row in _published_records(wiki)}
    destination = index_path(wiki)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".proofs-", suffix=".sqlite3", dir=destination.parent)
    os.close(fd)
    temp = Path(name)
    count = 0
    try:
        with closing(sqlite3.connect(temp)) as db, db:
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO metadata VALUES (?,?)", (catalog, VERSION))
            for fact in data["facts"]:
                original = records[fact["locator"]]
                _verified(fact, original)
                db.execute(
                    "INSERT OR IGNORE INTO source VALUES (?,?,?,?,?,?,?,?)",
                    (fact["locator"], original["bundle"], original["source_id"],
                     original["source_name"], original["title"], original["page_stamp"],
                     len(original["text"]), _sha(original["text"])),
                )
                cursor = db.execute(
                    """INSERT INTO proof(locator,subject,subject_key,field,value,value_key,
                       qualifier,start,end,digest,text) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (fact["locator"], fact["subject"], _key(fact["subject"]), fact["field"],
                     fact["value"], _key(fact["value"]), fact["qualifier"], fact["start"],
                     fact["end"], fact["digest"], fact["text"]),
                )
                db.execute(
                    "INSERT INTO proof_terms(rowid,subject,predicate,body) VALUES (?,?,?,?)",
                    (cursor.lastrowid, " ".join(index_terms(fact["subject"])),
                     " ".join(index_terms(FIELDS[fact["field"]])),
                     " ".join(index_terms(fact["text"]))),
                )
                count += 1
            documents = db.execute("SELECT count(*) FROM source").fetchone()[0]
        with publication_view(wiki):
            if catalog != catalog_revision(wiki):
                raise ValueError("Active source catalogue changed during index construction")
            os.replace(temp, destination)
    finally:
        temp.unlink(missing_ok=True)
    return {"facts": count, "source_locators": documents, "catalog": catalog}


@contextmanager
def current(wiki: Path) -> Iterator[sqlite3.Connection | None]:
    path = index_path(wiki.resolve())
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        row = db.execute("SELECT catalog,version FROM metadata").fetchone()
        if row != (catalog_revision(wiki), VERSION):
            yield None
            return
        db.row_factory = sqlite3.Row
        yield db


def ranked_candidates(wiki: Path, variants: list[str], limit: int = 12) -> list[dict]:
    """Offer evidence and a single exact subject-to-value dependency for selection."""
    tokens = list(dict.fromkeys(
        token for variant in variants[:3] for token in index_terms(variant)
    ))[:64]
    if not tokens or limit < 1:
        return []
    match = " OR ".join(f'"{token}"' for token in tokens)
    question_key = _key(variants[0])
    try:
        with current(wiki) as db:
            if db is None:
                return []
            rows = list(db.execute(
                """SELECT p.*,s.bundle,s.source_id,s.source_name,s.title,s.page_stamp
                    FROM proof_terms JOIN proof AS p ON p.id=proof_terms.rowid
                    JOIN source AS s USING(locator) WHERE proof_terms MATCH ?
                    ORDER BY bm25(proof_terms,4.0,2.5,1.0),p.id LIMIT ?""",
                (match, limit*3),
            ))
            def exact_subject(row: sqlite3.Row) -> bool:
                return len(row["subject_key"]) >= 4 and row["subject_key"] in question_key

            rows.sort(key=lambda row: not exact_subject(row))
            starts = {
                row["value_key"] for row in rows[:limit]
                if exact_subject(row) and len(row["value_key"]) >= 4
                and row["field"] in {"identity", "relationship", "location", "owner"}
            }
            linked = db.execute(
                """SELECT p.*,s.bundle,s.source_id,s.source_name,s.title,s.page_stamp
                    FROM json_each(?) AS k JOIN proof AS p ON p.subject_key=k.value
                    JOIN source AS s USING(locator) ORDER BY p.id LIMIT ?""",
                (json.dumps(sorted(starts)), limit),
            )
            unique: dict[str, dict] = {}
            for group, bound in ((rows[:4], False), (linked, True), (rows[4:], False)):
                for row in group:
                    unique.setdefault(row["locator"], {
                        **dict(row), "compiled_binding": bound or exact_subject(row),
                    })
            return list(unique.values())[:limit]
    except (OSError, sqlite3.Error):
        return []


def _goals(question: str) -> tuple[str, list[str]] | None:
    goals = explicit_goals(question, require_entire_question=True)
    if goals and all(goal.field in _LABELS for goal in goals):
        # All coordinated fields share the same subject.
        return goals[0].subject, [goal.field for goal in goals]
    if matched := _QUESTION.fullmatch(question):
        return matched[1], [matched[2]]
    return None


def _current_witness(wiki: Path, row: sqlite3.Row) -> str | None:
    path = wiki / f"{row['locator']}.md"
    if not path.resolve().is_relative_to(wiki) or page_revision(path) != row["page_stamp"]:
        return None
    if active_source(wiki, row["source_id"]).get("source_key") != row["bundle"]:
        return None
    page = path.read_text(encoding="utf-8")
    body = page.split("\n---\n", 1)[-1].lstrip("\n").partition("\n\n")[2]
    original = body[:row["length"]]
    text = original[row["start"]:row["end"]]
    if _sha(original) == row["source_digest"] and text == row["text"]:
        return text
    return None


def direct_answer(wiki: Path, project: Path, question: str) -> dict | None:
    """Render only complete, unambiguous, explicitly labeled evidence fields."""
    query = _goals(question)
    if query is None or not index_path(wiki).is_file():
        return None
    subject, labels = query
    try:
        with publication_view(wiki), current(wiki) as db:
            if db is None:
                return None
            result = []
            for label in labels:
                rows = list(db.execute(
                    """SELECT p.*,s.bundle,s.source_id,s.source_name,s.title,s.length,s.page_stamp,
                              s.digest AS source_digest
                       FROM proof AS p JOIN source AS s USING(locator)
                       WHERE subject_key=? AND field=? ORDER BY p.id""",
                    (_key(subject), _LABELS[label]),
                ))
                if len({row["value_key"] for row in rows}) != 1 or any(
                    row["qualifier"] or _CONDITIONAL.search(row["text"].replace(label, "", 1))
                    for row in rows
                ):
                    return None
                # Require an explicit original label. The model field alone is a search hint.
                row = next((
                    row for row in rows if (
                        _key(row["title"]) == _key(subject) or re.search(
                            rf"{re.escape(row['subject'])}\s*(?:的)?\s*{label}", row["text"],
                        )
                    ) and re.search(
                        rf"(?:{label}[：:]|\|\s*{label}\s*\|)\s*{re.escape(row['value'])}",
                        row["text"],
                    )
                ), None)
                if row is None or not (text := _current_witness(wiki, row)):
                    return None
                source = {
                    "id": row["locator"], "path": str(wiki / f"{row['locator']}.md"),
                    "citation_title": row["title"], "source_id": row["source_id"],
                }
                targets = local_citation_targets([source], project)
                if f"/{source['id']}.md" not in targets:
                    return None
                result.append((text, source_link(source, targets), source))
    except (OSError, ValueError, sqlite3.Error):
        return None
    lines = []
    for quote, link, _ in result:
        literal = re.sub(r"([\\`*_\[\]])", r"\\\1", escape(" ".join(quote.split()), quote=False))
        lines.append(f"- {literal} {link}")
    answer = "\n".join(lines)
    sources = [source for _, _, source in result]
    return {
        "query": question, "retrieval_query": question, "format": "markdown", "mode": "agent",
        "answer": answer, "answer_text": answer, "pages_searched": len(sources),
        "sources": [source["id"] for source in sources], "source_details": sources,
        "images": [], "visuals": [], "retrieval_strategy": "compiled_proof",
        "direct_answer": True,
        "verification": {"status": "pass", "method": "compiled_original_fields"},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wiki", type=Path)
    parser.add_argument("compiled", type=Path)
    args = parser.parse_args()
    print(json.dumps(rebuild(args.wiki, args.compiled), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
