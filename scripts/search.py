#!/usr/bin/env python3
"""search.py — Wiki-native Hybrid Search for llm-wiki.

Karpathy/Rohit design: search compiled wiki pages (BM25 + metadata + graph),
not raw source chunks. No embeddings, no chunks, no rerankers — the wiki pages
are already structured knowledge units curated by the LLM during compile.

Streams:
- metadata: Search page frontmatter (aliases, keywords, questions, summary)
- bm25: Full-page BM25 keyword search with jieba Chinese segmentation
- visual: Search structured multimodal chart/diagram records and original assets
- graph: Entity-aware graph search with symbolic name matching + traversal
- table: BM25 search over DuckDB ledger tables
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from functools import cached_property, lru_cache
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).parent))
import yaml
from confidence import normalize_confidence
from config import get_wiki_dir
from source_versions import (
    atomic_bytes,
    consistent_read,
    current_compiled_table,
    publication_read_memo,
    publication_view,
)

WIKI_DIR = get_wiki_dir()
PAGES_DIR = WIKI_DIR / "pages"
GRAPH_DIR = WIKI_DIR / "graph"
ENTITIES_FILE = os.path.join(GRAPH_DIR, "entities.json")
EDGES_FILE = os.path.join(GRAPH_DIR, "edges.json")


@lru_cache(maxsize=1)
def _chinese_tokenizer() -> ModuleType | None:
    try:
        import jieba
    except ImportError:
        return None
    return jieba


def _load_jieba_entities() -> None:
    """Add Chinese entity names to jieba's dictionary for better tokenization."""
    jieba = _chinese_tokenizer()
    if jieba is None:
        return
    try:
        entities_path = Path(ENTITIES_FILE)
        if not entities_path.exists():
            return
        entities = json.loads(entities_path.read_text(encoding="utf-8"))
        for eid, data in entities.items():
            if not isinstance(data, dict):
                continue
            name = data.get("name", "")
            if name and any("一" <= c <= "鿿" for c in name):
                jieba.add_word(name, freq=100)
                if any("一" <= c <= "鿿" for c in eid):
                    jieba.add_word(eid, freq=80)
        _graph_name_terms.cache_clear()
    except Exception:
        pass  # Best-effort


# ── Module-level caches (invalidated when pages change) ──
_cache_marker: tuple[str, str] | None = None
_entities_cache: dict | None = None
_edges_cache: dict | list | None = None
_BM25_CACHE_FILE = WIKI_DIR / "graph" / ".bm25_index.json"
_METADATA_CACHE_FILE = WIKI_DIR / "graph" / ".metadata_index.json"
_CLAIM_CACHE_FILE = WIKI_DIR / "graph" / ".claim_index.json"
_VISUAL_CACHE_FILE = WIKI_DIR / "graph" / ".visual_index.json"
_BM25_CACHE_VERSION = 4
_METADATA_CACHE_VERSION = 5
_CLAIM_CACHE_VERSION = 2
_VISUAL_CACHE_VERSION = 1
_NATIVE_SCAN_MIN_PAGES = 128
_CLAIM_FIELD_WEIGHTS = {
    "subject": 2.4,
    "predicate": 3.0,
    "value": 1.7,
    "conditions": 2.0,
    "exceptions": 2.2,
    "audience": 2.2,
    "jurisdiction": 2.2,
    "footnotes": 1.2,
}


def _page_snapshot(pages_dir: str | Path) -> tuple[tuple[str, str], dict[str, str]]:
    """Fingerprint all native pages and reuse their revisions within a consistent read."""
    root = Path(pages_dir).resolve()
    memo = publication_read_memo(root.parent)
    key = ("page_snapshot", root)
    if memo is not None and key in memo:
        return memo[key]
    digest = hashlib.sha256()
    revisions = {}
    for path in _known_page_paths(root):
        try:
            stat = path.stat()
        except OSError:
            continue
        revision = f"{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}"
        revisions[str(path)] = revision
        digest.update(os.fsencode(path))
        digest.update(f"\0{revision}\0".encode())
    snapshot = (str(root), digest.hexdigest()), revisions
    if memo is not None:
        memo[key] = snapshot
    return snapshot


def _pages_signature(pages_dir: str | Path = PAGES_DIR) -> tuple[str, str]:
    return _page_snapshot(pages_dir)[0]


def _load_page_records(
    signature: tuple[str, str],
    cache_file: Path,
    version: int,
    build_records: Callable[[Path, Path], list[dict]],
) -> list[dict]:
    """Reuse records by exact page revision and remove records for deleted pages."""
    root = Path(signature[0])
    current_signature, revisions = _page_snapshot(root)
    payload = {}
    try:
        cached = json.loads(cache_file.read_bytes())
        if (
            isinstance(cached, dict)
            and cached.get("version") == version
            and isinstance(cached.get("items"), list)
        ):
            payload = cached
    except (ValueError, OSError):
        pass

    if payload.get("signature") == list(signature):
        items = payload["items"]
        if "file_revisions" in payload:
            return items
    else:
        previous_items: dict[str, list[dict]] = {}
        previous_revisions = payload.get("file_revisions", {})
        if previous_revisions:
            for item in payload["items"]:
                previous_items.setdefault(item["path"], []).append(item)
        items = []
        for path, revision in revisions.items():
            if previous_revisions.get(path) == revision:
                items.extend(previous_items.get(path, ()))
            else:
                items.extend(build_records(Path(path), root))

    if current_signature == signature:
        updated: dict = {"version": version}
        # Metadata's existing disk format includes root, while claims only use signature.
        if cache_file.name == _METADATA_CACHE_FILE.name:
            updated["root"] = str(root)
        updated.update(signature=signature, file_revisions=revisions, items=items)
        try:
            atomic_bytes(cache_file, json.dumps(updated, ensure_ascii=False).encode("utf-8"))
        except OSError:
            pass
    return items


def _pages_changed(pages_dir: str | Path = PAGES_DIR) -> bool:
    """Return whether the complete OKF concept fingerprint changed."""
    global _cache_marker
    marker = _pages_signature(pages_dir)
    if _cache_marker != marker:
        _cache_marker = marker
        return True
    return False


def _read_bm25_cache(signature: tuple[str, str], cache_file: Path) -> dict:
    try:
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    if (
        isinstance(payload, dict)
        and payload.get("version") == _BM25_CACHE_VERSION
        and payload.get("root") == signature[0]
        and isinstance(payload.get("docs"), dict)
    ):
        return payload
    return {}


def _load_entities() -> dict:
    global _entities_cache
    if _entities_cache is not None and not _pages_changed():
        return _entities_cache
    _entities_cache = _load_json(ENTITIES_FILE) if os.path.exists(ENTITIES_FILE) else {}
    if not isinstance(_entities_cache, dict):
        _entities_cache = {}
    _load_jieba_entities()
    return _entities_cache


def _load_edges() -> list:
    global _edges_cache
    if _edges_cache is not None and not _pages_changed():
        return _edges_cache
    data = _load_json(EDGES_FILE)
    _edges_cache = data.get("edges", []) if isinstance(data, dict) else []
    return _edges_cache


def _load_json(path: str) -> dict | list:
    if not os.path.exists(path):
        return {} if "entities" in path else {"edges": []}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {} if "entities" in path else {"edges": []}


def _load_json_safe(path: str, default: dict | list) -> dict | list:
    try:
        return _cached_json(*_graph_file_revision(path))
    except (json.JSONDecodeError, OSError):
        return default


def _graph_file_revision(path: str) -> tuple[str, int, int, int, int]:
    stat = Path(path).stat()
    return path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino


@lru_cache(maxsize=8)
def _cached_json(path: str, modified: int, changed: int, size: int, inode: int) -> dict | list:
    return json.loads(Path(path).read_bytes())


def _read_page_content(filepath: str) -> str:
    """Read a markdown page, stripping YAML frontmatter."""
    try:
        with open(filepath, encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return ""
    content = re.sub(r"^---\s*\n.*?\n---\s*\n", "", content, flags=re.DOTALL)
    return content


def _read_page_parts(filepath: str) -> tuple[dict, str]:
    """Read a page as (frontmatter dict, body text)."""
    try:
        raw = Path(filepath).read_text(encoding="utf-8")
    except OSError:
        return {}, ""
    if not raw.startswith("---"):
        return {}, raw
    lines = raw.split("\n")
    end = 0
    for i, line in enumerate(lines):
        if i > 0 and line.strip() == "---":
            end = i
            break
    if end <= 0:
        return {}, raw
    frontmatter_text = "\n".join(lines[1:end])
    try:
        frontmatter = yaml.load(
            frontmatter_text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader),
        ) or {}
        if not isinstance(frontmatter, dict):
            frontmatter = {}
    except Exception:
        frontmatter = {}
    return frontmatter, "\n".join(lines[end + 1 :])


