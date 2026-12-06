"""Exercise code compile through native worklists and searchable evidence."""

from __future__ import annotations

import json
from pathlib import Path
from textwrap import dedent

import compile_todo
import compile_v2
import pytest
import yaml
from raw_evidence import search_raw_evidence, verify_evidence_bundle
from source_versions import active_source, source_id_for


def write_source(root: Path, name: str, source: str) -> Path:
    path = root / name
    path.write_text(dedent(source).lstrip("\n"), encoding="utf-8")
    return path


def publish(plan: dict) -> dict:
    todo = Path(plan["todo"])
    manifest = compile_todo.load_manifest(todo)
    stage = Path(manifest["metadata"]["staged_pages"])
    for task in manifest["items"]:
        artifact = json.loads(Path(task["artifact_path"]).read_text(encoding="utf-8"))
        quote = next(
            (span["text"].strip() for span in artifact["source_spans"] if span["text"].strip()),
            artifact["title"],
        ).splitlines()[0]
        output = task["expected_output"]
        page = stage / f"{output}.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        frontmatter = {
            "id": output,
            "type": "code",
            "title": task["label"],
            "description": "源码职责与调用关系",
            "source_citations": [{"artifact": task["source_citation"], "quote": quote}],
        }
        page.write_text(
            "---\n" + yaml.safe_dump(frontmatter, allow_unicode=True) + "---\n\n源码实现说明。\n",
            encoding="utf-8",
        )
        compile_todo.update_task(todo, task["id"], "in_progress")
        compile_todo.update_task(todo, task["id"], "completed", outputs=[output])
    verified = compile_todo.verify_manifest(todo)
    assert verified["coverage_complete"], verified["verification"]
    return verified


def artifacts(plan: dict) -> dict[str, dict]:
    manifest = compile_todo.load_manifest(plan["todo"])
    return {
        task["label"]: json.loads(Path(task["artifact_path"]).read_text(encoding="utf-8"))
        for task in manifest["items"]
    }


def pages(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.stem: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in (root / "pages" / "code").rglob("*.md")
    }


