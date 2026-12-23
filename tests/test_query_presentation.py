"""Regression: structured OKF evidence must survive CLI output and multi-hop ranking."""

import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import unquote

import dream
import pytest
import query_display
from source_versions import publication_write

from scripts import query, query_cache, query_multihop, wiki
from scripts.query_display import exact_subject_match, query_subject, read_snippet, source_detail


def test_required_wiki_reports_missing_directory_before_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / ".wiki"
    monkeypatch.setattr(query, "WIKI_DIR", missing)
    monkeypatch.setattr(sys, "argv", ["query.py", "--require-wiki", "--", "What is X?"])

    def unexpected_query(*args: object, **kwargs: object) -> dict:
        pytest.fail("The CLI should report the missing Wiki before searching")

    monkeypatch.setattr(query, "query_wiki", unexpected_query)
    with pytest.raises(SystemExit) as error:
        query.main()

    assert error.value.code == 2
    assert f"Wiki directory not found: {missing}" in capsys.readouterr().err


def test_query_times_out_while_waiting_for_publication_lock(tmp_path: Path) -> None:
    wiki_dir = tmp_path / ".wiki"
    with publication_write(wiki_dir):
        result = subprocess.run(
            [
                sys.executable, query.__file__, "--require-wiki", "--mode", "agent",
                "--timeout", "0.5", "--", "What is X?",
            ],
            cwd=tmp_path,
            env={**os.environ, "LLM_WIKI_DIR": str(wiki_dir)},
            capture_output=True,
            text=True,
            timeout=5,
        )
    assert result.returncode == 124
    assert not result.stdout
    assert "Local Wiki retrieval stopped after 0.5s" in result.stderr


def test_agent_query_uses_only_the_explicit_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(query, "WIKI_DIR", tmp_path)
    monkeypatch.setattr(query, "_CLI_STARTED", 100.0)
    monkeypatch.setattr(query, "monotonic", lambda: 100.5)
    argv = ["query.py", "--require-wiki", "--mode", "agent", "--timeout", "90", "--", "FDE"]
    monkeypatch.setattr(sys, "argv", argv)

    def run(command: list[str], *, timeout: float) -> subprocess.CompletedProcess:
        assert timeout == 89.5
        assert command[command.index("--_retrieval-deadline") + 1] == "188.75"
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit) as error:
        query.main()
    assert error.value.code == 0


def test_large_agent_query_uses_current_pages_without_rebuilding_full_indexes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki_dir = tmp_path / ".wiki"
    pages = wiki_dir / "pages"
    pages.mkdir(parents=True)
    for index in range(500):
        (pages / f"background-{index}.md").write_text("# Other reference", encoding="utf-8")
    target = pages / "handbook.md"
    monkeypatch.setattr(query, "WIKI_DIR", wiki_dir)
    monkeypatch.setattr(query, "PAGES_DIR", pages)
    monkeypatch.setenv("LLM_WIKI_SEARCH_STREAMS", "claim,metadata,bm25,visual")

    def write_target(value: str) -> None:
        target.write_text(
            f"---\ntitle: Nightblue\nclaims:\n"
            f"- {{subject: nightblue, predicate: limit, value: {value}}}\n"
            f"---\n# Nightblue\nThe limit is {value}.\n",
            encoding="utf-8",
        )

    write_target("15")
    result, trace = query.search_wiki("nightblue limit", debug=True, interactive=True)
    assert result[0]["path"] == str(target.resolve())
    assert trace["streams"]["claim"][0]["matched_claim"]["value"] == "15"
    assert trace["page_candidates"] == 1
    assert not list((wiki_dir / "graph").glob(".*index.json"))

    write_target("200")
    result, trace = query.search_wiki("nightblue limit", debug=True, interactive=True)
    assert result[0]["path"] == str(target.resolve())
    assert trace["streams"]["claim"][0]["matched_claim"]["value"] == "200"

    target.unlink()
    assert not query.search_wiki("nightblue limit", interactive=True)