def _markdown_sections(body: str) -> list[tuple[str, str]]:
    """Return heading-bounded virtual sections without changing page storage."""
    headings = list(re.finditer(r"^#{1,6}\s+(.+)$", body, re.MULTILINE))
    if not headings:
        return [("Document", body)] if body.strip() else []
    sections: list[tuple[str, str]] = []
    if body[: headings[0].start()].strip():
        sections.append(("Preamble", body[: headings[0].start()].strip()))
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(body)
        sections.append((heading.group(1).strip(), body[heading.start() : end].strip()))
    return sections


def _page_path_for_id(page_id: str, pages_dir: str | Path = PAGES_DIR) -> str:
    """Resolve an OKF Concept ID or unique filename stem."""
    from okf import find_concept

    path = find_concept(pages_dir, page_id)
    return str(path) if path else ""


def _known_page_paths(pages_dir: str | Path = PAGES_DIR) -> list[Path]:
    """Return all concept documents in the native OKF bundle."""
    from okf import iter_concepts

    return iter_concepts(pages_dir)


def _tokenize(text: str) -> list[str]:
    """Split text into tokens: jieba for Chinese, regex for English."""
    tokens: list[str] = []
    cjk_chars = sum(1 for c in text if "一" <= c <= "鿿")
    jieba = _chinese_tokenizer() if cjk_chars else None
    if jieba is not None:
        tokens.extend(w for w in jieba.cut(text) if len(w.strip()) > 1)
    else:
        tokens.extend(re.findall(r"[a-z0-9]+", text.lower()))
    # Extract English tokens if CJK content is mixed with English
    if cjk_chars > 0 and len(text) > cjk_chars * 1.5:
        tokens.extend(re.findall(r"[a-z0-9]+", text.lower()))
    return tokens


@lru_cache(maxsize=16_384)
def _stem(word: str) -> str:
    """Simple suffix-stripping stemmer. English only — CJK passed through."""
    if any("一" <= c <= "鿿" for c in word):
        return word
    if word.endswith("ing") and len(word) > 5:
        word = word[:-3]
    elif word.endswith("ed") and len(word) > 4:
        word = word[:-2]
    elif word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        word = word[:-1]
    elif word.endswith("ion") and len(word) > 5:
        word = word[:-3]
    return word


@lru_cache(maxsize=8192)
def _candidate_text(path: str, revision: str) -> tuple[str, str, str, bool]:
    """Read cheap lexical fields without tokenizing or parsing claims in frontmatter."""
    try:
        text = Path(path).read_text(encoding="utf-8").casefold()
    except (OSError, UnicodeError):
        return "", "", "", False
    if text.startswith("---\n"):
        metadata, separator, body = text[4:].partition("\n---\n")
        if not separator:
            metadata, body = "", text
    else:
        metadata, body = "", text
    lead_metadata = re.split(r"\n(?:claims|source_citations|visuals):", metadata, maxsplit=1)[0]
    title = re.search(r"^title:[ \t]*(.+)$", lead_metadata, re.MULTILINE)
    heading = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
    names = [Path(path).stem.casefold().replace("-", " ")]
    names.extend(match[1] for match in (title, heading) if match)
    return " ".join(names), lead_metadata, text, "![" in body or "\nvisuals:" in metadata


class _FocusedPage:
    def __init__(self, path: Path, root: Path) -> None:
        self.path = path
        self.root = root

    @cached_property
    def parts(self) -> tuple[dict, str]:
        return _read_page_parts(str(self.path))

    @cached_property
    def claims(self) -> list[tuple[dict, dict[str, str]]]:
        return _parsed_claims(self.path, self.root, self.parts)

    @cached_property
    def metadata(self) -> list[dict]:
        return _metadata_records(self.path, self.root, parts=self.parts)


@lru_cache(maxsize=768)
def _focused_page(path: str, root: Path, revision: str) -> _FocusedPage:
    return _FocusedPage(Path(path), root)


class FocusedSearch:
    """Detailed scorers share a bounded set of pages for one interactive search."""

    def __init__(
        self, root: Path, revisions: dict[str, str], terms: set[str], *, corpus_size: int
    ) -> None:
        self.root = root
        self.paths = tuple(revisions)
        self.pages = [_focused_page(path, root, revision) for path, revision in revisions.items()]
        self.terms = terms
        self.corpus_size = corpus_size

    @cached_property
    def bm25(self) -> tuple[dict, Counter, float]:
        docs = {
            str(page.path): _bm25_document(
                page.path, page.root, parts=page.parts, terms=self.terms
            )
            for page in self.pages
        }
        return _bm25_statistics(docs)

    @cached_property
    def claims(self) -> tuple[list[dict], Counter[str], dict[str, list[int]], list[str]]:
        @lru_cache(maxsize=4096)
        def matching_fields(text: str) -> Counter:
            return _term_statistics(text, self.terms)[0]

        items = []
        for page in self.pages:
            for item, source_fields in page.claims:
                text = item["text"].casefold()
                if any(term in text for term in self.terms):
                    tokens = matching_fields(text)
                    fields = {
                        name: counts
                        for name, value in source_fields.items()
                        if (counts := matching_fields(value))
                    }
                else:
                    tokens, fields = (), {}
                items.append({**item, "tokens": tokens, "fields": fields})
        return _claim_postings(items)

    @cached_property
    def metadata(self) -> list[dict]:
        return [item for page in self.pages for item in page.metadata]

    @cached_property
    def visuals(self) -> list[dict]:
        if self.corpus_size < _NATIVE_SCAN_MIN_PAGES:
            # Keep the existing small visual cache used by attachment-only imports.
            return _load_visual_index(self.root)
        return [
            item
            for page in self.pages
            for item in _visual_records_for_page(page.path, page.root, parts=page.parts)
        ]


