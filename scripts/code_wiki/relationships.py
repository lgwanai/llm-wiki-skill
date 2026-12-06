"""Project file references that can be tied to published knowledge pages."""

from __future__ import annotations

import posixpath
import re
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

try:
    from ..source_versions import active_source, json_bytes, publish_changes, read_json
except ImportError:
    from source_versions import active_source, json_bytes, publish_changes, read_json

from .model import digest

JS_EXTENSIONS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")
_JS_STRING = r""""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*' """.strip()
_JS_IMPORT = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|`(?:\\.|[^`\\])*`"
    r"|(?<![\w$.])(?:import|export)\s+(?:type\s+)?"
    r"(?:[\w$]+\s*,\s*)?(?:\{[^{};]*\}|\*\s*(?:as\s+[\w$]+)?|[\w$]+)"
    rf"\s+from\s*(?P<from>{_JS_STRING})"
    rf"|(?<![\w$.])import\s*(?P<side>{_JS_STRING})"
    rf"|(?<![\w$.])(?:import|require)\s*\(\s*(?P<dynamic>{_JS_STRING})\s*\)"
    rf"|{_JS_STRING}"
)
_MARKDOWN_REFERENCE = re.compile(
    r"(?<!!)\[[^\]\n]*\]\(\s*(<[^>\n]+>|[^\s)]+)(?:\s+\"[^\n\"]*\")?\s*\)"
    r"|(?<!`)`([^`\n]+)`(?!`)"
)
_INLINE_CODE = re.compile(r"(`+)(?!`).*?\1(?!`)")
_MARKDOWN_BLOCK = re.compile(
    r"^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?^ {0,3}(?P=fence)[`~]*[ \t]*$|<!--.*?-->",
    re.M | re.S,
)


def js_imports(text: str) -> list[str]:
    imports = []
    for match in _JS_IMPORT.finditer(text):
        literal = match["from"] or match["side"] or match["dynamic"]
        if literal and literal[1:-1].startswith(("./", "../")) and "\\" not in literal:
            imports.append(literal[1:-1])
    return list(dict.fromkeys(imports))


def document_references(text: str) -> list[str]:
    text = _MARKDOWN_BLOCK.sub("", text)
    return list(
        dict.fromkeys(
            link.strip("<>") if link else code for link, code in _MARKDOWN_REFERENCE.findall(text)
        )
    )


def page_link_targets(source: str, text: str) -> list[tuple[str, str]]:
    """Read links to OKF Markdown pages while preserving their case and directory."""
    links = []
    for line in _MARKDOWN_BLOCK.sub("", text).splitlines():
        for href, _ in _MARKDOWN_REFERENCE.findall(_INLINE_CODE.sub("", line)):
            try:
                url = urlsplit(href.strip("<>"))
            except ValueError:
                continue
            path = unquote(url.path)
            if url.scheme or url.netloc or not path.endswith(".md") or "\\" in path:
                continue
            if path.startswith("/"):
                target = posixpath.normpath(path.lstrip("/"))[:-3]
            else:
                target = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))[:-3]
            if target and target != source and not target.startswith("../"):
                links.append((target, line))
    return links


def edge_key(edge: dict) -> tuple[str, str, str]:
    return edge["source"], edge["target"], edge["type"]


def require_source_edges(expected: list[dict], actual: list[dict]) -> None:
    missing = {edge_key(edge) for edge in expected} - {edge_key(edge) for edge in actual}
    if missing:
        source, target, kind = min(missing)
        raise ValueError(
            f"Graph is missing {len(missing)} expected relationships: {source} → {target} ({kind})"
        )


def published_code_edges(wiki: Path, active: dict) -> list[dict]:
    checksum = active.get("code_state_sha256")
    if not checksum:
        return []
    state = read_json(wiki / "source" / "evidence" / active["source_key"] / "code-state.json")
    if digest(state) != checksum:
        raise ValueError("Published code relationship plan failed integrity verification")
    return planned_code_edges(state, set(active["outputs"]))


def planned_code_edges(state: dict, outputs: set[str]) -> list[dict]:
    if state.get("version", 1) >= 2 and not isinstance(state.get("relationships"), list):
        raise ValueError("Code compile plan is missing its relationship inventory")
    relations = state.get("relationships", [])
    if any(edge["source"] not in outputs or edge["target"] not in outputs for edge in relations):
        raise ValueError("Code relationship points outside the verified outputs")
    return relations


def ensure_published_code_graph(wiki: Path, source_id: str, revision: str) -> bool:
    """Restore missing edges for the active revision while leaving historical runs alone."""
    is_current = False

    def prepare() -> dict[str, bytes]:
        nonlocal is_current
        active = active_source(wiki, source_id)
        is_current = active.get("compiled_revision") == revision
        if not is_current:
            return {}
        if not active.get("code_state_sha256"):
            raise ValueError("Published code revision has no relationship plan checksum")
        expected = published_code_edges(wiki, active)
        if any(not (wiki / "pages" / f"{output}.md").is_file() for output in active["outputs"]):
            raise ValueError("Published code revision has missing outputs")
        path = wiki / "graph" / "edges.json"
        stored = read_json(path)
        existing = stored if isinstance(stored, list) else stored.get("edges", [])
        if {edge_key(edge) for edge in expected} <= {edge_key(edge) for edge in existing}:
            return {}
        edges = merge_source_edges(existing, expected)
        require_source_edges(expected, edges)
        return {"graph/edges.json": json_bytes({"edges": edges})}

    publish_changes(wiki, prepare)
    return is_current


def resolve_reference(
    path: str,
    reference: str,
    targets: dict[str, str],
    *,
    javascript: bool,
) -> str | None:
    try:
        url = urlsplit(reference)
    except ValueError:
        return None
    if url.scheme or url.netloc or not url.path:
        return None
    decoded = unquote(url.path)
    if decoded.startswith("/") or "\\" in decoded:
        return None
    candidate = posixpath.normpath(posixpath.join(posixpath.dirname(path), decoded))
    if candidate in targets:
        return targets[candidate]
    if not javascript:
        if not decoded.startswith(("./", "../")):
            return targets.get(posixpath.normpath(decoded))
        return None
    if PurePosixPath(candidate).suffix:
        return None
    matches = {
        targets[name]
        for ext in JS_EXTENSIONS
        for name in (candidate + ext, f"{candidate}/index{ext}")
        if name in targets
    }
    return next(iter(matches)) if len(matches) == 1 else None


def source_edges(
    paths: dict[str, str],
    documents: dict[str, str],
    javascript: dict[str, str],
) -> list[dict]:
    edges = {}
    for inputs, is_code in ((documents, False), (javascript, True)):
        for path, content in inputs.items():
            source = paths[path]
            references = js_imports(content) if is_code else document_references(content)
            for reference in references:
                target = resolve_reference(path, reference, paths, javascript=is_code)
                if target and target != source:
                    edge_type = "uses" if is_code else "references"
                    edges.setdefault(
                        (source, target, edge_type),
                        {
                            "source": source,
                            "target": target,
                            "type": edge_type,
                            "weight": 1.0,
                            "description": reference,
                            "source_file": path,
                            "origin": "code-analysis" if is_code else "project-reference",
                        },
                    )
    return list(edges.values())


def merge_source_edges(edges: list[dict], additions: list[dict]) -> list[dict]:
    merged = {edge_key(edge): edge for edge in edges}
    for edge in additions:
        merged.setdefault(edge_key(edge), edge)
    return list(merged.values())
