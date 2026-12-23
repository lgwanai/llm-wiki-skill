"""Independent, synthetic tests for complementary evidence at a fixed budget."""

from __future__ import annotations

from scripts import branch_solver
from scripts.chain_solver import Edge
from scripts.query_once_evidence import Passage, selection_goal_options, suggested_selection
from scripts.structured_lookup import structured_excerpts


def test_endpoint_must_be_bound_and_must_not_displace_unique_evidence() -> None:
    pool = {i: dict(locator_id=i, locator=str(i), score=1.0) for i in range(1, 8)}
    head = list(pool.values())[:6]
    terms = {i: frozenset({"date"}) for i in pool}
    terms[1] = frozenset({"opening", "harbour"})
    titles = {i: {"dock"} for i in pool}
    phrases = {i: set() for i in pool}
    edge = Edge(1.35, "south dock", "reference", 10, 70, (None, None))
    trace = {}

    def solve() -> list[int]:
        rows = branch_solver.complete(
            head,
            pool,
            {1: {7: edge}},
            {},
            terms,
            titles,
            len,
            phrases,
            6,
            trace,
            original={1, 2, 3, 4, 5, 6},
        )
        return [r["locator_id"] for r in rows]

    result = solve()
    assert len(result) == len(set(result)) == 6 and result[-1] == 7
    assert result[:3] == [1, 2, 3]
    assert trace["completion"][0]["edge"]["left"] == 10
    for i in (3, 4, 5, 6):
        phrases[i].add(f"unique phrase {i}")
    assert solve() == [1, 2, 3, 4, 5, 6]
    phrases[6].clear()
    terms[7] = terms[1]
    assert solve() == [1, 2, 3, 4, 5, 6]


def test_compound_suggestion_prefers_two_actions_over_shared_label() -> None:
    texts = [
        "Spring inspection and winter inspection.",
        "Spring inspection requires a dry sample.",
        "Winter inspection requires a heated tray.",
    ]
    packet = {f"E{i}": Passage(1, "", t, i, t) for i, t in enumerate(texts)}
    goals = ["spring inspection", "winter inspection"]
    options = selection_goal_options(goals, packet)
    assert suggested_selection("Compare both inspections", options, packet) == ["E1", "E2"]
    assert suggested_selection("Compare both inspections", {"a": []}, packet) == []
    assert suggested_selection("Compare both inspections", {"a": ["E0"]}, packet) == ["E0"]


def test_workbook_keeps_bound_description_and_distinctive_rows() -> None:
    body = """## 材料名录
| 编号 | 名称 | 定义 |
| --- | --- | --- |
| AX-1 | 松木 | 仅用于室内 |
| AX-2 | 榉木 | 必须干燥 |
## 东侧运输表
| 线路 | 工具 |
| --- | --- |
| 公共 | 平车 |
| 东一 | 船 |
| 东二 | 火车 |
## 西侧运输表
| 线路 | 工具 |
| --- | --- |
| 公共 | 平车 |
| 西一 | 卡车 |
| 西二 | 吊车 |"""
    goals = ["材料名录", "两张运输表"]
    rows = structured_excerpts("worksheet_overview", " ".join(goals), goals, "货物.xlsx", body)
    assert rows[0].text == "AX-1：松木｜定义：仅用于室内"
    assert all(body.splitlines()[row.line] == row.original for row in rows)
    samples = [row for row in rows if row.text.startswith("示例行")]
    assert len(samples) == 4
    assert all("公共" not in row.text and row.section[0] in row.text for row in samples)


def test_synthesis_requires_each_sheet_and_anchor_next_to_its_own_citation() -> None:
    from scripts.answer_brief import missing_support, workbook_context

    body = """## 调度规则
| 条件 | 操作 |
| --- | --- |
| 大雨 | 切换到室内场地 |
## 夜间轮值
| 时段 | 任务 |
| --- | --- |
| 午夜 | 重新确认签到人数 |
## 附表
其他资料"""
    sections = ["调度规则", "夜间轮值"]
    context = workbook_context(body, sections)
    assert "附表" not in context
    assert "切换到室内场地" in context and "重新确认签到人数" in context
    assert not workbook_context(body, sections + ["未知表格"])
    assert not workbook_context(body + "\n" + body, sections)
    docs = {"a": body, "b": "Independent evidence about vehicle movements."}
    sources = [{"id": k} for k in docs]
    answer = "调度规则，大雨时切换到室内场地 [[cite-1]]\n夜间轮值，午夜重新确认签到人数 [[cite-1]]"
    assert not missing_support(answer, sources, docs, sections)
    assert missing_support(answer.replace("cite-1", "cite-2"), sources, docs, sections)
    assert missing_support(answer.splitlines()[0], sources, docs, sections)
    assert missing_support("Unrelated claim [[cite-2]]", sources, docs, [])
    assert missing_support("Independent evidence", sources, docs, [])
    assert not missing_support("Independent evidence [[cite-2]]", sources, docs, [])


def test_wide_sheet_keeps_trailing_rules_and_lost_preambles() -> None:
    from scripts.answer_brief import _spread
    from scripts.structured_lookup import missing_declarations

    rows = ["类型 | 项目简述 | 限制", "城市 | " + "多余说明" * 50 + " | 限工作日"]
    assert _spread(rows, 44) == [rows[0], "城市 | … | 限工作日"]
    body = """## 材料名录
| 编号 | 名称 |
| --- | --- |
| AX-1 | 松木 |
| AX-2 | 榉木 |
## 东区运输表
| 发布信息 | NaN |
| --- | --- |
| 周末停运 | NaN |
## 西区运输表
| 发布信息 | NaN |
| --- | --- |
| 仅雨天停运 | NaN |"""
    goals = ["材料名录", "两张运输表"]
    found = missing_declarations(
        "随车材料.xlsx", body, goals, "东区运输表周末停运，AX-1 松木、AX-2。"
    )
    assert [(r.section, r.text) for r in found] == [
        ("材料名录", "AX-2：榉木"),
        ("西区运输表", "仅雨天停运"),
    ]
    assert all(r.original == body.splitlines()[r.line] for r in found)
    assert not missing_declarations(
        "随车材料.xlsx", body, goals, "周末停运，西区仅雨天停运。AX-1 松木，AX-2 榉木。"
    )
