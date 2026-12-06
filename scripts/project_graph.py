"""Recover project relationships from the active, published source evidence."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from code_wiki.compile import code_file_outputs, code_relationships, output_id
from code_wiki.model import Source, digest
from code_wiki.python_graph import PythonGraph
from code_wiki.relationships import (
    JS_EXTENSIONS,
    edge_key,
    merge_source_edges,
    planned_code_edges,
    require_source_edges,
    source_edges,
)
from source_versions import active_source, json_bytes, publish_changes, read_json


def _published_raw(wiki: Path, source_id: str) -> tuple[dict, str]:
    active = active_source(wiki, source_id)
    if not active.get("compiled_revision"):
        return {}, ""
    folder = wiki / "source" / "evidence" / active["source_key"]
    manifest = read_json(folder / "manifest.json")
    raw = (folder / "raw.md").read_bytes()
    if manifest.get("revision") != active["revision"] or hashlib.sha256(
        raw
    ).hexdigest() != manifest.get("source_sha256"):
        raise ValueError(f"Published source evidence failed integrity verification: {source_id}")
    return active, raw.decode("utf-8")


def relink_project(
    wiki: Path,
    root: Path,
    documents: dict[Path, str],
    code_targets: dict[Path, str],
    *,
    verified_outputs: dict[str, tuple[list[str], str | None]] | None = None,
) -> dict[str, int]:
    """Index explicit references and code dependencies without recompiling pages."""
    summary = {"code_edges": 0, "document_edges": 0, "added": 0}

    def prepare() -> dict[str, bytes]:
        paths: dict[str, str] = {}
        markdown = {}
        javascript = {}
        analyzed = []
        code_paths = set()

        def live_outputs(active: dict) -> set[str]:
            return {
                output
                for output in active.get("outputs", [])
                if (wiki / "pages" / f"{output}.md").is_file()
            }

        for source_id, (outputs, revision) in (verified_outputs or {}).items():
            active = active_source(wiki, source_id)
            if (
                not active.get("compiled_revision")
                or set(outputs) != set(active["outputs"])
                or set(outputs) != live_outputs(active)
                or (revision and active["compiled_revision"] != revision)
            ):
                raise ValueError(f"Published project outputs changed or are missing: {source_id}")

        for file, source_id in documents.items():
            active = active_source(wiki, source_id)
            outputs = live_outputs(active)
            if not outputs:
                continue
            path = file.relative_to(root).as_posix()
            paths[path] = min(outputs)
            if file.suffix.lower() in {".md", ".markdown"}:
                _, raw = _published_raw(wiki, source_id)
                markdown[path] = raw
            elif file.suffix.lower() in JS_EXTENSIONS and not active.get("code_state_sha256"):
                _, raw = _published_raw(wiki, source_id)
                javascript[path] = raw

        # More specific previous compilations can fill gaps in an older import.
        # When a file was also compiled as part of the root, its root page wins.
        for target in sorted(code_targets, key=lambda path: (len(path.parts), path)):
            source_id = code_targets[target]
            active, raw = _published_raw(wiki, source_id)
            if not active.get("code_state_sha256"):
                continue
            folder = wiki / "source" / "evidence" / active["source_key"]
            state = read_json(folder / "code-state.json")
            if digest(state) != active["code_state_sha256"]:
                raise ValueError(f"Published code graph failed integrity verification: {source_id}")
            live = live_outputs(active)
            texts = json.loads(raw)["files"]
            code_root = target if target.is_dir() else target.parent
            if "files" in state:
                files = state["files"]
                relationships = planned_code_edges(state, set(active["outputs"]))
            else:
                sources = {
                    name: Source(text, tuple(text.removesuffix("\n").split("\n")) if text else ())
                    for name, text in texts.items()
                }
                prefix = code_root.name if (code_root / "__init__.py").is_file() else ""
                analysis = PythonGraph(sources, prefix)
                outputs = {
                    key: identifier
                    for key, topic in analysis.topics.items()
                    if (identifier := output_id(source_id, key, topic)) in live
                }
                files = code_file_outputs(analysis, outputs)
                relationships = code_relationships(analysis, outputs)
            analyzed.extend(
                edge for edge in relationships if edge["source"] in live and edge["target"] in live
            )
            for name, output in files.items():
                path = (code_root / name).relative_to(root).as_posix()
                if path in code_paths or output not in live:
                    continue
                code_paths.add(path)
                paths[path] = output
                if Path(name).suffix.lower() in JS_EXTENSIONS:
                    javascript[path] = texts[name]

        expected = analyzed + source_edges(paths, markdown, javascript)
        if not expected and not markdown and not javascript:
            return {}
        additions = merge_source_edges([], expected)
        graph_file = wiki / "graph" / "edges.json"
        stored = read_json(graph_file)
        edges = stored if isinstance(stored, list) else stored.get("edges", [])
        doc_outputs = {paths[path] for path in markdown}
        retained = [
            edge
            for edge in edges
            if not (edge.get("origin") == "project-reference" and edge["source"] in doc_outputs)
        ]
        merged = merge_source_edges(retained, additions)
        require_source_edges(expected, merged)
        prior = {edge_key(edge) for edge in edges}
        summary["added"] = len({edge_key(edge) for edge in merged} - prior)
        summary["document_edges"] = sum(edge["origin"] == "project-reference" for edge in additions)
        summary["code_edges"] = len(additions) - summary["document_edges"]
        if merged == edges:
            return {}
        return {"graph/edges.json": json_bytes({"edges": merged})}

    publish_changes(wiki, prepare)
    return summary
