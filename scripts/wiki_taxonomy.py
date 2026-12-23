"""Versioned topic labels for the lightweight Wiki compilation trial."""

from __future__ import annotations

VERSION = 1
TREE = {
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
    for parent, (_, children) in TREE.items() for key, (label, words) in children.items()
}
KINDS = frozenset({
    "policy", "procedure", "concept", "course", "case", "record", "reference", "other",
})
UNCATEGORIZED = "unclassified"


def route(question: str) -> tuple[str, ...]:
    ranked = sorted(
        ((key, sum(word in question for word in item[2])) for key, item in LEAVES.items()),
        key=lambda row: (-row[1], row[0]),
    )
    first, second = ranked[:2]
    if not first[1]:
        return ()
    if first[1] > second[1]:
        return (first[0],)
    if LEAVES[first[0]][0] == LEAVES[second[0]][0]:
        return tuple(TREE[LEAVES[first[0]][0]][1])
    return (first[0], second[0])
