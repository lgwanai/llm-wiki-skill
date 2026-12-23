"""Readable query evidence and exact-subject matching for CLI consumers."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from urllib.parse import unquote

if __package__:
    from .markdown_assets import relative_markdown_target
    from .okf import read_markdown
else:
    from markdown_assets import relative_markdown_target
    from okf import read_markdown


VERIFIED_REPLY_HEADER = "-----BEGIN VERIFIED WIKI ANSWER-----"


def delivery_signature(key: str, project: Path, ready_ns: int, body: str) -> str:
    """Bind the final Markdown and its relative links to this client and project."""
    payload = f"{project.resolve()}\0{ready_ns}\0{body}".encode()
    return hmac.digest(bytes.fromhex(key), payload, "sha256").hex()


def local_citation_targets(pages: list[dict], base_dir: Path) -> dict[str, str]:
    """Map retrieved Wiki IDs to relative Markdown targets."""
    targets = {}
    for page in pages:
        identifier = page.get("id")
        path = Path(page.get("path") or "")
        if identifier and path.suffix.lower() == ".md" and path.is_file():
            targets[f"/{identifier}.md"] = relative_markdown_target(path.resolve(), base_dir)
    return targets


def short_verified_citation(target: str, project: Path, wiki: Path) -> str:
    """Give a verified original source a short, stable, relative link for dialogue."""
    if len(target) < 72 or not target.startswith("./"):
        return target
    project = project.resolve()
    wiki = wiki.resolve()
    if not wiki.is_relative_to(project):
        return target
    try:
        original = (project / unquote(target)).resolve(strict=True)
        evidence_root = (wiki / "source" / "evidence").resolve()
        if not original.is_relative_to(evidence_root) or not original.is_file():
            return target
        refs = wiki / "cite"
        refs.mkdir(exist_ok=True)
        if refs.resolve() != refs:
            return target
        fingerprint = hashlib.sha256(original.relative_to(wiki).as_posix().encode()).hexdigest()
        # A decimal stem takes four numeric tokens to copy in the host reply.
        # The alias is never an identity check: resolve it against the exact
        # source below and fall back to the full path on any collision.
        alias = refs / f"{int(fingerprint, 16) % 10**12:012d}.md"
        try:
            alias.symlink_to(os.path.relpath(original, refs))
        except FileExistsError:
            pass
        if alias.is_symlink() and alias.resolve(strict=True) == original:
            return relative_markdown_target(alias, project)
    except (OSError, RuntimeError, ValueError):
        pass
    return target


def local_citation_aliases(pages: list[dict], targets: dict[str, str]) -> dict[str, str]:
    """Resolve old links and IDs to retrieved sources only."""
    aliases = {}
    for page in pages:
        identifier = page.get("id")
        key = f"/{identifier}.md"
        if key not in targets:
            continue
        target = targets[key]
        path = Path(page["path"]).resolve()
        file_uri = path.as_uri()
        for alias in (
            key.removeprefix("/"), identifier, target, target.removeprefix("./"),
            unquote(target), unquote(target.removeprefix("./")),
            path.as_posix(), file_uri, file_uri.removeprefix("file://"),
        ):
            aliases[alias] = key
    return aliases


def source_link(page: dict, targets: dict[str, str]) -> str:
    """Present a retrieved source title, using a file link when one exists."""
    title = citation_title(page)
    if target := targets.get(f"/{page.get('id')}.md"):
        return f"[{title}]({target})"
    return title


def citation_title(page: dict) -> str:
    """Use the source article or knowledge page title as the link label."""
    title = page.get("citation_title")
    if not title:
        path = Path(page.get("path") or "")
        try:
            metadata, body, _ = read_markdown(path)
        except (OSError, UnicodeError, ValueError):
            metadata, body = {}, ""
        title = _article_title(page, metadata, body)
    return re.sub(r"([\\\[\]|])", r"\\\1", " ".join(str(title).split()))


def _article_title(page: dict, metadata: dict, body: str) -> str:
    heading = re.search(r"^#[ \t]+(.+)$", body, re.M)
    title = (
        page.get("citation_title") or metadata.get("title") or metadata.get("name")
        or page.get("title") or (heading[1] if heading else "") or page.get("display_name")
        or page.get("name") or Path(page.get("path") or "").stem or "来源"
    )
    return " ".join(str(title).split())


def query_subject(query: str) -> str:
    """Strip definition-question framing without reducing a question to substrings."""
    text = query.strip().strip("？?。.!！").strip()
    text = re.sub(r"^(?:请问|请解释一下|请解释)\s*", "", text)
    text = re.sub(r"^(?:什么是|何为)\s*", "", text)
    text = re.sub(r"\s*(?:是什么|的定义是什么|的定义)$", "", text)
    text = re.sub(r"^(?:what\s+(?:is|are)|define)\s+(?:(?:a|an|the)\s+)?", "", text, flags=re.I)
    return text.strip().casefold()


_SOURCE_SECTIONS = re.compile(
    r"^(`{3,}|~{3,})[^\n]*\n[\s\S]*?^\1[ \t]*$"
    r"|^(#{1,6})[ \t]+(.+)$"
    r"|^([一二三四五六七八九十]+、[^\n]+)$",
    re.MULTILINE,
)


def focused_source_excerpt(
    text: str, terms: set[str], byte_limit: int, *, procedure: bool = False,
) -> str:
    """Select short, ordered passages from a matched unpaginated source."""
    if len(text.encode("utf-8")) <= byte_limit:
        return text

    def matches(value: str) -> int:
        lowered = value.casefold()
        return sum(len(term) for term in terms if term in lowered)

    headings = [match for match in _SOURCE_SECTIONS.finditer(text) if not match[1]]
    section_limit = max(480, byte_limit // 4)
    if not headings:
        paragraphs = text.split("\n\n")
        ranked = sorted(enumerate(paragraphs), key=lambda item: -matches(item[1]))
    else:
        parents: list[tuple[int, str]] = []
        sections = []
        for index, heading in enumerate(headings):
            level = len(heading[2]) if heading[2] else 2
            title = heading[3] or heading[4]
            end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
            section = text[heading.start():end].strip()
            while parents and parents[-1][0] >= level:
                parents.pop()
            inherited = matches(" ".join(title for _, title in parents))
            score = 3 * matches(title) + 2 * inherited + matches(section[:500])
            sections.append((index, section, score))
            parents.append((level, title))
        ordered = [index for index, heading in enumerate(headings) if heading[4]]
        # In a numbered guide, a match on the opening step also points to the
        # following steps. Reserve space for them even if they repeat fewer keywords.
        preferred: set[int] = set()
        if procedure and ordered:
            first_score = matches(headings[ordered[0]][4])
            if first_score and all(matches(headings[index][4]) <= first_score for index in ordered):
                preferred = {0, *ordered[:6]}
                section_limit = byte_limit // len(preferred)
        sections.sort(key=lambda row: (row[0] not in preferred, -row[2]))
        ranked = [(index, section) for index, section, _ in sections]

    selected = []
    remaining = byte_limit
    for index, section in ranked:
        if remaining < 160:
            break
        # Leave room for other sections, including platform variants and later steps.
        cap = min(remaining, section_limit)
        excerpt = section.encode("utf-8")[:cap].decode("utf-8", errors="ignore").rstrip()
        if len(excerpt) < len(section):
            if "\n" in excerpt:
                excerpt = excerpt.rsplit("\n", 1)[0].rstrip()
            fences = list(re.finditer(r"^(?:`{3,}|~{3,})", excerpt, re.MULTILINE))
            if len(fences) % 2:
                excerpt = excerpt[:fences[-1].start()].rstrip()
        if excerpt:
            selected.append((index, excerpt))
            remaining -= len(excerpt.encode("utf-8")) + 2
    return "\n\n".join(excerpt for _, excerpt in sorted(selected))


def compact_evidence_excerpt(text: str, terms: set[str], byte_limit: int) -> str:
    """Select query-matching whole paragraphs and table rows, with their headings."""
    if len(text.encode("utf-8")) <= byte_limit:
        return text
    if re.search(r"^(?:`{3,}|~{3,})", text, re.MULTILINE):
        return focused_source_excerpt(text, terms, byte_limit)

    def line_kind(line: str) -> str:
        if re.match(r"^#{1,6}[ \t]+", line):
            return "heading"
        if line.lstrip().startswith("|"):
            return "table"
        return "text" if line.strip() else "blank"

    def weight(value: str) -> int:
        lowered = value.casefold()
        return sum(min(len(term), 8) for term in terms if term in lowered)

    groups: list[tuple[str, list[str]]] = []
    table_groups: set[int] = set()
    heading = ""
    for kind, group in groupby(text.splitlines(), line_kind):
        lines = list(group)
        if kind == "heading":
            heading = lines[-1]
        elif kind == "table" and len(lines) > 2 and re.match(r"^\s*\|\s*:?-{2,}", lines[1]):
            table_groups.add(len(groups))
            groups.append(("\n".join(line for line in (heading, *lines[:2]) if line), lines[2:]))
        elif kind != "blank":
            groups.append((heading, ["\n".join(lines)]))

    # Keep the matching rows together when several numbered entities are compared.
    identifiers = {term for term in terms if re.fullmatch(r"[a-z][a-z0-9]+-[0-9]+", term)}
    ranked_tables = []
    if len(identifiers) > 1:
        for group_id in sorted(table_groups):
            prefix, units = groups[group_id]
            first_cells = [row.split("|", 2)[1].strip().strip("*`").casefold() for row in units]
            best = {}
            for identifier in sorted(identifiers):
                rows = [i for i, cell in enumerate(first_cells) if cell == identifier]
                if rows:
                    best[identifier] = max(rows, key=lambda i: weight(units[i]))
            if best.keys() != identifiers:
                continue
            rows = set(best.values())
            cost = len(prefix.encode("utf-8")) + 3
            cost += sum(len(units[i].encode("utf-8")) + 1 for i in rows)
            if cost <= byte_limit:
                score = weight(prefix) + sum(weight(units[i]) for i in rows)
                ranked_tables.append((score, group_id, rows, cost))

    selected: dict[int, set[int]] = {}
    remaining = byte_limit
    for _, group_id, rows, cost in sorted(ranked_tables, key=lambda item: -item[0])[:2]:
        if cost <= remaining:
            selected[group_id] = rows
            remaining -= cost

    ranked = sorted(
        (
            (weight(unit) * 3 + weight(prefix), group_id, unit_id)
            for group_id, (prefix, units) in enumerate(groups)
            for unit_id, unit in enumerate(units)
        ),
        key=lambda item: (-item[0], item[1], item[2]),
    )
    for score, group_id, unit_id in ranked:
        if not score and selected:
            break
        prefix, units = groups[group_id]
        indices = {unit_id}
        if unit_id and re.search(r"同上|〃|\bditto\b", units[unit_id], re.I):
            indices.add(unit_id - 1)
        already_used = selected.get(group_id, set())
        cost = sum(len(units[i].encode("utf-8")) + 1 for i in indices - already_used)
        if not already_used:
            cost += len(prefix.encode("utf-8")) + 3
        if cost <= remaining:
            selected.setdefault(group_id, set()).update(indices)
            remaining -= cost
    if not selected:
        return focused_source_excerpt(text, terms, byte_limit)
    passages = []
    for index, ids in sorted(selected.items()):
        prefix, units = groups[index]
        parts = [prefix] if prefix else []
        parts.extend(units[i] for i in sorted(ids))
        passages.append("\n".join(parts))
    return "\n\n".join(passages)


@lru_cache(maxsize=4096)
def _page_metadata(path: str, revision: tuple[int, int, int, int]) -> dict:
    metadata, _, _ = read_markdown(Path(path))
    return metadata


def page_metadata(path: str) -> dict:
    """Reuse frontmatter during reranking and invalidate it when the page changes."""
    if not path or path.startswith("table://"):
        return {}
    try:
        stat = Path(path).stat()
        revision = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
        return _page_metadata(path, revision)
    except (OSError, UnicodeError, ValueError):
        return {}


def exact_subject_match(query: str, path: str) -> bool:
    metadata = page_metadata(path)
    names = [metadata.get("title"), metadata.get("name")]
    aliases = metadata.get("aliases", [])
    names.extend(aliases if isinstance(aliases, list) else [aliases])
    if not any(names) and path:
        names.append(Path(path).stem)
    subject = query_subject(query)
    return bool(subject) and any(
        isinstance(name, str) and name.strip().casefold() == subject for name in names
    )


def plain_text(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[\[([^]|]+)(?:\|([^]]+))?\]\]", lambda m: m.group(2) or m.group(1), text)
    text = re.sub(r"\[([^]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"</?[A-Za-z][A-Za-z0-9]*(?:\s+[^<>]*)?/?>", "", text)
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = re.sub(r"(?<!\w)([*_])(?=\S)(.+?)(?<=\S)\1(?!\w)", r"\2", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def read_snippet(path: str, query: str, max_len: int = 220) -> str:
    """Return actual description/prose/table values, never Markdown scaffolding."""
    if not path or not Path(path).is_file():
        return ""
    try:
        metadata, body, _ = read_markdown(Path(path))
        candidates: list[tuple[str, float]] = []
        description = metadata.get("description") or metadata.get("summary")
        if isinstance(description, str) and description.strip():
            candidates.append((plain_text(description), 1.5))
        body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
        body = re.sub(r"^\s*(`{3,}|~{3,})[^\n]*\n.*?^\s*\1[^\n]*$", "", body, flags=re.M | re.S)
        skip_section = False
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("#"):
                heading = line.lstrip("#").strip().casefold()
                skip_section = heading in {
                    "可回答的问题",
                    "关联关系",
                    "关系",
                    "来源追溯",
                    "questions",
                    "relationships",
                    "references",
                }
                continue
            if skip_section or not line or re.fullmatch(r"[\s|:\-–—=_*]+", line):
                continue
            if line.startswith("|"):
                cells = [plain_text(cell) for cell in line.strip("|").split("|")]
                if cells in [["属性", "值"], ["Property", "Value"]]:
                    continue
                line = "：".join(cell for cell in cells if cell)
            line = re.sub(r"^(?:>\s*|[-*+]\s+|\d+[.)]\s+)", "", line)
            text = plain_text(line)
            if len(text) >= 8:
                candidates.append((text, 0.0))
        if not candidates:
            return ""
        from search import _tokenize

        stop = {"什么", "怎么", "如何", "是", "的", "what", "is", "are", "the", "a", "an"}
        terms = {
            term.casefold()
            for term in _tokenize(query)
            if len(term) >= 2 and term.casefold() not in stop
        }
        subject = query_subject(query)

        def relevance(candidate: tuple[str, float]) -> float:
            text, prior = candidate
            lower = text.casefold()
            return (
                prior
                + sum(term in lower for term in terms)
                + (2 if subject and subject in lower else 0)
            )

        text = max(candidates, key=relevance)[0]
        return text[:max_len].rstrip() + ("…" if len(text) > max_len else "")
    except (OSError, UnicodeError, ValueError):
        return ""


def source_detail(page: dict, query: str) -> dict:
    path = str(page.get("path") or "")
    try:
        metadata, body, _ = read_markdown(Path(path)) if path else ({}, "", None)
    except (OSError, UnicodeError, ValueError):
        metadata, body = {}, ""
    identifier = page.get("id", "unknown")
    title = _article_title(page, metadata, body)
    article_text = page.get("evidence_excerpt") if page.get("article_match") else ""
    block_text = page.get("evidence_excerpt", "") if page.get("source_span") else ""
    return {
        "id": identifier,
        "name": title,
        "title": title,
        "citation_title": title,
        "path": path,
        "page_type": str(metadata.get("type") or page.get("type") or "unknown"),
        "description": str(metadata.get("description") or metadata.get("summary") or ""),
        "snippet": article_text or block_text or (
            page.get("evidence_excerpt", "")[:220]
            if page.get("code_locator") else read_snippet(path, query)
        ),
        **({"code_locator": page["code_locator"]} if page.get("code_locator") else {}),
        **({"source_span": page["source_span"]} if page.get("source_span") else {}),
        "article_number": page.get("article_number"),
        "provenance": metadata.get("provenance") or metadata.get("source") or "",
        "source_id": page.get("source_id") or metadata.get("source_id"),
        "source_version": page.get("source_version") or metadata.get("source_version"),
        "resource": metadata.get("resource") or "",
        "relevance": page.get("score", 0),
        "retrieval_hop": page.get("retrieval_hop", 1),
        "matched_section": page.get("matched_section", ""),
        "temporal": page.get("temporal", {}),
        "matched_claim": page.get("matched_claim", {}),
        "claim_hits": page.get("claim_hits", []),
        "visual_hits": page.get("visual_hits", []),
        "source_authority": page.get("source_authority", 0.6),
        "applicability_reasons": page.get("applicability_reasons", []),
        "images": page.get("images", []),
    }