def test_named_workbook_returns_a_verified_value_and_skips_other_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.raw_evidence import persist_raw_evidence

    wiki_dir = tmp_path / ".wiki"
    persist_raw_evidence(
        "## 入门课纲\n| 课程时长：1天，共4小时 |\n"
        "\n## FDE课纲 吴亮\n| 3天，共18小时；讲解与示范5小时50分钟 |\n",
        "人才方案.xlsx", wiki_dir,
    )
    monkeypatch.setattr(query, "WIKI_DIR", wiki_dir)
    monkeypatch.setattr(query, "PAGES_DIR", wiki_dir / "pages")
    monkeypatch.setattr(query, "get_project_root", lambda: tmp_path)
    monkeypatch.setenv("LLM_WIKI_SEARCH_STREAMS", "raw,bm25,claim")
    question = "人才方案中吴亮版 FDE 课纲的课时是多少？"
    result, trace = query.search_wiki(question, interactive=True, debug=True)
    assert trace["source_route"] == "named_evidence"
    assert len(result) == 1 and result[0]["source_name"] == "人才方案.xlsx"

    answer = query.query_wiki(question, mode="agent", retrieval_deadline=monotonic() + 8)
    assert answer["direct_answer"] is True
    assert answer["verification"]["status"] == "pass"
    assert "3天，共18小时" in answer["answer"]
    assert "4小时" not in answer["answer"]
    altered = query.verify_answer_evidence(
        answer["answer"].replace("18小时", "19小时"), result, question,
        literal_source=(result[0]["id"], result[0]["source_field_value"]),
    )
    assert altered["status"] == "warning"
    assert {"reason": "literal_source_mismatch"} in altered["unsupported_claims"]


def test_named_source_returns_complete_verified_level_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.raw_evidence import persist_raw_evidence, search_named_source

    wiki_dir = tmp_path / ".wiki"
    labels = ("AI一级认证 · 基础能力", "AI二级认证 · 场景融合", "AI三级认证 · 集成开发")
    persist_raw_evidence(
        "\n\n".join(f"## {label}" for label in labels), "人才培养规划.md", wiki_dir,
    )
    monkeypatch.setattr(query, "WIKI_DIR", wiki_dir)
    monkeypatch.setattr(query, "PAGES_DIR", wiki_dir / "pages")
    monkeypatch.setattr(query, "get_project_root", lambda: tmp_path)
    question = "人才培养规划图的三个等级是什么？"
    result = query.query_wiki(question, mode="agent", retrieval_deadline=monotonic() + 8)
    assert result["direct_answer"] and result["verification"]["status"] == "pass"
    assert result["answer"].startswith("、".join(labels))
    assert "[人才培养规划]" in result["answer"]

    different_count = "人才培养规划图的两个等级是什么？"
    matches = search_named_source(different_count, wiki_dir, query.plan_query(different_count), 5)
    assert not any(item.get("source_field_value") for item in matches)


def test_multihop_searches_missing_evidence_with_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = 0.0
    attempted = []
    content = {"first.md": "上线需要保留记录", "second.md": "移交向维护人提供说明"}
    monkeypatch.setattr(query_multihop, "monotonic", lambda: clock)

    def lookup(subquery: str, limit: int) -> list[dict]:
        nonlocal clock
        attempted.append(subquery)
        if len(attempted) == 1:
            clock += 1.5
            return [{"path": "first.md", "id": "first"}]
        clock += 0.1
        return [{"path": "second.md", "id": "second"}] if subquery == "移交" else []

    pages, trace = query_multihop.run_multi_hop(
        "上线和移交有什么区别？", lookup, content.__getitem__, deadline=2.0, debug=True
    )
    assert attempted == ["上线和移交有什么区别？", "移交"]
    assert {page["id"] for page in pages} == {"first", "second"}
    assert trace["evidence"]["status"] == "complete"


