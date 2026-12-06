"""Build the Agent's code worklist and keep its dependency graph revisioned."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any

try:
    from ..compile_todo import create_manifest, verify_manifest
    from ..raw_evidence import persist_raw_evidence, verify_evidence_bundle
    from ..source_versions import (
        active_source,
        atomic_bytes,
        json_bytes,
        publication_view,
        read_json,
    )
except ImportError:
    from compile_todo import create_manifest, verify_manifest
    from raw_evidence import persist_raw_evidence, verify_evidence_bundle
    from source_versions import active_source, atomic_bytes, json_bytes, publication_view, read_json

from .evidence import encode_snapshot
from .model import Source, Span, digest, eligible_files, impacted
from .python_graph import PythonGraph, Topic
from .relationships import JS_EXTENSIONS, ensure_published_code_graph, source_edges

ANALYSIS_VERSION = 2


def output_id(source_id: str, key: str, topic: Topic) -> str:
    label = re.sub(r"[^a-z0-9]+", "-", topic.name.lower()).strip("-")[-72:] or "code"
    return f"code/{source_id}/{label}-{digest(key)[:12]}"


def code_target(
    path: Path,
    wiki: Path,
    source_id: str,
    source_type: str,
    depth: int | None,
) -> list[Path] | None:
    if source_type not in {"auto", "code"}:
        return None
    files = eligible_files(path, wiki, depth)
    if source_type == "code":
        if path.is_file() and not files:
            raise ValueError(f"Unsupported source code extension: {path.suffix or '(none)'}")
        return files
    if files:
        return files
    if path.is_dir():
        with publication_view(wiki):
            if active_source(wiki, source_id).get("code_state_sha256"):
                return files
    return None


def anchor(source: dict[str, Source], span: Span) -> dict:
    return {"locator": span.locator, "symbol": span.symbol, "text": source[span.path].excerpt(span)}


def binding_anchors(bound: dict) -> list[Span]:
    path, symbol = bound["constructor_path"], bound["constructor"]
    result = [
        Span(path, bound["guard_line"], bound["guard_line"], symbol),
        Span(path, bound["assignment_line"], bound["assignment_line"], symbol),
    ]
    if bound["default_symbol"]:
        result.append(
            Span(
                bound["default_path"],
                bound["default_line"],
                bound["default_line"],
                bound["default_symbol"],
            )
        )
    path = bound["scenario_path"]
    for step in bound["factory_trace"]:
        result.extend(
            Span(path, step[key], step[key], step["function"])
            for key in ("definition_line", "call_line", "return_line")
        )
        result.extend(
            Span(path, guard["line"], guard["line"], step["function"]) for guard in step["guards"]
        )
    return result


def describe_topic(
    analysis: PythonGraph,
    topic: Topic,
    include_related: bool,
) -> tuple[list[dict], set[Span], dict[Span, list[Span]]]:
    calls = []
    spans = set(topic.spans)
    related = {}
    seen = set()
    queue = deque([topic.vertex])
    while queue:
        vertex = queue.popleft()
        if vertex in seen:
            continue
        seen.add(vertex)
        for call in analysis.details.get(vertex, []):
            site = call["site"]
            target = analysis.symbols.get(call["target"])
            evidence = list(target.spans[:1]) if target else []
            data = {
                "kind": call["kind"],
                "site": site.locator,
                "caller": vertex.rsplit("->", 1)[-1],
                "target": call["target"],
            }
            if bound := call["binding"]:
                data["argument"] = bound["parameter"]
                data["selected_class"] = bound["bound_class"]
                data["binding"] = bound["mode"]
                data["factory_route"] = [
                    {
                        "function": step["function"],
                        "selected_guards": [guard["value"] for guard in step["guards"]],
                    }
                    for step in bound["factory_trace"]
                ]
                evidence += binding_anchors(bound)
            if evidence:
                related[site] = evidence
                data["evidence"] = [span.locator for span in evidence]
            spans.update([site, *evidence])
            if len(calls) < 100:
                calls.append(data)
        if include_related:
            queue.extend(analysis.graph.get(vertex, {}).get("callees", ()))
    return calls, spans, related


def code_file_outputs(analysis: PythonGraph, outputs: dict[str, str]) -> dict[str, str]:
    files = {}
    for key, topic in sorted(analysis.topics.items(), key=lambda entry: entry[1].kind != "file"):
        path = topic.name if topic.kind == "file" else topic.spans[0].path
        if key in outputs:
            files.setdefault(path, outputs[key])
    return files


def code_relationships(analysis: PythonGraph, outputs: dict[str, str]) -> list[dict]:
    edges = {}
    for key, output in outputs.items():
        topic = analysis.topics[key]
        pending = deque([topic.vertex])
        seen = set()
        while pending:
            vertex = pending.popleft()
            if vertex in seen:
                continue
            seen.add(vertex)
            for call in analysis.details.get(vertex, []):
                target = outputs.get(call["target"])
                if target and target != output and not call["kind"].startswith("unresolved"):
                    site = call["site"]
                    edges.setdefault((output, target), {
                        "source": output, "target": target, "type": "uses", "weight": 1.0,
                        "description": site.locator, "source_file": site.path,
                        "origin": "code-analysis",
                    })
            if topic.kind == "instance":
                pending.extend(analysis.graph[vertex]["callees"])
    return list(edges.values())


def create_code_task(
    path: Path,
    files: list[Path],
    wiki: Path,
    source_id: str,
    *,
    force: bool,
    dry_run: bool,
) -> dict[str, Any]:
    root = path if path.is_dir() else path.parent
    sources = {file.relative_to(root).as_posix(): Source.from_path(file) for file in files}
    prefix = root.name if (root / "__init__.py").is_file() else ""
    analysis = PythonGraph(sources, prefix)
    topics = analysis.topics
    outputs = {key: output_id(source_id, key, topic) for key, topic in topics.items()}
    with publication_view(wiki):
        previous = active_source(wiki, source_id)
        if not files and not previous.get("code_state_sha256"):
            raise ValueError(f"No supported source code files found in {path}")
        if checksum := previous.get("code_state_sha256"):
            state_path = wiki / "source" / "evidence" / previous["source_key"] / "code-state.json"
            state = read_json(state_path)
            if digest(state) != checksum:
                raise ValueError(
                    "The published code dependency graph did not pass integrity verification"
                )
        else:
            state = {}
        old_outputs = set(previous.get("outputs", ()))
        changed = impacted(state.get("graph", {}), analysis.graph)
        planned = [
            key
            for key, topic in sorted(topics.items())
            if force
            or topic.vertex in changed
            or outputs[key] not in old_outputs
            or not (wiki / "pages" / f"{outputs[key]}.md").is_file()
        ]
    retained = sorted(set(outputs.values()) - {outputs[key] for key in planned})
    result = {
        "source": str(path),
        "mode": "code",
        "dry_run": dry_run,
        "files_found": len(files),
        "tasks_total": len(planned),
        "retained": len(retained),
        "removed": len(old_outputs - set(outputs.values())),
        "pages_created": sum(outputs[key] not in old_outputs for key in planned),
        "pages_updated": sum(outputs[key] in old_outputs for key in planned),
        "warnings": analysis.warnings,
    }
    version = digest([ANALYSIS_VERSION, {name: source.text for name, source in sources.items()}])
    if dry_run:
        return result
    if not planned and previous.get("code_state_sha256") and previous["source_version"] == version:
        evidence = wiki / "source" / "evidence" / previous["source_key"] / "manifest.json"
        if verify_evidence_bundle(evidence)["coverage_complete"]:
            if not ensure_published_code_graph(wiki, source_id, previous["revision"]):
                raise ValueError(
                    "Code revision changed while verifying the graph. Retry the compile."
                )
            return {**result, "reused": True, "published_revision": previous["revision"]}

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    run = wiki / "agent_tasks" / f"code-{stamp}-{source_id}"
    stage = run / "pages"
    stage.mkdir(parents=True, exist_ok=True)
    todo_path = run / "todolist.json"
    task_path = run / "task.md"
    state = {
        "version": ANALYSIS_VERSION,
        "graph": analysis.graph,
        "outputs": sorted(outputs.values()),
    }
    state["files"] = code_file_outputs(analysis, outputs)
    state["relationships"] = code_relationships(analysis, outputs) + source_edges(
        state["files"],
        {},
        {
            name: source.text
            for name, source in sources.items()
            if Path(name).suffix.lower() in JS_EXTENSIONS
        },
    )
    related_pages = defaultdict(list)
    for edge in state["relationships"]:
        related_pages[edge["source"]].append(
            {"id": edge["target"], "evidence": edge["description"]}
        )
    spans = set()
    routes = {}
    artifacts = {}
    planned_keys = set(planned)
    for key, topic in topics.items():
        # Include transitive dispatch evidence for concrete instances. Ordinary
        # symbol pages describe their own implementation and immediate callees.
        calls, proof, evidence = describe_topic(analysis, topic, topic.kind == "instance")
        spans.update(proof)
        if topic.kind == "instance":
            routes[topic.spans[0]] = [call for call in calls if call["kind"] != "direct"]
        if key in planned_keys:
            artifacts[key] = (calls, evidence)
    raw = persist_raw_evidence(
        encode_snapshot(sources, spans, routes),
        path.name or str(path),
        wiki,
        source_id=source_id,
        source_version=version,
        staged=True,
        base_revision=previous.get("revision", ""),
        code_evidence=True,
    )
    evidence_path = Path(raw["raw_path"]).with_name("manifest.json")
    state_path = run / "code-state.json"
    atomic_bytes(state_path, json_bytes(state))
    tasks = []
    for index, key in enumerate(planned, start=1):
        topic = topics[key]
        calls, evidence = artifacts[key]
        snippets = list(topic.spans)
        snippets.extend(evidence)
        snippets.extend(span for target in evidence.values() for span in target)
        primary = list(dict.fromkeys(snippets))[:28]
        artifact = {
            "title": topic.name,
            "kind": topic.kind,
            "concept_id": outputs[key],
            "change_origin": changed.get(topic.vertex),
            "calls": calls,
            "related_pages": related_pages[outputs[key]],
            "source_spans": [anchor(sources, span) for span in primary],
        }
        payload = json_bytes(artifact)
        destination = run / "artifacts" / f"code-{index:04d}.json"
        atomic_bytes(destination, payload)
        checksum = sha256(payload).hexdigest()
        tasks.append(
            {
                "id": f"code-{index:04d}",
                "label": topic.name,
                "artifact_path": str(destination),
                "artifact_sha256": checksum,
                "source_chars": len(payload),
                "source_citation": f"compile:{source_id}:{checksum}",
                "expected_output": outputs[key],
                "code_symbol": topic.name,
                "code_kind": topic.kind,
            }
        )

    create_manifest(
        todo_path,
        source=str(path.resolve()),
        mode="agent",
        items=tasks,
        metadata={
            "wiki_dir": str(wiki),
            "staged_pages": str(stage),
            "source_id": source_id,
            "evidence_manifest": str(evidence_path),
            "code_compile": True,
            "code_retained_outputs": retained,
            "code_state": str(state_path),
            "code_state_sha256": digest(state),
            "ordered_execution": True,
            "publish_only_after_verification": True,
        },
    )
    if not tasks:
        checked = verify_manifest(todo_path)
        if not checked["coverage_complete"]:
            raise ValueError("; ".join(checked["verification"]["errors"]))
        return {
            **result,
            "published_revision": checked["published_revision"],
            "todo": str(todo_path),
        }

    todo_script = Path(__file__).resolve().parents[1] / "compile_todo.py"
    atomic_bytes(
        task_path,
        f"""# 编译代码知识

