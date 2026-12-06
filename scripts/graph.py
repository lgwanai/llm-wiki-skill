#!/usr/bin/env python3
"""graph.py — Knowledge Graph Builder & Querier for llm-wiki."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import deque
from pathlib import Path

try:
    from .code_wiki.relationships import (
        merge_source_edges,
        page_link_targets,
        published_code_edges,
        require_source_edges,
    )
    from .confidence import normalize_confidence
    from .config import get_wiki_dir
    from .okf import iter_concepts, read_markdown
    from .source_versions import json_bytes, publish_changes, read_json
except ImportError:
    from code_wiki.relationships import (
        merge_source_edges,
        page_link_targets,
        published_code_edges,
        require_source_edges,
    )
    from confidence import normalize_confidence
    from config import get_wiki_dir
    from okf import iter_concepts, read_markdown
    from source_versions import json_bytes, publish_changes, read_json

WIKI_DIR = get_wiki_dir()
GRAPH_DIR = WIKI_DIR / "graph"
ENTITIES_FILE = os.path.join(GRAPH_DIR, "entities.json")
EDGES_FILE = os.path.join(GRAPH_DIR, "edges.json")


def _paths() -> tuple[Path, Path, Path]:
    """Resolve wiki graph paths at runtime for per-project wiki directories."""
    wiki_dir = (
        Path(os.environ["LLM_WIKI_DIR"]).expanduser().resolve()
        if "LLM_WIKI_DIR" in os.environ
        else get_wiki_dir()
    )
    graph_dir = wiki_dir / "graph"
    return wiki_dir, graph_dir / "entities.json", graph_dir / "edges.json"


def _load_json(path: str) -> dict | list:
    """Load JSON file, return empty dict/list on missing file."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"Warning: could not read {path}: {e}", file=sys.stderr)
        return {}


def rebuild_graph(pages_dir: str | Path) -> tuple[dict, list[dict]]:
    """Refresh page-derived relations and retain structured relations from other workflows."""
    pages = Path(pages_dir).resolve()
    if not pages.is_dir():
        return {}, []
    if __package__:
        from .compile_v2 import extract_edge_type
    else:
        from compile_v2 import extract_edge_type

    wiki = pages.parent
    entities = {}
    edges = []

    def prepare() -> dict[str, bytes]:
        nonlocal edges
        prior_entities = read_json(wiki / "graph" / "entities.json")
        stored = read_json(wiki / "graph" / "edges.json")
        prior_edges = stored if isinstance(stored, list) else stored.get("edges", [])
        records = {}
        aliases: dict[str, set[str]] = {}
        ids = {}
        for path in iter_concepts(pages):
            if path.is_symlink() or not path.resolve().is_relative_to(pages):
                continue
            relative = path.relative_to(pages)
            if relative.parts[0] == "assets":
                continue
            fm, body, error = read_markdown(path)
            if error:
                continue
            concept = relative.with_suffix("").as_posix()
            legacy = prior_entities.get(path.stem, {})
            page_path = path.relative_to(wiki).as_posix()
            legacy_id = path.stem if legacy.get("page") == page_path else concept
            identifier = fm.get("id") or legacy_id
            ids[concept] = identifier
            aliases.setdefault(path.stem, set()).add(identifier)
            records[concept] = (identifier, body)
            entity = prior_entities.get(identifier, {})
            entities[identifier] = {
                **entity,
                "id": identifier,
                "type": fm.get("type", "unknown"),
                "name": fm.get("title") or fm.get("name") or identifier,
                "path": str(path),
                "page": page_path,
                "confidence": normalize_confidence(fm.get("confidence", entity.get("confidence"))),
                "sources": entity.get("sources", []),
            }
            if relative.parts[0] == "entities":
                entities[identifier]["attributes"] = {
                    key: value for key, value in fm.items() if key not in {"id", "type", "name"}
                }

        links = []
        for concept, (identifier, body) in records.items():
            for target, context in page_link_targets(concept, body):
                links.append(
                    {
                        "source": identifier,
                        "target": ids.get(target, target),
                        "type": extract_edge_type(context),
                        "origin": "page-link",
                    }
                )
            section = re.search(r"^##\s+Relationships[^\S\n]*\n(.*?)(?=^##|\Z)", body, re.M | re.S)
            if section:
                for line in section[1].splitlines():
                    match = re.match(
                        r"^\s*-\s+\*?(\w+)\*?\s+\[\[([^\]]+)\]\](?:\s*—\s*(.*))?", line
                    )
                    if match:
                        kind, target, description = match.groups()
                        candidates = aliases.get(target, set())
                        if len(candidates) == 1:
                            target = next(iter(candidates))
                        links.append(
                            {
                                "source": identifier,
                                "target": ids.get(target, target),
                                "type": kind,
                                "origin": "page-link",
                                "description": description or "",
                                "confidence": entities[identifier]["confidence"],
                                "sources": [identifier],
                            }
                        )

        saved = [
            edge
            for source in sorted((wiki / "source" / "evidence" / ".active").glob("*.json"))
            for edge in published_code_edges(wiki, read_json(source))
        ]
        for edge in saved:
            missing = {edge["source"], edge["target"]} - entities.keys()
            if missing:
                raise ValueError(f"Published code relationship is missing its page: {min(missing)}")
        durable = [edge for edge in prior_edges if edge.get("origin") != "page-link"]
        edges = merge_source_edges(durable, saved + links)
        require_source_edges(saved + links, edges)
        return {
            "graph/entities.json": json_bytes(entities),
            "graph/edges.json": json_bytes({"edges": edges}),
        }

    publish_changes(wiki, prepare)
    return entities, edges