@pytest.mark.skipif(os.name != "posix" or not hasattr(socket, "AF_UNIX"), reason="Unix socket")
def test_reused_query_worker_sees_published_page_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wiki_dir = tmp_path / ".wiki"
    page = wiki_dir / "pages" / "example.md"
    page.parent.mkdir(parents=True)
    page.write_text("# Example\n\nquasarword", encoding="utf-8")
    env = {
        **os.environ, "LLM_WIKI_DIR": str(wiki_dir), "LLM_WIKI_SEARCH_STREAMS": "bm25",
    }
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="lwq-") as directory:
        endpoint = Path(directory) / "test.sock"
        monkeypatch.setattr(query_cache, "_socket_path", lambda: endpoint)
        worker = subprocess.Popen(
            [sys.executable, query_cache.__file__, str(endpoint)],
            cwd=tmp_path,
            env=env,
        )
        try:
            deadline = monotonic() + 3
            while not endpoint.is_socket() and monotonic() < deadline and worker.poll() is None:
                sleep(0.01)
            assert endpoint.is_socket()
            first = query_cache.query_with_cached_index(
                {"query": "quasarword", "synthesis": False}, timeout=5,
            )
            assert first and "example.md" in first["answer"]
            page.write_text("# Example\n\nupdatedword", encoding="utf-8")
            second = query_cache.query_with_cached_index(
                {"query": "updatedword", "synthesis": False}, timeout=5,
            )
            assert second and "example.md" in second["answer"] and "updatedword" in second["answer"]
            handoff = query_cache.query_with_cached_index(
                {"query": "updatedword", "mode": "agent"}, timeout=5,
            )
            assert handoff and "answer_task" in handoff
            answer_task = Path(handoff["answer_task"])
            assert answer_task.is_file()
            answer_task.unlink()
            assert worker.poll() is None
        finally:
            if worker.poll() is None:
                worker.terminate()
            worker.wait(timeout=5)


def test_ranking_reuses_frontmatter_and_invalidates_when_a_page_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = tmp_path / "concept.md"
    page.write_text("---\ntitle: Initial title\n---\n# Initial title\n", encoding="utf-8")
    seen = []
    original = query_display.read_markdown

    def counted(path: Path) -> tuple[dict, str, str | None]:
        seen.append(path)
        return original(path)

    monkeypatch.setattr(query_display, "read_markdown", counted)
    query._annotate_page_applicability([{"path": str(page)}], {})
    assert query_display.exact_subject_match("What is Initial title?", str(page))
    assert seen == [page]
    page.write_text("---\ntitle: Updated document\n---\n# Updated document\n", encoding="utf-8")
    assert query_display.exact_subject_match("What is Updated document?", str(page))
    assert seen == [page, page]


