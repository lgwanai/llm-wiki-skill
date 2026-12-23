"""Single-pass selections must remain bound to their actual source evidence."""

import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import asdict, replace
from pathlib import Path
from urllib.parse import unquote

import pytest

from scripts import query_once
from scripts.query_display import short_verified_citation
from scripts.query_once_evidence import (
    Passage,
    _compact_passages,
    _complete_wrapped_lines,
    _distinct_quotes,
    _markdown,
    _reserve_missing_excerpts,
    _shared_field,
    _with_callable_identity,
    _without_navigation,
    build_packet,
    exact_option_selection,
    exact_table_answer,
    indexed_task,
    passages,
    selected_goals_covered,
    selected_passages,
    selection_goal_options,
)
from scripts.relation_review import (
    RelationGroup,
    missing_relations,
    rank_complete_chain,
    rank_witnesses,
)
from scripts.wiki_dialogue import WikiDialogue


def test_interactive_delivery_checks_the_complete_reply_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    stream = io.StringIO()
    client = WikiDialogue(stream)
    client.project = tmp_path
    monkeypatch.setenv("LLM_WIKI_CLIENT_KEY", client.key)
    monkeypatch.setattr(query_once.query, "get_project_root", lambda: tmp_path)
    answer = "- [Guide](./manual.md)\n  - Use both interlocks.\n  - Keep the seal intact."
    query_once.query._print_verified_reply(answer)
    output = capsys.readouterr().out
    item = {"type": "commandExecution", "command": "python3 query.py", "exitCode": 0,
            "aggregatedOutput": output}
    for change in (
        {"exitCode": 1}, {"command": "cat notes.md"},
        {"aggregatedOutput": output.replace("manual.md", "other.md")},
        {"aggregatedOutput": output.replace("both", "one")},
        {"aggregatedOutput": output[:-6]},
    ):
        assert not client.publish({**item, **change})
    assert not WikiDialogue(stream).publish(item)
    client.project = tmp_path / "other"
    assert not client.publish(item)
    client.project = tmp_path
    assert stream.getvalue() == ""
    assert client.publish(item)
    assert not client.publish(item)
    assert stream.getvalue() == answer + "\n"
    assert client.verified_ns and client.displayed_ns
    assert client.started_ns <= client.verified_ns <= client.displayed_ns
    client.delivered = ""
    client.started_ns = client.verified_ns + 1
    assert not client.publish(item)