def _literal_matches(root: Path, terms: list[str], timeout: float) -> set[str] | None:
    """Run native multi-pattern search as a shortlist filter when ripgrep is available."""
    if not terms or timeout <= 0 or any("\n" in term or "\r" in term for term in terms):
        return None
    try:
        found = subprocess.run(
            [
                "rg", "--no-config", "--hidden", "--no-ignore", "--glob", "*.md",
                "--ignore-case", "--fixed-strings", "--files-with-matches", "--null",
                "--file", "-", "--", ".",
            ],
            cwd=root,
            input=("\n".join(terms) + "\n").encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if found.returncode not in (0, 1):
        return None
    return {str(root / os.fsdecode(path)) for path in found.stdout.split(b"\0") if path}


def focus_page_search(
    pages_dir: Path, variants: list[str], limit: int,
    *,
    include_visuals: bool,
    allows_path: Callable[[str], bool],
    native_timeout: float = 0.35,
) -> FocusedSearch:
    """Shortlist full-text, title, and metadata matches without rebuilding disk indexes."""
    from query_multihop import query_terms

    signature, revisions = _page_snapshot(pages_dir)
    root = Path(signature[0])
    terms: dict[str, None] = {}
    scorer_terms = set()
    for variant in variants:
        # Preserve phrases and identifiers as well as segmented terms.
        keywords = sorted(query_terms(variant), key=lambda term: (-len(term), term))
        tokens = _tokenize(variant.casefold())
        terms.update(dict.fromkeys(keywords + tokens))
        scorer_terms.update(_stem(token) for token in tokens)
    usable = [term for term in terms if len(term) > 1][:28] or list(terms)[:8]
    max_pages = max(64, min(160, 8 * limit))
    native = None
    if len(revisions) >= _NATIVE_SCAN_MIN_PAGES:
        if (root.parent / "graph" / ".retrieval.sqlite3").is_file():
            try:
                from retrieval_index import candidate_paths
            except ImportError:
                pass
            else:
                indexed = candidate_paths(root.parent, revisions, usable, max(384, 6 * max_pages))
                if indexed is not None and len(indexed) >= max_pages:
                    if sum(1 for path in indexed if allows_path(path)) >= max_pages:
                        native = indexed
        if native is None:
            native = _literal_matches(root, usable, native_timeout)
    # Sparse hits are cheap to check against the full snapshot, including filename
    # matches and Unicode case-folding that can differ from the native matcher.
    scan = revisions
    if native is not None and len(native) >= max_pages:
        scan = {}
        for path, revision in revisions.items():
            name = Path(path).stem.casefold().replace("-", " ")
            if path in native or any(term in name for term in usable):
                scan[path] = revision
    document_frequency: Counter[str] = Counter()
    matches: list[tuple[str, dict[str, float], bool]] = []
    for path, revision in scan.items():
        names, metadata, text, has_visual = _candidate_text(path, revision)
        fields = {}
        for term in usable:
            count = text.count(term)
            if count or term in names:
                fields[term] = (
                    1.0 + 0.2 * min(5, count)
                    + 2.5 * (term in names) + 0.8 * (term in metadata)
                )
        if fields:
            document_frequency.update(fields.keys())
            matches.append((path, fields, has_visual))
    weights = {
        term: math.log1p(len(revisions) / (1 + count))
        for term, count in document_frequency.items()
    }
    matches.sort(key=lambda row: -sum(weights[term] * value for term, value in row[1].items()))
    selected: dict[str, None] = {}
    visual_paths: dict[str, None] = {}
    max_visual_pages = 16 if include_visuals else 0
    for path, _, has_visual in matches:
        has_slot = len(selected) < max_pages
        has_visual_slot = has_visual and len(visual_paths) < max_visual_pages
        if (has_slot or has_visual_slot) and allows_path(path):
            if has_slot:
                selected[path] = None
            if has_visual_slot:
                visual_paths[path] = None
        if len(selected) == max_pages and len(visual_paths) == max_visual_pages:
            break
    return FocusedSearch(
        root,
        {path: revisions[path] for path in selected | visual_paths},
        scorer_terms,
        corpus_size=len(revisions),
    )


# ═══════════════════════════════════════════════════════════════════════════
# Stream 1: BM25 keyword search over full wiki pages
# ═══════════════════════════════════════════════════════════════════════════


@lru_cache(maxsize=2)
def _bm25_corpus(signature: tuple[str, str], cache_file: Path) -> tuple[dict, Counter, float]:
    """Load corpus statistics once, retokenizing only pages changed since the last index."""
    cached = _read_bm25_cache(signature, cache_file)
    docs = cached.get("docs", {})
    if cached.get("signature") != list(signature):
        root = Path(signature[0])
        current_signature, revisions = _page_snapshot(root)
        previous_docs, docs = docs, {}
        previous_revisions = cached.get("file_revisions", {})
        for file, revision in revisions.items():
            if previous_revisions.get(file) == revision and file in previous_docs:
                docs[file] = previous_docs[file]
                continue
            document = _bm25_document(Path(file), root)
            if document["length"]:
                docs[file] = document
        if current_signature == signature:
            try:
                payload = {
                    "version": _BM25_CACHE_VERSION,
                    "root": str(root),
                    "signature": signature,
                    "file_revisions": revisions,
                    "docs": docs,
                }
                atomic_bytes(cache_file, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            except OSError:
                pass

    return _bm25_statistics(docs)


_CJK = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD = re.compile(r"[a-z0-9]+")


def _term_statistics(text: str, terms: set[str] | None) -> tuple[Counter, int]:
    if terms is None:
        tokens = [_stem(token) for token in _tokenize(text)]
        return Counter(tokens), len(tokens)
    folded = text.casefold()
    words = _ASCII_WORD.findall(folded)
    counts = Counter(stem for word in words if (stem := _stem(word)) in terms)
    cjk_terms = [term for term in terms if _CJK.search(term)]
    for term in cjk_terms:
        if count := folded.count(term):
            counts[term] = count
    # Approximate the length normalization without segmenting the entire candidate text.
    length = len(words) + sum((len(run) + 1) // 2 for run in _CJK.findall(folded))
    return counts, length


def _bm25_document(
    path: Path,
    root: Path,
    *,
    parts: tuple[dict, str] | None = None,
    terms: set[str] | None = None,
) -> dict:
    fm, body = _read_page_parts(str(path)) if parts is None else parts
    headings = " ".join(re.findall(r"^#{1,6}\s+(.+)$", body, re.MULTILINE))
    facts = " ".join(
        re.findall(
            r"^##\s+(?:Key Facts|关键事实).*?(?=^##\s+|\Z)",
            body,
            re.MULTILINE | re.DOTALL,
        )
    )
    field_texts = {
        "concept_id": path.relative_to(root).with_suffix("").as_posix(),
        "title": str(fm.get("title", path.stem)),
        "tags": " ".join(_as_list(fm.get("tags"))),
        "description": str(fm.get("description", "")),
        "facts": facts,
        "headings": headings,
        "body": body,
    }
    fields: dict[str, dict] = {}
    all_tokens: Counter = Counter()
    total_length = 0
    for name, text in field_texts.items():
        counts, length = _term_statistics(text, terms)
        fields[name] = {"freqs": counts, "length": length}
        all_tokens.update(counts)
        total_length += length
    sections = []
    for heading, section_text in _markdown_sections(body):
        counts, length = _term_statistics(section_text, terms)
        if counts:
            sections.append(
                {
                    "heading": heading,
                    "freqs": counts,
                    "length": length,
                }
            )

    return {
        "freqs": all_tokens,
        "length": total_length,
        "fields": fields,
        "sections": sections,
    }


def _bm25_statistics(docs: dict) -> tuple[dict, Counter, float]:
    frequencies: Counter[str] = Counter()
    for doc in docs.values():
        frequencies.update(doc["freqs"].keys())
    avg_length = sum(doc["length"] for doc in docs.values()) / len(docs) if docs else 1.0
    return docs, frequencies, avg_length


def bm25_search(
    query: str, pages_dir: str, limit: int = 10, *, focus: FocusedSearch | None = None
) -> list[dict]:
    """Field-weighted BM25F search over native OKF concepts."""
    k1, b = 1.5, 0.75
    query_terms = [_stem(t) for t in _tokenize(query)]
    if not query_terms:
        return []

    if focus is None:
        signature = _pages_signature(pages_dir)
        cache_file = Path(signature[0]).parent / "graph" / _BM25_CACHE_FILE.name
        docs, doc_freq, avg_dl = _bm25_corpus(signature, cache_file)
    else:
        docs, doc_freq, avg_dl = focus.bm25
    num_docs = len(docs)
    inverse_frequency = {}
    for term in set(query_terms):
        df = doc_freq.get(term, 0)
        inverse_frequency[term] = math.log((num_docs - df + 0.5) / (df + 0.5) + 1.0)

    field_weights = {
        "concept_id": 3.0,
        "title": 4.0,
        "tags": 3.0,
        "description": 2.5,
        "facts": 2.5,
        "headings": 1.5,
        "body": 1.0,
    }
    scores: list[tuple[str, float, str, float]] = []
    for path, idx in docs.items():
        score = 0.0
        dl = idx["length"]
        fields = idx.get("fields", {})
        for term in query_terms:
            if term not in idx["freqs"]:
                continue
            f = (
                sum(
                    field_weights.get(name, 1.0) * field["freqs"].get(term, 0)
                    for name, field in fields.items()
                )
                if fields
                else idx["freqs"].get(term, 0)
            )
            if f == 0:
                continue
            idf = inverse_frequency[term]
            score += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / avg_dl))
        best_section_score = 0.0
        best_section = ""
        for section in idx.get("sections", []):
            section_score = 0.0
            section_length = max(int(section.get("length", 0)), 1)
            frequencies = section.get("freqs", {})
            for term in query_terms:
                frequency = frequencies.get(term, 0)
                if not frequency:
                    continue
                idf = inverse_frequency[term]
                section_score += (
                    idf
                    * (frequency * (k1 + 1))
                    / (frequency + k1 * (0.35 + 0.65 * section_length / 100.0))
                )
            if section_score > best_section_score:
                best_section_score = section_score
                best_section = str(section.get("heading", ""))
        # A focused section can rescue a long page whose full-document length
        # normalization would otherwise bury a precise fact near the end.
        score += 1.35 * best_section_score
        if score > 0:
            scores.append((path, score, best_section, best_section_score))

    scores.sort(key=lambda x: -x[1])
    results = []
    for path, score, best_section, section_score in scores[:limit]:
        from okf import concept_id

        results.append(
            {
                "file": concept_id(path, pages_dir),
                "path": path,
                "score": round(score, 3),
                "stream": "bm25",
                "matched_section": best_section,
                "section_score": round(section_score, 3),
            }
        )
    return results


# ═══════════════════════════════════════════════════════════════════════════
# Stream 2: Metadata search (frontmatter aliases, keywords, questions, summary)
# ═══════════════════════════════════════════════════════════════════════════


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value if str(v).strip()]
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(value)]


def _flatten_visual_value(value) -> list[str]:
    """Flatten nested visual metadata into searchable, human-readable strings."""
    if value in (None, "", [], {}):
        return []
    if isinstance(value, dict):
        flattened: list[str] = []
        for key, nested in value.items():
            flattened.append(str(key))
            flattened.extend(_flatten_visual_value(nested))
        return flattened
    if isinstance(value, list):
        flattened = []
        for nested in value:
            flattened.extend(_flatten_visual_value(nested))
        return flattened
    return [str(value)]


def _resolve_visual_image(page_path: Path, target: str) -> tuple[str, str]:
    """Return a display target and local path for one visual asset."""
    from markdown_assets import local_image_target

    target = target.strip()
    if not target:
        return "", ""
    local = local_image_target(target)
    if local is None:
        return target, ""
    candidate = (page_path.parent / local).resolve()
    return (str(candidate), str(candidate)) if candidate.is_file() else (target, "")