def test_agent_install_lookup_returns_targeted_evidence_in_one_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    question = "page agent 如何安装"
    assert query.plan_query(question)["intent"] == "procedure"
    assert query.plan_query("What is the command on page 2?")["intent"] == "structural_lookup"
    wiki_dir = tmp_path / ".wiki"
    wiki_dir.mkdir()
    handbook = wiki_dir / "handbook.md"
    handbook.write_text(
        "# 工具手册\n\n### 别的工具安装\n\n" + "无关章节。\n" * 3000
        + "\n## Page Agent\n\n### 安装\n\n"
        "解压后 Mac 双击 `Setup.command`，Windows 双击 `Setup.cmd`。\n"
        "在 `chrome://extensions` 加载 `extension`。\n",
        encoding="utf-8",
    )
    page = {
        "id": "handbook", "path": str(handbook), "type": "source_evidence",
        "locator": "Document", "evidence_excerpt": "从文档开头截取的内容", "score": 1.0,
    }
    monkeypatch.setattr(query, "WIKI_DIR", wiki_dir)
    monkeypatch.setattr(query, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(query, "search_wiki", lambda *args, **kwargs: [page])

    result = query.query_wiki(question, mode="agent", multi_hop=False)
    answer = result["answer"]
    assert len(answer.encode("utf-8")) < 4500
    assert answer.count("--verify-agent-answer") == 1
    assert "Setup.command" in answer and "Setup.cmd" in answer and "chrome://extensions" in answer
    assert "从文档开头截取的内容" not in answer
    assert "After a pass, copy the marked final reply" in answer
    link = "[工具手册](./.wiki/handbook.md)"
    assert link in answer
    assert "[[cite-1]]" in answer
    claim = "Mac 双击 `Setup.command`，Windows 双击 `Setup.cmd`。"
    unknown = query.verify_agent_answer(result["answer_task"], f"{claim} [[cite-2]]")
    assert unknown["verification"]["unsupported_citations"] == ["cite-2"]
    draft = f"{claim} [[cite-1]]"
    verified = query.verify_agent_answer(result["answer_task"], draft)
    assert verified["verification"]["status"] == "pass"
    assert verified["answer"] == f"{claim} {link}"


def test_workbook_context_surfaces_the_matching_sheet(tmp_path: Path) -> None:
    path = tmp_path / "curriculum.md"
    path.write_text(
        "## 入门教程\n| 章节 | 课时 |\n| --- | --- |\n"
        + "| 通用课程 | 30分钟 |\n" * 220
        + "\n## 高级交付课纲\n| 课程 | 课时 |\n| --- | --- |\n| 实战 | 共18小时 |\n",
        encoding="utf-8",
    )
    page = {
        "type": "source_evidence",
        "path": str(path),
        "source_name": "课程.xlsx",
        "locator": "Document",
        "evidence_excerpt": "## 入门教程\n| 通用课程 | 30分钟 |",
        "tables": [path.read_text(encoding="utf-8")],
    }
    context = query._format_page_context(page, 1, "高级交付课纲的课时是多少？")
    assert "| 实战 | 共18小时 |" in context
    assert "Structured table evidence" not in context


def test_compact_context_keeps_table_header_and_relevant_row() -> None:
    rows = "| 模块 | 交付物 |\n| --- | --- |\n" + "| 普通流程 | 一般说明 |\n" * 700
    rows += "| 计费校验例外 | 退款须保留审批编号 |"
    page = {
        "id": "evidence/checkout",
        "type": "source_evidence",
        "source_name": "交付记录.md",
        "locator": "第 4 页",
        "evidence_excerpt": "# 验收记录\n" + rows,
        "tables": [rows],
    }
    context = query._format_page_context(
        page, 1, "计费校验例外交什么？", compact_terms={"计费", "例外"}
    )
    assert "Original source**: 交付记录.md" in context and "第 4 页" in context
    assert "| 模块 | 交付物 |\n| --- | --- |\n| 计费校验例外 | 退款须保留审批编号 |" in context
    assert context.count("| 模块 | 交付物 |") == 1
    assert len(context.encode()) < 6000


def test_compact_excerpt_keeps_both_sides_of_numbered_comparison() -> None:
    from scripts.query_display import compact_evidence_excerpt

    text = (
        "# 术语\n\n"
        + "| FDE-2 | 交付的技能解释和说明 |\n" * 120
        + "\n# 等级对照\n\n| 等级 | 交付物 |\n| --- | --- |\n"
        + "| FDE-2 | 场景交付包：验收后可移交。 |\n"
        + "| FDE-3 | 迭代与回流包：记录版本和维护人。 |"
    )
    output = compact_evidence_excerpt(text, {"fde-2", "fde-3", "交付", "交付物"}, 340)
    assert "| 等级 | 交付物 |" in output
    assert "场景交付包" in output and "迭代与回流包" in output


def test_table_separator_never_becomes_snippet(tmp_path: Path) -> None:
    page = tmp_path / "theorem.md"
    page.write_text(
        "---\ntitle: 勾股定理\n"
        "description: 两直角边长的平方和等于斜边长的平方，即 a²+b²=c²。\n"
        "---\n# 勾股定理\n\n| 属性 | 值 |\n|------|-----|\n"
        "| 定理 | 两直角边长的平方和等于斜边长的平方 |\n"
    )
    snippet = read_snippet(str(page), "什么是勾股定理")
    assert "a²+b²=c²" in snippet
    assert "|---" not in snippet
    detail = source_detail({"id": "concepts/theorem", "path": str(page)}, "什么是勾股定理")
    assert detail["title"] == "勾股定理"
    assert detail["snippet"] == snippet


def test_table_values_are_readable_without_description(tmp_path: Path) -> None:
    page = tmp_path / "density.md"
    page.write_text(
        "# 密度\n\n| 属性 | 值 |\n| :--- | ---: |\n"
        "| 定义 | 密度是单位体积物质的质量 |\n\n"
        "```md\n这是不应该出现在摘要中的代码示例。\n```\n"
    )
    assert read_snippet(str(page), "什么是密度") == "定义：密度是单位体积物质的质量"


def test_subject_matches_whole_okf_title_and_legacy_alias(tmp_path: Path) -> None:
    page = tmp_path / "definition.md"
    history = tmp_path / "history.md"
    legacy = tmp_path / "legacy.md"
    page.write_text("---\ntitle: 勾股定理\n---\nDefinition")
    history.write_text("---\ntitle: 勾股定理史话\n---\nHistory")
    legacy.write_text("---\nname: Density\naliases: [Mass density]\n---\nDefinition")
    for question in ["什么是勾股定理", "勾股定理是什么？", "勾股定理的定义是什么？", "勾股定理"]:
        assert exact_subject_match(question, str(page))
        assert not exact_subject_match(question, str(history))
    assert exact_subject_match("What is mass density?", str(legacy))
    assert query_subject("勾股定理与逆定理的区别") == "勾股定理与逆定理的区别"


def test_multihop_uses_final_relevance_not_stale_rrf_score() -> None:
    candidates = [
        {"id": "definition", "path": "definition.md", "score": 0.0387, "rerank_score": 1.49},
        {"id": "history", "path": "history.md", "score": 0.0390, "rerank_score": 1.00},
    ]
    ranked = query_multihop.run_multi_hop(
        "什么是勾股定理",
        lambda *_: candidates,
        lambda _: "勾股定理指出直角三角形两直角边的平方和等于斜边的平方。",
        max_hops=1,
        limit=2,
    )
    assert ranked[0]["id"] == "definition"
    assert ranked[0]["single_hop_score"] == 1.49


def test_exact_subject_participates_in_ranking_without_registry(tmp_path: Path) -> None:
    page = tmp_path / "theorem.md"
    history = tmp_path / "history.md"
    page.write_text("---\ntitle: 勾股定理\n---\nDefinition")
    history.write_text("---\ntitle: 勾股定理史话\n---\nHistory")
    candidates = [
        {"id": "history", "path": str(history), "score": 0.04},
        {"id": "theorem", "path": str(page), "score": 0.035},
    ]
    ranked = query.rerank_results("什么是勾股定理", candidates, {"intent": "fact"})
    assert ranked[0]["id"] == "theorem"


def test_empty_search_has_structured_empty_sources(monkeypatch) -> None:
    monkeypatch.setattr(query, "search_wiki", lambda *a, **kw: [])
    monkeypatch.setattr(query, "get_query_config", lambda: {"multi_hop_enabled": False})
    result = query.query_wiki("no-matching-concept", synthesis=False)
    assert result["source_details"] == []
    assert result["format"] == "fast"
    assert "未找到相关知识页" in result["answer"]


@pytest.mark.parametrize("fmt", ["markdown", "table", "timeline", "slides", "json"])
def test_synthesis_formats_render_all_retrieved_markdown_as_portable_titles(
    fmt: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    compiled = tmp_path / ".wiki/pages/concepts/流程 指南.md"
    evidence = tmp_path / ".wiki/source/evidence/handbook/pages/page-0001.md"
    for path, body in ((compiled, "# 入职 [流程]\n\n"), (evidence, "# 员工手册\n\n")):
        path.parent.mkdir(parents=True)
        path.write_text(body + "新员工在前三天完成入职培训。", encoding="utf-8")
    pages = [
        {"id": "concepts/onboarding", "path": str(compiled), "score": 1},
        {"id": "source/evidence/handbook/pages/page-0001", "path": str(evidence), "score": 0.9},
    ]
    monkeypatch.setattr(query, "WIKI_DIR", tmp_path / ".wiki")
    monkeypatch.setattr(query, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(query, "search_wiki", lambda *a, **kw: pages)

    def respond(_system: str, user: str) -> str:
        assert "[入职 \\[流程\\]](./.wiki/pages/concepts/" in user
        assert "[员工手册](./.wiki/source/evidence/" in user
        answer = (
            "新员工在前三天完成入职培训。[[concepts/onboarding#培训|内部路径]] "
            f'[本机路径]({evidence.as_uri()} "原始记录") [公开文档](https://example.com/readme.md)'
        )
        return json.dumps({"answer": answer}) if fmt == "json" else answer

    monkeypatch.setattr(query, "call_llm", respond)
    result = query.query_wiki("新员工如何办理入职", mode="llm", fmt=fmt, multi_hop=False)
    response = result["answer_text"]
    body = json.loads(response)["answer"] if fmt == "json" else response
    first, second = (detail["url"] for detail in result["source_details"])
    assert [detail["title"] for detail in result["source_details"]] == ["入职 [流程]", "员工手册"]
    assert f"[入职 \\[流程\\]]({first}#培训)" in body
    assert f'[员工手册]({second} "原始记录")' in body
    assert "[公开文档](https://example.com/readme.md)" in body
    assert "内部路径" not in body and str(tmp_path) not in body
    assert (tmp_path / unquote(first)) == compiled
    assert (tmp_path / unquote(second)) == evidence


def test_graph_paths_link_to_titles_of_pages_outside_search_results(monkeypatch, tmp_path):
    import graph

    pages = tmp_path / ".wiki/pages"
    for filename, title in (("a", "连接服务"), ("b", "消息路由")):
        page = pages / f"modules/{filename}.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(f"---\ntitle: {title}\n---\n# {title}\n\n描述。", encoding="utf-8")
    first = {"id": "modules/a", "path": str(pages / "modules/a.md"), "score": 1}
    monkeypatch.setattr(query, "WIKI_DIR", pages.parent)
    monkeypatch.setattr(query, "PAGES_DIR", pages)
    monkeypatch.setattr(query, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(query, "search_wiki", lambda *a, **kw: [first])
    monkeypatch.setattr(query, "_detect_graph_intent", lambda _: {
        "intent": "path", "entities": ["modules/a", "modules/b"],
    })
    monkeypatch.setattr(graph, "find_path", lambda source, target: [
        {"source": source, "target": target, "type": "depends_on"},
    ])
    result = query.query_wiki("查找实体关系", mode="agent", multi_hop=False)
    Path(result["answer_task"]).unlink()
    assert "[连接服务](./.wiki/pages/modules/a.md)" in result["answer"]
    assert "[消息路由](./.wiki/pages/modules/b.md)" in result["answer"]
    assert result["answer"].count("的路径 (1 步)") == 1


def test_cli_json_keeps_progress_on_stderr(monkeypatch, capsys) -> None:
    def answer(*args, **kwargs) -> dict:
        print("Reading knowledge pages...")
        return {"success": True, "answer": "Readable answer", "source_details": []}

    monkeypatch.setattr(wiki, "cmd_query", answer)
    monkeypatch.setattr(dream, "cancel_active_dream", lambda *_: None)
    monkeypatch.setattr(dream, "log_query", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["wiki", "query", "question", "--json"])
    wiki.main()
    captured = capsys.readouterr()
    assert json.loads(captured.out)["answer"] == "Readable answer"
    assert "Reading knowledge pages" in captured.err


def test_excerpt_preserves_math_operators_and_subscripts(tmp_path: Path) -> None:
    page = tmp_path / "formula.md"
    page.write_text("# Formula\n\n**Formula**: a*b = c_d; a < b > c.\n")
    snippet = read_snippet(str(page), "Formula")
    assert "a*b = c_d; a < b > c" in snippet
    assert "**" not in snippet


def test_explicit_llm_mode_generates_answer_with_legacy_synthesis_disabled(
    monkeypatch, tmp_path
) -> None:
    page = tmp_path / "concept.md"
    page.write_text("# Concept\n\nActual evidence supports an answer.")
    monkeypatch.setattr(
        query, "get_query_config", lambda: {"llm_synthesis": False, "multi_hop_enabled": False}
    )
    monkeypatch.setattr(
        query,
        "search_wiki",
        lambda *a, **kw: [{"id": "concept", "path": str(page), "type": "Concept", "score": 1}],
    )
    monkeypatch.setattr(query, "synthesize_answer", lambda *a, **kw: "Synthesized answer")
    result = query.query_wiki("question", mode="llm")
    assert result["answer_text"] == "Synthesized answer"
    assert result["format"] != "fast"
    assert result["source_details"]
    raw = query.query_wiki("question", mode="llm", synthesis=False)
    assert raw["format"] == "fast"


def test_structured_answer_excludes_automatic_source_gallery(monkeypatch, tmp_path) -> None:
    page = tmp_path / "concept.md"
    page.write_text("# Concept\n\nEvidence.")
    image = {"markdown": "![raw](/assets/raw.png)", "path": "/assets/raw.png"}
    monkeypatch.setattr(query, "get_query_config", lambda: {"multi_hop_enabled": False})
    monkeypatch.setattr(
        query,
        "search_wiki",
        lambda *a, **kw: [{"id": "concept", "path": str(page), "type": "Concept", "score": 1}],
    )
    monkeypatch.setattr(
        query, "_attach_page_images", lambda pages: [{**p, "images": [image]} for p in pages]
    )
    monkeypatch.setattr(query, "synthesize_answer", lambda *a, **kw: "Final answer")
    result = query.query_wiki("question", mode="llm")
    assert result["answer_text"] == "Final answer"
    assert "raw.png" in result["answer"]
    assert result["source_details"][0]["images"] == [image]
