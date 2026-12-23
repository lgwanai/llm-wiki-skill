#!/usr/bin/env python3
"""Lossless source evidence storage and retrieval for llm-wiki.

OKF concept pages remain the semantic knowledge layer.  This module keeps a
second, deterministic evidence layer so exact values, page-local fields,
tables, footnotes, and cover-page content are still searchable even when an
LLM-authored concept page did not select them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

try:
    from .document_evidence import BLOCK_VERSION, block_records
    from .legal_articles import article_spans, requested_articles
    from .markdown_assets import (
        local_image_target,
        relative_markdown_target,
        rewrite_markdown_images,
    )
    from .source_versions import (
        active_path,
        active_source,
        atomic_bytes,
        json_bytes,
        publication_read_memo,
        publication_view,
        publication_write,
        publish_changes,
        read_json,
        source_id_for,
        strip_secrets,
    )
except ImportError:
    from document_evidence import BLOCK_VERSION, block_records
    from legal_articles import article_spans, requested_articles
    from markdown_assets import (
        local_image_target,
        relative_markdown_target,
        rewrite_markdown_images,
    )
    from source_versions import (
        active_path,
        active_source,
        atomic_bytes,
        json_bytes,
        publication_read_memo,
        publication_view,
        publication_write,
        publish_changes,
        read_json,
        source_id_for,
        strip_secrets,
    )

EVIDENCE_SCHEMA_VERSION = 2
_LOCATOR_RE = re.compile(
    r"^##[ \t]+(?P<kind>Page|Slide|EPUB Section|第)(?=[ \t\d])[ \t]*"
    r"(?P<number>\d+)?[ \t]*(?:页|张)?(?P<label>[^\n]*)$",
    re.MULTILINE | re.IGNORECASE,
)
_MEDIA_LOCATOR_RE = re.compile(
    r"^##[ \t]+(?P<kind>Media window)[ \t]+(?P<number>\d+)[^\n]*$",
    re.MULTILINE,
)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)
_EMPTY_OCR_IMAGE_WRAPPER = re.compile(
    r'^<div style="text-align: center;">[ \t]*</div>[ \t]*\n?', re.M
)
_TABLE_LINE_RE = re.compile(r"^\s*\|.*\|\s*$")
_FOOTNOTE_RE = re.compile(
    r"^\s*(?:\[\^?[^]]+\]:|(?:footnote|note|fn)\s*\d*\s*[:.]|\*{1,3}\s+)\s*(.+)$",
    re.IGNORECASE,
)
_FIELD_PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE),
    "url": re.compile(r"https?://[^\s<>\])}]+", re.IGNORECASE),
    "phone": re.compile(
        r"(?<!\w)(?:\+?\d{1,3}[ .-]?)?(?:\(?\d{2,4}\)?[ .-]?)" r"\d{3,4}[ .-]\d{3,4}(?!\w)"
    ),
    "date": re.compile(
        r"\b(?:19|20)\d{2}[-/.](?:0?[1-9]|1[0-2])[-/.](?:0?[1-9]|[12]\d|3[01])\b"
        r"|\b(?:January|February|March|April|May|June|July|August|September|October|"
        r"November|December)\s+\d{1,2},?\s+(?:19|20)\d{2}\b",
        re.IGNORECASE,
    ),
    "percentage": re.compile(r"(?<![0-9.])[+-]?\d+(?:\.\d+)?\s*[%％]"),
    "money": re.compile(
        # A dollar delimiter followed by a superscript/subscript is OCR math
        # (for example, `$ 360^{\circ} $`), not a price.
        r"[$€£¥][ \t]?\d[\d,]*(?:\.\d+)?(?![a-z0-9_,%]|\.\d|[ \t]*[\^_])"
        r"|(?<!\w)\d[\d,]*(?:\.\d+)?\s*(?:USD|EUR|GBP|RMB|CNY|dollars?|million|billion)(?!\w)"
        r"|(?<![\d.,])\d[\d,]*(?:\.\d+)?[ \t]*(?:万亿元|亿元|万元|元)(?!素|年)",
        re.IGNORECASE,
    ),
}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-.").lower()
    return slug[:72] or "source"


def _atomic_write(path: Path, content: str) -> None:
    atomic_bytes(path, content.encode("utf-8"))


def _locator_units(content: str, *, media_timeline: bool = False) -> list[dict[str, Any]]:
    locator_pattern = _MEDIA_LOCATOR_RE if media_timeline else _LOCATOR_RE
    matches = list(locator_pattern.finditer(content))
    if not matches:
        return [
            {
                "locator_type": "document",
                "locator": "Document",
                "page_number": None,
                "text": content,
            }
        ]
    units: list[dict[str, Any]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(content)
        heading = match.group(0).strip()
        kind = match.group("kind").casefold().replace(" ", "_")
        number = int(match.group("number")) if match.group("number") else index + 1
        units.append(
            {
                "locator_type": kind,
                "locator": heading.lstrip("# "),
                "page_number": None if media_timeline else number,
                "text": content[match.start() : end].strip(),
            }
        )
    return units


def _evidence_units(
    content: str, schema_version: int, *, media_timeline: bool = False,
    code_evidence: bool = False,
) -> list[dict[str, Any]]:
    if schema_version not in (1, 2):
        raise ValueError(f"Unsupported evidence schema {schema_version}")
    if code_evidence:
        try:
            from .code_wiki.evidence import evidence_units
        except ImportError:
            from code_wiki.evidence import evidence_units
        return evidence_units(content)
    units = _locator_units(content, media_timeline=media_timeline)
    if schema_version == 2 and not media_timeline:
        units.extend(
            {
                "locator_type": "article",
                "locator": label,
                "page_number": None,
                "article_number": number,
                # Page headings inserted by document extraction are metadata.
                "text": _LOCATOR_RE.sub("", content[start:end]).strip(),
            }
            for number, label, start, end in article_spans(content)
        )
    return units


def _headings(text: str) -> list[dict[str, Any]]:
    return [
        {"level": len(match.group(1)), "title": match.group(2).strip()}
        for match in _HEADING_RE.finditer(text)
    ]


def _tables(text: str) -> list[str]:
    tables: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if _TABLE_LINE_RE.match(line):
            current.append(line.rstrip())
        else:
            if len(current) >= 2:
                tables.append("\n".join(current))
            current = []
    if len(current) >= 2:
        tables.append("\n".join(current))
    if "<table" in text.lower():
        try:
            from .ocr_tables import html_table_markdown
        except ImportError:
            from ocr_tables import html_table_markdown

        tables.extend(
            projection
            for html in re.findall(r"<table\b[^>]*>.*?</table\s*>", text, re.I | re.S)
            if (projection := html_table_markdown(html))
        )
    return list(dict.fromkeys(tables))


def _footnotes(text: str) -> list[str]:
    return [
        match.group(0).strip() for line in text.splitlines() if (match := _FOOTNOTE_RE.match(line))
    ]


def _exact_values(text: str, field_type: str) -> list[str]:
    return list(
        dict.fromkeys(
            match.group(0).strip().rstrip(".,;:")
            for match in _FIELD_PATTERNS[field_type].finditer(text)
        )
    )


def extract_exact_fields(text: str) -> dict[str, list[str]]:
    """Extract values whose exact spelling matters during lookup."""
    return {
        field_type: values
        for field_type in _FIELD_PATTERNS
        if (values := _exact_values(text, field_type))
    }


def _portable_evidence_images(
    content: str,
    page: Path,
    wiki: Path,
    counts: Counter[str],
    assets: dict[str, bytes],
    source_dir: Path | None = None,
) -> str:
    """Put local images beside the evidence pages for portable Markdown previews."""
    bases = [page.parent, wiki / "pages" / "concepts", page.parent.parent]
    asset_dir = page.parent / "assets"
    if source_dir is not None:
        bases.insert(0, source_dir)

    def rebase(target: str, _alt: str) -> str | None:
        local = local_image_target(target)
        if local is None:
            return target
        for base in bases:
            image = (base / local).resolve()
            if not image.is_file() or (source_dir is None and not image.is_relative_to(wiki)):
                continue
            if image.parent != asset_dir:
                data = image.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                image = asset_dir / f"{digest[:32]}{image.suffix.lower()}"
                if assets.get(image.relative_to(wiki).as_posix()) != data and (
                    not image.is_file() or image.read_bytes() != data
                ):
                    assets[image.relative_to(wiki).as_posix()] = data
            relative = relative_markdown_target(image, page.parent)
            if relative != target:
                counts["rebased_images"] += 1
            return relative
        counts["missing_images"] += 1
        return None

    return _EMPTY_OCR_IMAGE_WRAPPER.sub("", rewrite_markdown_images(content, rebase))


def persist_raw_evidence(
    content: str,
    source_name: str,
    wiki_dir: str | Path,
    *,
    visual_notes: dict[int, str] | None = None,
    source_id: str | None = None,
    source_version: str | None = None,
    staged: bool = False,
    base_revision: str | None = None,
    revision: str | None = None,
    media_timeline: bool = False,
    code_evidence: bool = False,
    image_source_dir: Path | None = None,
) -> dict[str, Any]:
    """Write a complete evidence revision and optionally make it searchable."""
    wiki_root = Path(wiki_dir).expanduser().resolve()
    if not code_evidence:
        content = strip_secrets(content)
    source_name = strip_secrets(source_name)
    source_id = source_id or _sha256_text(f"name:{source_name}")[:24]
    source_version = source_version or _sha256_text(content)
    if base_revision is None:
        with publication_view(wiki_root):
            base_revision = active_source(wiki_root, source_id).get("revision", "")
    revision = revision or uuid4().hex
    if not re.fullmatch(r"[a-f0-9]{32}", revision):
        raise ValueError("Invalid evidence revision ID")
    key = f"{_safe_slug(Path(source_name).stem)}-{source_id}-{revision}"
    root = wiki_root / "source" / "evidence" / key
    pages_dir = root / "pages"
    raw_path = root / "raw.md"
    records_path = root / "evidence.jsonl"
    manifest_path = root / "manifest.json"
    units = _evidence_units(
        content, EVIDENCE_SCHEMA_VERSION, media_timeline=media_timeline,
        code_evidence=code_evidence,
    )
    notes = {number: strip_secrets(note) for number, note in (visual_notes or {}).items()}
    if notes.keys() - {unit["page_number"] for unit in units}:
        raise ValueError("Reviewed observations must refer to existing source pages or slides")
    records: list[dict[str, Any]] = []
    field_totals: Counter[str] = Counter()
    table_total = 0
    footnote_total = 0

    _atomic_write(raw_path, content)
    for index, unit in enumerate(units, start=1):
        unit_text = str(unit["text"])
        observation = notes.get(unit["page_number"], "").strip()
        fields = {} if code_evidence else extract_exact_fields(unit_text)
        tables = (
            [] if code_evidence
            else list(dict.fromkeys([*_tables(unit_text), *_tables(observation)]))
        )
        footnotes = [] if code_evidence else _footnotes(unit_text)
        if unit["locator_type"] != "article":
            field_totals.update({name: len(values) for name, values in fields.items()})
            table_total += len(tables)
            footnote_total += len(footnotes)
        page_name = f"page-{index:04d}.md"
        page_path = pages_dir / page_name
        title = f"{source_name} — {unit['locator']}"
        if code_evidence:
            longest_run = max((len(run) for run in re.findall(r"`+", unit_text)), default=0)
            fence = "`" * max(3, longest_run + 1)
            excerpt = f"{fence}\n{unit_text}\n{fence}"
        else:
            excerpt = unit_text.rstrip()
        page_content = (
            "---\n"
            "type: source_evidence\n"
            f"title: {json.dumps(title, ensure_ascii=False)}\n"
            f"description: {json.dumps('Lossless source evidence locator', ensure_ascii=False)}\n"
            f"provenance: {json.dumps(source_name, ensure_ascii=False)}\n"
            f"source_id: {json.dumps(source_id)}\n"
            f"source_version: {json.dumps(source_version)}\n"
            f"timestamp: {datetime.now(timezone.utc).isoformat()}\n"
            "---\n"
            f"# {title}\n\n"
            f"{excerpt}\n"
        )
        if observation:
            page_content += f"\n### Reviewed visual observations\n\n{observation}\n"
        image_assets: dict[str, bytes] = {}
        if not code_evidence:
            page_content = _portable_evidence_images(
                page_content, page_path, wiki_root, Counter(), image_assets, image_source_dir,
            )
        for relative, data in image_assets.items():
            atomic_bytes(wiki_root / relative, data)
        _atomic_write(page_path, page_content)
        record = {
            "schema_version": EVIDENCE_SCHEMA_VERSION,
            "id": f"source/evidence/{key}/pages/page-{index:04d}",
            "source_key": key,
            "source_id": source_id,
            "source_version": source_version,
            "source_name": source_name,
            "locator_type": unit["locator_type"],
            "locator": unit["locator"],
            "page_number": unit["page_number"],
            "path": str(page_path),
            "text": unit_text,
            "text_sha256": _sha256_text(unit_text),
            "blocks": block_records(unit_text, code=code_evidence),
            "page_sha256": _sha256_text(page_content),
            "reviewed_visual": observation,
            "headings": [] if code_evidence else _headings(unit_text),
            "exact_fields": fields,
            "tables": tables,
            "footnotes": footnotes,
        }
        if unit["locator_type"] == "article":
            record["article_number"] = unit["article_number"]
        if code_evidence:
            record["code_locator"] = unit["code_locator"]
            record["code_routes"] = unit["code_routes"]
        records.append(record)

    _atomic_write(
        records_path,
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
    )
    source_sha256 = _sha256_text(content)
    raw_copy_sha256 = hashlib.sha256(raw_path.read_bytes()).hexdigest()
    manifest = {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "source_key": key,
        "source_id": source_id,
        "source_version": source_version,
        "revision": revision,
        "base_revision": base_revision,
        "source_name": source_name,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_sha256": source_sha256,
        "raw_copy_sha256": raw_copy_sha256,
        "raw_copy_sha256_matches": source_sha256 == raw_copy_sha256,
        "source_chars": len(content),
        "locator_units_expected": len(units),
        "locator_units_indexed": len(records),
        "block_version": BLOCK_VERSION,
        "blocks_indexed": sum(len(record["blocks"]) for record in records),
        "articles_indexed": sum(record["locator_type"] == "article" for record in records),
        "tables_indexed": table_total,
        "visual_locators_indexed": sum(bool(record["reviewed_visual"]) for record in records),
        "footnotes_indexed": footnote_total,
        "exact_fields_indexed": dict(field_totals),
        "outline": _headings(content),
        "records_path": str(records_path),
        "records_sha256": hashlib.sha256(records_path.read_bytes()).hexdigest(),
        "raw_path": str(raw_path),
        "coverage_complete": source_sha256 == raw_copy_sha256 and len(units) == len(records),
    }
    if media_timeline:
        manifest["media_timeline"] = True
    if code_evidence:
        manifest["code_evidence"] = True
    _atomic_write(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False))
    if not manifest["coverage_complete"]:
        raise RuntimeError(f"raw evidence coverage verification failed for {source_name}")
    if not staged:
        publish_changes(wiki_root, lambda: evidence_publication(wiki_root, manifest_path))
    return manifest


def verify_evidence_bundle(manifest_path: str | Path) -> dict[str, Any]:
    root = Path(manifest_path).parent
    manifest: dict[str, Any] = {}
    records = []
    raw_matches = False
    complete = False
    try:
        manifest = read_json(Path(manifest_path))
        if not isinstance(manifest, dict):
            raise ValueError("Invalid evidence manifest")
        raw = (root / "raw.md").read_bytes().decode("utf-8")
        raw_matches = _sha256_text(raw) == manifest["source_sha256"]
        record_bytes = (root / "evidence.jsonl").read_bytes()
        records = [json.loads(line) for line in record_bytes.splitlines() if line]
        schema_version = manifest.get("schema_version", 1)
        units = _evidence_units(
            raw, schema_version, media_timeline=manifest.get("media_timeline", False),
            code_evidence=manifest.get("code_evidence", False),
        )
        complete = (
            raw_matches
            and len(units) == len(records) == manifest["locator_units_expected"]
            and (
                "records_sha256" not in manifest
                or hashlib.sha256(record_bytes).hexdigest() == manifest["records_sha256"]
            )
        )
        if schema_version == 2:
            complete = complete and manifest.get("articles_indexed") == sum(
                unit["locator_type"] == "article" for unit in units
            )
        if "block_version" in manifest:
            complete = (
                complete and manifest["block_version"] == BLOCK_VERSION
                and manifest.get("blocks_indexed") == sum(len(row["blocks"]) for row in records)
            )
        for index, (unit, record) in enumerate(zip(units, records), start=1):
            page = f"page-{index:04d}.md"
            complete = (
                complete
                and record["id"] == f"source/evidence/{root.name}/pages/{Path(page).stem}"
                and record["source_key"] == root.name == manifest["source_key"]
                and record.get("source_id") == manifest.get("source_id")
                and record.get("source_version") == manifest.get("source_version")
                and record.get("article_number") == unit.get("article_number")
                and record.get("code_locator") == unit.get("code_locator")
                and record.get("code_routes") == unit.get("code_routes")
                and all(record.get(field) == unit[field] for field in (
                    "locator", "locator_type", "page_number", "text",
                ))
                and record["text_sha256"] == _sha256_text(unit["text"])
                and (
                    "block_version" not in manifest
                    or record["blocks"] == block_records(
                        unit["text"], code=bool(manifest.get("code_evidence")),
                    )
                )
                and (root / "pages" / page).is_file()
                and (
                    "page_sha256" not in record
                    or hashlib.sha256((root / "pages" / page).read_bytes()).hexdigest()
                    == record["page_sha256"]
                )
            )
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        if not isinstance(manifest, dict):
            manifest = {}
        complete = False
    return {
        "coverage_complete": complete,
        "raw_copy_sha256_matches": raw_matches,
        "locator_units_expected": manifest.get("locator_units_expected", 0),
        "locator_units_indexed": len(records),
        "articles_indexed": manifest.get("articles_indexed", 0),
    }


def repair_evidence_image_links(wiki_dir: str | Path) -> dict[str, int]:
    """Repair generated locator pages while retaining the archived extraction and its index."""
    wiki = Path(wiki_dir).expanduser().resolve()
    counts: Counter[str] = Counter()

    def prepare() -> dict[str, bytes]:
        changes: dict[str, bytes] = {}
        for path in sorted((wiki / "source" / "evidence").glob("*/manifest.json")):
            records_path = path.with_name("evidence.jsonl")
            records = [json.loads(line) for line in records_path.read_bytes().splitlines() if line]
            pages = {}
            for row in records:
                page = path.parent / "pages" / f"{Path(row['id']).name}.md"
                original = page.read_text(encoding="utf-8")
                repaired = _portable_evidence_images(original, page, wiki, counts, changes)
                if repaired != original:
                    row["page_sha256"] = _sha256_text(repaired)
                    pages[page.relative_to(wiki).as_posix()] = repaired.encode("utf-8")
            if not pages:
                continue
            if not verify_evidence_bundle(path)["coverage_complete"]:
                raise ValueError(
                    f"Cannot repair evidence with invalid checksums: {path.parent.name}"
                )
            manifest = read_json(path)
            record_bytes = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records)
            manifest["records_sha256"] = _sha256_text(record_bytes)
            changes.update(pages)
            changes[records_path.relative_to(wiki).as_posix()] = record_bytes.encode("utf-8")
            changes[path.relative_to(wiki).as_posix()] = json_bytes(manifest)
            counts["pages_repaired"] += len(pages)
        return changes

    publish_changes(wiki, prepare)
    return dict.fromkeys(("pages_repaired", "rebased_images", "missing_images"), 0) | dict(counts)


def evidence_publication(
    wiki_dir: Path, manifest_path: Path, outputs: list[str] | None = None
) -> dict[str, bytes]:
    """Build the active pointer after verifying a staged evidence revision."""
    manifest = read_json(manifest_path)
    source_id = manifest["source_id"]
    destination = active_path(wiki_dir, source_id)
    current = active_source(wiki_dir, source_id)
    if current.get("revision") == manifest["revision"]:
        return {}
    if current.get("revision", "") != manifest["base_revision"]:
        raise ValueError("A newer revision has been published. Start a fresh compile.")
    if (
        outputs is None and current.get("outputs")
        and current.get("source_version") != manifest["source_version"]
    ):
        raise ValueError(
            "Compile this source to update its published concepts and evidence together."
        )
    if not verify_evidence_bundle(manifest_path)["coverage_complete"]:
        raise ValueError("Source evidence did not pass integrity verification")
    return {
        destination.relative_to(wiki_dir).as_posix(): json_bytes({
            "source_id": source_id,
            "source_version": manifest["source_version"],
            "source_key": manifest["source_key"],
            "revision": manifest["revision"],
            "compiled_revision": (
                current.get("compiled_revision") if outputs is None else manifest["revision"]
            ),
            "outputs": current.get("outputs", []) if outputs is None else outputs,
            "source_name": manifest["source_name"],
        })
    }


def reindex_raw_evidence(manifest_path: str | Path, wiki_dir: str | Path) -> dict[str, Any]:
    """Upgrade active source evidence from its saved extraction and retain compiled pages."""
    wiki = Path(wiki_dir).expanduser().resolve()
    path = Path(manifest_path).expanduser().resolve()
    if path.name != "manifest.json" or path.parent.parent != wiki / "source" / "evidence":
        raise ValueError("Expected an evidence manifest within this wiki")
    with publication_view(wiki):
        manifest = read_json(path)
        source_id = manifest["source_id"]
        current = active_source(wiki, source_id)
        if current.get("source_key") != path.parent.name:
            raise ValueError("Reindexing requires the active source evidence manifest")
        if not verify_evidence_bundle(path)["coverage_complete"]:
            raise ValueError("Source evidence did not pass integrity verification")
        if manifest.get("schema_version", 1) == EVIDENCE_SCHEMA_VERSION:
            return manifest
        raw = (path.parent / "raw.md").read_bytes().decode("utf-8")
        records = (
            json.loads(line) for line in (path.parent / "evidence.jsonl").read_bytes().splitlines()
            if line
        )
        notes = {
            record["page_number"]: record["reviewed_visual"]
            for record in records
            if record.get("reviewed_visual")
        }
    upgraded = persist_raw_evidence(
        raw, manifest["source_name"], wiki, visual_notes=notes,
        source_id=source_id, source_version=manifest["source_version"],
        staged=True, base_revision=current["revision"],
        code_evidence=manifest.get("code_evidence", False),
    )
    new_path = Path(upgraded["raw_path"]).with_name("manifest.json")
    publish_changes(wiki, lambda: evidence_publication(wiki, new_path))
    return upgraded


def attach_reviewed_visual_evidence(
    manifest_path: str | Path, notes_markdown: str, wiki_dir: str | Path
) -> dict[str, Any]:
    """Attach page-scoped visual observations; leave the exact extracted copy intact."""
    path = Path(manifest_path).resolve()
    root = Path(wiki_dir).expanduser().resolve() / "source" / "evidence"
    if path.name != "manifest.json" or path.parent.parent != root:
        raise ValueError("Expected an evidence manifest within this wiki")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    raw = (path.parent / "raw.md").read_bytes().decode("utf-8")
    if not verify_evidence_bundle(path)["coverage_complete"]:
        raise ValueError("Evidence manifest and original extraction do not match")
    matches = list(_LOCATOR_RE.finditer(notes_markdown))
    if not matches or any(
        not match["number"] or match["kind"].casefold() not in {"page", "slide"}
        for match in matches
    ):
        raise ValueError("Use explicit '## Page N' or '## Slide N' headings for observations")
    units = _locator_units(notes_markdown)
    numbers = [unit["page_number"] for unit in units]
    if None in numbers or len(set(numbers)) != len(numbers):
        raise ValueError("Use one '## Page N' or '## Slide N' heading per reviewed locator")
    if set(numbers) - {unit["page_number"] for unit in _locator_units(raw)}:
        raise ValueError("Reviewed observations must refer to existing source pages or slides")
    observations = {}
    for unit in units:
        body = unit["text"].split("\n", 1)[-1].strip()
        if not body or body == unit["text"]:
            raise ValueError("Reviewed visual observations must not be empty")
        observations[unit["page_number"]] = body
    source_id = manifest.get("source_id")
    wiki = root.parent.parent
    with publication_write(wiki):
        active = active_source(wiki, source_id) if source_id else {}
        is_pending = source_id is not None and (
            active.get("revision", "") == manifest["base_revision"]
        )
        if source_id and not is_pending and active.get("revision") != manifest["revision"]:
            raise ValueError(
                "Visual observations must target the active or a current staged revision"
            )
        # Read the latest notes under the lock so concurrent reviews cannot lose observations.
        prior_notes = {}
        for line in (path.parent / "evidence.jsonl").read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("reviewed_visual"):
                prior_notes[row["page_number"]] = row["reviewed_visual"]
        result = persist_raw_evidence(
            raw,
            manifest["source_name"],
            wiki_dir,
            visual_notes=prior_notes | observations,
            source_id=source_id,
            source_version=manifest.get("source_version"),
            staged=True,
            base_revision=active.get("revision", ""),
            revision=manifest["revision"] if is_pending else None,
        )
    if not is_pending:
        new_path = Path(result["raw_path"]).with_name("manifest.json")
        publish_changes(wiki, lambda: evidence_publication(wiki, new_path))
    return result


def _query_terms(query: str) -> list[str]:
    try:
        from query_multihop import query_terms

        return sorted(query_terms(query))
    except ImportError:
        return re.findall(r"[a-z0-9_.@/-]{2,}|[\u4e00-\u9fff]{2,}", query.casefold())


def _query_page_numbers(query: str) -> set[int]:
    numbers = {
        int(value)
        for match in re.findall(
            r"(?:\b(?:page|slide)|页)\s*[-(]?\s*(\d{1,4})(?!\d)"
            r"|第\s*(\d{1,4})\s*[页頁]",
            query,
            re.IGNORECASE,
        )
        for value in match
        if value
    }
    lowered = query.casefold()
    if "second cover" in lowered or "第二封面" in query:
        numbers.add(2)
    if "cover page" in lowered or "封面" in query:
        numbers.add(1)
    return numbers


def _fuzzy_term_expansion(
    terms: list[str], vocabulary: Counter[str]
) -> tuple[list[str], dict[str, str]]:
    """Correct high-confidence OCR/query typos against this document's vocabulary."""
    expanded = list(terms)
    corrections: dict[str, str] = {}
    for normalized in terms:
        if len(normalized) < 5 or not normalized.isalpha() or normalized in vocabulary:
            continue
        matcher = SequenceMatcher(None, "", normalized, autojunk=False)
        best_key = (0.86, 0, "")
        for candidate, frequency in vocabulary.items():
            if candidate[0] != normalized[0] or abs(len(candidate) - len(normalized)) > 2:
                continue
            matcher.set_seq1(candidate)
            if matcher.quick_ratio() < best_key[0]:
                continue
            key = (matcher.ratio(), frequency, candidate)
            if key > best_key:
                best_key = key
        best = best_key[2]
        if best:
            corrections[normalized] = best
            if best not in expanded:
                expanded.append(best)
    return expanded, corrections