def _visual_records_for_page(
    path: Path, pages_dir: str | Path, *, parts: tuple[dict, str] | None = None,
) -> list[dict]:
    """Normalize structured ``visuals`` metadata and legacy Markdown images."""
    fm, body = _read_page_parts(str(path)) if parts is None else parts
    page_id = path.relative_to(Path(pages_dir)).with_suffix("").as_posix()
    raw_visuals = fm.get("visuals", [])
    if isinstance(raw_visuals, dict):
        raw_visuals = [raw_visuals]
    if not isinstance(raw_visuals, list):
        raw_visuals = []

    records: list[dict] = []
    seen_images: set[str] = set()
    for index, raw in enumerate(raw_visuals, start=1):
        if not isinstance(raw, dict):
            continue
        visual = dict(raw)
        visual_id = str(visual.get("id") or f"{page_id}#visual-{index}")
        kind = str(visual.get("kind") or "visual")
        title = str(visual.get("title") or visual.get("summary") or visual_id)
        image_target = str(visual.get("image") or visual.get("source_image") or "")
        display_url, local_path = _resolve_visual_image(path, image_target)
        if image_target:
            seen_images.add(local_path or display_url or image_target)
        searchable = " ".join([page_id, kind, title] + _flatten_visual_value(visual))
        records.append(
            {
                "id": visual_id,
                "page_id": page_id,
                "path": str(path),
                "page_type": str(fm.get("type", "unknown")),
                "kind": kind,
                "title": title,
                "summary": str(visual.get("summary") or ""),
                "source_locator": str(visual.get("source_locator") or ""),
                "image": display_url,
                "image_path": local_path,
                "searchable": searchable,
                "tokens": [_stem(token) for token in _tokenize(searchable)],
                "data": visual,
            }
        )

    image_pattern = re.compile(r"!\[(?P<alt>[^]]*)\]\((?P<target><[^>]+>|[^)\n]+)\)")
    for index, match in enumerate(image_pattern.finditer(body), start=1):
        target = match.group("target").strip()
        if target.startswith("<") and ">" in target:
            target = target[1 : target.find(">")].strip()
        else:
            target = target.split(maxsplit=1)[0]
        display_url, local_path = _resolve_visual_image(path, target)
        identity = local_path or display_url or target
        if identity in seen_images:
            continue
        alt = match.group("alt").strip() or f"Image {index}"
        searchable = f"{page_id} image visual figure diagram chart {alt}"
        records.append(
            {
                "id": f"{page_id}#image-{index}",
                "page_id": page_id,
                "path": str(path),
                "page_type": str(fm.get("type", "unknown")),
                "kind": "image",
                "title": alt,
                "summary": alt,
                "source_locator": "",
                "image": display_url,
                "image_path": local_path,
                "searchable": searchable,
                "tokens": [_stem(token) for token in _tokenize(searchable)],
                "data": {"kind": "image", "title": alt, "image": target},
            }
        )
        seen_images.add(identity)
    return records


def build_visual_index(pages_dir: str | Path = PAGES_DIR) -> list[dict]:
    """Build records for multimodally interpreted visuals in compiled pages."""
    records: list[dict] = []
    for path in _known_page_paths(pages_dir):
        records.extend(_visual_records_for_page(path, pages_dir))
    return records


def _load_visual_index(pages_dir: str | Path = PAGES_DIR) -> list[dict]:
    """Load or rebuild the disk-backed visual evidence index."""
    signature = _pages_signature(pages_dir)
    pages_root = Path(signature[0])
    cache_file = pages_root.parent / "graph" / _VISUAL_CACHE_FILE.name
    return _cached_visual_index(signature, cache_file)


@lru_cache(maxsize=2)
def _cached_visual_index(signature: tuple[str, str], cache_file: Path) -> list[dict]:
    pages_root = Path(signature[0])
    if cache_file.is_file():
        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            if (
                payload.get("version") == _VISUAL_CACHE_VERSION
                and payload.get("root") == str(pages_root)
                and payload.get("signature") == list(signature)
                and isinstance(payload.get("records"), list)
            ):
                return payload["records"]
        except (json.JSONDecodeError, OSError):
            pass

    records = build_visual_index(pages_root)
    try:
        atomic_bytes(
            cache_file,
            json.dumps(
                {
                    "version": _VISUAL_CACHE_VERSION,
                    "root": str(pages_root),
                    "signature": signature,
                    "records": records,
                },
                ensure_ascii=False,
            ).encode("utf-8"),
        )
    except OSError:
        pass
    return records


def visual_search(
    query: str, pages_dir: str | Path = PAGES_DIR, limit: int = 10,
    *, focus: FocusedSearch | None = None,
) -> list[dict]:
    """Search chart, diagram, timeline, and other structured visual evidence."""
    query_terms = [_stem(term) for term in _tokenize(query)]
    if not query_terms:
        return []
    query_phrase = query.casefold().strip()
    grouped: dict[str, dict] = {}
    records = _load_visual_index(pages_dir) if focus is None else focus.visuals
    for record in records:
        frequencies = Counter(record.get("tokens", []))
        score = sum(
            1.0 + math.log1p(frequencies.get(term, 0))
            for term in query_terms
            if term in frequencies
        )
        searchable = str(record.get("searchable", "")).casefold()
        if query_phrase and query_phrase in searchable:
            score += 4.0
        if score <= 0:
            continue
        path = str(record.get("path", ""))
        page_id = str(record.get("page_id", ""))
        result = grouped.setdefault(
            path,
            {
                "file": page_id,
                "path": path,
                "type": record.get("page_type", "unknown"),
                "score": 0.0,
                "stream": "visual",
                "matched_section": "Visual Evidence",
                "visual_hits": [],
            },
        )
        result["score"] = max(float(result["score"]), score)
        result["visual_hits"].append({**record, "score": round(score, 3)})

    results = list(grouped.values())
    for result in results:
        result["visual_hits"] = sorted(
            result["visual_hits"],
            key=lambda item: -float(item.get("score", 0)),
        )[:5]
        result["score"] = round(
            float(result["score"])
            + 0.15 * sum(float(hit.get("score", 0)) for hit in result["visual_hits"]),
            3,
        )
    return sorted(results, key=lambda item: -float(item["score"]))[:limit]


