"""Compiled bindings require exact sources, original labels, and conflict checks."""

import json
from pathlib import Path

from scripts.proof_compile import packets_for, validate
from scripts.proof_index import direct_answer, ranked_candidates, rebuild
from scripts.proof_schema import VERSION
from scripts.raw_evidence import persist_raw_evidence


def _snapshot(wiki: Path, compiled: Path, body: str, proposed: list[list]) -> dict:
    persist_raw_evidence(body, "inspection.md", wiki, source_id="a" * 24)
    catalog, packets = packets_for(wiki, 0, 4000)
    packet = packets[0]
    facts = []
    for subject, field, value, qualifier in proposed:
        found = next(i for i, part in enumerate(packet["parts"], 1) if value in part["text"])
        facts.append([found, subject, field, value, qualifier])
    accepted, rejected = validate(json.dumps([[packet["id"], facts]]), packets)
    assert rejected == 0
    document = {
        "wiki": str(wiki), "catalog": catalog, "version": VERSION, "facts": accepted,
    }
    compiled.write_text(json.dumps(document), encoding="utf-8")
    rebuild(wiki, compiled)
    return packet


def test_proof_binds_all_fields_and_fails_closed_for_changed_source(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    body = "# 北岸巡检\n\n责任人：仓配主管李原。\n\n交付物：冷链异常记录表。"
    packet = _snapshot(wiki, tmp_path / "compiled.json", body, [
        ["北岸巡检", "owner", "仓配主管李原", ""],
        ["北岸巡检", "deliverable", "冷链异常记录表", ""],
    ])
    result = direct_answer(wiki, tmp_path, "北岸巡检的责任人和交付物是什么？")
    assert result and result["verification"]["method"] == "compiled_original_fields"
    assert "仓配主管李原" in result["answer"] and "冷链异常记录表" in result["answer"]
    assert packet["locator"] in result["answer"]
    ranked = ranked_candidates(wiki, ["北岸巡检 责任人 交付物"])
    assert ranked[0]["locator"] == packet["locator"]
    assert direct_answer(wiki, tmp_path, "北岸巡检的责任人和通过标准是什么？") is None
    path = wiki / (packet["locator"] + ".md")
    path.write_text(path.read_text().replace("李原", "邱淼"), encoding="utf-8")
    assert direct_answer(wiki, tmp_path, "北岸巡检的责任人是谁？") is None


def test_conflicting_values_and_unsupported_fields_cannot_auto_answer(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    body = "# 北岸巡检\n\n责任人：仓配主管李原。\n\n责任人：渠道主管王芮。"
    packet = _snapshot(wiki, tmp_path / "compiled.json", body, [
        ["北岸巡检", "owner", "仓配主管李原", ""],
        ["北岸巡检", "owner", "渠道主管王芮", ""],
    ])
    assert direct_answer(wiki, tmp_path, "北岸巡检的责任人是谁？") is None
    model = [[packet["id"], [[1, "北岸巡检", "owner", "不存在的人名", ""]]]]
    assert validate(json.dumps(model), [packet]) == ([], 1)


def test_compiled_fields_can_close_across_two_current_sources(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence("# 河湾检修\n\n维护人：运行工程组周澄。", "roster.md", wiki,
                         source_id="a" * 24)
    persist_raw_evidence("# 河湾检修\n\n交付物：设备维护交接单。", "deliverables.md", wiki,
                         source_id="b" * 24)
    catalog, packets = packets_for(wiki, 0, 4000)
    rows = []
    for packet in packets:
        if "维护人" in packet["parts"][0]["text"]:
            rows.append([packet["id"], [[1, "河湾检修", "owner", "运行工程组周澄", ""]]])
        else:
            rows.append([packet["id"], [[1, "河湾检修", "deliverable", "设备维护交接单", ""]]])
    facts, rejected = validate(json.dumps(rows), packets)
    assert rejected == 0
    compiled = tmp_path / "proofs.json"
    compiled.write_text(json.dumps({
        "wiki": str(wiki), "catalog": catalog, "version": VERSION, "facts": facts,
    }), encoding="utf-8")
    rebuild(wiki, compiled)
    answer = direct_answer(wiki, tmp_path, "河湾检修的维护人和交付物是什么？")
    assert answer and answer["verification"]["status"] == "pass"
    assert len(set(answer["sources"])) == 2
    assert all(locator in answer["answer"] for locator in answer["sources"])