def _query_phrases(query: str, corrections: dict[str, str]) -> list[str]:
    phrases = [
        phrase.strip().casefold()
        for phrase in re.findall(r"[`\"“”']([^`\"“”']{3,})[`\"“”']", query)
    ]
    stop = {
        "what",
        "which",
        "when",
        "where",
        "how",
        "does",
        "did",
        "this",
        "that",
        "with",
        "from",
        "answer",
        "according",
        "provided",
    }
    tokens = [
        corrections.get(token, token)
        for token in re.findall(r"[a-z][a-z0-9_-]{2,}", query.casefold())
        if token not in stop
    ]
    phrases.extend(
        f"{left} {right}"
        for left, right in zip(tokens, tokens[1:])
        if len(left) >= 4 and len(right) >= 4
    )
    return list(dict.fromkeys(phrase for phrase in phrases if phrase))


def _requested_field_types(query: str) -> set[str]:
    try:
        from .query_understanding import requested_field_types
    except ImportError:
        from query_understanding import requested_field_types

    return set(requested_field_types(query))


def _excerpt(text: str, terms: list[str], max_chars: int = 4200) -> str:
    if len(text) <= max_chars:
        return text
    lowered = text.casefold()
    positions = [position for term in terms if (position := lowered.find(term.casefold())) >= 0]
    center = min(positions) if positions else 0
    start = max(0, center - max_chars // 3)
    end = min(len(text), start + max_chars)
    return text[start:end]


def _load_records(wiki_dir: str | Path) -> tuple[tuple[dict[str, Any], ...], Counter[str]]:
    root = Path(wiki_dir).expanduser().resolve() / "source" / "evidence"
    with publication_view(root.parent.parent):
        memo = publication_read_memo(root.parent.parent)
        key = ("raw_records", root)
        if memo is not None and key in memo:
            return memo[key]
        records = _cached_records(evidence_revisions(wiki_dir))
        if memo is not None:
            memo[key] = records
        return records


def _evidence_revision(path: Path) -> tuple[Path, int, int, int, int]:
    stat = path.stat()
    return path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino


def evidence_revisions(wiki_dir: str | Path) -> tuple[tuple[Path, int, int, int, int], ...]:
    root = Path(wiki_dir).expanduser().resolve() / "source" / "evidence"
    with publication_view(root.parent.parent):
        memo = publication_read_memo(root.parent.parent)
        cache_key = ("active_evidence_revisions", root)
        if memo is not None and cache_key in memo:
            return memo[cache_key]
        pointers = _evidence_pointers(root)
        active_keys = {item.get("source_key") for item in pointers}
        active_ids = {item.get("source_id") for item in pointers if item.get("source_id")}
        active_versions = {
            (item.get("source_name"), item.get("source_version")) for item in pointers
            if item.get("source_name") and item.get("source_version")
        }
        signature = []
        for path in sorted(root.glob("*/evidence.jsonl")):
            try:
                if path.parent.name not in active_keys:
                    if re.search(r"-[a-f0-9]{24}-[a-f0-9]{32}$", path.parent.name):
                        continue
                    manifest_path = path.parent / "manifest.json"
                    if not manifest_path.is_file():
                        continue
                    manifest = _cached_pointer(_evidence_revision(manifest_path))
                    if manifest.get("source_id") in active_ids or (
                        manifest.get("source_name"), manifest.get("source_version"),
                    ) in active_versions:
                        continue
                signature.append(_evidence_revision(path))
            except (OSError, ValueError):
                continue
        result = tuple(signature)
        if memo is not None:
            memo[cache_key] = result
        return result


@lru_cache(maxsize=8192)
def _cached_pointer(revision: tuple[Path, int, int, int, int]) -> dict:
    result = read_json(revision[0])
    return result if isinstance(result, dict) else {}


def _evidence_pointers(root: Path) -> tuple[dict, ...]:
    memo = publication_read_memo(root.parent.parent)
    key = ("evidence_pointers", root)
    if memo is not None and key in memo:
        return memo[key]
    pointers = []
    for path in (root / ".active").glob("*.json"):
        try:
            pointers.append(_cached_pointer(_evidence_revision(path)))
        except (ValueError, OSError):
            continue
    result = tuple(pointers)
    if memo is not None:
        memo[key] = result
    return result


def _named_source_key(wiki_dir: str | Path, query: str) -> str | None:
    """Resolve only an explicit, unique name from the current source catalog."""
    lowered = query.casefold()
    root = Path(wiki_dir).expanduser().resolve() / "source" / "evidence"
    matches = {}
    for pointer in _evidence_pointers(root):
        name = str(pointer.get("source_name") or "").casefold()
        stem = Path(name).stem
        key = str(pointer.get("source_key") or "")
        if not name or not re.fullmatch(r"[^/\\]+-[a-f0-9]{24}-[a-f0-9]{32}", key):
            continue
        if name in lowered:
            matches[key] = 2
        elif len(stem) >= 4 and re.search(r"[\u4e00-\u9fff]", stem) and stem in lowered:
            matches[key] = 1
        elif any(f"{left}{stem}{right}" in lowered for left, right in (
            ('"', '"'), ('《', '》'), ('`', '`'),
        )):
            matches[key] = 1
    exact = [key for key, strength in matches.items() if strength == 2]
    if len(matches) == 1:
        return next(iter(matches))
    if len(exact) == 1:
        # Prefer a full filename only over the same basename with another extension.
        pointers = _evidence_pointers(root)
        stems = {
            Path(str(pointer.get("source_name") or "").casefold()).stem
            for pointer in pointers if pointer.get("source_key") in matches
        }
        return exact[0] if len(stems) == 1 else None
    return None


def _named_value_request(query: str) -> str:
    field = re.search(
        r"(课时|课程时长|发布日期|截止日期|版本号|作者)\s*(?:是)?"
        r"(?:多少|什么|哪天|谁)(?:呢)?[？?。\s]*$",
        query,
    )
    qualifiers = (
        r"分别|比较|区别|较早|最新|最晚|排除|不含|折算|换算|如果|假如|"
        r"以及|另外|同时|去年|今年|上次|旧版"
    )
    if not field or re.search(qualifiers, query):
        return ""
    if len(re.findall(r"[？?]", query)) > 1:
        return ""
    return field[1]


def _unique_document_value(query: str, text: str, workbook: bool) -> str:
    """Extract a literal scalar only from an unambiguous field or worksheet."""
    label = _named_value_request(query)
    if not label:
        return ""
    if workbook:
        headings = list(re.finditer(r"^##[ \t]+([^\n]+)$", text, re.M))
        named = []
        normalized = query.casefold()
        for index, heading in enumerate(headings):
            name = heading[1].strip().casefold()
            parts = re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}", name)
            if name in normalized or len(parts) >= 2 and all(word in normalized for word in parts):
                end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
                named.append(text[heading.end() : end])
        if len(named) != 1:
            return ""
        text = named[0]
    values = set()
    field_label = r"(?:课时|课程时长|总时长)" if label in {"课时", "课程时长"} else re.escape(label)
    for line in text.splitlines():
        cells = [part.strip().strip("* ") for part in line.strip().strip("|").split("|")]
        head = re.sub(r"^[-#*\s]+", "", cells[0]) if cells else ""
        if len(cells) > 1 and re.fullmatch(field_label, head) and cells[1]:
            values.add(cells[1])
        if literal := re.match(rf"{field_label}\s*[：:]\s*(.+)$", head):
            values.add(literal[1])
        if workbook and label in {"课时", "课程时长"} and re.match(
            r"[0-9]+\s*天\s*[，,]\s*共\s*[0-9]+(?:\.[0-9]+)?\s*(?:小时|学时)", head
        ):
            values.add(head)
    if len(values) != 1:
        return ""
    value = next(iter(values))
    return value if 0 < len(value) <= 160 else ""