def _normalize_date(value) -> str:
    """Normalize a frontmatter date to ``YYYY-MM-DD`` for date-based retrieval.

    Accepts date/datetime objects, ISO strings, and ``YYYY/MM/DD`` or
    ``YYYY-MM-DD`` prefixes. Returns ``""`` for missing/invalid values (including
    out-of-range months/days like ``2024-13-45``) so the metadata index always
    has a comparable string field.
    """
    import datetime as _dt
    import re as _re

    if value is None:
        return ""
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return ""
        m = _re.match(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            try:
                _dt.date(y, mo, d)  # validates ranges
            except ValueError:
                return ""
            return f"{y:04d}-{mo:02d}-{d:02d}"
        m = _re.match(r"(\d{4})[-/](\d{1,2})", s)
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            if 1 <= mo <= 12:
                return f"{y:04d}-{mo:02d}"
            return ""
        return ""
    # datetime.date / datetime.datetime
    try:
        return f"{value.year:04d}-{value.month:02d}-{value.day:02d}"
    except AttributeError:
        return ""


def build_metadata_index(pages_dir: str | Path = PAGES_DIR) -> list[dict]:
    """Build a page metadata index from frontmatter search fields."""
    root = Path(pages_dir)
    return [record for path in _known_page_paths(root) for record in _metadata_records(path, root)]


def _metadata_records(
    path: Path, pages_dir: Path, *, parts: tuple[dict, str] | None = None,
) -> list[dict]:
    fm, body = _read_page_parts(str(path)) if parts is None else parts
    title_match = re.search(r"^#\s+(.+)$", body, flags=re.MULTILINE)
    title = title_match.group(1).strip() if title_match else fm.get("title", path.stem)
    from okf import concept_id

    fields = {
        "id": concept_id(path, pages_dir),
        "name": fm.get("title", title),
        "type": fm.get("type", ""),
        "summary": fm.get("description", ""),
        "aliases": _as_list(fm.get("aliases")),
        "keywords": list(dict.fromkeys(_as_list(fm.get("tags")) + _as_list(fm.get("keywords")))),
        "questions": _as_list(fm.get("questions")),
        "facts": fm.get("facts", {}),
        # Date fields for date-based retrieval (compile creation / source publication).
        "created_at": _normalize_date(fm.get("timestamp")),
        "published_at": _normalize_date(fm.get("timestamp")),
        "effective_from": _normalize_date(
            fm.get("effective_from") or fm.get("valid_from") or fm.get("effective_at")
        ),
        "effective_until": _normalize_date(fm.get("effective_until") or fm.get("valid_until")),
        "supersedes": _as_list(fm.get("supersedes")),
        "superseded_by": _as_list(fm.get("superseded_by")),
    }
    # Build searchable text including facts
    facts_text = ""
    facts_dict = fields["facts"]
    if isinstance(facts_dict, dict):
        facts_text = " ".join(f"{k} {v}" for k, v in facts_dict.items())
    searchable = " ".join(
        [
            str(fields["id"]),
            str(fields["name"]),
            str(fields["type"]),
            str(fields["summary"]),
            " ".join(fields["aliases"]),
            " ".join(fields["keywords"]),
            " ".join(fields["questions"]),
            facts_text,
            title,
            str(fields["effective_from"]),
            str(fields["effective_until"]),
            " ".join(fields["supersedes"]),
            " ".join(fields["superseded_by"]),
        ]
    )
    return [
        {
            "page_id": fields["id"],
            "path": str(path),
            "title": title,
            "searchable": searchable,
            "tokens": [_stem(t) for t in _tokenize(searchable)],
            **fields,
        }
    ]


def _load_metadata_index(pages_dir: str | Path = PAGES_DIR) -> list[dict]:
    """Load or rebuild the disk-backed metadata index."""
    signature = _pages_signature(pages_dir)
    cache_file = Path(signature[0]).parent / "graph" / _METADATA_CACHE_FILE.name
    return _cached_metadata_index(signature, cache_file)


@lru_cache(maxsize=2)
def _cached_metadata_index(signature: tuple[str, str], cache_file: Path) -> list[dict]:
    return _load_page_records(signature, cache_file, _METADATA_CACHE_VERSION, _metadata_records)


def metadata_search(
    query: str, pages_dir: str, limit: int = 10, *, focus: FocusedSearch | None = None
) -> list[dict]:
    """Search page frontmatter: aliases, keywords, summary, questions."""
    items = _load_metadata_index(pages_dir) if focus is None else focus.metadata
    query_terms = [_stem(t) for t in _tokenize(query)]
    if not items or not query_terms:
        return []

    scored: list[tuple[dict, float]] = []
    for item in items:
        searchable = item.get("searchable", "")
        tokens = item.get("tokens") or [_stem(t) for t in _tokenize(searchable)]
        if not tokens:
            continue
        freqs = Counter(tokens)
        exact_bonus = 0.0
        query_lower = query.lower()
        for field in ("id", "name", "summary"):
            if query_lower and query_lower in str(item.get(field, "")).lower():
                exact_bonus += 2.0
        if any(query_lower == alias.lower() for alias in item.get("aliases", [])):
            exact_bonus += 4.0
        if any(query_lower == tag.lower() for tag in item.get("keywords", [])):
            exact_bonus += 3.0
        score = exact_bonus
        for term in query_terms:
            score += freqs.get(term, 0)
        if score > 0:
            scored.append((item, score))

    scored.sort(key=lambda x: -x[1])
    return [
        {
            "file": item["page_id"],
            "path": item["path"],
            "score": round(score, 3),
            "stream": "metadata",
            "text": item.get("summary") or item.get("searchable", "")[:800],
            "aliases": item.get("aliases", []),
            "keywords": item.get("keywords", []),
            "type": item.get("type", "concept"),
            "name": item.get("name", item.get("title", item["page_id"])),
        }
        for item, score in scored[:limit]
    ]


# ═══════════════════════════════════════════════════════════════════════════
# Stream 3: Atomic claim search
# ═══════════════════════════════════════════════════════════════════════════


def build_claim_index(pages_dir: str | Path = PAGES_DIR) -> list[dict]:
    """Build retrieval units from explicit and deterministically derived claims."""
    root = Path(pages_dir)
    build_records = _claim_record_builder()
    return [record for path in _known_page_paths(root) for record in build_records(path, root)]


def _parsed_claims(
    path: Path, pages_dir: Path, parts: tuple[dict, str],
) -> list[tuple[dict, dict[str, str]]]:
    """Keep normalized claims and source fields independent of query tokenization."""
    from knowledge_claims import claim_text, extract_claims, source_authority
    from okf import concept_id

    metadata, body = parts
    page_id = concept_id(path, pages_dir)
    authority = source_authority(metadata)
    items = []
    for claim in extract_claims(metadata, body, page_id):
        fields = {}
        for name in _CLAIM_FIELD_WEIGHTS:
            value = claim.get(name, "")
            fields[name] = " ".join(str(part) for part in value) if isinstance(value, list) else str(value)
        item = {
            "page_id": page_id,
            "path": str(path),
            "page_type": str(metadata.get("type", "concept")),
            "page_title": str(metadata.get("title", path.stem)),
            "claim": claim,
            "text": claim_text(claim),
            "authority": authority,
        }
        items.append((item, fields))
    return items


def _claim_record_builder() -> Callable[..., list[dict]]:
    @lru_cache(maxsize=4096)
    def field_frequencies(text: str) -> dict[str, int]:
        return dict(Counter(_stem(token) for token in _tokenize(text)))

    def build_records(
        path: Path, pages_dir: Path, *, parts: tuple[dict, str] | None = None,
    ) -> list[dict]:
        items: list[dict] = []
        parsed = _parsed_claims(path, pages_dir, _read_page_parts(str(path)) if parts is None else parts)
        for item, source_fields in parsed:
            tokens = [_stem(token) for token in _tokenize(item["text"])]
            if not tokens:
                continue
            fields = {
                name: counts
                for name, value in source_fields.items()
                if (counts := field_frequencies(value))
            }
            items.append({**item, "tokens": tokens, "fields": fields})
        return items

    return build_records


@lru_cache(maxsize=2)
def _load_claim_index(
    signature: tuple[str, str], cache_file: Path
) -> tuple[list[dict], Counter[str], dict[str, list[int]], list[str]]:
    items = _load_page_records(signature, cache_file, _CLAIM_CACHE_VERSION, _claim_record_builder())

    return _claim_postings(items)


def _claim_postings(
    items: list[dict],
) -> tuple[list[dict], Counter[str], dict[str, list[int]], list[str]]:
    frequencies: Counter[str] = Counter()
    postings: dict[str, list[int]] = {}
    folded_texts = []
    for index, item in enumerate(items):
        frequencies.update(set(item["tokens"]))
        fields = item["fields"]
        for term in set().union(*fields.values()):
            postings.setdefault(term, []).append(index)
        folded_texts.append(item["text"].casefold())
    return items, frequencies, postings, folded_texts


def _qualifier_match_score(claim: dict, plan: dict) -> float:
    """Reward matching scope while retaining conflicting or unknown evidence."""
    multiplier = 1.0
    for plan_key, claim_key in (("jurisdictions", "jurisdiction"), ("audiences", "audience")):
        requested = {str(value).casefold() for value in plan.get(plan_key, [])}
        available_raw = claim.get(claim_key, [])
        if not isinstance(available_raw, list):
            available_raw = [available_raw]
        available = {str(value).casefold() for value in available_raw if str(value).strip()}
        if not requested:
            continue
        if requested & available or any(
            requested_value in available_value or available_value in requested_value
            for requested_value in requested
            for available_value in available
        ):
            multiplier *= 1.45
        elif available:
            multiplier *= 0.45
        else:
            multiplier *= 0.85
    return multiplier


def claim_search(
    query: str,
    pages_dir: str,
    limit: int = 10,
    plan: dict | None = None,
    *,
    focus: FocusedSearch | None = None,
) -> list[dict]:
    """Search atomic claims, then group matches back to canonical OKF pages."""
    if focus is None:
        signature = _pages_signature(pages_dir)
        cache_file = Path(signature[0]).parent / "graph" / _CLAIM_CACHE_FILE.name
        items, frequencies, postings, folded_texts = _load_claim_index(signature, cache_file)
    else:
        items, frequencies, postings, folded_texts = focus.claims
    query_terms = [_stem(token) for token in _tokenize(query)]
    if not items or not query_terms:
        return []
    plan = plan or {}
    total = len(items)
    weighted_terms = [
        (term, math.log((total - frequencies[term] + 0.5) / (frequencies[term] + 0.5) + 1.0))
        for term in query_terms
    ]

    page_hits: dict[str, list[tuple[float, dict]]] = {}
    query_lower = query.casefold()
    matching_terms = set().union(*(postings.get(term, ()) for term in query_terms))
    phrase_hits = {
        index for index, text in enumerate(folded_texts) if query_lower and query_lower in text
    }
    for index in sorted(matching_terms | phrase_hits):
        item = items[index]
        claim = item["claim"]
        fields = item["fields"]
        score = 0.0
        for term, idf in weighted_terms:
            for field, counts in fields.items():
                score += idf * _CLAIM_FIELD_WEIGHTS[field] * min(counts.get(term, 0), 3)
        if index in phrase_hits:
            score += 5.0
        if score <= 0:
            continue
        score *= _qualifier_match_score(claim, plan)
        score *= 0.8 + 0.4 * float(item.get("authority", 0.6))
        page_hits.setdefault(item["page_id"], []).append((score, item))

    results: list[dict] = []
    for page_id, hits in page_hits.items():
        hits.sort(key=lambda pair: pair[0], reverse=True)
        best_score, best = hits[0]
        aggregate = best_score + sum(score * 0.2 for score, _ in hits[1:3])
        results.append(
            {
                "file": page_id,
                "path": best["path"],
                "score": round(aggregate, 4),
                "stream": "claim",
                "text": best["text"],
                "matched_claim": best["claim"],
                "claim_hits": [item["claim"] for _, item in hits[:3]],
                "source_authority": best.get("authority", 0.6),
                "type": best.get("page_type", "concept"),
                "name": best.get("page_title", page_id),
            }
        )
    results.sort(key=lambda item: -float(item["score"]))
    return results[:limit]


# ═══════════════════════════════════════════════════════════════════════════
# Stream 4: Entity-aware graph search
# ═══════════════════════════════════════════════════════════════════════════

_RELATION_QUERY_TERMS = {
    "影响",
    "依赖",
    "关系",
    "路径",
    "关联",
    "对比",
    "比较",
    "区别",
    "考查",
    "先修",
    "前置",
    "例题",
    "易混",
    "推导",
    "同类题",
    "impact",
    "depends",
    "dependency",
    "relationship",
    "related",
    "compare",
    "difference",
    "versus",
    "vs",
    "tests",
    "prerequisite",
    "example",
}

_RELATION_TYPE_HINTS = {
    "考查": {"tests"},
    "tests": {"tests"},
    "先修": {"depends_on"},
    "前置": {"depends_on"},
    "依赖": {"depends_on"},
    "prerequisite": {"depends_on"},
    "例题": {"has_example", "example_of", "similar_question"},
    "题目": {"tests", "has_example", "example_of", "similar_question"},
    "易混": {"confuses_with"},
    "混淆": {"confuses_with"},
    "推导": {"derived_from"},
    "章节": {"appears_in_chapter"},
    "同类题": {"similar_question"},
}


def _requested_relation_types(query: str) -> set[str]:
    lowered = query.casefold()
    requested: set[str] = set()
    for marker, relation_types in _RELATION_TYPE_HINTS.items():
        if marker in lowered:
            requested.update(relation_types)
    return requested


def _normalize_match_text(text: str) -> str:
    """Normalize names/aliases for entity linking."""
    return re.sub(r"[\s_\-./:]+", "", text.lower())


@lru_cache(maxsize=16_384)
def _graph_name_terms(text: str) -> frozenset[str]:
    return frozenset(_stem(term) for term in _tokenize(text))


def _normalized_entity_names(entity_id: str, entity: dict) -> tuple[tuple[str, str, str], ...]:
    names = [
        entity_id,
        str(entity.get("id", "")),
        str(entity.get("name", "")),
    ]
    names.extend(_as_list(entity.get("aliases")))
    names.extend(_as_list(entity.get("keywords")))
    return tuple(
        (name, name.lower(), normalized)
        for raw_name in dict.fromkeys(names)
        if (name := str(raw_name).strip()) and (normalized := _normalize_match_text(name))
    )


@lru_cache(maxsize=4)
def _graph_entities(
    revision: tuple[str, int, int, int, int],
) -> tuple[dict, dict[str, tuple[tuple[str, str, str], ...]]]:
    data = _cached_json(*revision)
    if not isinstance(data, dict):
        return {}, {}
    names = {
        entity_id: _normalized_entity_names(entity_id, entity)
        for entity_id, entity in data.items()
        if isinstance(entity, dict)
    }
    return data, names


@lru_cache(maxsize=4)
def _indexed_graph_edges(revision: tuple[str, int, int, int, int]) -> dict[str, list[dict]]:
    data = _cached_json(*revision)
    edges = data.get("edges", []) if isinstance(data, dict) else []
    adjacent: dict[str, list[dict]] = {}
    for edge in edges:
        source, target = edge.get("source"), edge.get("target")
        adjacent.setdefault(source, []).append(edge)
        if target != source:
            adjacent.setdefault(target, []).append(edge)
    return adjacent


def graph_adjacency(graph_dir: Path) -> dict[str, list[dict]]:
    """Reuse the adjacency index until the graph's edge file changes."""
    try:
        return _indexed_graph_edges(_graph_file_revision(str(graph_dir / "edges.json")))
    except (json.JSONDecodeError, OSError):
        return {}


def _entity_match_score(
    query_lower: str,
    query_norm: str,
    query_terms: frozenset[str],
    names: tuple[tuple[str, str, str], ...],
    entity: dict,
) -> float:
    """Score exact, substring, and token matches for one entity."""
    if not query_norm and not query_terms:
        return 0.0

    score = 0.0
    for name, name_lower, name_norm in names:
        # Exact match
        if query_norm == name_norm or query_lower == name_lower:
            score = max(score, 1.0)
            continue
        # Substring match (entity name contained in query)
        if len(name_norm) >= 3 and name_norm in query_norm:
            score = max(score, 0.9)
            continue
        # Substring match (query contained in entity name)
        if len(query_norm) >= 3 and query_norm in name_norm:
            score = max(score, 0.72)

        # Term overlap scoring
        name_terms = _graph_name_terms(name)
        if name_terms:
            overlap = query_terms & name_terms
            if overlap:
                coverage = len(overlap) / len(name_terms)
                score = max(score, 0.45 + 0.35 * coverage)

    if score <= 0:
        return 0.0
    confidence = normalize_confidence(entity.get("confidence"), default=0.7)
    return round(score * (0.85 + min(max(confidence, 0.0), 1.0) * 0.15), 4)


def _entity_page_path(
    entity_id: str, entity: dict, pages_dir: Path, resolve_id: Callable[[str], str],
) -> str:
    page_rel = str(entity.get("page", "")).strip()
    if page_rel:
        path = Path(pages_dir).parent / page_rel
        if path.exists():
            return str(path)
    return resolve_id(entity_id)


def graph_search(query: str, graph_dir: str, limit: int = 10) -> list[dict]:
    """Entity-aware graph traversal search — symbolic, no embeddings."""
    graph_path = Path(graph_dir)
    try:
        entities_data, names = _graph_entities(_graph_file_revision(str(graph_path / "entities.json")))
    except (json.JSONDecodeError, OSError):
        return []
    if not names:
        return []

    pages_dir = graph_path.parent / "pages"

    @lru_cache(maxsize=1)
    def paths_by_stem() -> dict[str, str]:
        paths: dict[str, str] = {}
        for path in _known_page_paths(pages_dir):
            # Duplicate stems are ambiguous unless the full Concept ID is present.
            paths[path.stem] = "" if path.stem in paths else str(path)
        return paths

    def resolve_id(identifier: str) -> str:
        normalized = identifier.strip().split("#", 1)[0].lstrip("/").removesuffix(".md")
        direct = pages_dir / f"{normalized}.md"
        return str(direct) if direct.is_file() else paths_by_stem().get(Path(normalized).name, "")

    query_lower = query.lower()
    query_norm = _normalize_match_text(query)
    query_terms = _graph_name_terms(query)
    scored_entities: list[tuple[str, float]] = []
    for eid, entity_names in names.items():
        score = _entity_match_score(query_lower, query_norm, query_terms, entity_names, entities_data[eid])
        if score > 0:
            scored_entities.append((eid, score))

    results: list[dict] = []
    visited: set = set()
    relation_query = any(term in query_lower for term in _RELATION_QUERY_TERMS)
    requested_types = _requested_relation_types(query)
    neighbor_scores: dict[str, tuple[float, str, str, list[str]]] = {}
    adjacent = graph_adjacency(graph_path)

    for eid, match_score in sorted(scored_entities, key=lambda item: -item[1])[:limit]:
        if eid in visited:
            continue
        visited.add(eid)
        entity = entities_data.get(eid, {})
        connected: list = []
        for edge in adjacent.get(eid, []):
            if edge.get("source") == eid or edge.get("target") == eid:
                other = edge["target"] if edge["source"] == eid else edge["source"]
                if other in entities_data:
                    relation = edge.get("type", "related_to")
                    relation_relevant = not requested_types or relation in requested_types
                    connected.append(
                        {
                            "entity": other,
                            "name": entities_data[other].get("name", other),
                            "relation": relation,
                            "relation_relevant": relation_relevant,
                        }
                    )
                    if relation_query and other not in visited:
                        neighbor_score = match_score * (0.78 if relation_relevant else 0.42)
                        previous = neighbor_scores.get(other)
                        if previous is None or neighbor_score > previous[0]:
                            neighbor_scores[other] = (
                                neighbor_score,
                                eid,
                                relation,
                                [eid, other],
                            )
        connected.sort(key=lambda item: not item.get("relation_relevant", False))
        path = _entity_page_path(eid, entity, pages_dir, resolve_id)
        results.append(
            {
                "entity_id": eid,
                "name": entity.get("name", eid),
                "type": entity.get("type", "unknown"),
                "confidence": match_score,
                "connected": connected[:5],
                "path": path,
                "stream": "graph",
            }
        )

    # Expand one additional typed hop. This supports paths such as
    # question --tests--> concept --depends_on--> prerequisite without
    # turning graph search into an unconstrained graph crawl.
    if relation_query and requested_types:
        direct_neighbors = list(neighbor_scores.items())
        for middle_id, (middle_score, anchor_id, _, graph_path_ids) in direct_neighbors:
            for edge in adjacent.get(middle_id, []):
                relation = edge.get("type", "relates_to")
                if relation not in requested_types:
                    continue
                other = (
                    edge.get("target") if edge.get("source") == middle_id else edge.get("source")
                )
                if other not in entities_data or other in graph_path_ids:
                    continue
                path_score = middle_score * 0.72
                previous = neighbor_scores.get(other)
                if previous is None or path_score > previous[0]:
                    neighbor_scores[other] = (
                        path_score,
                        anchor_id,
                        relation,
                        graph_path_ids + [other],
                    )

    # For relationship queries: include typed 1-2 hop neighbors as supplement
    if relation_query and len(results) < limit:
        for eid, (match_score, source_id, relation, graph_path_ids) in sorted(
            neighbor_scores.items(),
            key=lambda item: -item[1][0],
        ):
            if len(results) >= limit:
                break
            if eid in visited:
                continue
            entity = entities_data.get(eid, {})
            if not isinstance(entity, dict):
                continue
            visited.add(eid)
            path = _entity_page_path(eid, entity, pages_dir, resolve_id)
            results.append(
                {
                    "entity_id": eid,
                    "name": entity.get("name", eid),
                    "type": entity.get("type", "unknown"),
                    "confidence": round(match_score, 4),
                    "connected": [
                        {
                            "entity": source_id,
                            "name": entities_data.get(source_id, {}).get("name", source_id),
                            "relation": relation,
                        }
                    ],
                    "path": path,
                    "stream": "graph",
                    "graph_anchor": source_id,
                    "graph_path": graph_path_ids,
                }
            )

    return results[:limit]


# ═══════════════════════════════════════════════════════════════════════════
# Reciprocal Rank Fusion
# ═══════════════════════════════════════════════════════════════════════════


def reciprocal_rank_fusion(
    results: list[list[dict]], k: int = 60, weights: dict[str, float] | None = None
) -> list[dict]:
    """Fuse result lists using weighted Reciprocal Rank Fusion."""
    fused: dict[str, dict] = {}
    weights = weights or {}

    for result_list in results:
        for rank, item in enumerate(result_list, start=1):
            key = item.get("file") or item.get("entity_id", str(rank))
            stream = item.get("stream", "unknown")
            if key not in fused:
                fused[key] = dict(item)
                fused[key]["rrf_score"] = 0.0
                fused[key]["streams"] = {stream}
                fused[key]["stream_ranks"] = {}
                fused[key]["stream_scores"] = {}
            else:
                fused[key]["streams"].add(stream)
                if float(item.get("section_score", 0) or 0) > float(
                    fused[key].get("section_score", 0) or 0
                ):
                    fused[key]["section_score"] = item.get("section_score", 0)
                    fused[key]["matched_section"] = item.get("matched_section", "")
                if item.get("graph_path") and not fused[key].get("graph_path"):
                    fused[key]["graph_path"] = item["graph_path"]
                if item.get("connected") and not fused[key].get("connected"):
                    fused[key]["connected"] = item["connected"]
                if item.get("matched_claim") and not fused[key].get("matched_claim"):
                    fused[key]["matched_claim"] = item["matched_claim"]
                    fused[key]["claim_hits"] = item.get("claim_hits", [])
                if item.get("visual_hits"):
                    existing_visuals = fused[key].setdefault("visual_hits", [])
                    known_visuals = {str(hit.get("id", "")) for hit in existing_visuals}
                    existing_visuals.extend(
                        hit
                        for hit in item["visual_hits"]
                        if str(hit.get("id", "")) not in known_visuals
                    )
                fused[key]["source_authority"] = max(
                    float(fused[key].get("source_authority", 0) or 0),
                    float(item.get("source_authority", 0) or 0),
                )
            fused[key]["rrf_score"] += weights.get(stream, 1.0) / (k + rank)
            ranks = fused[key].setdefault("stream_ranks", {})
            scores = fused[key].setdefault("stream_scores", {})
            ranks[stream] = min(rank, int(ranks.get(stream, rank)))
            try:
                score = float(item.get("score", 0))
            except (TypeError, ValueError):
                score = 0.0
            scores[stream] = max(score, float(scores.get(stream, 0.0)))

    sorted_results = sorted(fused.values(), key=lambda x: -x["rrf_score"])
    for item in sorted_results:
        item["streams"] = sorted(item["streams"])
        item["rrf_score"] = round(item["rrf_score"], 4)

    return sorted_results


# ═══════════════════════════════════════════════════════════════════════════
# Ledger table search
# ═══════════════════════════════════════════════════════════════════════════


def table_search(query: str, wiki_dir: str, limit: int = 10) -> list[dict]:
    """BM25 search over text columns in all ledger tables."""
    import duckdb

    ledger_db = Path(wiki_dir) / "ledger" / "ledger.duckdb"
    if not ledger_db.exists():
        return []

    conn = duckdb.connect(str(ledger_db))

    rows = conn.execute(
        "SELECT actual_name, display_name, fields_json, description FROM _registry WHERE record_count > 0"
    ).fetchall()

    if not rows:
        conn.close()
        return []

    query_terms = [_stem(t) for t in _tokenize(query)]
    if not query_terms:
        conn.close()
        return []

    results: list[dict] = []
    k1, b = 1.5, 0.75

    for actual_name, display_name, fields_json_str, description in rows:
        if not current_compiled_table(Path(wiki_dir), description):
            continue
        fields = json.loads(fields_json_str)
        search_cols = [
            f["name"]
            for f in fields
            if f.get("type") in ("string", "text") and not f.get("auto_increment")
        ]
        if not search_cols:
            continue

        try:
            table_rows = conn.execute(f'SELECT * FROM "{actual_name}"').fetchall()
            col_names = [desc[0] for desc in conn.description]
        except duckdb.Error:
            continue

        for row in table_rows:
            row_dict = dict(zip(col_names, row))
            row_id = row_dict.get("_id", "")

            text_parts = [
                str(row_dict.get(c, "")) for c in search_cols if row_dict.get(c) is not None
            ]
            search_text = " ".join(text_parts)
            if not search_text.strip():
                continue

            tokens = [_stem(t) for t in _tokenize(search_text)]
            if not tokens:
                continue

            freq = Counter(tokens)
            dl = len(tokens)

            score = 0.0
            for term in query_terms:
                f = freq.get(term, 0)
                if f == 0:
                    continue
                idf = math.log(1.0 + (50.0 - 0.5) / (0.5 + 0.5))
                score += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / 50.0))

            if score > 0:
                results.append(
                    {
                        "file": f"table::{actual_name}::{row_id}",
                        "path": "",
                        "score": round(score, 3),
                        "stream": "table",
                        "table_name": actual_name,
                        "display_name": display_name,
                        "row_id": row_id,
                        "row_data": {
                            k: v for k, v in row_dict.items() if not k.startswith("_search")
                        },
                    }
                )

    # ── Table-level results: match table name/description/fields ──
    # A "预算表" may have no cell containing "预算", but the table IS about budgets.
    # Table-level results surface the entire table when the concept matches.
    table_results: list[dict] = []
    all_rows = conn.execute(
        "SELECT actual_name, display_name, description, fields_json FROM _registry WHERE record_count > 0"
    ).fetchall()

    for actual_name, display_name, description, fields_json_str in all_rows:
        fields = json.loads(fields_json_str)
        field_names = [f["name"] for f in fields]

        # Score table metadata against query
        table_searchable = " ".join(
            [
                str(display_name),
                str(description or ""),
                " ".join(field_names),
            ]
        )
        table_tokens = [_stem(t) for t in _tokenize(table_searchable)]
        if not table_tokens:
            continue

        # Simple TF scoring for table metadata
        table_score = 0.0
        for term in query_terms:
            count = table_tokens.count(term)
            if count > 0:
                table_score += count * 0.5  # Lower weight than row matches

        if table_score > 0:
            # Get sample rows for context
            try:
                sample_rows = conn.execute(f'SELECT * FROM "{actual_name}" LIMIT 5').fetchall()
                sample_cols = [desc[0] for desc in conn.description]
                sample_data = [
                    {c: v for c, v in zip(sample_cols, row) if not str(c).startswith("_")}
                    for row in sample_rows
                ]
            except duckdb.Error:
                sample_data = []

            table_results.append(
                {
                    "file": f"table::{actual_name}",
                    "path": "",
                    "score": round(table_score, 3),
                    "stream": "table",
                    "table_name": actual_name,
                    "display_name": display_name,
                    "row_id": "",
                    "is_table_level": True,
                    "table_schema": {f["name"]: f["type"] for f in fields},
                    "sample_rows": sample_data,
                }
            )

    conn.close()

    # Merge row-level and table-level results
    results.sort(key=lambda x: -x["score"])
    table_results.sort(key=lambda x: -x["score"])

    # Deduplicate: if we have table-level result for a table that already has
    # row-level results, keep the table-level one as a summary (lower score)
    table_names_with_rows = {r["table_name"] for r in results}
    merged = list(results)
    for tr in table_results:
        if tr["table_name"] not in table_names_with_rows:
            # Table matched but no rows matched → add as table-level result
            merged.append(tr)
        # If rows exist, table-level result is still useful as context summary

    merged.sort(key=lambda x: -x["score"])
    return merged[:limit]