def test_dialogue_flushes_before_host_receipt_and_ignores_other_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    stream = io.StringIO()
    client = WikiDialogue(stream)
    client.project = tmp_path
    client.thread = "current"
    monkeypatch.setenv("LLM_WIKI_CLIENT_KEY", client.key)
    monkeypatch.setattr(query_once.query, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(client, "_request", lambda *_: {"turn": {"id": "active"}})
    answer = "- [Guide](./manual.md)\n  - Allow 3 days for processing."

    def events() -> Iterator[dict]:
        query_once.query._print_verified_reply(answer)
        command = {"type": "commandExecution", "command": "python query.py",
                   "exitCode": 0, "aggregatedOutput": capsys.readouterr().out}
        params = {"threadId": "current", "turnId": "active", "item": command}
        yield {"method": "item/completed", "params": {**params, "turnId": "old"}}
        assert not stream.getvalue()
        yield {"method": "item/completed", "params": params}
        assert stream.getvalue() == answer + "\n"
        ack = {"type": "agentMessage", "phase": "final_answer", "text": "OK"}
        yield {"method": "item/completed", "params": {**params, "item": ack}}
        yield {"method": "turn/completed", "params": {
            "threadId": "current", "turn": {"id": "active", "status": "completed"},
        }}

    monkeypatch.setattr(client, "_receive", iter(events()).__next__)
    assert client.ask("What is the processing time?") == answer
    assert stream.getvalue() == answer + "\n"


def test_compact_table_preserves_the_shared_axis_and_every_value() -> None:
    owner = Passage(1, "Records", "Owner / East：A", 2, "|Owner|A|B|")
    date = Passage(1, "Records", "Date / East：2024", 3, "|Date|2024|2025|")
    assert _shared_field([owner, date]) == ("East", ["Owner：A", "Date：2024"])
    assert _shared_field([owner, replace(date, text="Date / West：2025")]) == ("", [])
    assert _shared_field([owner, replace(owner, text="Owner / East：B")]) == ("", [])


def test_client_dispatches_only_necessary_evidence_and_verifies_the_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.raw_evidence import evidence_revisions, persist_raw_evidence
    from scripts.retrieval_index import rebuild

    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "# 库房操作规范\n\n## 西区巡检\n"
        "| 字段 | 内容 |\n| --- | --- |\n"
        "| 责任人 | 日班值班管理员 |\n| 所需材料 | 工牌和登记册 |\n\n"
        "## 物品移交\n正式办理物品移交时，清点数量并填写领用记录。",
        "库房说明.md", wiki,
    )
    rebuild(wiki, {}, evidence_revisions(wiki))
    stream = io.StringIO()
    client = WikiDialogue(stream)
    client.project = tmp_path
    client.direct = True
    client._reader = "reader"
    client.effort = "high"
    selections = []

    def select(prompt: str, **options: str) -> str:
        assert options == {"thread_id": "reader", "effort": "high", "service_tier": "default"}
        assert "--verify-agent-answer" not in prompt and "llm-wiki-answer-" not in prompt
        selections.append(prompt)
        if len(selections) == 1:
            assert prompt.startswith("SELECT\n")
            return "E999"
        assert "invalid_selection" in prompt
        return re.search(r"^(E\d+) 正式办理物品移交时", selections[0], re.M)[1]

    monkeypatch.setattr(client, "select", select)
    monkeypatch.setenv("LLM_WIKI_DIR", str(wiki))
    first = client.ask("西区巡检的责任人和所需材料是什么？")
    assert client.verified_ns and not selections and client.model_calls == 0
    assert "日班值班管理员" in first and "工牌和登记册" in first
    second = client.ask("物品移交清点数量")
    assert client.verified_ns and client.model_calls == len(selections) == 2
    assert "填写领用记录" in second and "[库房操作规范]" in second
    assert stream.getvalue() == f"{first}\n{second}\n"


def test_missing_relation_keeps_link_and_end_evidence_together() -> None:
    obligations = {1: [("origin",)], 2: [("bridge", "end"), ("direct",)]}
    assert missing_relations(obligations, ["origin", "end"]) == {2: (
        ("bridge", "end"), ("direct",),
    )}
    assert not missing_relations(obligations, ["origin", "bridge", "end"])
    groups = [RelationGroup(2, ("bridge", "end"))]
    available = {"origin", "bridge", "end", "fallback"}
    assert rank_witnesses(["fallback"], groups, available=available, protected=["origin"],
                          limit=3) == ["origin", "bridge", "end"]
    assert rank_witnesses(["fallback"], groups, available=available, protected=["origin"],
                          limit=2) == ["origin", "fallback"]
    assert rank_witnesses(["fallback"], groups, available=available - {"end"},
                          limit=3) == ["fallback"]
    linked = [RelationGroup(1, ("origin",)), *groups]
    assert rank_complete_chain(["fallback"], linked, available=available, protected=["fallback"],
                                limit=3) == ["origin", "bridge", "end"]


def test_packet_replaces_redundant_quote_for_missing_goal() -> None:
    ownership, spare = passages(
        1, "The telemetry is owned by the monitoring team.\n\n"
        "The archive committee reads the quarterly newsletter.",
    )
    storage, = passages(2, "The equipment office stores the spare keys.")
    planned = ["Which team owns the telemetry?", "Which office stores the spare keys?"]
    pack = _reserve_missing_excerpts(planned, [ownership, spare], [ownership, storage, spare])
    assert pack == [ownership, storage]


def test_compact_table_cell_preserves_row_and_field_context() -> None:
    requested = "ARC-2 的审批责任由桥梁工程组的负责人承担，由工程值班人员登记审批记录。"
    archive = "工程台账登记设备、仓储、主厂房和分区维保的清单，交由档案专员按月汇总。"
    cell = requested + archive * 3
    row = f"| ARC-2 | {cell} | 第一版 |"
    table = "| 对象 | 审批责任 | 修订 |\n| --- | --- | --- |\n"
    query = "ARC-2 的审批责任由哪个团队承担？"
    items = passages(1, table + row)
    compact = _compact_passages(items, [query])
    expected = f"ARC-2 / 审批责任：{requested}"
    alternative = next(item for item in compact if item.text == expected)
    assert alternative.original == row
    assert _compact_passages(passages(1, table + row.replace(
        "第一版", "仅限年度复核后生效",
    )), [query]) == []