def test_code_compile_tracks_selected_factory_and_refreshes_current_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wiki = tmp_path / "wiki"
    source = tmp_path / "repo"
    source.mkdir()
    monkeypatch.setattr(compile_v2, "WIKI_DIR", wiki)
    write_source(
        source,
        "codec.py",
        """
        def encode(value):
            return f"old:{value}"
    """,
    )
    signer = write_source(
        source,
        "signer.py",
        """
        from codec import encode

        class Signer:
            def __init__(self):
                pass

            def sign(self, value):
                return value

        class TimedSigner(Signer):
            def sign(self, value):
                return encode(value)
    """,
    )
    write_source(
        source,
        "serializer.py",
        """
        from signer import Signer

        class Serializer:
            signer = Signer

            def __init__(self, *, signer=None):
                if signer is None:
                    signer = self.signer
                self.signer = signer

            def make_signer(self):
                return self.signer()

            def dump_payload(self, value):
                return value

            def dumps(self, value):
                return self.make_signer().sign(self.dump_payload(value))
    """,
    )
    write_source(
        source,
        "timed.py",
        """
        from serializer import Serializer
        from signer import TimedSigner

        class TimedSerializer(Serializer):
            signer = TimedSigner

            def dump_payload(self, value):
                return str(value)
    """,
    )
    write_source(
        source,
        "scenarios.py",
        """
        from os import getenv
        from signer import TimedSigner, Signer
        from serializer import Serializer
        from timed import TimedSerializer

        def choose_signer(timed=True):
            if timed:
                return TimedSigner
            return Signer

        def choose_default():
            return None

        def choose_unknown():
            if getenv("TIMED"):
                return TimedSigner
            return Signer

        use_timed = Serializer(signer=choose_signer())
        use_plain = TimedSerializer(signer=choose_signer(False))
        use_default = TimedSerializer(signer=choose_default())
        use_unknown = Serializer(signer=choose_unknown())
    """,
    )

    def compile_fixture(**kwargs: bool) -> dict:
        return compile_v2.compile_path(str(source), mode="auto", **kwargs)

    initial = compile_fixture()
    baseline = artifacts(initial)
    known = baseline["serializer.Serializer · use_timed"]["calls"]
    assert any(
        call["target"] == "signer.TimedSigner.sign" and call.get("binding") == "factory-class"
        for call in known
    )
    fallback = baseline["timed.TimedSerializer · use_default"]["calls"]
    assert any(
        call["target"] == "signer.TimedSigner.sign"
        and call.get("binding") == "factory-none"
        and "timed.py:L5" in call["evidence"]
        for call in fallback
    )
    plain = baseline["timed.TimedSerializer · use_plain"]["calls"]
    assert any(call["target"] == "timed.TimedSerializer.dump_payload" for call in plain)
    unknown = baseline["serializer.Serializer · use_unknown"]["calls"]
    assert any(call["kind"] == "unresolved factory result" for call in unknown)
    publish(initial)
    relation_file = wiki / "graph" / "edges.json"
    edges = json.loads(relation_file.read_text())["edges"]
    assert any(
        edge["source"] == baseline["signer.TimedSigner.sign"]["concept_id"]
        and edge["target"] == baseline["codec.encode"]["concept_id"]
        and edge["type"] == "uses"
        for edge in edges
    )
    prior_pages = pages(wiki)

    signer.write_text(
        signer.read_text(encoding="utf-8").replace(
            "return encode(value)",
            "return encode(str(value))",
        ),
        encoding="utf-8",
    )
    update = compile_fixture()
    affected = artifacts(update)
    assert set(affected) == {
        "signer.TimedSigner.sign",
        "serializer.Serializer · use_timed",
        "timed.TimedSerializer · use_default",
    }
    assert pages(wiki) == prior_pages  # Publication waits for every replacement.
    verified = publish(update)
    assert verified["metadata"]["code_retained_outputs"]
    replaced = {Path(row["concept_id"]).name for row in affected.values()}
    assert {name for name, value in pages(wiki).items() if value != prior_pages[name]} == replaced

    write_source(
        source,
        "codec.py",
        """
        def encode(value):
            return f"new:{value}"
    """,
    )
    cross_module = compile_fixture()
    assert set(artifacts(cross_module)) == {"codec.encode", *affected}
    publish(cross_module)

    before_move = pages(wiki)
    signer.write_text("\n" + signer.read_text(encoding="utf-8"), encoding="utf-8")
    moved = compile_fixture()
    assert moved["tasks_total"] == 0 and moved["published_revision"]
    assert pages(wiki) == before_move
    assert compile_fixture()["published_revision"] == moved["published_revision"]
    assert compile_fixture()["reused"]
    current_edges = json.loads(relation_file.read_text())["edges"]
    relation_file.write_text('{"edges": []}')
    assert compile_fixture()["reused"]
    assert json.loads(relation_file.read_text())["edges"] == current_edges
    relation_file.unlink()
    assert compile_todo.verify_manifest(moved["todo"])["coverage_complete"]
    assert json.loads(relation_file.read_text())["edges"] == current_edges
    assert pages(wiki) == before_move

    records = search_raw_evidence("use_timed 的 dumps 调哪个签名器？", wiki, limit=8)
    assert records[0]["code_locator"]["symbol"] == "use_timed"
    assert any(record["locator"] == "signer.py:L12-L13" for record in records)
    for record in records:
        location = record["code_locator"]
        lines = (source / location["path"]).read_text(encoding="utf-8").splitlines()
        exact = "\n".join(lines[location["start_line"] - 1 : location["end_line"]])
        assert record["text"] == exact
        assert record["citation_title"] == record["locator"]
    from query import verify_answer_evidence

    declaration = records[0]["id"]
    implementation = next(
        record["id"] for record in records if record["locator"] == "signer.py:L12-L13"
    )
    question = "use_timed 的 dumps 调哪个签名器？"
    answer = (
        "`use_timed` 的 `dumps` 调用 `TimedSigner.sign`。"
        f"[构造](/{declaration}.md) [实现](/{implementation}.md)"
    )
    assert verify_answer_evidence(answer, records, question)["status"] == "pass"
    wrong = verify_answer_evidence(
        answer.replace("TimedSigner.sign", "Signer.sign"), records, question
    )
    assert "dispatch_target_mismatch" in [row.get("reason") for row in wrong["unsupported_claims"]]
    active = active_source(wiki, source_id_for(source, wiki))
    evidence = wiki / "source" / "evidence" / active["source_key"] / "manifest.json"
    assert verify_evidence_bundle(evidence)["coverage_complete"]

    for file in source.glob("*.py"):
        file.unlink()
    removed = compile_fixture()
    assert removed["removed"] == len(before_move)
    assert removed["published_revision"]
    assert not pages(wiki)
    assert not json.loads(relation_file.read_text())["edges"]
    assert not search_raw_evidence("use_timed", wiki)