# ═══════════════════════════════════════════════════════════════════════════
# Diagnostics
# ═══════════════════════════════════════════════════════════════════════════


def search_doctor(wiki_dir: str | Path = WIKI_DIR) -> dict:
    """Return retrieval index health diagnostics."""
    wiki = Path(wiki_dir)
    from okf import concept_id, iter_concepts, validate_bundle

    pages = iter_concepts(wiki / "pages")

    metadata_items = build_metadata_index(wiki / "pages")
    claim_items = build_claim_index(wiki / "pages")
    visual_items = build_visual_index(wiki / "pages")
    entities = _load_json_safe(str(wiki / "graph" / "entities.json"), {})
    edges_data = _load_json_safe(str(wiki / "graph" / "edges.json"), {"edges": []})
    edges = edges_data.get("edges", []) if isinstance(edges_data, dict) else []

    page_ids = {concept_id(path, wiki / "pages") for path in pages}
    graph_ids = set(entities.keys()) if isinstance(entities, dict) else set()

    issues = []
    if not pages:
        issues.append("no wiki pages found")
    if len(metadata_items) < len(pages):
        issues.append("metadata index has fewer items than pages")
    orphan_graph_ids = sorted(graph_ids - page_ids)
    if orphan_graph_ids:
        issues.append(f"{len(orphan_graph_ids)} graph entities have no matching page")

    return {
        "pages": len(pages),
        "metadata_items": len(metadata_items),
        "claim_items": len(claim_items),
        "visual_items": len(visual_items),
        "entities": len(graph_ids),
        "edges": len(edges),
        "orphan_graph_entities": orphan_graph_ids[:20],
        "issues": issues,
        "okf": validate_bundle(wiki / "pages"),
        "healthy": not issues,
    }