def test_verified_quote_deduplication_keeps_distinct_originals() -> None:
    original = "The shared inspection report is approved by the cabinet safety board."
    long, = passages(1, original)
    short = replace(long, text="approved by the cabinet safety board.")
    other = replace(short, source=2)
    assert _distinct_quotes([(short, "A"), (long, "A"), (other, "B")]) == [
        (long, "A"), (other, "B"),
    ]


def test_quoting_long_prose_keeps_a_condition_with_its_claim() -> None:
    background = "The workshop records regular temperature readings in a register. " * 7
    statement = "The valve closes at the end of the cycle."
    condition = "This applies only when the temperature alarm is enabled."
    body = f"## Valve control\n\n{background}{statement} {condition}"
    relevant = [item for item in passages(1, body) if statement in item.text]
    assert relevant
    assert all(condition in item.text and condition in item.original for item in relevant)


def test_rendered_quotes_preserve_identifiers_and_display_text() -> None:
    from html import unescape

    text = 'Use start_cycle() with a "ready" flag.'
    rendered = _markdown(text)
    assert rendered == "Use start_cycle() with a &quot;ready&quot; flag."
    assert unescape(rendered) == text
    assert _markdown(r'Use start_cycle() with a \"ready\" flag.') == rendered


def test_compact_procedure_keeps_every_explicit_step() -> None:
    procedure = "ARC-2 的设备登记首先录入资产号，然后由工务组核对记录，最后提交登记表。"
    background = "馆藏目录涵盖不同工区的备品、旧箱、紧固件、冬季标识等物资。"
    original = procedure + background * 3
    question = "ARC-2 的设备登记步骤包括哪些？"
    assert [item.text for item in _compact_passages(passages(1, original), [question])] == [
        procedure,
    ]
    split = original + "第四步由库房管理员保管复核结果。"
    assert _compact_passages(passages(1, split), [question]) == []


def test_linked_selection_ranks_the_complete_bounded_source_list(tmp_path: Path) -> None:
    from scripts.raw_evidence import persist_raw_evidence
    from scripts.retrieval_index import page_revision

    wiki = tmp_path / ".wiki"
    originals = [
        (f"Archive record {i}", "The annual inventory lists empty cabinets and spare keys.")
        for i in range(12)
    ] + [
        (
            "Asset transfer register",
            "The transfer record connects the monitoring and storage units.",
        ),
        ("Ownership register", "The telemetry is owned by the monitoring team."),
        ("Storage register", "The equipment office stores the spare keys."),
    ]
    hits = []
    for i, (title, body) in enumerate(originals):
        record = persist_raw_evidence(
            f"# {title}\n\n{body}", f"record-{i}.md", wiki, source_id=f"{i+1:024x}",
        )
        evidence = Path(record["records_path"])
        raw = json.loads(evidence.read_text(encoding="utf-8").splitlines()[0])
        locator = raw["id"]
        hits.append({"locator": locator, "title": title, "source_name": f"record-{i}.md",
                     "source_id": f"{i+1:024x}", "bundle": evidence.parent.name,
                     "page_stamp": page_revision(wiki / f"{locator}.md")})
    hits[-1]["neighborhood_path"] = [
        {"from": hits[-2]["locator"], "to": hits[-3]["locator"]},
        {"from": hits[-3]["locator"], "to": hits[-1]["locator"]},
    ]
    question = "Which team owns the telemetry, and which office stores the spare keys?"
    task = indexed_task(question, wiki, source_hits=hits, linked_selection=True)
    assert task is not None
    assert {source["citation_title"] for source in task["sources"]} >= {
        "Ownership register", "Asset transfer register", "Storage register",
    }
    assert len(task["sources"]) <= 5


