"""Isolated pilot of a maintained taxonomy, scoped retrieval, and cross-category joins."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from scripts.event_facts import AliasMatcher, index_terms, name_words
from scripts.event_index import current_index

TAXONOMY = {
    "govern": ("组织治理", {
        "gpolicy": ("制度与授权", ("授权", "权限", "制度", "审批", "例外", "许可")),
        "gpeople": ("组织与职责", ("岗位", "职责", "角色", "责任人", "任命", "负责人")),
    }),
    "delivery": ("交付运营", {
        "dflow": ("流程与现场", ("流程", "交接", "工单", "现场", "操作", "派工")),
        "dquality": ("质量与验收", ("验收", "质检", "合格", "检验", "缺陷", "通过标准")),
        "dcase": ("项目与案例", ("案例", "复盘", "试点", "经验", "项目复盘")),
    }),
    "talent": ("人才发展", {
        "tcourse": ("课程与训练", ("培训", "课程", "课纲", "教学", "训练", "实训")),
        "tgrade": ("能力与评估", ("能力", "评级", "考核", "评估", "认证", "评分", "分级")),
    }),
    "technology": ("数据技术", {
        "tplatform": ("系统与集成", ("系统", "接口", "部署", "架构", "版本", "集成")),
        "tsecurity": ("数据与安全", ("数据", "脱敏", "加密", "安全", "保密", "备份")),
    }),
    "commercial": ("商务资源", {
        "ccontract": ("采购与合同", ("合同", "采购", "供应商", "招标", "签约", "续签")),
        "cfinance": ("预算与核算", ("预算", "费用", "报销", "单价", "付款", "计费")),
    }),
}
LEAVES = {
    key: (parent, label, words)
    for parent, (_, children) in TAXONOMY.items() for key, (label, words) in children.items()
}
_TOP = 5
_TAXONOMY_VERSION = 1


@dataclass(frozen=True)
class Card:
    key: str
    entity: str
    title: str
    source: str
    category: str
    secondary: str = ""
    links: tuple[str, ...] = ()
    locator: str = ""


@dataclass(frozen=True)
class Case:
    key: str
    kind: str
    question: str
    expected: tuple[str, ...]


def scores(text: str) -> list[tuple[str, int]]:
    return sorted(
        ((leaf, sum(1 for word in spec[2] if word in text)) for leaf, spec in LEAVES.items()),
        key=lambda item: (-item[1], item[0]),
    )


def categories_at_ingest(title: str, section: str, body: str) -> tuple[str, str]:
    signals = dict(scores(title))
    details = dict(scores(f"{section}\n{body}"))
    ranked = sorted(
        ((leaf, 3 * signals[leaf] + details[leaf]) for leaf in signals),
        key=lambda item: (-item[1], item[0]),
    )
    best, second = ranked[:2]
    if best[1] == 0:
        return "unclassified", ""
    return best[0], second[0] if second[1] >= 2 and second[1] * 2 >= best[1] else ""


def scopes(question: str, mode: str) -> tuple[str, ...]:
    ranked = scores(question)
    first, second = ranked[:2]
    if mode == "full" or not first[1]:
        return ()
    if mode == "hard" or first[1] > second[1]:
        return (first[0],)
    if LEAVES[first[0]][0] == LEAVES[second[0]][0]:
        return tuple(TAXONOMY[LEAVES[first[0]][0]][1])
    return (first[0], second[0])


def _terms(text: str) -> str:
    return " ".join(index_terms(text))


class Pilot:
    """Use one FTS5 table, scope postings, and a B-tree for linked entities."""

    def __init__(self, db: sqlite3.Connection, cards: list[Card]) -> None:
        self.db = db
        self.cards = {card.key: card for card in cards}
        self.size = len(cards)
        self.db.executescript("""
            CREATE VIRTUAL TABLE cards USING fts5(key UNINDEXED, entity, title, body, scope);
            CREATE TABLE identities(entity TEXT, row INTEGER, PRIMARY KEY(entity,row))
                WITHOUT ROWID;
        """)
        self.db.executemany(
            "INSERT INTO cards VALUES(?,?,?,?,?)",
            ((card.key, _terms(card.entity), _terms(card.title), _terms(card.source),
              f"{card.category} {card.secondary}") for card in cards),
        )
        self.db.executemany(
            "INSERT OR IGNORE INTO identities VALUES(?,?)",
            ((card.entity, row) for row, card in enumerate(cards, 1) if card.entity),
        )
        for leaf in LEAVES:
            partition = f"cards_{leaf}"
            self.db.execute(f"CREATE VIRTUAL TABLE {partition} USING fts5("
                            "key UNINDEXED, entity, title, body, scope)")
            self.db.execute(
                f"INSERT INTO {partition} SELECT * FROM cards WHERE cards MATCH ?",
                (f'scope:"{leaf}"',),
            )
        self.names = {}
        for card in cards:
            if alias := name_words(card.entity):
                self.names.setdefault(alias, card.entity)
        self.matcher = AliasMatcher(self.names)
        self.card_counts = Counter(card.category for card in cards)
        self.scope_counts = Counter(
            frozenset(tag for tag in (card.category, card.secondary) if tag) for card in cards
        )

    def scope_size(self, leaves: tuple[str, ...]) -> int:
        return (
            sum(size for tags, size in self.scope_counts.items() if tags.intersection(leaves))
            if leaves else self.size
        )

    def lookup(
        self, question: str, leaves: tuple[str, ...] = (), *,
        entity: str = "", limit: int = _TOP, partitioned: bool = False,
    ) -> list[str]:
        terms = dict.fromkeys(index_terms(question))
        chunks = [" OR ".join(f'"{word}"' for word in list(terms)[:48])]
        if leaves:
            chunks.append("scope:(" + " OR ".join(f'"{leaf}"' for leaf in leaves) + ")")
        if not chunks[0]:
            return []
        if partitioned and leaves and not entity:
            scores_by_card: dict[str, float] = defaultdict(float)
            for leaf in leaves:
                if leaf not in LEAVES:
                    raise ValueError(f"Unknown partition: {leaf}")
                partition = f"cards_{leaf}"
                matches = self.db.execute(
                    f"SELECT key FROM {partition} WHERE {partition} MATCH ? "
                    f"ORDER BY bm25({partition},0,4.5,1.5,1.0,0),rowid LIMIT ?",
                    (chunks[0], limit),
                )
                for rank, (key,) in enumerate(matches, 1):
                    scores_by_card[key] += 1 / (12 + rank)
            return sorted(scores_by_card, key=lambda key: -scores_by_card[key])[:limit]
        expression = " AND ".join(f"({chunk})" for chunk in chunks)
        entity_clause = (
            " AND rowid IN (SELECT row FROM identities WHERE entity=?)" if entity else ""
        )
        args = (expression, *((entity,) if entity else ()), limit)
        return [row[0] for row in self.db.execute(
            "SELECT key FROM cards WHERE cards MATCH ?" + entity_clause
            + " ORDER BY bm25(cards,0,4.5,1.5,1.0,0), rowid LIMIT ?", args,
        )]

    def evidence_lookup(self, question: str, mode: str, *, hop: bool) -> dict:
        leaves = scopes(question, mode)
        initial = self.lookup(question, leaves, partitioned=mode == "partitioned")
        names = {self.names[alias] for alias in self.matcher.find(question)}
        rescued = False
        # A named source outside the routed class is cheap to check by identity.
        if mode in {"guided", "probe", "partitioned"} and leaves:
            missing = names - {self.cards[key].entity for key in initial}
            exact = [
                key for name in sorted(missing)
                for key in self.lookup(question, entity=name, limit=1)
            ]
            if exact:
                initial = list(dict.fromkeys([*exact, *initial]))[:_TOP]
                rescued = True
            if not initial:
                initial = self.lookup(question)
                rescued = True
        links = []
        if hop:
            reached = {self.cards[key].entity for key in initial[:2]}
            for key in initial[:2]:
                for entity in self.cards[key].links:
                    if entity in reached:
                        continue
                    reached.add(entity)
                    scope = leaves if mode == "hard" else ()
                    links.extend(self.lookup(question, scope, entity=entity, limit=1))
        ranked = list(dict.fromkeys([*initial[:2], *links, *initial[2:]]))[:_TOP]
        inspected_global = mode == "probe" and bool(leaves)
        if inspected_global:
            # Keep part of the final budget for evidence from outside the chosen branch.
            probe = self.lookup(question, limit=2)
            fresh = [key for key in probe if key not in ranked]
            if fresh:
                ranked = list(dict.fromkeys([*ranked[:_TOP - len(fresh)], *fresh]))[:_TOP]
                rescued = True
        return {"ranked": ranked, "leaves": leaves,
                "rescued": rescued, "linked": list(dict.fromkeys(links)),
                "global_probe": inspected_global}


def _background(size: int) -> list[Card]:
    return [
        Card(
            f"background-{leaf}-{item}", f"工业园区{item:04d}{label}",
            f"工业园区资料 {label} {item:04d}",
            f"{'、'.join(aliases)}。附录：编号{item:04d}，交接登记后录入运营台账。",
            leaf,
        )
        for leaf, (_, label, aliases) in LEAVES.items() for item in range(size)
    ]


def synthetic(size: int) -> tuple[list[Card], list[Case]]:
    cards, cases = _background(size), []
    labels = ("岚汊", "鹭角", "檀梁", "沙垛", "苏岸", "清塘", "临桐", "汀槐", "北杳", "香峪")
    for odd, prefix in enumerate(labels):
        factory, auditor, academy = (f"{prefix}{name}" for name in ("车间", "计量所", "工艺学堂"))
        a, b, c, d, e, f, g = (f"{odd}-{tag}" for tag in "abcdefg")
        cards.extend([
            Card(a, factory, f"{factory}质量验收", f"{factory}的现场验收由质量组批准。"
                 f"外部复核交由{auditor}，超出限度时要求二次复核。", "dquality",
                 links=(auditor,)),
            Card(b, auditor, f"{auditor}合同费用", f"{auditor}的二次复核计费标准为每次"
                 f"{143 + odd}元。付款期限十个工作日。", "cfinance", "ccontract"),
            Card(c, factory, f"{factory}培训课程", f"{factory}的质量组负责人培训由维保组批准。"
                 f"课程设计由{academy}承接。", "tcourse", links=(academy,)),
            Card(d, academy, f"{academy}能力评级", f"{academy}的课程讲师认证等级要求为二级。"
                 "认证每年复查一次。", "tgrade", "tcourse"),
            Card(e, factory, f"{factory}系统权限", f"{factory}系统联调授权须由系统负责人批准。"
                 "现行制度只允许持证人进行平台部署。", "gpolicy", "tplatform"),
            Card(f, factory, f"{factory}现场流程", f"{factory}夜班停机工单由运维组派发。"
                 "现场交接时录入次日台账。", "dflow"),
            Card(g, academy, f"{academy}培训数据安全", f"{academy}的培训材料导出前必须脱敏。"
                 "脱敏记录每日备份。", "tsecurity", "tcourse"),
        ])
        cases.extend([
            Case(f"direct-{odd}", "direct", f"{factory}现场验收由谁批准？", (a,)),
            Case(f"policy-{odd}", "direct", f"{factory}部署授权的权限条件是什么？", (e,)),
            Case(f"charge-{odd}", "direct", f"{auditor}二次复核的计费标准是多少？", (b,)),
            Case(f"link-fee-{odd}", "cross_category",
                 f"{factory}验收委托的外部机构二次复核收多少钱？", (a, b)),
            Case(f"link-cert-{odd}", "cross_category",
                 f"{factory}的培训课程承接机构对讲师有何资格要求？", (c, d)),
            Case(f"multi-{odd}", "multi_label", f"{academy}培训材料导出要脱敏吗？", (g,)),
            Case(f"weak-{odd}", "no_route", f"{factory}停机单据谁发？", (f,)),
            Case(f"confusable-{odd}", "ambiguous",
                 f"{factory}签收前外部计量所复核的费用是多少？", (a, b)),
        ])
    return cards, cases


def actual(wiki: Path, cases_path: Path) -> tuple[list[Card], list[Case]]:
    """Project the current published event catalogue without rebuilding it."""
    with current_index(wiki) as db:
        if db is None:
            raise ValueError("The existing-corpus pilot needs a current event index")
        rows = db.execute(
            "SELECT events.id, locators.locator, locators.title, events.section, events.text "
            "FROM events JOIN locators ON events.locator_id=locators.id ORDER BY events.id"
        ).fetchall()
        edges = defaultdict(list)
        topics: dict[str, str] = {}
        for title, in db.execute("SELECT DISTINCT title FROM locators ORDER BY title"):
            if name := name_words(title):
                topics.setdefault(" ".join(name), title)
        for source, entity in db.execute(
            "SELECT event_id, roles.entity FROM roles JOIN entities USING(entity) "
            "WHERE role<3 AND subject_degree>0 AND degree BETWEEN 2 AND 25 "
            "ORDER BY event_id,degree,entity"
        ):
            if entity in topics and len(edges[source]) < 3:
                edges[source].append(topics[entity])
    cards = []
    for event, locator, title, section, body in rows:
        first, extra = categories_at_ingest(title, section, body)
        cards.append(Card(str(event), title, title + "\n" + section, body, first, extra,
                          tuple(edges[event]), locator))
    test_rows = [json.loads(line) for line in cases_path.read_text().splitlines() if line.strip()]
    return cards, [
        Case(row["id"], "recorded_dialogue", row["question"], tuple(row.get("sources", ())))
        for row in test_rows
    ]


def _stats(samples: list[dict]) -> dict:
    latencies = sorted(sample["ms"] for sample in samples)
    return {
        "cases": len(samples),
        "complete": sum(item["complete"] for item in samples),
        "scope_cards_median": statistics.median(item["scope_cards"] for item in samples),
        "rescues": sum(item["rescued"] for item in samples),
        "p50_ms": round(statistics.median(latencies), 3),
        "p95_ms": round(latencies[math.ceil(0.95 * len(latencies)) - 1], 3),
    }


def evaluate(
    pilot: Pilot, cases: list[Case], actual_sources: bool = False, repeats: int = 3,
) -> dict:
    methods = (("full_direct", "full", False), ("full_hop", "full", True),
               ("hard_direct", "hard", False), ("hard_hop", "hard", True),
               ("guided_direct", "guided", False), ("guided_hop", "guided", True),
               ("probe_hop", "probe", True), ("partitioned_hop", "partitioned", True))
    results: dict[str, list[dict]] = defaultdict(list)
    for case_no, case in enumerate(cases):
        times: dict[str, list[float]] = defaultdict(list)
        traces = {}
        for turn in range(repeats):
            offset = (turn + case_no) % len(methods)
            for name, mode, hop in (*methods[offset:], *methods[:offset]):
                started = perf_counter()
                traces[name] = pilot.evidence_lookup(case.question, mode, hop=hop)
                times[name].append((perf_counter() - started) * 1000)
        for name, trace in traces.items():
            elapsed = statistics.median(times[name])
            ranked = trace["ranked"]
            if actual_sources:
                locators = [pilot.cards[key].locator for key in ranked]
                complete = bool(case.expected) and all(
                    any(marker in locator for locator in locators) for marker in case.expected
                )
            else:
                complete = set(case.expected) <= set(ranked)
            results[name].append({"case": case.key, "kind": case.kind, "ms": elapsed,
                                  "complete": complete,
                                  "scope_cards": pilot.scope_size(trace["leaves"]), **trace})
    summary = {}
    for mode, samples in results.items():
        grouped = defaultdict(list)
        for sample in samples:
            grouped[sample["kind"]].append(sample)
        summary[mode] = _stats(samples) | {"by_kind": {k: _stats(v) for k, v in grouped.items()}}
    return {
        "cards": pilot.size, "case_count": len(cases), "taxonomy_version": _TAXONOMY_VERSION,
        "timing_repetitions": repeats,
        "category_counts": pilot.card_counts, "summary": summary, "runs": results,
        "scoring": "source locator marker coverage" if actual_sources else "all original card IDs",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--background-per-leaf", type=int, default=750)
    parser.add_argument("--wiki", type=Path)
    parser.add_argument("--cases", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if bool(args.wiki) != bool(args.cases) or args.background_per_leaf < 0:
        parser.error("Use both --wiki and --cases for the existing-corpus pilot")
    if args.wiki:
        cards, cases = actual(args.wiki, args.cases)
    else:
        cards, cases = synthetic(args.background_per_leaf)
    with closing(sqlite3.connect(":memory:")) as db:
        report = evaluate(Pilot(db, cards), cases, bool(args.wiki))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({key: value for key, value in report.items() if key != "runs"},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