def eval_retrieval(eval_file: str | Path, limit: int = 5) -> dict:
    """Evaluate search recall from a jsonl file."""
    eval_path = Path(eval_file)
    if not eval_path.exists():
        return {"status": "error", "message": f"Eval file not found: {eval_path}"}

    cases = []
    for line in eval_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        cases.append(json.loads(line))

    evaluated = []
    hits = 0
    reciprocal_ranks = []
    for case in cases:
        query = case.get("query", "")
        expected = set(case.get("expected_pages", []))
        results = reciprocal_rank_fusion(
            [
                claim_search(query, str(PAGES_DIR), limit=limit * 2),
                metadata_search(query, str(PAGES_DIR), limit=limit * 2),
                bm25_search(query, str(PAGES_DIR), limit=limit * 2),
                graph_search(query, str(GRAPH_DIR), limit=limit),
            ]
        )[:limit]
        returned = [r.get("file") or r.get("entity_id", "") for r in results]
        first_rank = None
        for rank, rid in enumerate(returned, 1):
            if rid in expected:
                first_rank = rank
                break
        hit = first_rank is not None if expected else bool(returned)
        if hit:
            hits += 1
            reciprocal_ranks.append(1.0 / first_rank if first_rank else 0.0)
        evaluated.append(
            {
                "query": query,
                "expected": sorted(expected),
                "returned": returned,
                "hit": hit,
                "rank": first_rank,
            }
        )

    total = len(cases)
    return {
        "status": "ok",
        "cases": total,
        "recall_at_k": round(hits / total, 4) if total else 0.0,
        "mrr": round(sum(reciprocal_ranks) / total, 4) if total else 0.0,
        "details": evaluated,
    }