def test_compact_quotes_are_substrings_and_leave_qualifications_attached() -> None:
    first = "NIM-3 的维护责任人是工务组，维护责任由工务组的轮值负责人承担。"
    detail = "资料库每天同步各工区的运维日志和设备配置清单，每次变更会形成一份记录。"
    original = (
        first + detail + "档案会按照来源系统与发布月份整理。" + detail
        + "每个工区的归档材料保管期限单独记录在审批单上。"
    )
    assert len(original) >= 140
    question = "NIM-3 的维护责任人是谁？"
    choices = _compact_passages(passages(1, original), [question])
    assert [item.text for item in choices] == [first]
    assert all(item.text in item.original for item in choices)
    conditioned = f"{first}只有年度审批通过时才适用这项安排。{detail}{detail}{detail}"
    assert _compact_passages(passages(1, conditioned), [question]) == []


def test_one_option_definition_can_answer_multiple_constraints() -> None:
    question = (
        "Which archive types does asset_sync support with --archive, "
        "and what source location does it require?"
    )
    goals = [
        "Which archive types does asset_sync support with --archive?",
        "What source location does asset_sync require with --archive?",
    ]
    original = (
        "Only encrypted archive types are supported. The source location must be a local volume."
    )
    task = {
        "synthesis_query": question,
        "selection_goals": goals,
        "sources": [{"id": "guide", "citation_title": "asset_sync reference"}],
        "evidence": {"guide": f"# asset_sync\n\n## --archive\n\n{original}"},
    }
    prompt, packet = build_packet(task, "")
    assert prompt.count("asset_sync reference") == 1
    options = selection_goal_options(goals, packet)
    assert [item.text for item in exact_option_selection(question, options, packet, task)] == [
        original,
    ]

    # A conflicting paragraph can be outside the candidate packet's budget.
    task["evidence"]["guide"] += "\n\nThe source location must be a mounted remote volume."
    assert not exact_option_selection(question, options, packet, task)


def test_compact_reply_keeps_substantive_source_references() -> None:
    source = "The pump requires a pressure check. See Chapter 5 for further discussion."
    item, = passages(1, source)
    shortened = _without_navigation(item, "What does the pump require?")
    assert shortened.text == "The pump requires a pressure check."
    assert shortened.original == item.original
    assert _without_navigation(item, "Where is the pump described?") == item
    qualified, = passages(1, source.replace("for further discussion", "if the pressure rises"))
    assert _without_navigation(qualified, "What does the pump require?") == qualified
    preview, = passages(1, "The pump requires a pressure check. Below, we discuss maintenance.")
    assert _without_navigation(preview, "What does the pump require?").text == shortened.text


def test_original_api_definition_keeps_the_callable_name() -> None:
    body = (
        "## Rotation API\n\n"
        "The operation rotates logs while the service continues to run.\n\n"
        "1. Function audit_rotation_init() starts a rotation session."
    )
    behavior, declaration = passages(1, body)
    assert _with_callable_identity(
        ["Which API rotates logs while the service is running?"], [behavior],
        [{"id": "manual"}], {"manual": body},
    ) == [behavior, declaration]


def test_wrapped_line_expands_to_the_same_original_paragraph() -> None:
    body = "The guard accepts a token\nfrom an enrolled device for up to 30 seconds."
    rows = passages(1, body)
    fragment = next(item for item in rows if item.text.startswith("from"))
    paragraph = next(item for item in rows if "\n" in item.original)
    packet = {"E1": asdict(fragment), "E2": asdict(paragraph)}
    assert _complete_wrapped_lines([fragment], packet) == [paragraph]
    assert _complete_wrapped_lines([fragment], {"E1": packet["E1"]}) == [fragment]