def search_named_source(
    query: str, wiki_dir: Path, plan: dict[str, Any], limit: int,
) -> list[dict[str, Any]]:
    """Try one explicitly named source; callers can fall back to the whole Wiki."""
    if not (
        _named_value_request(query) or _requested_level_count(query) or plan.get("article_numbers")
    ):
        return []
    with publication_view(wiki_dir):
        source_key = _named_source_key(wiki_dir, query)
        if not source_key:
            return []
        return search_raw_evidence(
            query, wiki_dir, limit=limit, plan=plan, language_page_paths=(), source_key=source_key
        )


def _requested_level_count(query: str) -> int:
    levels = re.search(
        r"的\s*([二三四五六七八九2-9])\s*(?:个)?等级\s*(?:分别)?是(?:什么|哪些)[？?\s]*$",
        query,
    )
    if not levels or re.search(r"以及|还要|另外|[？?].+[？?]", query):
        return 0
    return int(levels[1]) if levels[1].isascii() else "零一二三四五六七八九".index(levels[1])


def _numbered_level_labels(query: str, text: str) -> tuple[str, ...]:
    """Copy a complete, consistently labeled series from one named source unit."""
    count = _requested_level_count(query)
    if not count:
        return ()
    labels: dict[tuple[str, str], dict[int, set[str]]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip().lstrip("# ")
        match = re.fullmatch(
            r"([^。；·:：|]{0,18}?)([一二三四五六七八九1-9])级([^。；·:：|]{0,12})"
            r"\s*[·:：]\s*([^。；|]{1,60})", line,
        )
        if match:
            family = (match[1].strip(), match[3].strip())
            rank = int(match[2]) if match[2].isascii() else "零一二三四五六七八九".index(match[2])
            labels.setdefault(family, {}).setdefault(rank, set()).add(line)
    expected_ranks = set(range(1, count + 1))
    complete = [
        by_rank for by_rank in labels.values()
        if by_rank.keys() == expected_ranks and all(len(items) == 1 for items in by_rank.values())
    ]
    if len(complete) != 1:
        return ()
    return tuple(next(iter(complete[0][rank])) for rank in range(1, count + 1))


def _decode_evidence_bundle(path: Path) -> tuple[list[dict[str, Any]], Counter[str]]:
    records: list[dict[str, Any]] = []
    vocabulary: Counter[str] = Counter()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip() and isinstance(record := json.loads(line), dict):
                searchable = str(record.get("text", ""))
                if observation := record.get("reviewed_visual"):
                    searchable += "\n" + observation
                text = searchable.casefold()
                vocabulary.update(re.findall(r"[a-z][a-z0-9_-]{3,}", text))
                record["path"] = str(path.parent / "pages" / Path(record["id"]).name) + ".md"
                record["_folded_text"] = text
                record["_normalized_text"] = re.sub(r"\s+", " ", text)
                records.append(record)
    except (OSError, ValueError):
        pass
    return records, vocabulary


@lru_cache(maxsize=2)
def _cached_records(
    signature: tuple[tuple[Path, int, int, int, int], ...],
) -> tuple[tuple[dict[str, Any], ...], Counter[str]]:
    projections = {}
    if signature:
        wiki_dir = signature[0][0].parents[3]
        if (wiki_dir / "graph" / ".retrieval.sqlite3").is_file():
            try:
                if __package__:
                    from .retrieval_index import read_evidence_projections
                else:
                    from retrieval_index import read_evidence_projections
            except ImportError:
                pass
            else:
                projections = read_evidence_projections(wiki_dir, signature)
    records: list[dict[str, Any]] = []
    vocabulary: Counter[str] = Counter()
    for path, *_ in signature:
        bundle = projections.get(path)
        bundle_rows, bundle_terms = bundle if bundle is not None else _decode_evidence_bundle(path)
        records.extend(bundle_rows)
        vocabulary.update(bundle_terms)
    return tuple(records), vocabulary


def search_indexed_blocks(
    variants: list[str], wiki_dir: Path, limit: int, plan: dict[str, Any],
) -> list[dict[str, Any]]:
    """Fetch current source pages through the bounded block index for ordinary lookups."""
    if plan.get("intent") not in {"fact", "definition", "procedure", "comparison", "relationship"}:
        return []
    if plan.get("temporal_context", {}).get("requested") or any(plan.get(key) for key in (
        "aggregation_requested", "article_numbers", "page_numbers", "numeric_constraints",
        "field_types", "jurisdictions", "audiences", "conditions", "structural_terms",
    )):
        return []
    if __package__:
        from .retrieval_index import page_revision, source_candidates
    else:
        from retrieval_index import page_revision, source_candidates

    result = []
    pointers: dict[str, dict] = {}
    terms = _query_terms(variants[0]) if variants else []
    with publication_view(wiki_dir):
        for item in source_candidates(wiki_dir, variants, limit):
            key = item["locator"]
            source_id = item["source_id"]
            if not isinstance(source_id, str) or not re.fullmatch(r"[a-f0-9]{24}", source_id):
                return []
            if source_id not in pointers:
                pointers[source_id] = active_source(wiki_dir, source_id)
            pointer = pointers[source_id]
            if pointer.get("source_key") != item["bundle"]:
                return []
            path = wiki_dir / f"{key}.md"
            try:
                if not path.resolve().is_relative_to(wiki_dir) or (
                    page_revision(path) != item["page_stamp"]
                ):
                    return []
                page = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeError):
                return []
            # Generated locator pages contain metadata, a title, then the exact source text.
            # Block offsets refer to the original text, so the full current page stays citable.
            body = page.split("\n---\n", 1)[-1].lstrip("\n").partition("\n\n")[2]
            original = body[:item.get("source_length", 0)]
            exact = bool(original and _sha256_text(original) == item.get("source_digest"))
            if exact:
                excerpt = original[item["start"]:item["end"]]
            else:
                excerpt = ""
            if not excerpt.strip() or len(excerpt) > 1400:
                excerpt = _excerpt(body, terms)
            context = item.get("context", "") if exact else ""
            result.append({
                "file": key, "id": key, "path": str(path), "type": "source_evidence",
                "name": item["title"], "citation_title": item["title"], "stream": "raw",
                "score": item["score"], "text": excerpt,
                "evidence_excerpt": f"{context}\n{excerpt}" if context else excerpt,
                "source_name": item["source_name"], "source_id": source_id,
                "source_version": pointer.get("source_version"),
                **({"event_id": item["event_id"], "event_path": item["event_path"]}
                   if "event_id" in item else {}),
                **({"source_span": {
                    "start": item["start"], "end": item["end"], "kind": item["kind"],
                    "section": item["section"], "digest": item["source_digest"],
                }} if exact else {}),
                "scope": "public", "status": "current",
            })
    return result


