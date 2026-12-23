"""Structured answers must use complete, original worksheet and record evidence."""

from pathlib import Path

from scripts.query_once_evidence import exact_table_answer, indexed_task, render_selection
from scripts.raw_evidence import evidence_revisions, persist_raw_evidence
from scripts.retrieval_index import rebuild
from scripts.structured_lookup import request_kind, structured_excerpts

WORKBOOK = """# 地区巡检资料

## 设备巡检名录
| 编号 | 名称 | 备注 |
| --- | --- | --- |
| EQ-1 | 岸边设备 | 每月复核 |
| EQ-2 | 隧道设备 | 每周复核 |

## 北区检查表
| 北区执行范围 | Unnamed: 1 |
| --- | --- |
| 有效期六个月，覆盖河东作业区 | NaN |
| 设施 | 检查步骤 |
| 护栏 | 检查裂纹 |

## 南区检查清单表
| 南区执行范围 | Unnamed: 1 |
| --- | --- |
| 有效期四个月，覆盖河西作业区 | NaN |
| 设施 | 检查步骤 |
| 排水孔 | 检查堵塞 |
"""

RECORDS = """# 设备验收手册

## 交付物与证据

### 巡检照片包（EQ-12）
| 字段 | 要求 |
| --- | --- |
| 证明材料 | 两张带定位照片，以及异常登记单。 |
| 通过标准 | 现场检查时可重拍。 |

### 运行记录包（EQ-16）
| 字段 | 要求 |
| --- | --- |
| 证明材料 | 一份全天电流记录，交运行组签字。 |
| 通过标准 | 停机期间除外。 |
"""


def test_worksheet_overview_requires_every_section_and_uses_original_metadata() -> None:
    question = "设备巡检名录 两张检查表"
    goals = ["设备巡检名录", "两张检查表"]
    kind = request_kind(question, goals)
    choices = structured_excerpts(kind, question, goals, "巡检.xlsx", WORKBOOK)
    assert [item.text for item in choices] == [
        "EQ-1：岸边设备", "EQ-2：隧道设备", "北区检查表", "有效期六个月，覆盖河东作业区",
        "南区检查清单表", "有效期四个月，覆盖河西作业区",
    ]
    assert all(WORKBOOK.splitlines()[item.line] == item.original for item in choices)
    assert not structured_excerpts(kind, question, goals, "巡检.xlsx", WORKBOOK.split("## 南区")[0])
    assert not structured_excerpts(kind, question, goals, "巡检.md", WORKBOOK)


def test_record_comparison_requires_both_sections_in_one_parent() -> None:
    question = "EQ-12 和 EQ-16 的交付物有什么区别？分别需要什么证据？"
    kind = request_kind(question, [])
    choices = structured_excerpts(kind, question, [], "设备验收.md", RECORDS)
    assert [item.section for item in choices] == ["巡检照片包（EQ-12）", "运行记录包（EQ-16）"]
    assert [item.text for item in choices] == [
        "两张带定位照片，以及异常登记单。", "一份全天电流记录，交运行组签字。",
    ]
    different_parent = RECORDS.replace("### 运行记录包", "## 历史要求\n\n### 运行记录包")
    assert not structured_excerpts(kind, question, [], "设备验收.md", different_parent)
    assert not request_kind(f"{question}何时公布？", [])


def test_structured_comparison_cites_original_and_refuses_conflicts(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    record = persist_raw_evidence(RECORDS, "设备验收.md", wiki)
    rebuild(wiki, {}, evidence_revisions(wiki))
    question = "EQ-12 和 EQ-16 的交付物有什么区别？分别需要什么证据？"
    task = indexed_task(question, wiki)
    assert task is not None
    answer = render_selection(task, exact_table_answer(task), tmp_path, wiki, grouped=True)
    assert answer["verification"]["status"] == "pass"
    assert record["source_key"] in answer["answer"]
    assert "交运行组签字" in answer["answer"]

    persist_raw_evidence(RECORDS.replace("运行组签字", "审计组签字"), "设备验收另版.md", wiki)
    rebuild(wiki, {}, evidence_revisions(wiki))
    conflicted = indexed_task(question, wiki)
    assert conflicted is None or not conflicted.get("structured_selection")