# ═══════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════


def _main() -> None:
    parser = argparse.ArgumentParser(description="llm-wiki Hybrid Search")
    parser.add_argument("query", nargs="?", help="Search query")
    parser.add_argument(
        "--streams",
        default="claim,metadata,bm25,visual,graph,ledger",
        help="Comma-separated streams: claim,metadata,bm25,visual,graph,table",
    )
    parser.add_argument("--limit", type=int, default=10, help="Max results per stream")
    parser.add_argument("--impact", help="Impact analysis (entity ID)")
    parser.add_argument("--related", help="Find entities related to this entity ID")
    parser.add_argument("--doctor", action="store_true", help="Diagnose retrieval index health")
    parser.add_argument(
        "--index-candidates", action="store_true",
        help="Prepare the incremental candidate and source evidence cache",
    )
    parser.add_argument(
        "--index-events", action="store_true",
        help="Build the local event, entity, and enabled relation indexes",
    )
    parser.add_argument(
        "--index-relations", action="store_true",
        help="Enable and compile original-source predicates using installed spaCy language models",
    )
    parser.add_argument(
        "--compile-predicates", action="store_true",
        help="Compile recurring predicate paraphrases via signed-in Codex Standard, then refresh events",
    )
    parser.add_argument("--eval", dest="eval_file", help="Evaluate retrieval with a jsonl file")
    args = parser.parse_args()

    if args.index_relations or args.compile_predicates:
        from directed_index import rebuild as rebuild_relations
        from event_index import rebuild as rebuild_events
        from proof_neighborhood import compile_neighborhood

        report = rebuild_relations(WIKI_DIR)
        if args.compile_predicates:
            from predicate_vocabulary import compile_vocabulary

            report["vocabulary"] = compile_vocabulary(WIKI_DIR)
        report["event_index"] = rebuild_events(WIKI_DIR)
        report["compiled_neighborhood"] = compile_neighborhood(WIKI_DIR)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    _search_main(args, parser)


@consistent_read(lambda: WIKI_DIR)
def _search_main(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    # Model-assisted compilation above snapshots and checks its own revisions.
    # Never hold the publication lock while waiting for a remote response.
    if args.index_events:
        from directed_index import refresh_enabled
        from event_index import rebuild as rebuild_events
        from proof_neighborhood import compile_neighborhood

        relations = refresh_enabled(WIKI_DIR)
        report = rebuild_events(WIKI_DIR)
        if relations is not None:
            relations["compiled_neighborhood"] = compile_neighborhood(WIKI_DIR)
            report["relation_index"] = relations
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    if args.index_candidates:
        from directed_index import refresh_enabled
        from event_index import rebuild as rebuild_events
        from proof_neighborhood import compile_neighborhood
        from raw_evidence import evidence_revisions
        from retrieval_index import rebuild

        with publication_view(WIKI_DIR):
            _, revisions = _page_snapshot(PAGES_DIR)
            report = rebuild(WIKI_DIR, revisions, evidence_revisions(WIKI_DIR))
        relations = refresh_enabled(WIKI_DIR)
        report["event_index"] = rebuild_events(WIKI_DIR)
        if relations is not None:
            relations["compiled_neighborhood"] = compile_neighborhood(WIKI_DIR)
            report["relation_index"] = relations
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    if args.doctor:
        print(json.dumps(search_doctor(WIKI_DIR), indent=2, ensure_ascii=False, default=str))
        return

    if args.eval_file:
        print(
            json.dumps(
                eval_retrieval(args.eval_file, limit=args.limit),
                indent=2,
                ensure_ascii=False,
                default=str,
            )
        )
        return

    if args.impact:
        from graph import impact_analysis

        result = impact_analysis(args.impact)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return

    if args.related:
        from graph import traverse

        result = traverse(args.related, depth=1)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return

    if not args.query:
        parser.print_help()
        sys.exit(1)

    streams = [s.strip() for s in args.streams.split(",")]
    all_results: list[list[dict]] = []

    if "claim" in streams:
        all_results.append(claim_search(args.query, str(PAGES_DIR), args.limit))
    if "bm25" in streams:
        all_results.append(bm25_search(args.query, PAGES_DIR, args.limit))
    if "metadata" in streams:
        all_results.append(metadata_search(args.query, PAGES_DIR, args.limit))
    if "visual" in streams:
        all_results.append(visual_search(args.query, PAGES_DIR, args.limit))
    if "graph" in streams:
        all_results.append(graph_search(args.query, GRAPH_DIR, args.limit))
    if "table" in streams:
        all_results.append(table_search(args.query, str(WIKI_DIR), args.limit))

    if len(all_results) >= 2:
        fused = reciprocal_rank_fusion(all_results)
        output = {
            "query": args.query,
            "streams": streams,
            "method": "rrf",
            "total_results": len(fused),
            "results": fused,
        }
    else:
        output = {
            "query": args.query,
            "streams": streams,
            "method": "single",
            "total_results": len(all_results[0]) if all_results else 0,
            "results": all_results[0] if all_results else [],
        }

    print(json.dumps(output, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    _main()