@pytest.mark.skipif(os.name == "nt", reason="requires writable project symlinks")
def test_short_citation_returns_the_original_link_if_an_alias_conflicts(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    document = wiki / "source" / "evidence" / ("source-revision-" * 5) / "article.md"
    document.parent.mkdir(parents=True)
    document.write_text("# Original", encoding="utf-8")
    original = f"./{document.relative_to(tmp_path).as_posix()}"
    shortened = short_verified_citation(original, tmp_path, wiki)
    assert len(shortened) < len(original)
    alias = tmp_path / shortened
    assert alias.resolve() == document.resolve()
    different = document.with_name("different.md")
    different.write_text("# Different", encoding="utf-8")
    alias.unlink()
    alias.symlink_to(different)
    assert short_verified_citation(original, tmp_path, wiki) == original
    assert alias.resolve() == different.resolve()


def test_linked_selection_requires_an_original_excerpt_for_each_subgoal() -> None:
    goals = ["Which team owns the telemetry?", "When does the renewal window open?"]
    task = {
        "synthesis_query": ", and ".join(goals), "selection_goals": goals,
        "sources": [{"id": "guide", "citation_title": "Service guide"}],
        "evidence": {
            "guide": "The monitoring team owns the telemetry.\n\n"
                     "The renewal window opens in September.",
        },
    }
    _, packet = build_packet(task, "")
    team = next(item for item in packet.values() if "monitoring team" in item.text)
    assert not selected_goals_covered(goals, [team])
    assert selected_goals_covered(goals, list(packet.values()))


def test_packet_keeps_matching_sections_of_an_original_document() -> None:
    task = {
        "synthesis_query": "West reservoir monitoring and maintenance",
        "passage_limit": 6,
        "sources": [{"id": "manual", "citation_title": "Reservoir handbook"}],
        "evidence": {"manual": (
            "## West reservoir monitoring and maintenance procedures\n"
            + "\n\n".join(f"West reservoir monitoring and maintenance action number {n}."
                          for n in range(8))
            + "\n\n## Maintenance schedule\nShut off the secondary pump before inspection."
        )},
    }
    _, packet = build_packet(task, "")
    assert len(packet) == 6
    assert any("secondary pump" in item.text for item in packet.values())


@pytest.mark.parametrize("abstained", [False, True])
def test_missing_selection_part_can_be_verified_from_the_same_packet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    abstained: bool,
) -> None:
    wiki = tmp_path / ".wiki"
    wiki.mkdir()
    page = wiki / "guide.md"
    text = "The monitoring team owns the telemetry.\n\nThe renewal window opens in September."
    page.write_text(text, encoding="utf-8")
    first, second = "Which team owns the telemetry?", "When does the renewal window open?"
    task = {
        "version": 1, "wiki_dir": str(wiki), "synthesis_query": f"{first} {second}",
        "selection_goals": [first, second],
        "sources": [{
            "id": "guide", "path": str(page), "citation_title": "Service Guide",
            "revision": None, "digest": query_once.query._source_digest(str(page)),
        }],
        "evidence": {"guide": text},
    }
    _, packet = build_packet(task, "")
    options = selection_goal_options([first, second], packet)
    task_file = tmp_path / "task.json"
    task["selection_packet"] = {key: asdict(item) for key, item in packet.items()}
    task_file.write_text(json.dumps(task), encoding="utf-8")
    monkeypatch.setattr(query_once.query, "WIKI_DIR", wiki)
    monkeypatch.setattr(query_once.query, "get_project_root", lambda: tmp_path)

    verify = query_once.query._verify_agent_draft
    initial = "INSUFFICIENT" if abstained else options[first][0]
    incomplete = verify(task_file, initial, limit_retries=True)
    assert incomplete["retry_allowed"] and task_file.exists()
    assert incomplete["verification"]["reason"] == "selection_missing_goals"
    assert incomplete["verification"]["missing_goals"] == (
        options if abstained else {second: options[second]}
    )
    assert incomplete["verification"]["retained_evidence"] == (
        [] if abstained else [options[first][0]]
    )
    complete = verify(task_file, f"{options[first][0]} {options[second][0]}", limit_retries=True)
    assert complete["verification"]["status"] == "pass"
    assert "September" in complete["answer"] and "monitoring team" in complete["answer"]
    assert not task_file.exists()


def test_procedural_goal_retains_the_complete_original_sequence() -> None:
    goals = ["How do we calibrate the monitor?"]
    task = {
        "synthesis_query": goals[0],
        "sources": [{"id": "guide", "citation_title": "Service guide"}],
        "evidence": {
            "guide": "To calibrate the monitor, you need a test card.\n\n"
                     "To calibrate the monitor, first power it down, then insert the test card, "
                     "and finally start diagnostics.",
        },
    }
    _, packet = build_packet(task, "")
    options = selection_goal_options(goals, packet)
    assert len(options[goals[0]]) == 1
    assert "finally start diagnostics" in packet[options[goals[0]][0]].text
    incomplete = next(item for item in packet.values() if "you need a test card" in item.text)
    assert selected_goals_covered(goals, [incomplete])
    assert not selected_goals_covered(goals, [incomplete], packet)


