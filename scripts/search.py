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
import sys
from collections import Counter
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import yaml
from confidence import normalize_confidence
from config import get_wiki_dir

try:
    import jieba
except ImportError:
    jieba = None

from source_versions import (
    atomic_bytes,
    consistent_read,
    current_compiled_table,
    publication_read_memo,
)

WIKI_DIR = get_wiki_dir()
PAGES_DIR = WIKI_DIR / "pages"
GRAPH_DIR = WIKI_DIR / "graph"
ENTITIES_FILE = os.path.join(GRAPH_DIR, "entities.json")
EDGES_FILE = os.path.join(GRAPH_DIR, "edges.json")


def _load_jieba_entities():
    """Add Chinese entity names to jieba's dictionary for better tokenization."""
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
        stat = Path(path).stat()
        return _cached_json(path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
    except (json.JSONDecodeError, OSError):
        return default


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
    if cjk_chars > 0 and jieba is not None:
        tokens.extend(w for w in jieba.cut(text) if len(w.strip()) > 1)
    else:
        tokens.extend(re.findall(r"[a-z0-9]+", text.lower()))
    # Extract English tokens if CJK content is mixed with English
    if cjk_chars > 0 and len(text) > cjk_chars * 1.5:
        tokens.extend(re.findall(r"[a-z0-9]+", text.lower()))
    return tokens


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
            path = Path(file)
            fm, body = _read_page_parts(str(path))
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
            all_tokens: list[str] = []
            for name, text in field_texts.items():
                tokens = [_stem(t) for t in _tokenize(text)]
                fields[name] = {"freqs": Counter(tokens), "length": len(tokens)}
                all_tokens.extend(tokens)
            sections = []
            for heading, section_text in _markdown_sections(body):
                section_tokens = [_stem(t) for t in _tokenize(section_text)]
                if section_tokens:
                    sections.append(
                        {
                            "heading": heading,
                            "freqs": Counter(section_tokens),
                            "length": len(section_tokens),
                        }
                    )
            if all_tokens:
                docs[file] = {
                    "freqs": Counter(all_tokens),
                    "length": len(all_tokens),
                    "fields": fields,
                    "sections": sections,
                }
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

    frequencies: Counter[str] = Counter()
    for doc in docs.values():
        frequencies.update(doc["freqs"].keys())
    avg_length = sum(doc["length"] for doc in docs.values()) / len(docs) if docs else 1.0
    return docs, frequencies, avg_length


def bm25_search(query: str, pages_dir: str, limit: int = 10) -> list[dict]:
    """Field-weighted BM25F search over native OKF concepts."""
    k1, b = 1.5, 0.75
    query_terms = [_stem(t) for t in _tokenize(query)]
    if not query_terms:
        return []

    signature = _pages_signature(pages_dir)
    cache_file = Path(signature[0]).parent / "graph" / _BM25_CACHE_FILE.name
    docs, doc_freq, avg_dl = _bm25_corpus(signature, cache_file)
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


def _visual_records_for_page(path: Path, pages_dir: str | Path) -> list[dict]:
    """Normalize structured ``visuals`` metadata and legacy Markdown images."""
    fm, body = _read_page_parts(str(path))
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


def visual_search(query: str, pages_dir: str | Path = PAGES_DIR, limit: int = 10) -> list[dict]:
    """Search chart, diagram, timeline, and other structured visual evidence."""
    query_terms = [_stem(term) for term in _tokenize(query)]
    if not query_terms:
        return []
    query_phrase = query.casefold().strip()
    grouped: dict[str, dict] = {}
    for record in _load_visual_index(pages_dir):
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
    items: list[dict] = []
    for path in _known_page_paths(pages_dir):
        fm, body = _read_page_parts(str(path))
        title_match = re.search(r"^#\s+(.+)$", body, flags=re.MULTILINE)
        title = title_match.group(1).strip() if title_match else fm.get("title", path.stem)
        from okf import concept_id

        fields = {
            "id": concept_id(path, pages_dir),
            "name": fm.get("title", title),
            "type": fm.get("type", ""),
            "summary": fm.get("description", ""),
            "aliases": _as_list(fm.get("aliases")),
            "keywords": list(
                dict.fromkeys(_as_list(fm.get("tags")) + _as_list(fm.get("keywords")))
            ),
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
        items.append(
            {
                "page_id": fields["id"],
                "path": str(path),
                "title": title,
                "searchable": searchable,
                "tokens": [_stem(t) for t in _tokenize(searchable)],
                **fields,
            }
        )
    return items


def _load_metadata_index(pages_dir: str | Path = PAGES_DIR) -> list[dict]:
    """Load or rebuild the disk-backed metadata index."""
    signature = _pages_signature(pages_dir)
    cache_file = Path(signature[0]).parent / "graph" / _METADATA_CACHE_FILE.name
    return _cached_metadata_index(signature, cache_file)


@lru_cache(maxsize=2)
def _cached_metadata_index(signature: tuple[str, str], cache_file: Path) -> list[dict]:
    root = signature[0]
    if cache_file.is_file():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            valid = (
                data.get("version") == _METADATA_CACHE_VERSION
                and data.get("root") == root
                and data.get("signature") == list(signature)
                and isinstance(data.get("items"), list)
            )
            if valid:
                return data["items"]
        except (json.JSONDecodeError, OSError):
            pass

    items = build_metadata_index(root)
    try:
        atomic_bytes(
            cache_file,
            json.dumps(
                {
                    "version": _METADATA_CACHE_VERSION,
                    "root": root,
                    "signature": signature,
                    "items": items,
                },
                ensure_ascii=False,
            ).encode("utf-8"),
        )
    except OSError:
        pass
    return items


def metadata_search(query: str, pages_dir: str, limit: int = 10) -> list[dict]:
    """Search page frontmatter: aliases, keywords, summary, questions."""
    items = _load_metadata_index(pages_dir)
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
    from knowledge_claims import claim_text, extract_claims, source_authority
    from okf import concept_id

    @lru_cache(maxsize=4096)
    def field_frequencies(text: str) -> dict[str, int]:
        return dict(Counter(_stem(token) for token in _tokenize(text)))

    items: list[dict] = []
    for path in _known_page_paths(pages_dir):
        metadata, body = _read_page_parts(str(path))
        page_id = concept_id(path, pages_dir)
        authority = source_authority(metadata)
        for claim in extract_claims(metadata, body, page_id):
            text = claim_text(claim)
            tokens = [_stem(token) for token in _tokenize(text)]
            if not tokens:
                continue
            fields = {}
            for field in _CLAIM_FIELD_WEIGHTS:
                raw = claim.get(field, "")
                field_text = (
                    " ".join(str(value) for value in raw) if isinstance(raw, list) else str(raw)
                )
                if counts := field_frequencies(field_text):
                    fields[field] = counts
            items.append(
                {
                    "page_id": page_id,
                    "path": str(path),
                    "page_type": str(metadata.get("type", "concept")),
                    "page_title": str(metadata.get("title", path.stem)),
                    "claim": claim,
                    "text": text,
                    "tokens": tokens,
                    "fields": fields,
                    "authority": authority,
                }
            )
    return items


@lru_cache(maxsize=2)
def _load_claim_index(
    signature: tuple[str, str], cache_file: Path
) -> tuple[list[dict], Counter[str], dict[str, list[int]], list[str]]:
    root = signature[0]
    items = None
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        if (
            isinstance(data, dict)
            and data.get("version") == _CLAIM_CACHE_VERSION
            and data.get("signature") == list(signature)
            and isinstance(data.get("items"), list)
        ):
            items = data["items"]
    except (ValueError, OSError):
        pass
    if items is None:
        items = build_claim_index(root)
        try:
            payload = {"version": _CLAIM_CACHE_VERSION, "signature": signature, "items": items}
            atomic_bytes(cache_file, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        except OSError:
            pass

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
) -> list[dict]:
    """Search atomic claims, then group matches back to canonical OKF pages."""
    signature = _pages_signature(pages_dir)
    cache_file = Path(signature[0]).parent / "graph" / _CLAIM_CACHE_FILE.name
    items, frequencies, postings, folded_texts = _load_claim_index(signature, cache_file)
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


@lru_cache(maxsize=4096)
def _graph_name_terms(text: str) -> frozenset[str]:
    return frozenset(_stem(term) for term in _tokenize(text))


def _entity_match_score(
    query_lower: str, query_norm: str, query_terms: frozenset[str], entity_id: str, entity: dict,
) -> float:
    """Score how strongly a natural-language query mentions an entity.

    Symbolic matching — no embeddings. Anchors queries to compiled wiki
    entities and aliases before graph traversal.
    """
    if not query_norm and not query_terms:
        return 0.0

    names = [
        entity_id,
        str(entity.get("id", "")),
        str(entity.get("name", "")),
    ]
    names.extend(_as_list(entity.get("aliases")))
    names.extend(_as_list(entity.get("keywords")))

    score = 0.0
    for raw_name in names:
        name = str(raw_name).strip()
        if not name:
            continue
        name_lower = name.lower()
        name_norm = _normalize_match_text(name)
        if not name_norm:
            continue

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


def _entity_page_path(entity_id: str, entity: dict, pages_dir: str | Path) -> str:
    page_rel = str(entity.get("page", "")).strip()
    if page_rel:
        path = Path(pages_dir).parent / page_rel
        if path.exists():
            return str(path)
    return _page_path_for_id(entity_id, pages_dir)


def graph_search(query: str, graph_dir: str, limit: int = 10) -> list[dict]:
    """Entity-aware graph traversal search — symbolic, no embeddings."""
    graph_path = Path(graph_dir)
    entities_data = _load_json_safe(str(graph_path / "entities.json"), {})
    if not isinstance(entities_data, dict):
        entities_data = {}
    edges_data = _load_json_safe(str(graph_path / "edges.json"), {"edges": []})
    all_edges = edges_data.get("edges", []) if isinstance(edges_data, dict) else []

    if not entities_data:
        return []

    pages_dir = graph_path.parent / "pages"
    query_lower = query.lower()
    query_norm = _normalize_match_text(query)
    query_terms = _graph_name_terms(query)
    scored_entities: list[tuple[str, float]] = []
    for eid, entity in entities_data.items():
        if not isinstance(entity, dict):
            continue
        score = _entity_match_score(query_lower, query_norm, query_terms, eid, entity)
        if score > 0:
            scored_entities.append((eid, score))

    results: list[dict] = []
    visited: set = set()
    relation_query = any(term in query_lower for term in _RELATION_QUERY_TERMS)
    requested_types = _requested_relation_types(query)
    neighbor_scores: dict[str, tuple[float, str, str, list[str]]] = {}
    adjacent: dict[str, list[dict]] = {}
    for edge in all_edges:
        source, target = edge.get("source"), edge.get("target")
        adjacent.setdefault(source, []).append(edge)
        if target != source:
            adjacent.setdefault(target, []).append(edge)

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
        path = _entity_page_path(eid, entity, pages_dir)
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
            path = _entity_page_path(eid, entity, pages_dir)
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


@consistent_read(lambda: WIKI_DIR)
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
    parser.add_argument("--eval", dest="eval_file", help="Evaluate retrieval with a jsonl file")
    args = parser.parse_args()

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