def test_code_detection_preserves_document_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(compile_v2, "WIKI_DIR", tmp_path / "wiki")
    source = tmp_path / "mixed"
    source.mkdir()
    code = write_source(source, "tool.ts", "export const value = 42;")
    document = write_source(source, "notes.md", "# Notes\n\nSome notes.")
    assert compile_v2.compile_path(str(code), mode="auto", dry_run=True)["mode"] == "code"
    assert compile_v2.compile_path(str(document), mode="auto", dry_run=True)["mode"] == "agent"
    ordinary = compile_v2.compile_path(str(code), source_type="doc", mode="auto", dry_run=True)
    assert ordinary["mode"] == "agent" and not ordinary.get("code_compile")
    assert compile_v2.compile_path(str(source), mode="auto", dry_run=True)["mode"] == "agent"
    assert (
        compile_v2.compile_path(
            str(source),
            source_type="code",
            mode="auto",
            dry_run=True,
        )["files_found"]
        == 1
    )


def test_mixed_project_publishes_and_recovers_code_and_document_relationships(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import graph
    import project_graph

    wiki = tmp_path / ".wiki"
    monkeypatch.setattr(compile_v2, "WIKI_DIR", wiki)
    monkeypatch.setenv("LLM_WIKI_DIR", str(wiki))
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "docs").mkdir()
    write_source(root, "package.json", '{"type": "module"}')
    write_source(root, "src/model.mjs", "export const MODEL = 42;")
    write_source(
        root,
        "src/app.mjs",
        """
        // import './other.mjs';
        import {
            MODEL,
        } from './model.mjs';
        export const run = () => MODEL;
    """,
    )
    write_source(root, "src/other.mjs", "export const other = 24;")
    write_source(root, "docs/usage.md", "# Usage\n\nUse `src/app.mjs`.")
    write_source(
        root,
        "README.md",
        """
        # Guide

        See [usage](docs/usage.md) and `src/model.mjs`.

        ```
        Example with `src/other.mjs`.
        ```
    """,
    )

    plan = compile_v2.compile_path(str(root), mode="auto")
    todo = Path(plan["todo"])
    items = compile_todo.load_manifest(todo)["items"]
    assert [item["id"] for item in items if item.get("code_worklist")] == ["project-code"]
    assert {item["label"] for item in items[1:]} == {"README.md", "package.json", "usage.md"}
    code = items[0]
    compile_todo.update_task(todo, code["id"], "in_progress")
    publish({"todo": code["child_manifest"]})
    code_pages = artifacts({"todo": code["child_manifest"]})
    compile_todo.update_task(todo, code["id"], "completed", child=code["child_manifest"])

    for item in items[1:]:
        compile_todo.update_task(todo, item["id"], "in_progress")
        child = Path(compile_v2.compile_path(item["source_path"], mode="auto")["todo"])
        child_manifest = compile_todo.load_manifest(child)
        task = child_manifest["items"][0]
        compile_todo.update_task(child, task["id"], "in_progress")
        output = f"concepts/{Path(item['label']).stem}"
        stage = Path(child_manifest["metadata"]["staged_pages"])
        frontmatter = {
            "type": "concept",
            "title": item["label"],
            "source_citations": [
                {
                    "artifact": task["source_citation"],
                    "quote": Path(task["artifact_path"]).read_text().splitlines()[0],
                }
            ],
        }
        (stage / "concepts").mkdir()
        (stage / f"{output}.md").write_text(
            "---\n" + yaml.safe_dump(frontmatter) + "---\n\nText.\n"
        )
        compile_todo.update_task(child, task["id"], "completed", outputs=[output])
        assert compile_todo.verify_manifest(child)["coverage_complete"]
        compile_todo.update_task(todo, item["id"], "completed", child=child)

    checked = compile_todo.verify_manifest(todo)
    assert checked["coverage_complete"], checked["verification"]
    assert checked["relationships"] == {"code_edges": 1, "document_edges": 3, "added": 3}
    app = code_pages["src/app.mjs"]["concept_id"]
    model = code_pages["src/model.mjs"]["concept_id"]
    edge_file = wiki / "graph" / "edges.json"
    expected = {
        (app, model, "uses"),
        ("concepts/README", "concepts/usage", "references"),
        ("concepts/README", model, "references"),
        ("concepts/usage", app, "references"),
    }

    def relationships() -> set[tuple[str, str, str]]:
        return {
            (edge["source"], edge["target"], edge["type"])
            for edge in json.loads(edge_file.read_text())["edges"]
        }

    assert relationships() == expected
    edge_file.write_text('{"edges": []}')
    with monkeypatch.context() as patch:
        patch.setattr(project_graph, "merge_source_edges", lambda current, _: current)
        failed = compile_todo.verify_manifest(todo)
    assert not failed["coverage_complete"]
    assert "relationships" not in failed
    assert "missing 4 expected relationships" in failed["verification"]["errors"][0]
    assert compile_todo.verify_manifest(todo)["coverage_complete"]
    assert relationships() == expected

    usage = wiki / "pages/concepts/usage.md"
    original = usage.read_bytes()
    usage.unlink()
    failed = compile_todo.verify_manifest(todo)
    assert not failed["coverage_complete"]
    assert "outputs changed or are missing" in failed["verification"]["errors"][0]
    usage.write_bytes(original)

    retry = compile_v2.compile_path(str(root), mode="auto")
    reused_code = compile_todo.load_manifest(retry["todo"])["items"][0]
    assert reused_code["status"] == "completed" and len(reused_code["outputs"]) == 3

    before = pages(wiki)
    edge_file.write_text('{"edges": []}')
    monkeypatch.setattr("sys.argv", ["graph.py", "relink", str(root)])
    graph._main()
    assert relationships() == expected
    graph._main()
    assert len(json.loads(edge_file.read_text())["edges"]) == len(expected)
    assert pages(wiki) == before
    graph.rebuild_graph(wiki / "pages")
    assert relationships() == expected
    edge_file.write_text('{"edges": []}')
    graph.rebuild_graph(wiki / "pages")
    assert relationships() == {(app, model, "uses")}
    (wiki / "pages" / f"{model}.md").unlink()
    with pytest.raises(ValueError, match="Published code relationship is missing its page"):
        graph.rebuild_graph(wiki / "pages")
    assert relationships() == {(app, model, "uses")}


def test_llm_directory_indexes_project_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wiki = tmp_path / ".wiki"
    monkeypatch.setattr(compile_v2, "WIKI_DIR", wiki)
    root = tmp_path / "project"
    root.mkdir()
    write_source(root, "README.md", "# Guide marker\n\nSee `app.mjs`.")
    write_source(root, "app.mjs", "import { MODEL } from './model.mjs';")
    write_source(root, "model.mjs", "export const MODEL = 42;")

    def compile_response(_system: str, text: str) -> str:
        if "Guide marker" in text:
            title = "Guide"
        elif "import { MODEL }" in text:
            title = "Application"
        else:
            title = "Model"
        return (
            f"---\ntype: concept\ntitle: {title}\n---\n\n"
            f"# {title}\n\nProject overview.\n===PAGE_END==="
        )

    monkeypatch.setattr(compile_v2, "call_llm", compile_response)
    result = compile_v2.compile_path(str(root), source_type="auto", mode="llm")
    assert result["coverage_complete"] and result["files_found"] == 3
    assert compile_todo.load_manifest(result["todo"])["relationships"] == {
        "code_edges": 1, "document_edges": 1, "added": 2,
    }