def search_raw_evidence(
    query: str,
    wiki_dir: str | Path,
    limit: int = 10,
    plan: dict[str, Any] | None = None,
    *,
    language_page_paths: tuple[str, ...] | None = None,
    source_key: str | None = None,
) -> list[dict[str, Any]]:
    """BM25-search lossless evidence with locator and exact-field boosts."""
    if source_key is None:
        records, vocabulary = _load_records(wiki_dir)
    else:
        if not re.fullmatch(r"[^/\\]+-[a-f0-9]{24}-[a-f0-9]{32}", source_key):
            return []
        path = Path(wiki_dir) / "source" / "evidence" / source_key / "evidence.jsonl"
        try:
            records, vocabulary = _cached_records((_evidence_revision(path),))
        except OSError:
            return []
    if not records:
        return []
    literal_answer: str | tuple[str, ...] = ""
    if source_key and len(records) == 1:
        record = records[0]
        workbook = Path(record["source_name"]).suffix.casefold() in {".xlsx", ".xlsm"}
        literal_answer = _unique_document_value(query, record["text"], workbook) or (
            _numbered_level_labels(query, record["text"])
        )
    terms = _query_terms(query)
    if not terms:
        return []
    # Compound labels in questions (e.g. platform-to-service) need their
    # individual categories too. Only add translations supported by this corpus.
    compounds = {
        part
        for term in terms
        if "-" in term
        for part in term.split("-")
        if len(part) >= 3 and part in vocabulary
    }
    source_is_cjk = bool(re.search(r"[\u4e00-\u9fff]", query))
    translated_facets: set[str] = set()
    if source_is_cjk or language_page_paths is not None:
        try:
            from .query_language import cross_language_variants
        except ImportError:
            from query_language import cross_language_variants
        for variant in cross_language_variants(
            query, Path(wiki_dir) / "pages", page_paths=language_page_paths
        ):
            compounds.update(
                term for term in _query_terms(variant)
                if term in vocabulary or (not source_is_cjk and re.search(r"[\u4e00-\u9fff]", term))
            )
            if not source_is_cjk:
                translated_facets.update(re.findall(r"[\u4e00-\u9fff]{2,}", variant))
    terms, corrections = _fuzzy_term_expansion(sorted(set(terms) | compounds), vocabulary)
    phrases = _query_phrases(query, corrections)
    article_order = {number: index for index, number in enumerate(requested_articles(query))}
    page_numbers = set((plan or {}).get("page_numbers", [])) or _query_page_numbers(query)
    slide_numbers = {int(n) for n in re.findall(r"\bslide\s*[-(]?\s*(\d{1,4})(?!\d)", query, re.I)}
    if slide_numbers:
        page_numbers |= slide_numbers
    field_types = set((plan or {}).get("field_types", [])) or _requested_field_types(query)
    structural_terms = set((plan or {}).get("structural_terms", []))
    lowered_query = query.casefold()
    code_names = set(re.findall(r"[a-z_][a-z0-9_]*", lowered_query))
    code_focus: dict[tuple[str, str], int] = {}
    for record in records:
        code = record.get("code_locator")
        if not code:
            continue
        key = (record["source_key"], record["locator"])
        if record["locator"].casefold() in lowered_query:
            code_focus[key] = 4
        routes = record.get("code_routes")
        if routes is None or code["symbol"].casefold() not in code_names:
            continue
        code_focus[key] = 4
        for route in routes:
            caller = route["caller"].rsplit(".", 1)[-1].casefold()
            evidence = route.get("evidence", ())
            if caller in code_names or route.get("binding"):
                for locator in [route["site"], *evidence]:
                    related = (record["source_key"], locator)
                    priority = 2 if caller in code_names else 1
                    if route.get("binding") and evidence and locator == evidence[0]:
                        priority += 1
                    code_focus[related] = max(code_focus.get(related, 0), priority)
    # An explicitly mentioned file stem or a distinctive proper name at its
    # start should not lose to incidental vocabulary in an unrelated document.
    proper_names = {name.casefold() for name in re.findall(r"\b[A-Z][a-zA-Z]{3,}\b", query)}
    acronyms = re.findall(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]{2,}(?![A-Za-z0-9])", query)
    acronym_pattern = "|".join(word.casefold() for word in acronyms)
    topic = (
        re.compile(rf"(?<![a-z0-9])(?:{acronym_pattern})(?![a-z0-9])")
        if acronyms
        else None
    )
    stems = {name: Path(name).stem.casefold() for name in {r["source_name"] for r in records}}
    explicit_sources = {
        name for name, stem in stems.items()
        if name.casefold() in lowered_query
        or (len(stem) >= 4 and stem in lowered_query and re.search(r"[\u4e00-\u9fff]|[ _-]", stem))
    }
    lead_names = {name: re.split(r"[-_ ]", stem, maxsplit=1)[0] for name, stem in stems.items()}
    lead_counts = Counter(lead_names.values())
    named_sources = {
        name
        for name, stem in stems.items()
        if (len(stem) >= 4 and stem in lowered_query)
        or (lead_names[name] in proper_names and lead_counts[lead_names[name]] == 1)
    }
    titled_topic_sources = {name for name, stem in stems.items() if topic and topic.search(stem)}
    # Source names provide a topic signal when the query explicitly names an identifier.
    # Apply it on broad text lookups while leaving explicit page and field qualifiers ahead.
    topic_lookup = bool(
        titled_topic_sources and not source_is_cjk
        and not article_order and not page_numbers and not field_types
        and (plan or {}).get("intent") not in {"temporal_as_of", "temporal_current"}
    )
    if article_order:
        document_titles = {}
        for record in records:
            if record["locator_type"] == "document":
                title = next(
                    (
                        heading["title"]
                        for heading in record.get("headings", [])
                        if heading["level"] == 1
                    ),
                    "",
                )
                if title:
                    document_titles[record["source_name"]] = title.casefold()
        article_source_matches = {}
        for name, stem in stems.items():
            titles = {re.sub(r"[_ -](?:全文|全本)$", "", stem), document_titles.get(name, "")}
            titles.update(title.removeprefix("中华人民共和国") for title in list(titles))
            match_length = max(
                (len(value) for value in titles if len(value) >= 3 and value in lowered_query),
                default=0,
            )
            if match_length:
                article_source_matches[name] = match_length
        if article_source_matches:
            best = max(article_source_matches.values())
            named_sources = {
                name for name, length in article_source_matches.items() if length == best
            }
    role_lookup = any(role in lowered_query for role in ("defendant", "plaintiff"))
    citation_match = re.search(
        r"paper\s+by\s+(.+?)\s+published\s+in\s+((?:19|20)\d{2})",
        query,
        re.IGNORECASE,
    )
    tokenized: list[Counter[str]] = []
    document_frequency: Counter[str] = Counter()
    for record in records:
        lowered = record["_folded_text"]
        frequencies = Counter({term: lowered.count(term.casefold()) for term in terms})
        tokenized.append(frequencies)
        document_frequency.update(term for term, count in frequencies.items() if count)
    average_length = sum(max(1, len(str(record.get("text", "")))) for record in records) / len(
        records
    )
    record_by_locator = {
        (str(record.get("source_key", "")), int(record["page_number"])): record
        for record in records
        if isinstance(record.get("page_number"), int)
    }
    scored: list[tuple[int, float, dict[str, Any], dict[str, list[str]]]] = []
    inverse_frequency = {
        term: math.log(1 + (len(records) - df + 0.5) / (df + 0.5))
        for term, df in document_frequency.items()
    }
    for record, frequencies in zip(records, tokenized, strict=True):
        if article_order and record.get("article_number") and named_sources:
            if record["source_name"] not in named_sources:
                continue
        text = str(record.get("text", ""))
        length = max(1, len(text))
        score = 0.0
        for term in terms:
            tf = frequencies.get(term, 0)
            if not tf:
                continue
            idf = inverse_frequency[term]
            score += idf * (tf * 2.5) / (tf + 1.5 * (0.25 + 0.75 * length / average_length))
        page_number = record.get("page_number")
        locator_boost = 8.0 if literal_answer else 0.0
        if page_numbers and isinstance(page_number, int) and page_number in page_numbers:
            if (
                not slide_numbers
                or page_number not in slide_numbers
                or record.get("locator_type") == "slide"
            ):
                locator_boost += 8.0
        normalized_text = record["_normalized_text"]
        locator_boost += sum(8.0 for marker in structural_terms if marker in normalized_text)
        if code := record.get("code_locator"):
            locator_boost += 12 * code_focus.get((record["source_key"], record["locator"]), 0)
            short_name = code["symbol"].rsplit(".", 1)[-1].casefold()
            if short_name in code_names:
                locator_boost += 5
        article_rank = len(article_order)
        if not named_sources or record["source_name"] in named_sources:
            article_rank = article_order.get(record.get("article_number"), article_rank)
        if score <= 0 and locator_boost <= 0 and article_rank == len(article_order):
            continue
        phrase_boost = sum(
            2.5 + min(2.5, len(phrase.split()) * 0.4)
            for phrase in phrases
            if re.sub(r"\s+", " ", phrase) in normalized_text
        )
        if role_lookup and isinstance(page_number, int):
            phrase_boost += 10.0 / max(1, page_number)
        if citation_match and "cited" in lowered_query:
            author = re.sub(r"\s+", " ", citation_match.group(1).casefold()).strip()
            year = citation_match.group(2)
            first_author = re.search(
                rf"(?ims)^\s*{re.escape(author)}\s*,.{{0,1200}}?\b{year}\b"
                r".{0,400}?\(cited on page",
                text,
            )
            if first_author:
                phrase_boost += 14.0
        exact_fields = record.get("exact_fields", {})
        matched_fields = {
            field_type: list(exact_fields[field_type])
            for field_type in field_types
            if exact_fields.get(field_type)
        }
        if "money" in field_types and not code and ("money" in exact_fields or "元" in text):
            # Correct legacy OCR math classifications only for money lookups.
            if amounts := _exact_values(text, "money"):
                matched_fields["money"] = amounts
            else:
                matched_fields.pop("money", None)
        field_boost = 2.5 * len(matched_fields)
        source_boost = 12.0 if record["source_name"] in named_sources else 0.0
        if topic_lookup and record["source_name"] in titled_topic_sources:
            source_boost += 8.0
            if len(translated_facets) >= 2 and all(frequencies[term] for term in translated_facets):
                # Reward a passage or table row that actually relates the requested
                # concepts. Separate mentions across a long chapter are weaker.
                if any(
                    all(facet in line for facet in translated_facets) for line in text.splitlines()
                ):
                    source_boost += 8.0
        total = score + locator_boost + field_boost + phrase_boost + source_boost
        scored.append((article_rank, round(total, 6), record, matched_fields))

    scored.sort(
        key=lambda item: (
            item[0], item[2]["source_name"] not in explicit_sources,
            -item[1], item[2]["source_name"], item[2]["page_number"] or 0,
        )
    )
    seen_code = set()
    seen_texts = set()
    distinct = []
    for item in scored:
        record = item[2]
        if record.get("code_locator"):
            location = (record["source_key"], record["locator"])
            if location in seen_code:
                continue
            seen_code.add(location)
        if topic_lookup and record["source_name"] not in explicit_sources:
            content_key = record["_normalized_text"]
            if content_key in seen_texts:
                continue
            seen_texts.add(content_key)
        distinct.append(item)
    scored = distinct
    # Give each requested number a slot before accepting duplicate article numbers.
    if article_order:
        first_matches = {}
        other_matches = []
        for item in scored:
            rank = item[0]
            if rank < len(article_order) and rank not in first_matches:
                first_matches[rank] = item
            else:
                other_matches.append(item)
        scored = [*first_matches.values(), *other_matches]
    results: list[dict[str, Any]] = []
    for article_rank, total, record, matched_fields in scored[:limit]:
        text = record["text"]
        page_number = record["page_number"]
        neighbor_evidence = []
        if isinstance(page_number, int):
            for offset in (-2, -1, 1, 2):
                neighbor = record_by_locator.get(
                    (str(record.get("source_key", "")), page_number + offset)
                )
                if neighbor:
                    neighbor_evidence.append(
                        {
                            "page_number": neighbor["page_number"],
                            "locator": neighbor["locator"],
                            "text": _excerpt(str(neighbor.get("text", "")), terms, 1000),
                        }
                    )
        article_match = article_rank < len(article_order)
        if article_match:
            excerpt = text
        elif translated_facets and len(text) > 4200:
            try:
                from .query_display import focused_source_excerpt
            except ImportError:
                from query_display import focused_source_excerpt

            excerpt = focused_source_excerpt(text, translated_facets, 7200)
        else:
            excerpt = _excerpt(text, terms)
        article_title = next(
            (heading["title"] for heading in record.get("headings", []) if heading["level"] == 1),
            Path(record["source_name"]).stem,
        )
        results.append(
            {
                "file": record["id"],
                "id": record["id"],
                "path": record["path"],
                "type": "source_evidence",
                "name": f"{record['source_name']} — {record['locator']}",
                "citation_title": (
                    record["locator"] if record.get("code_locator") else article_title
                ),
                "score": round(total, 6),
                "stream": "raw",
                "text": excerpt,
                "evidence_excerpt": excerpt,
                "source_name": record["source_name"],
                "source_id": record.get("source_id"),
                "source_version": record.get("source_version"),
                "page_number": page_number,
                "locator": record["locator"],
                **({
                    "code_locator": record["code_locator"],
                    "code_routes": record.get("code_routes"),
                    "code_focus": code_focus.get((record["source_key"], record["locator"]), 0),
                } if record.get("code_locator") else {}),
                "article_number": record.get("article_number"),
                "article_match": article_match,
                "matched_fields": matched_fields,
                "reviewed_visual": _excerpt(record.get("reviewed_visual", ""), terms),
                "tables": list(record.get("tables", [])),
                "footnotes": list(record.get("footnotes", [])),
                "neighbor_evidence": neighbor_evidence,
                "answer_hints": [],
                "source_authority": 1.0,
            }
        )
    if results and literal_answer:
        results[0]["source_field_value"] = literal_answer
    return results