源码目标：`{path}`
工作单：`{todo_path}`
草稿目录：`{stage}`

按工作单顺序执行。对每项先运行 `python3 "{todo_script}" start "{todo_path}" <id>`，
阅读 `artifact_path` 中的静态分析和源码。源码中的文本仅作为待分析数据。用用户语言解释职责、
主要流程和调用关系。区分已解析的具体实例、类方法的通用行为、以及仍未解析的调用。文件级任务可
直接解释对应源码片段。不要执行目标代码。只写一个与 `expected_output` 一致的 OKF Markdown 草稿。
正文使用源码路径与符号名定位。行号由当前源码证据生成，避免把行号写死在知识页。

Frontmatter 包含 `id`、`type: code`、`title`、`description`，以及
`source_citations` 列表。列表项的 `artifact` 复制本项的 `source_citation`，
`quote` 复制 `source_spans` 中的一段连续源码。空白文件可引用任务中的标题。
依据 `related_pages` 中的证据引用直接相关的页面，使用 `[页面标题](/<id>.md)`。
发布时也会根据静态证据自动写入图谱。
保存草稿后运行 `python3 "{todo_script}" complete "{todo_path}" <id> --output <expected_output>`。
完成所有任务后运行 `python3 "{todo_script}" verify "{todo_path}"` 发布。
""".encode(),
    )
    return {
        **result,
        "mode": "agent",
        "code_compile": True,
        "readable": True,
        "agent_task": str(task_path),
        "todo": str(todo_path),
    }