def test_procedural_goal_accepts_an_original_diagram_sequence() -> None:
    goal = "档案验收有哪些步骤？"
    plain, = passages(1, "档案验收步骤：首先审查、再签字、最后登记。")
    diagram, = passages(2, "档案验收步骤：审查材料 → 确认签章 → 登记结果。")
    parts, = passages(3, "档案验收步骤包括确认签章等要求。")
    packet = {"E1": plain, "E2": diagram, "E3": parts}
    assert selection_goal_options([goal], packet)[goal] == ["E1"]
    del packet["E1"]
    assert selection_goal_options([goal], packet)[goal] == ["E2"]


def test_named_fields_require_exact_subject_scope_and_agreement() -> None:
    task = {
        "synthesis_query": "北岸设备巡检的责任人和所需材料是什么？",
        "sources": [
            {"id": "manual", "citation_title": "维护说明"},
            {"id": "appendix", "citation_title": "巡检附表"},
        ],
        "evidence": {
            "manual": "## 北岸设备巡检\n责任人：夜间维护班组\n"
                      "## 南岸设备巡检\n责任人：日间维护班组",
            "appendix": "## 北岸设备巡检\n| 字段 | 内容 |\n| --- | --- |\n"
                        "| 所需材料 | 检查表和有效的设备编号 |",
        },
    }
    choices = exact_table_answer(task)
    assert len(choices) == 2 and [item.source for item in choices] == [1, 2]
    assert "夜间维护班组" in choices[0].text
    assert "检查表和有效的设备编号" in choices[1].text
    task["evidence"]["appendix"] += "\n责任人：地区巡检负责人"
    assert not exact_table_answer(task)