def build_entity_registry(pages_dir: str) -> dict:
    """Refresh the registry from the current OKF pages."""
    return rebuild_graph(pages_dir)[0]


def build_edges(pages_dir: str) -> list[dict]:
    """Refresh the relationship index from the current OKF pages and evidence."""
    return rebuild_graph(pages_dir)[1]


def traverse(entity_id: str, depth: int = 2, edge_types: list[str] | None = None) -> dict:
    """BFS walk from an entity, filtering by edge type and depth."""
    _, entities_file, edges_file = _paths()
    entities_data = _load_json(str(entities_file))
    edges_data = _load_json(str(edges_file))
    all_edges = edges_data.get("edges", []) if isinstance(edges_data, dict) else []

    subgraph: dict = {}
    visited: set = {entity_id}
    queue = deque([(entity_id, 0)])

    while queue:
        current, current_depth = queue.popleft()
        if current_depth > depth:
            continue

        if current in entities_data:
            subgraph[current] = {"entity": entities_data[current], "edges": []}

        for edge in all_edges:
            if edge["source"] != current:
                continue
            if edge_types and edge["type"] not in edge_types:
                continue
            target = edge["target"]
            subgraph.setdefault(current, {"entity": entities_data.get(current, {}), "edges": []})
            subgraph[current]["edges"].append(edge)

            if target not in visited and current_depth < depth:
                visited.add(target)
                queue.append((target, current_depth + 1))

    return subgraph


def find_path(source: str, target: str) -> list[dict] | None:
    """BFS shortest typed path between two entities."""
    _, _, edges_file = _paths()
    edges_data = _load_json(str(edges_file))
    all_edges = edges_data.get("edges", []) if isinstance(edges_data, dict) else []

    adj: dict[str, list[dict]] = {}
    for edge in all_edges:
        adj.setdefault(edge["source"], []).append(edge)

    queue = deque([(source, [])])
    visited = {source}

    while queue:
        current, path = queue.popleft()
        if current == target:
            return path
        for edge in adj.get(current, []):
            if edge["target"] not in visited:
                visited.add(edge["target"])
                queue.append((edge["target"], path + [edge]))

    return None


def impact_analysis(entity_id: str) -> dict:
    """Find everything downstream — entities that depend ON this entity."""
    _, entities_file, edges_file = _paths()
    edges_data = _load_json(str(edges_file))
    entities_data = _load_json(str(entities_file))
    all_edges = edges_data.get("edges", []) if isinstance(edges_data, dict) else []

    # Build reverse adjacency (target → sources)
    rev_adj: dict[str, list[dict]] = {}
    for edge in all_edges:
        rev_adj.setdefault(edge["target"], []).append(edge)

    affected: list = []
    paths: list = []
    visited = {entity_id}
    queue = deque([(entity_id, [])])

    while queue:
        current, path = queue.popleft()
        for edge in rev_adj.get(current, []):
            if edge["type"] not in ("uses", "depends_on"):
                continue
            if edge["source"] not in visited:
                visited.add(edge["source"])
                new_path = path + [edge]
                affected.append(entities_data.get(edge["source"], {"id": edge["source"]}))
                paths.append([e.get("id") or f"{e['source']} → {e['target']}" for e in new_path])
                queue.append((edge["source"], new_path))

    return {"affected_entities": affected, "paths": paths}


