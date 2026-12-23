"""Revalidate blinded single-answer outputs and report question-level outcomes."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

if __package__:
    from .benchmark_first_answer import (
        DATASETS,
        READER,
        REVIEW,
        SYSTEMS,
        assess,
        compact,
        digest,
        evidence,
        material,
    )
else:
    from benchmark_first_answer import (
        DATASETS,
        READER,
        REVIEW,
        SYSTEMS,
        assess,
        compact,
        digest,
        evidence,
        material,
    )

Row = dict[str, Any]


def stats(rows: list[Row]) -> dict[str, int]:
    counts = Counter()
    for row in rows:
        m = row["metrics"]
        counts.update(m)
        counts["questions"] += 1
        if "reference_complete" in row:
            complete = row["reference_complete"]
            counts["retrieved_all_but_failed"] += complete and not m["first_pass"]
            counts["passed_without_all"] += not complete and m["first_pass"]
            counts["cited_subset_pass"] += m["first_pass"] and not row["cited_all_reference"]
        counts["errors"] += bool(row.get("error"))
        counts["abstentions"] += not m["answered"] and not row.get("error")
        counts["unmapped"] += row["unmapped"]
        counts["one_source_pass"] += bool(
            m["first_pass"] and len({c["doc"] for c in row["originals"]}) == 1
        )
        counts["correct_partial"] += m["correct"] and not m["first_pass"]
        counts["incorrect_attempt"] += m["answered"] and not m["correct"]
    return dict(counts)


def paired(rows: list[Row], metric: str) -> dict[str, int]:
    a, b = SYSTEMS
    outcomes = {
        s: {(j["ds"], j["id"]): j["metrics"][metric] for j in rows if j["method"] == s}
        for s in SYSTEMS
    }
    if outcomes[a].keys() != outcomes[b].keys() or len(outcomes[a]) * 2 != len(rows):
        raise ValueError("Missing, extra or duplicate results")
    c = dict(both=0, neither=0, wiki_only=0, sag2_only=0)
    for key, left in outcomes[a].items():
        right = outcomes[b][key]
        c[
            (
                ("both" if left else "neither")
                if left == right
                else ("wiki_only" if left else "sag2_only")
            )
        ] += 1
    return c


def validate(folder: Path, data: Path, reference: Path, frozen: Path) -> list[Row]:
    manifest = json.loads((folder / "manifest.json").read_text())
    jobs, corpora = material(data, frozen, reference, manifest["per_set"])
    if (
        digest(compact(jobs)) != manifest["input_hash"]
        or digest(READER + REVIEW) != manifest["prompt"]
        or manifest["methods"] != SYSTEMS
    ):
        raise ValueError("Manifest no longer matches benchmark")
    from benchmark_knowledge import _sag_material

    by_key = {}
    for name in DATASETS:
        cases, _ = _sag_material(data, name)
        by_key.update({(name, c["id"]): c["gold"] for c in cases})
    validated = []
    for job in jobs:
        file = folder / (digest(compact([job["ds"], job["id"], job["method"]])) + ".json")
        first = json.loads(file.with_suffix(".first").read_text())
        row = json.loads(file.read_text())
        if any(first[k] != v for k, v in job.items()) or any(row[k] != v for k, v in first.items()):
            raise ValueError(f"First response changed in {file}")
        corpus = corpora[job["ds"]]
        _, indices = evidence(job["ranked"], corpus)
        actual = [dict(id=k, **indices[k]) for k in first["cite"] if k in indices]
        if first["originals"] != actual or assess(first, row["review"], corpus) != row["metrics"]:
            raise ValueError(f"Invalid source or metric in {file}")
        gold = by_key[job["ds"], job["id"]]
        row["reference_complete"] = gold.issubset(job["ranked"])
        row["cited_all_reference"] = gold.issubset({c["doc"] for c in actual})
        validated.append(row)
    if len({r["reader"] for r in validated if r.get("reader")}) != 1:
        raise ValueError("Readers do not match")
    return validated


def pct(a: int, b: int) -> str:
    return f"{a}/{b}（{a/b:.1%}）" if b else "无引用"


def render(rows: list[Row], folder: Path) -> None:
    readers = sorted({r["reader"] for r in rows if r.get("reader")})
    reviewers = sorted({r["reviewer"] for r in rows if r.get("reviewer")})
    report = {"reader": readers, "reviewer": reviewers, "groups": {}}
    n = len(rows) // 2
    lines = [
        "# 首次作答与原文支持度对照",
        "",
        f"共 {n} 道不同问题，每题两份首次回答。"
        f"两边使用相同的答题模型 {', '.join(readers)}，各自读取本方冻结排名的前十段原文。"
        f"判卷模型为 {', '.join(reviewers)}，使用新的隔离上下文，"
        f"无法看到系统名和未引用文段。"
        f"没有用第二次答案替换首次答案。",
        "",
        "SAG2 使用公开检索顺序加共用答题模型。"
        "结果描述这套组合的表现，不代表原作者发布的生成答案成绩，也不等同于产品对话入口的表现。",
        "",
        "## 主指标",
        "",
        "一次完整答对要求首次回答正确、每条引用都能定位且支持回答、引用合起来足以证明全部必要结论。"
        "单条原文可以满足全部条件。空答、运行错误和缺失引用不能通过。",
        "",
        "|题库|检索来源|首次回答正确|逐条引用支持|证据充分|一次完整答对|",
        "|---|---|---:|---:|---:|---:|",
    ]
    names = {"wiki": "llm-wiki", "sag2": "SAG2"}
    for ds in ("all", *DATASETS):
        subset = [r for r in rows if ds == "all" or r["ds"] == ds]
        if not subset:
            continue
        group = {k: stats([r for r in subset if r["method"] == k]) for k in SYSTEMS}
        report["groups"][ds] = {
            **group,
            "paired_answer": paired(subset, "correct"),
            "paired_pass": paired(subset, "first_pass"),
        }
        for method, s in group.items():
            count = s["questions"]
            lines.append(
                f"|{'全部' if ds=='all' else ds}|{names[method]}|"
                + "|".join(
                    [
                        pct(s["correct"], count),
                        pct(s["relevant"], s["citations"]),
                        pct(s["sufficient"], count),
                        pct(s["first_pass"], count),
                    ]
                )
                + "|"
            )
    whole = report["groups"]["all"]
    lines += [
        "",
        "## 实际作答与引用",
        "",
        "有回答时的正确率单独列出，以免把空答排除后高估实际使用效果。"
        "所有引用均支持要求至少引一处且全部有效，分母仍是全体问题。",
        "",
        "|来源|作答比例|有回答时的正确率|所有引用均支持|",
        "|---|---:|---:|---:|",
    ]
    for name in SYSTEMS:
        s = whole[name]
        conditional = pct(s["correct"], s["answered"]) if s["answered"] else "无作答"
        lines.append(
            f"|{names[name]}|{pct(s['answered'], n)}|{conditional}|"
            f"{pct(s['all_supported'], n)}|"
        )
    lines += ["", "## 同题胜负", ""]
    for label, key in [("首次正确", "paired_answer"), ("一次完整答对", "paired_pass")]:
        w = whole[key]
        lines.append(
            f"- {label}方面，双方都通过 {w['both']} 题"
            f"，仅 llm-wiki 通过 {w['wiki_only']} 题"
            f"，仅 SAG2 通过 {w['sag2_only']} 题"
            f"，均未通过 {w['neither']} 题。"
        )
    lines += [
        "",
        "## 每个结果只归到一类",
        "",
        "|来源|完整通过|答对但证据或引用不合格|有回答但答错|空答|运行错误|",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for k in SYSTEMS:
        s = whole[k]
        lines.append(
            "|"
            + names[k]
            + "|"
            + "|".join(
                str(s[f])
                for f in (
                    "first_pass",
                    "correct_partial",
                    "incorrect_attempt",
                    "abstentions",
                    "errors",
                )
            )
            + "|"
        )
    lines += [
        "",
        "## 为什么以回答为准",
        "",
        "下表在完成判卷后才与公开标注对照。引用未覆盖全部标注段落，包括引用了等效原文的情况。",
        "",
        "|来源|没检齐标注段落仍完整通过|检齐标注段落却未完整通过|引用未覆盖全部标注仍完整通过|",
        "|---|---:|---:|---:|",
    ]
    for name in SYSTEMS:
        s = whole[name]
        lines.append(
            f"|{names[name]}|{s['passed_without_all']}|"
            f"{s['retrieved_all_but_failed']}|{s['cited_subset_pass']}|"
        )
    lines += ["", "## 原文核验与辅助指标", ""]
    for k in SYSTEMS:
        s = whole[k]
        lines.append(
            f"- {names[k]} 有 {s['authentic']}/{s['citations']} 条能按原文位置逐字回查。"
            f"{s['one_source_pass']} 题只引用一份原文就完整通过。"
            f"答案规范化匹配 {s['exact']}/{n}。"
            f"未映射到锁定语料的检索段落共 {s['unmapped']} 段次，未补入其他段落。"
        )
    lines += [
        "",
        "## 口径与边界",
        "",
        "- 提交给答题模型的只有问题和带编号原文。冻结输出后才允许判卷读取标准答案与别名。"
        "按固定哈希顺序取样，不按题目难度或上轮表现筛题。",
        "- 首次回答正确按全部问题计。标准答案或别名规范化相符，或盲审判为语义等价，均可计为正确。",
        "- 逐条引用支持的分母为所有实际引用的不同句子编号，先校验来源、位置和内容，"
        "再判读是否构成回答所需的事实依据。空答不增加引用分母，仍计入问题总数。",
        "- 证据充分以全部问题为分母，只看引用的原文能否证明回答所需事实及关系。"
        "未对命中的标准段落数量设门槛。",
        "- 机器评审可能误判。相同模型在不同上下文中作答和判卷，不能视为独立人工评审。"
        "小样本差值不能直接外推为全库准确率。",
        "",
        "[逐题证据](逐题证据.md) · [汇总数据](summary.json) · [输入指纹](manifest.json)",
    ]
    (folder / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    (folder / "首次作答评测.md").write_text("\n".join(lines) + "\n")
    details = ["# 逐题首次回答与实际引用", ""]
    for r in sorted(rows, key=lambda t: (t["ds"], t["id"], t["method"])):
        if r["method"] == "sag2":
            details += [
                f"## {r['ds']} · {r['id']}",
                "",
                r["question"],
                "",
                f"参考答案为 {' / '.join(r['accepted'])}。",
                "",
            ]
        m = r["metrics"]
        details += [
            f"### {names[r['method']]}",
            "",
            r["answer"] or ("运行错误" if r.get("error") else "未作答"),
            "",
            f"答对 {int(m['correct'])}，证据充分 {int(m['sufficient'])}"
            f"，完整通过 {int(m['first_pass'])}。",
            "",
            r["review"].get("reason", ""),
            "",
        ]
        for c in r["originals"]:
            status = "支持" if c["id"] in r["review"].get("relevant", []) else "不支持"
            details += [
                f"- {c['id']} · {c['title']} · {status} · {c['start']}–{c['end']}",
                "",
                "> " + c["text"].replace("\n", "\n> "),
                "",
            ]

    (folder / "逐题证据.md").write_text("\n".join(details) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    for name in ("data", "frozen", "reference", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    render(validate(args.out, args.data, args.reference, args.frozen), args.out)


if __name__ == "__main__":
    main()