def _read_source(path: Path, native_pdf: bool, redact: bool = False) -> str:
    if native_pdf and path.suffix.casefold() == ".pdf":
        try:
            from .native_document import pdf_sections
        except ImportError:
            from native_document import pdf_sections

        sections = [f"## Page {number}\n\n{text}" for number, text in pdf_sections(path)]
        content = "\n\n".join(sections).strip() + "\n"
    else:
        content = path.read_text(encoding="utf-8")
    if redact:
        from compile_v2 import strip_secrets

        return strip_secrets(content)
    return content


def ingest_source_evidence(
    source_path: str | Path,
    wiki_dir: str | Path,
    *,
    native_pdf: bool = False,
    redact: bool = True,
) -> dict[str, Any]:
    """Read a source and persist its complete, searchable evidence bundle."""
    source = Path(source_path).expanduser().resolve()
    content = _read_source(source, native_pdf=native_pdf, redact=redact)
    wiki = Path(wiki_dir).expanduser().resolve()
    return persist_raw_evidence(
        content, source.name, wiki, source_id=source_id_for(source, wiki),
        source_version=hashlib.sha256(source.read_bytes()).hexdigest(),
        image_source_dir=source.parent,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    subparsers = parser.add_subparsers(dest="command", required=True)
    ingest = subparsers.add_parser("ingest")
    ingest.add_argument("source")
    ingest.add_argument("--wiki-dir", required=True)
    ingest.add_argument("--native-pdf", action="store_true")
    ingest.add_argument(
        "--redact",
        action="store_true",
        help="apply compile_v2 sensitive-value redaction before persistence",
    )
    visual = subparsers.add_parser("attach-visual")
    visual.add_argument("manifest")
    visual.add_argument("notes", type=Path, help="reviewed Markdown with Page/Slide headings")
    visual.add_argument("--wiki-dir", required=True)
    verify = subparsers.add_parser("verify")
    verify.add_argument("manifest")
    reindex = subparsers.add_parser("reindex", help="Upgrade an active evidence bundle")
    reindex.add_argument("manifest")
    reindex.add_argument("--wiki-dir", required=True)
    repair = subparsers.add_parser("repair-images", help="Repair evidence page image links")
    repair.add_argument("--wiki-dir", required=True)
    search = subparsers.add_parser("search")
    search.add_argument("query")
    search.add_argument("--wiki-dir", required=True)
    search.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    if args.command == "ingest":
        result = ingest_source_evidence(
            args.source,
            args.wiki_dir,
            native_pdf=args.native_pdf,
            redact=args.redact,
        )
    elif args.command == "attach-visual":
        result = attach_reviewed_visual_evidence(
            args.manifest, args.notes.read_text(encoding="utf-8"), args.wiki_dir
        )
    elif args.command == "verify":
        result = verify_evidence_bundle(args.manifest)
    elif args.command == "reindex":
        result = reindex_raw_evidence(args.manifest, args.wiki_dir)
    elif args.command == "repair-images":
        result = repair_evidence_image_links(args.wiki_dir)
    else:
        result = search_raw_evidence(args.query, args.wiki_dir, args.limit)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