def graph_stats() -> dict:
    """Compute graph statistics."""
    _, entities_file, edges_file = _paths()
    entities_data = _load_json(str(entities_file))
    edges_data = _load_json(str(edges_file))
    all_edges = edges_data.get("edges", []) if isinstance(edges_data, dict) else []

    entity_count = len(entities_data) if isinstance(entities_data, dict) else 0
    edge_count = len(all_edges)

    edge_type_counts: dict[str, int] = {}
    for edge in all_edges:
        t = edge.get("type", "unknown")
        edge_type_counts[t] = edge_type_counts.get(t, 0) + 1

    incoming: set = set()
    outgoing: set = set()
    for edge in all_edges:
        incoming.add(edge.get("target", ""))
        outgoing.add(edge.get("source", ""))
    all_node_ids = set(entities_data.keys()) if isinstance(entities_data, dict) else set()
    orphan_count = len(all_node_ids - incoming - outgoing)

    avg_edges = edge_count / entity_count if entity_count > 0 else 0

    return {
        "entity_count": entity_count,
        "edge_count": edge_count,
        "edge_types": edge_type_counts,
        "avg_edges_per_entity": round(avg_edges, 2),
        "orphan_count": orphan_count,
    }


def _main() -> None:
    parser = argparse.ArgumentParser(description="llm-wiki Knowledge Graph Manager")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("build", help="Rebuild graph from wiki pages")
    relink = sub.add_parser("relink", help="Recover project links from published evidence")
    relink.add_argument("source", type=Path, help="Original project source directory")

    q = sub.add_parser("query", help="Show entity and its neighborhood")
    q.add_argument("entity", help="Entity ID")

    t = sub.add_parser("traverse", help="Walk graph with depth and type filter")
    t.add_argument("entity", help="Start entity ID")
    t.add_argument("--depth", type=int, default=2, help="Max traversal depth")
    t.add_argument("--type", dest="edge_types", help="Comma-separated edge types")

    p = sub.add_parser("path", help="Find shortest path between entities")
    p.add_argument("source", help="Source entity ID")
    p.add_argument("target", help="Target entity ID")

    i = sub.add_parser("impact", help="Impact analysis for an entity")
    i.add_argument("entity", help="Entity ID to analyze")

    sub.add_parser("stats", help="Graph statistics")
    sub.add_parser("show", help="Show graph overview (alias for stats)")

    args = parser.parse_args()

    if args.command == "build":
        wiki, _, _ = _paths()
        entities, edges = rebuild_graph(wiki / "pages")
        print(json.dumps({"entities": len(entities), "edges": len(edges)}, indent=2))

    elif args.command == "relink":
        if __package__:
            from .compile_v2 import iter_source_files
        else:
            from compile_v2 import iter_source_files
        from project_graph import relink_project
        from source_versions import source_id_for

        wiki, _, _ = _paths()
        root = args.source.resolve()
        if not root.is_dir():
            relink.error(f"Source directory does not exist: {root}")
        documents = {path: source_id_for(path, wiki) for path in iter_source_files(root)}
        code_targets = {}
        for path in (wiki / "agent_tasks").glob("code-*/todolist.json"):
            manifest = read_json(path)
            if not manifest.get("published_revision"):
                continue
            target = Path(manifest["source"]).resolve()
            if target.is_relative_to(root):
                code_targets[target] = manifest["metadata"]["source_id"]
        print(json.dumps(relink_project(wiki, root, documents, code_targets), ensure_ascii=False))

    elif args.command == "query":
        result = traverse(args.entity, depth=1)
        print(json.dumps(result, indent=2, ensure_ascii=False))

    elif args.command == "traverse":
        edge_types = args.edge_types.split(",") if args.edge_types else None
        result = traverse(args.entity, depth=args.depth, edge_types=edge_types)
        print(json.dumps(result, indent=2, ensure_ascii=False))

    elif args.command == "path":
        result = find_path(args.source, args.target)
        if result:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(f"No path found between '{args.source}' and '{args.target}'")

    elif args.command == "impact":
        result = impact_analysis(args.entity)
        print(json.dumps(result, indent=2, ensure_ascii=False))

    elif args.command == "stats":
        print(json.dumps(graph_stats(), indent=2))

    elif args.command == "show":
        print(json.dumps(graph_stats(), indent=2))

    else:
        parser.print_help()


if __name__ == "__main__":
    _main()
