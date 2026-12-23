"""Deterministic structured query understanding for wiki retrieval."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

try:
    from .legal_articles import requested_articles
except ImportError:
    from legal_articles import requested_articles

_INTENT_MARKERS = {
    "structural_lookup": (
        "第几页",
        "第1页",
        "第2页",
        "页码",
        "封面",
        "cover page",
    ),
    "exact_lookup": (
        "邮箱",
        "邮件地址",
        "电话",
        "传真",
        "网址",
        "案号",
        "编号",
        "类名",
        "email",
        "e-mail",
        "fax",
        "phone",
        "web link",
        "case number",
        "filing id",
        "class name",
        "defendant",
        "plaintiff",
        "code ",
        "what date",
        "what amount",
    ),
    "comparison": ("比较", "对比", "区别", "差异", "compare", "difference", "versus", "vs"),
    "relationship": ("影响", "依赖", "关系", "路径", "关联", "impact", "depends", "relationship"),
    "procedure": ("如何", "怎么", "步骤", "流程", "how to", "procedure", "steps"),
    "definition": ("是什么", "定义", "含义", "what is", "define", "meaning"),
    "aggregation": (
        "多少",
        "总计",
        "合计",
        "平均",
        "最大",
        "最小",
        "how many",
        "count",
        "sum",
        "average",
    ),
}
_LEDGER_FILTER = re.compile(
    r"台账|(?:筛选|列出|查询|查找).{0,24}(?:记录|清单|表格|预算|金额|字段)"
    r"|(?:预算|金额).{0,12}(?:超过|不少于|不超过|大于|小于|至少|至多|[<>]=?)"
    r"|\bledger\b|\b(?:list|show|find|filter|select|which)\b.{0,30}"
    r"\b(?:records?|rows?)\b",
    re.I,
)
_PROCEDURE_QUESTION = re.compile(r"^\s*how\s+(?:can|do|does|should|would)\b", re.I)
_RELATION_MARKERS = {
    "depends_on": ("依赖", "前置", "先修", "depends", "requires", "prerequisite"),
    "supersedes": ("替代", "取代", "废止", "supersedes", "replaces"),
    "contradicts": ("冲突", "矛盾", "不一致", "contradicts", "conflicts"),
    "caused_by": ("导致", "原因", "因为什么", "caused", "because"),
    "implemented_by": ("实现", "落地", "implemented by"),
    "part_of": ("属于", "组成", "包含于", "part of"),
}
_CURRENT_MARKERS = (
    "当前",
    "目前",
    "最新",
    "现行",
    "现在",
    "今天",
    "current",
    "currently",
    "latest",
    "today",
    "as of now",
)
_JURISDICTIONS = (
    "中国大陆",
    "中国",
    "香港",
    "澳门",
    "台湾",
    "北京",
    "上海",
    "深圳",
    "广州",
    "欧盟",
    "美国",
    "英国",
    "日本",
    "新加坡",
    "mainland china",
    "hong kong",
    "macau",
    "taiwan",
    "european union",
    "eu",
    "united states",
    "usa",
    "uk",
    "japan",
    "singapore",
)


@lru_cache(maxsize=256)
def _ascii_marker(marker: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9_]){re.escape(marker.strip())}(?![a-z0-9_])")


def _matches(text: str, marker: str) -> bool:
    if marker.isascii():
        return bool(_ascii_marker(marker).search(text))
    return marker in text


def _first_matching_intent(query: str) -> str:
    lowered = query.casefold()
    for intent in (
        "structural_lookup",
        "exact_lookup",
        "comparison",
        "relationship",
        "procedure",
        "definition",
        "aggregation",
    ):
        if any(_matches(lowered, marker) for marker in _INTENT_MARKERS[intent]):
            return intent
        if intent == "procedure" and _PROCEDURE_QUESTION.match(query):
            return intent
    if _LEDGER_FILTER.search(query):
        return "ledger_filter"
    return "fact"


def _audiences(query: str) -> list[str]:
    patterns = (
        r"(?:对于|面向|适用于|适用对象(?:是|为)?)[：:\s]*([^，。；;？?]{2,30})",
        r"\b(?:applies to|intended for|eligible for)\s+([a-z][a-z0-9 _-]{1,40})",
        r"\bfor\s+((?:(?:all|only|temporary|permanent|part-time|full-time)\s+)*"
        r"(?:employees|staff|contractors|customers|students|visitors|residents|members|users))\b",
    )
    values: list[str] = []
    for pattern in patterns:
        match = re.search(pattern, query, re.IGNORECASE)
        if match:
            value = re.split(r"(?:的|时|情况下|，|,|\?|？)", match.group(1), maxsplit=1)[0].strip()
            if value and value not in values:
                values.append(value)
    return values


def _conditions(query: str) -> list[str]:
    values: list[str] = []
    for match in re.finditer(
        r"(?:如果|若|\b(?:unless|if)\b|\bwhen\b(?!\s+(?:did|do|does|is|are|was|were|will|should|can)\b))"
        r"\s*([^，。；;,？?]{2,50})"
        r"|(?:当|在)\s*([^，。；;,？?]{2,42}?)(?:时|期间|情况下|之前|之后)",
        query,
        re.IGNORECASE,
    ):
        value = (match[1] or match[2]).strip()
        if value and value not in values:
            values.append(value)
    return values


def _numeric_constraints(query: str) -> list[dict[str, str]]:
    constraints: list[dict[str, str]] = []
    for operator, value, unit in re.findall(
        r"(不少于|不低于|至少|超过|大于|小于|不超过|至多|>=|<=|>|<)\s*"
        r"(\d+(?:\.\d+)?)\s*([%％万千百元天年月小时分钟A-Za-z]*)",
        query,
    ):
        constraints.append({"operator": operator, "value": value, "unit": unit})
    return constraints


def _required_evidence(intent: str) -> list[str]:
    return {
        "structural_lookup": ["requested page or section", "verbatim local evidence"],
        "exact_lookup": ["exact requested field", "verbatim source evidence"],
        "comparison": ["comparison side A", "comparison side B", "comparison dimensions"],
        "relationship": ["source entity", "target entity", "typed relationship or path"],
        "procedure": ["preconditions", "ordered steps", "exceptions or failure handling"],
        "definition": ["definition", "scope or boundary"],
        "aggregation": ["matching records", "aggregation field", "calculation result"],
        "ledger_filter": ["matching records", "filter fields"],
        "temporal_current": ["active rule", "audience and jurisdiction", "upcoming replacement"],
        "temporal_as_of": ["rule active at requested time", "audience and jurisdiction"],
    }.get(intent, ["direct supporting fact"])


def requested_field_types(query: str) -> list[str]:
    """Identify value types the question explicitly calls for."""
    lowered = query.casefold()
    field_markers = {
        "email": ("email", "e-mail", "邮箱", "邮件地址"),
        "url": ("url", "web link", "website", "网址", "链接"),
        "phone": ("phone", "fax", "telephone", "电话", "传真"),
        "date": ("date", "日期", "年月日"),
        "percentage": ("percentage", "proportion", "percent", "比例", "百分比", "占比", "采纳率"),
        "money": (
            "amount",
            "expense",
            "spend",
            "how much",
            "金额",
            "多少钱",
            "多少元",
            "亿元",
            "万元",
        ),
    }
    return [
        field_type
        for field_type, markers in field_markers.items()
        if any(_matches(lowered, marker) for marker in markers)
    ]


def understand_query(query: str) -> dict[str, Any]:
    """Parse stable retrieval constraints without making an LLM call."""
    try:
        from query_temporal import query_time_context
    except ImportError:
        from .query_temporal import query_time_context

    lowered = query.casefold()
    temporal = query_time_context(query)
    intent = _first_matching_intent(query)
    article_numbers = requested_articles(query)
    if article_numbers:
        intent = "structural_lookup"
    if temporal.get("mode") == "current" or any(_matches(lowered, m) for m in _CURRENT_MARKERS):
        intent = "temporal_current"
    elif temporal.get("requested"):
        intent = "temporal_as_of"

    jurisdictions = [value for value in _JURISDICTIONS if _matches(lowered, value.casefold())]
    relation_types = [
        relation
        for relation, markers in _RELATION_MARKERS.items()
        if any(_matches(lowered, marker) for marker in markers)
    ]
    output_format = "markdown"
    if ("表格" in lowered or "对照表" in lowered
            or re.search(r"\b(?:as|in|provide|show|create) (?:a )?table\b", lowered)):
        output_format = "table"
    elif any(_matches(lowered, marker) for marker in ("时间线", "timeline")):
        output_format = "timeline"

    page_numbers = {
        int(value)
        for match in re.findall(
            r"(?:\b(?:page|slide)|页)\s*[-(]?\s*(\d{1,4})(?!\d)"
            r"|第\s*(\d{1,4})\s*[页頁]",
            query,
            re.IGNORECASE,
        )
        for value in match
        if value
    }
    if "second cover" in lowered or "第二封面" in query:
        page_numbers.add(2)
    elif "cover page" in lowered or "封面" in query:
        page_numbers.add(1)
    field_types = requested_field_types(query)
    structural_terms = [
        f"{kind.casefold()} {number}"
        for kind, number in re.findall(
            r"\b(unit|section)\s*[-:]?\s*(\d{1,4})\b",
            query,
            re.IGNORECASE,
        )
    ]
    if intent not in {"temporal_current", "temporal_as_of"} and (page_numbers or structural_terms):
        intent = "structural_lookup"

    return {
        "intent": intent,
        "temporal_mode": temporal.get("mode", "unspecified"),
        "temporal_context": temporal,
        "jurisdictions": jurisdictions,
        "audiences": _audiences(query),
        "conditions": _conditions(query),
        "numeric_constraints": _numeric_constraints(query),
        "aggregation_requested": any(
            _matches(lowered, marker)
            for marker in ("how many", "多少", "总计", "合计", "count", "sum")
        ),
        "relation_types": relation_types,
        "required_evidence": _required_evidence(intent),
        "page_numbers": sorted(page_numbers),
        "article_numbers": list(article_numbers),
        "field_types": field_types,
        "structural_terms": structural_terms,
        "raw_evidence_preferred": intent in {"exact_lookup", "structural_lookup"},
        "output_format": output_format,
        "keywords": [token for token in re.split(r"\s+", query.strip()) if token],
    }