def test_selection_preserves_named_table_values_and_rejects_changed_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wiki = tmp_path / ".wiki"
    wiki.mkdir()
    path = wiki / "workbook.md"
    body = (
        "## Intro Course\n| Field | Value |\n| --- | --- |\n| Course duration | 18 hours |\n\n"
        "## Advanced Course\n| Field | Value |\n| --- | --- |\n| Course duration | 6 hours |\n"
    )
    path.write_text(body, encoding="utf-8")
    monkeypatch.setattr(query_once, "get_wiki_dir", lambda: wiki)
    task = {
        "synthesis_query": "What are the course durations?",
        "sources": [{
            "id": "workbook", "path": str(path), "citation_title": "Workbook",
            "digest": query_once.query._source_digest(str(path)), "revision": None,
        }],
        "evidence": {"workbook": body},
    }
    _, packet = build_packet(task, body)
    selected = [
        name for name, passage in packet.items()
        if passage.section and "|" not in passage.text and "hours" in passage.text
    ]
    choices = selected_passages(" ".join(selected), packet)
    result = query_once.render_selection(task, choices, tmp_path, wiki)
    assert result["verification"]["status"] == "pass"
    assert "**Intro Course**" in result["answer"].splitlines()[0]
    assert "18 hours" in result["answer"].splitlines()[0]
    assert "**Advanced Course**" in result["answer"].splitlines()[1]
    assert "6 hours" in result["answer"].splitlines()[1]
    assert result["answer"].count("[Workbook](./.wiki/workbook.md)") == 2

    clock = [0.0]

    class SlowHost:
        thread = "ready"

        def select(self, prompt: str) -> str:
            assert "18 hours" in prompt and "6 hours" in prompt
            clock[0] = 11.0
            return " ".join(selected)

    monkeypatch.setattr(query_once, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(query_once, "indexed_task", lambda *_: task)
    monkeypatch.setattr(query_once, "monotonic", lambda: clock[0])
    late = query_once.answer_once(task["synthesis_query"], SlowHost(), 0.0)
    assert late["total_seconds"] == 11.0
    assert late["answer"] == result["answer"]

    with pytest.raises(ValueError, match="could not be verified"):
        query_once.render_selection(
            task, [replace(choices[0], text="Course duration: 9 hours")], tmp_path, wiki,
        )
    path.write_text(body.replace("18 hours", "9 hours"), encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        query_once.render_selection(task, choices, tmp_path, wiki)


@pytest.mark.parametrize("invalid", ["E999", "E1 E1", "E1 plus an unsupported fact"])
def test_model_cannot_supply_its_own_facts_or_references(invalid: str) -> None:
    task = {
        "synthesis_query": "How is maintenance handed off?",
        "sources": [{"id": "handoff", "citation_title": "Handoff"}],
        "evidence": {"handoff": "## Handoff\nName the maintainer and explain how to take over."},
    }
    _, packet = build_packet(task, task["evidence"]["handoff"])
    with pytest.raises(ValueError):
        selected_passages(invalid, packet)


@pytest.mark.parametrize("body", [
    "## Asset inventory\n| Asset | Owner | Review interval |\n| --- | --- | --- |\n"
    "| West Pump | Maintenance | 30 days |\n| East Pump | Dispatch | 60 days |",
    "## Asset inventory\n| Field | West Pump | East Pump |\n| --- | --- | --- |\n"
    "| Owner | Maintenance | Dispatch |\n| Review interval | 30 days | 60 days |",
])
def test_named_record_fields_are_bound_in_both_table_orientations(body: str) -> None:
    task = {
        "synthesis_query": "What are the owner and review interval for West Pump?",
        "sources": [{"id": "ledger", "citation_title": "Asset inventory"}],
        "evidence": {"ledger": body},
    }
    selected = exact_table_answer(task)
    assert len(selected) == 2
    assert all("West Pump" in item.text for item in selected)
    assert "Maintenance" in selected[0].text and "30 days" in selected[1].text
    assert not exact_table_answer({**task, "synthesis_query": task["synthesis_query"] + " Price?"})
    ambiguous = {
        **task, "sources": [*task["sources"], {"id": "old", "citation_title": "Duplicate"}],
        "evidence": {**task["evidence"], "old": body.replace("30 days", "120 days")},
    }
    assert not exact_table_answer(ambiguous)
    conditioned = {**task, "evidence": {"ledger": body.replace("30 days", "30 days if staffed")}}
    assert not exact_table_answer(conditioned)


def test_concise_navigation_can_name_two_source_topics() -> None:
    from scripts.query_multihop import atomic_subgoals

    assert atomic_subgoals("北岭暗渠排水验收 服务交接计划") == ["北岭暗渠排水验收", "服务交接计划"]
    assert atomic_subgoals("暗渠 排水 夜班") == ["暗渠 排水 夜班"]


def test_compound_questions_preserve_separate_goals_without_comma() -> None:
    from scripts.query_multihop import atomic_subgoals

    assert atomic_subgoals("What is the coating and how long does it cure?") == [
        "What is the coating", "how long does it cure",
    ]
    assert atomic_subgoals("责任人是谁？更新记录存在哪里？") == [
        "责任人是谁", "更新记录存在哪里",
    ]
    assert atomic_subgoals("What is Research and Development?") == [
        "What is Research and Development?",
    ]


def test_hybrid_keeps_originals_found_for_different_subquestions() -> None:
    from scripts.query_multihop import run_multi_hop

    question = "Which team owns the telemetry, and which office stores the spare keys?"
    documents = {
        "index": "The index summarizes routine operations and responsible teams.",
        "old": "An old inventory records the furniture condition and wall fixtures.",
        "owner": "The monitoring team owns the telemetry.",
        "keys": "The equipment office stores the spare keys.",
    }

    def search(terms: str, limit: int) -> list[dict]:
        if terms == question:
            ids = ["index", "old"]
        elif "telemetry" in terms:
            ids = ["owner"]
        else:
            ids = ["keys"]
        return [{"id": key, "path": key, "score": 1.0} for key in ids[:limit]]

    got = run_multi_hop(question, search, documents.__getitem__, limit=3, max_hops=1)
    assert [page["id"] for page in got] == ["index", "owner", "keys"]


def test_default_agent_entry_uses_index_and_verifies_the_selected_excerpts(tmp_path: Path) -> None:
    from scripts.raw_evidence import evidence_revisions, persist_raw_evidence
    from scripts.retrieval_index import rebuild

    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "# 设备交付说明\n\n## 北闸例检\n"
        "| 字段 | 内容 |\n| --- | --- |\n"
        "| 责任人 | 设施运行组的值班主管 |\n"
        "| 所需材料 | 台账编号和工具卡 |\n\n"
        "## 工单移交\n正式工单移交时，指定维护责任人和接手日期。",
        "设备交付.md", wiki,
    )
    rebuild(wiki, {}, evidence_revisions(wiki))
    script = Path(query_once.query.__file__).resolve()

    def run(*args: str, text: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), *args],
            cwd=tmp_path, env={**os.environ, "LLM_WIKI_DIR": str(wiki)},
            input=text, capture_output=True, text=True, check=False,
        )

    question = "北闸例检的责任人和所需材料是什么？"
    direct = run("--require-wiki", "--mode", "agent", "--", question)
    assert direct.returncode == 0
    assert "Verification: pass" in direct.stdout
    assert "设施运行组" in direct.stdout and "工具卡" in direct.stdout
    assert direct.stdout.count("[设备交付说明](") == 1

    def hook(prompt: str, project: Path = tmp_path) -> str:
        return subprocess.run(
            [sys.executable, str(script.with_name("codex_query_context.py")), str(project)],
            cwd=tmp_path, check=True, capture_output=True, text=True,
            input=json.dumps({
                "hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path), "prompt": prompt,
            }),
        ).stdout

    assert not hook(question)
    output = json.loads(hook(f"知识库：{question}"))["hookSpecificOutput"]["additionalContext"]
    header = query_once.query.VERIFIED_REPLY_HEADER + "\n"
    verified_body = direct.stdout.split(header, 1)[1].split("Verification: pass", 1)[0].strip()
    assert output.split("-----BEGIN VERIFIED WIKI MARKDOWN-----\n", 1)[1] == verified_body
    assert not hook("请修改知识库里北闸例检的例行说明，并更新表格")
    assert not hook("工单移交维护责任人")
    assert not hook(question, tmp_path / "other-project")

    handoff = run("--require-wiki", "--mode", "agent", "--", "工单移交维护责任人")
    assert handoff.returncode == 0
    assert "# Wiki evidence selection" in handoff.stdout
    task_path = re.search(r"--verify-agent-answer (\S+\.json)", handoff.stdout)
    excerpt_id = re.search(r"^(E\d+) 正式工单移交时", handoff.stdout, re.M)
    assert task_path and excerpt_id
    attempt = run("--verify-agent-answer", task_path[1], text="E999")
    assert attempt.returncode == 1 and json.loads(attempt.stdout)["retry_allowed"]
    final = run("--verify-agent-answer", task_path[1], text=excerpt_id[1])
    result = json.loads(final.stdout)
    assert final.returncode == 0
    assert result["verification"]["status"] == "pass"
    assert "指定维护责任人和接手日期" in result["answer"]
    target = re.search(r"\[设备交付说明\]\(([^)]+)\)", result["answer"])
    assert target is not None
    linked = (tmp_path / unquote(target[1])).resolve(strict=True)
    assert linked.is_relative_to((wiki / "source" / "evidence").resolve())
    assert "正式工单移交时" in linked.read_text(encoding="utf-8")

    latest = run("--require-wiki", "--mode", "agent", "--", "工单移交维护责任人")
    task_path = re.search(r"--verify-agent-answer (\S+\.json) --verified-markdown", latest.stdout)
    assert task_path
    emitted = run("--verify-agent-answer", task_path[1], "--verified-markdown", text=excerpt_id[1])
    assert emitted.returncode == 0
    assert emitted.stdout.split(header, 1)[1] == result["answer"].rstrip() + (
        "\n\nVerification: pass\n"
    )


def test_narrative_and_table_require_evidence_selection() -> None:
    task = {
        "synthesis_query": "What does ABC deliver after rollout, and how is it handed off?",
        "sources": [
            {"id": "assignment", "citation_title": "ABC 交付作业"},
            {"id": "manual", "citation_title": "ABC 操作手册"},
        ],
        "evidence": {
            "assignment": "## 交付作业（ABC-3）\n| 项 | 要求 |\n| --- | --- |\n"
                          "| 交什么 | 上线后使用数据和移交说明（维护人和接手办法） |",
            "manual": "## 阶段五：移交\n移交阶梯执行（演练→陪跑→独立接手）",
        },
    }
    assert not exact_table_answer(task)
