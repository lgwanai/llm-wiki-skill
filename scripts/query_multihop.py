"""Evidence-driven multi-hop planning and coverage-aware result selection.

The module is retrieval-engine agnostic. Callers inject the official search and
page-reading functions, so every hop still goes through llm-wiki's access,
lifecycle, ranking, graph, and ledger controls.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from time import monotonic
from typing import Any

SearchFunction = Callable[[str, int], list[dict[str, Any]]]
ReadFunction = Callable[[str], str]

MAX_SUBGOALS = 5
MAX_LINKED_QUERIES_PER_HOP = 3
DEFAULT_COVERAGE_THRESHOLD = 0.40
FOLLOWUP_COVERAGE_THRESHOLD = 0.70
_BRIDGE_NAME = re.compile(
    r"《([^》]{2,64})》|\[\[([^\]|#]{2,64})\]\]|"
    r"\b([A-Z][\w’-]+(?: (?:[A-Z][\w’-]+|of|the)){1,4})\b"
)
_DEPENDENT_LOOKUP = re.compile(
    r"(?:\b(?:both|same|shared|respectively)\b|\band (?:then |(?:who|what|when|where|which|how)\b)"
    r"|\bof\b[^?]{1,100}\bof\b|\bof\b[^?]{1,100}(?:'s|’s)\b|"
    r"分别|共同|相同|依赖|关联|的[^？。]{1,40}的)", re.I,
)

_QUESTION_WORDS = (
    "分别说明",
    "分别解释",
    "请说明",
    "请解释",
    "有什么",
    "为什么",
    "怎么样",
    "是什么",
    "如何",
    "怎么",
    "哪些",
    "哪个",
    "是否",
    "列出",
    "说明",
    "解释",
    "介绍",
    "请问",
    "首先",
    "然后",
    "最后",
    "以及",
    "并且",
    "同时",
)
_STOP_TERMS = {
    "什么",
    "如何",
    "怎么",
    "哪些",
    "哪个",
    "说明",
    "解释",
    "介绍",
    "列出",
    "请问",
    "以及",
    "然后",
    "并且",
    "同时",
    "之间",
    "相关",
    "是否",
    "可以",
    "能够",
    "the",
    "and",
    "what",
    "how",
    "why",
    "which",
    "with",
    "from",
}
_COVERAGE_FILLERS = {
    "after", "before", "are", "be", "can", "could", "did", "do", "does", "is", "it",
    "its", "should", "was", "were", "will", "would", "an", "of", "on", "kind",
}
_NUMBERED_IDENTIFIER = re.compile(r"(?<![a-zA-Z0-9])[a-zA-Z][a-zA-Z0-9]+-[0-9]+(?![a-zA-Z0-9])")
_TECHNICAL_NAME = re.compile(r"\b[a-zA-Z][a-zA-Z0-9]*(?:_[a-zA-Z0-9]+)+\b")
_ANAPHORIC_SUBJECT = re.compile(r"\b(?:it|its|they|their|this (?:command|option|tool))\b", re.I)
_TERMINAL_NOUN_PHRASE = re.compile(
    r"\b(?:at|in|on|under|of|for|with)\s+(?:the|an?)\s+([a-z][\w-]+(?:\s+[a-z][\w-]+){1,3})$",
    re.I,
)
_RELATION_MARKERS = (
    "考查",
    "先修",
    "前置",
    "依赖",
    "导致",
    "影响",
    "关系",
    "关联",
    "例题",
    "应用于",
    "易混",
    "推导",
    "requires",
    "depends",
    "causes",
    "tests",
    "example",
    "related",
)
_RELATION_TYPE_MARKERS = {
    "depends_on": ("依赖", "前置", "先修", "depends", "requires", "prerequisite"),
    "supersedes": ("替代", "取代", "废止", "supersedes", "replaces"),
    "contradicts": ("冲突", "矛盾", "不一致", "contradicts", "conflicts"),
    "caused_by": ("导致", "原因", "caused", "because"),
    "implemented_by": ("实现", "落地", "implemented by"),
    "part_of": ("属于", "组成", "包含于", "part of"),
}


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", text.casefold())


def query_terms(text: str) -> set[str]:
    """Extract stable lexical evidence terms for Chinese and English queries."""
    cleaned = text.casefold()
    for word in _QUESTION_WORDS:
        cleaned = cleaned.replace(word, " ")

    terms = {
        token
        for token in re.findall(r"[a-z0-9][a-z0-9_.-]+", cleaned)
        if len(token) >= 2 and token not in _STOP_TERMS
    }
    for sequence in re.findall(r"[\u4e00-\u9fff]+", cleaned):
        if len(sequence) < 2 or sequence in _STOP_TERMS:
            continue
        if len(sequence) <= 8:
            terms.add(sequence)
        terms.update(
            sequence[index : index + 2]
            for index in range(len(sequence) - 1)
            if sequence[index : index + 2] not in _STOP_TERMS
        )
    return terms


@lru_cache(maxsize=256)
def _weighted_goal_variants(goal: str) -> tuple[tuple[tuple[str, int], ...], ...]:
    # Omit question framing from evidence matching while preserving the
    # requested field and its subject, condition and technical terms.
    focus = re.sub(r"(?:分别)?需要(?:怎样的|什么样的|哪些|什么)|(?:分别)?怎样的", " ", goal)
    goal_variants = [focus]
    try:
        try:
            from query_language import cross_language_variants
        except ImportError:
            from .query_language import cross_language_variants

        goal_variants.extend(cross_language_variants(focus, None, include_keywords=False))
    except (ImportError, OSError, TypeError, ValueError):
        pass
    return tuple(
        tuple(
            (_normalize(term), min(len(term), 6))
            for term in query_terms(variant)
            if term not in _COVERAGE_FILLERS
        )
        for variant in goal_variants
    )


def evidence_support_score(goal: str, content: str) -> float:
    """Estimate how completely one document supports a retrieval subgoal."""
    if not content:
        return 0.0
    identifiers = {match[0].casefold() for match in _NUMBERED_IDENTIFIER.finditer(goal)}
    if identifiers and not identifiers.issubset(
        match[0].casefold() for match in _NUMBERED_IDENTIFIER.finditer(content)
    ):
        return 0.0
    normalized_content = _normalize(content)
    scores: list[float] = []
    for weighted_terms in _weighted_goal_variants(goal):
        weighted_total = sum(weight for _, weight in weighted_terms)
        matched = sum(weight for term, weight in weighted_terms if term in normalized_content)
        if weighted_total:
            scores.append(matched / weighted_total)
    return round(max(scores, default=0.0), 4)


def _page_evidence_text(page: dict[str, Any], read_content: ReadFunction) -> str:
    """Read evidence uniformly from OKF pages and structured ledger rows."""
    path = str(page.get("path", ""))
    if path and not path.startswith("table://"):
        return read_content(path)
    row_data = page.get("row_data", {})
    if isinstance(row_data, dict) and row_data:
        return "\n".join(
            f"{key}: {value}" for key, value in row_data.items() if not str(key).startswith("_")
        )
    return str(page.get("text", ""))


def decompose_query(query: str) -> list[str]:
    """Create at most five deterministic subqueries for a compound question."""
    original = query.strip()
    if not original:
        return []
    try:
        from .query_language import answer_language
    except ImportError:
        from query_language import answer_language

    candidates = [original]
    _, lookup = answer_language(original)
    stripped = re.sub(r"[?？。.!！]+$", "", lookup).strip()
    clauses = re.split(
        r"(?:；|;|[?？]\s*(?=\S)|，并且|，然后|，同时|,\s*and\s+|\band then\b|"
        r"\band\s+(?=(?:what|which|who|where|when|why|how|can|does|is|are)\b)|"
        r"以及|并且|然后)",
        stripped,
        flags=re.IGNORECASE,
    )
    if len(clauses) > 1:
        candidates.extend(clause.strip(" ，,") for clause in clauses if len(clause.strip()) >= 3)
    elif stripped == original and re.fullmatch(r"[\w\s-]+", stripped):
        # Keyword-style navigation can name several source topics by placing
        # their titles side by side. Keep longer CJK phrases as search anchors.
        phrases = [phrase for phrase in stripped.split()
                   if len(re.findall(r"[\u4e00-\u9fff]", phrase)) >= 4]
        if 2 <= len(phrases) <= 3 and not any(
            word in stripped for word in _QUESTION_WORDS
        ):
            candidates.extend(phrases)

    comparison = re.search(
        r"(.+?)(?:和|与|及|versus|vs\.?)(.+?)(?:的)?(?:区别|差异|关系|比较|对比)",
        stripped,
        flags=re.IGNORECASE,
    )
    if comparison:
        for part in comparison.groups():
            cleaned_part = re.sub(
                r"(?:有什么|是什么|如何|how|what)$",
                "",
                part.strip(" ，,"),
                flags=re.IGNORECASE,
            ).strip()
            if cleaned_part:
                candidates.append(cleaned_part)

    deduped: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        normalized = re.sub(r"\s+", " ", candidate).strip()
        key = normalized.casefold()
        if normalized and key not in seen:
            seen.add(key)
            deduped.append(normalized)
    return deduped[:MAX_SUBGOALS]


def atomic_subgoals(query: str) -> list[str]:
    """Return answer slots, excluding a redundant compound parent query."""
    decomposed = decompose_query(query)
    return decomposed[1:] if len(decomposed) > 1 else decomposed


def focused_source_queries(question: str, goal: str) -> tuple[str, tuple[str, ...]]:
    """Carry an unambiguous technical antecedent and identify a local noun phrase."""
    symbols = set(_TECHNICAL_NAME.findall(question))
    if len(symbols) == 1 and _ANAPHORIC_SUBJECT.search(goal):
        goal = _ANAPHORIC_SUBJECT.sub(next(iter(symbols)), goal, count=1)
    phrase = _TERMINAL_NOUN_PHRASE.search(goal)
    terms = tuple(phrase[1].casefold().split()) if phrase else ()
    return goal, terms


def may_need_linked_evidence(query: str) -> bool:
    """Recognize a dependency or several requests before certifying coverage."""
    return len(atomic_subgoals(query)) > 1 or bool(_DEPENDENT_LOOKUP.search(query))


def _bridge_followups(
    question: str, pages: list[dict[str, Any]], read_content: ReadFunction, attempted: set[str],
) -> list[dict[str, Any]]:
    """Look up identities introduced by a relevant source sentence."""
    known = question.casefold()
    terms = query_terms(question)
    candidates = []
    for page in pages[:5]:
        text = str(page.get("evidence_excerpt") or _page_evidence_text(page, read_content))
        for line in re.split(r"[。！？\n]|(?<=[.!?])\s+", text[:4000]):
            overlap = sum(term in line.casefold() for term in terms if len(term) > 2)
            if not overlap:
                continue
            for match in _BRIDGE_NAME.finditer(line):
                name = next(group for group in match.groups() if group).strip()
                identity = name.casefold()
                if identity in known or identity in attempted:
                    continue
                candidates.append((overlap, name, str(page.get("id", ""))))
    frontier: dict[str, dict[str, Any]] = {}
    for score, name, parent in sorted(candidates, key=lambda item: -item[0]):
        frontier.setdefault(name.casefold(), {
            "query": name, "parent": parent, "parent_score": min(0.75, 0.35 + score * 0.08),
        })
    return list(frontier.values())[:MAX_LINKED_QUERIES_PER_HOP]


def retrieval_evidence_status(
    query: str,
    pages: list[dict[str, Any]],
    read_content: ReadFunction,
    threshold: float = DEFAULT_COVERAGE_THRESHOLD,
) -> dict[str, Any]:
    """Report which answer subgoals have direct support in retrieved pages."""
    goals = atomic_subgoals(query)
    try:
        from .legal_articles import requested_articles
    except ImportError:
        from legal_articles import requested_articles

    article_numbers = requested_articles(query)
    if article_numbers:
        goals = [goal for goal in goals if not requested_articles(goal)]
    support: list[dict[str, Any]] = []
    for index, goal in enumerate(goals):
        best_score = 0.0
        best_page = ""
        for page in pages:
            content = _page_evidence_text(page, read_content)
            score = evidence_support_score(goal, content)
            if score > best_score:
                best_score = score
                best_page = str(page.get("id", ""))
        support.append(
            {
                "id": index,
                "subgoal": goal,
                "score": round(best_score, 4),
                "supported_by": best_page,
                "satisfied": best_score >= threshold,
            }
        )
    try:
        try:
            from query_understanding import understand_query
        except ImportError:
            from .query_understanding import understand_query

        plan = understand_query(query)
    except (ImportError, TypeError, ValueError):
        plan = {}
    matched_articles = {
        page["article_number"]: str(page.get("id", ""))
        for page in pages if page.get("article_match")
    }
    for number in article_numbers:
        supporting_page = matched_articles.get(number, "")
        support.append(
            {
                "id": len(support),
                "subgoal": f"第{number}条",
                "score": float(bool(supporting_page)),
                "supported_by": supporting_page,
                "satisfied": bool(supporting_page),
            }
        )
    combined_content = "\n".join(_page_evidence_text(page, read_content) for page in pages)
    normalized_combined = _normalize(combined_content)
    for field, label in (("jurisdictions", "jurisdiction"), ("audiences", "audience")):
        for requested in plan.get(field, []):
            score = 1.0 if _normalize(str(requested)) in normalized_combined else 0.0
            support.append(
                {
                    "id": len(support),
                    "subgoal": f"{label}: {requested}",
                    "score": score,
                    "supported_by": "structured qualifier" if score else "",
                    "satisfied": bool(score),
                }
            )
    for relation_type in plan.get("relation_types", []):
        markers = _RELATION_TYPE_MARKERS.get(relation_type, (relation_type,))
        matched = any(marker.casefold() in combined_content.casefold() for marker in markers)
        support.append(
            {
                "id": len(support),
                "subgoal": f"relationship: {relation_type}",
                "score": 1.0 if matched else 0.0,
                "supported_by": "typed relationship" if matched else "",
                "satisfied": matched,
            }
        )
    missing = [item["subgoal"] for item in support if not item["satisfied"]]
    coverage = sum(1 for item in support if item["satisfied"]) / len(support) if support else 1.0
    return {
        "status": "complete" if not missing else "incomplete",
        "coverage": round(coverage, 4),
        "threshold": threshold,
        "subgoals": support,
        "missing_subgoals": missing,
    }


def _linked_followup_candidates(
    pages: list[dict[str, Any]],
    attempted: set[str],
    read_content: ReadFunction,
    goals: list[str],
    limit: int,
    relation_types: list[str] | None = None,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for page in pages:
        path = str(page.get("path", ""))
        if not path or path.startswith("table://"):
            continue
        content = read_content(path)
        for line in content.splitlines():
            links: list[tuple[str, str]] = []
            links.extend(
                (label.strip(), target.strip("/"))
                for label, target in re.findall(
                    r"\[([^\]]+)\]\((?:/)?([^)#]+?)\.md(?:#[^)]+)?\)", line
                )
            )
            links.extend(
                (target.strip(), target.strip())
                for target in re.findall(r"\[\[([^\]|#]+)(?:\|[^\]]+)?\]\]", line)
            )
            for label, target_id in links:
                query_text = label or Path(target_id).name.replace("-", " ")
                if (
                    target_id == page.get("id")
                    or len(query_text) < 2
                    or query_text.casefold() in attempted
                ):
                    continue
                goal_scores = [
                    evidence_support_score(goal, f"{query_text} {line}") for goal in goals
                ]
                relevance = max(goal_scores, default=0.0)
                relation_bonus = (
                    0.18 if any(marker in line.casefold() for marker in _RELATION_MARKERS) else 0.0
                )
                matched_relation_types = [
                    relation_type
                    for relation_type in relation_types or []
                    if any(
                        marker.casefold() in line.casefold()
                        for marker in _RELATION_TYPE_MARKERS.get(relation_type, (relation_type,))
                    )
                ]
                if goals and not relevance and not relation_bonus and not matched_relation_types:
                    continue
                if matched_relation_types:
                    relation_bonus += 0.30
                candidates.append(
                    {
                        "query": query_text,
                        "target": target_id,
                        "parent": str(page.get("id", "")),
                        "parent_score": float(page.get("retrieval_path_score", 1.0)),
                        "relevance": round(relevance + relation_bonus, 4),
                        "relation_types": matched_relation_types,
                    }
                )

    best_by_query: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        key = candidate["query"].casefold()
        previous = best_by_query.get(key)
        if previous is None or candidate["relevance"] > previous["relevance"]:
            best_by_query[key] = candidate
    return sorted(
        best_by_query.values(),
        key=lambda item: (item["relevance"], item["parent_score"]),
        reverse=True,
    )[:limit]


def linked_followup_queries(
    pages: list[dict[str, Any]],
    attempted: set[str],
    read_content: ReadFunction,
    limit: int = 5,
) -> list[str]:
    """Compatibility API returning ranked unresolved linked concepts."""
    return [
        item["query"]
        for item in _linked_followup_candidates(
            pages, attempted, read_content, goals=[], limit=limit
        )
    ]


def coverage_diverse_rank(
    query: str,
    candidates: list[dict[str, Any]],
    read_content: ReadFunction,
    limit: int,
) -> list[dict[str, Any]]:
    """Greedily retain relevant pages that add new answer-slot coverage."""
    if not candidates:
        return []
    goals = atomic_subgoals(query)
    annotated: list[dict[str, Any]] = []
    for rank, candidate in enumerate(candidates):
        item = dict(candidate)
        content = _page_evidence_text(item, read_content)
        goal_scores = [evidence_support_score(goal, content) for goal in goals]
        item["evidence_goal_scores"] = goal_scores
        item["evidence_goals"] = [
            index for index, score in enumerate(goal_scores) if score >= DEFAULT_COVERAGE_THRESHOLD
        ]
        item["_base_rank_score"] = 1.0 - rank / max(len(candidates), 1)
        annotated.append(item)

    selected: list[dict[str, Any]] = []
    covered: set[int] = set()
    remaining = annotated[:]
    try:
        try:
            from query_understanding import understand_query
        except ImportError:
            from .query_understanding import understand_query

        plan = understand_query(query)
    except (ImportError, TypeError, ValueError):
        plan = {}
    raw_candidates = [
        item for item in remaining if "raw" in set(str(item.get("stream", "")).split(","))
    ]
    raw_candidates.sort(
        key=lambda item: (
            not bool(item.get("answer_hints")),
            int(item.get("stream_ranks", {}).get("raw", 10_000)),
            -float(item.get("stream_scores", {}).get("raw", item.get("score", 0)) or 0),
        )
    )
    ordered_raw: list[dict[str, Any]] = []
    exact_articles = {}
    for item in raw_candidates:
        if item.get("article_match"):
            exact_articles.setdefault(item["article_number"], item)
    for number in plan.get("article_numbers", []):
        if number in exact_articles:
            ordered_raw.append(exact_articles[number])
    raw_reservation = min(limit, max(2, len(ordered_raw)))
    requested_fields = set(plan.get("field_types", []))
    requested_pages = set(plan.get("page_numbers", []))
    for item in raw_candidates:
        matched_fields = set(item.get("matched_fields", {}))
        page_number = item.get("page_number")
        field_match = not requested_fields or bool(requested_fields & matched_fields)
        page_match = not requested_pages or page_number in requested_pages
        if field_match and page_match and item not in ordered_raw:
            ordered_raw.append(item)
    ordered_raw.extend(item for item in raw_candidates if item not in ordered_raw)
    for reserved_raw in ordered_raw[:raw_reservation]:
        reserved_raw["coverage_gain"] = sorted(set(reserved_raw["evidence_goals"]) - covered)
        covered.update(reserved_raw["evidence_goals"])
        reserved_raw.pop("_base_rank_score", None)
        selected.append(reserved_raw)
        remaining.remove(reserved_raw)
    while remaining and len(selected) < limit:

        def utility(item: dict[str, Any]) -> float:
            goal_set = set(item["evidence_goals"])
            new_goals = goal_set - covered
            duplicate_goals = goal_set & covered
            retrieval_score = float(
                item.get(
                    "multi_hop_score",
                    item.get("rerank_score", item.get("score", 0)),
                )
                or 0
            )
            return (
                0.55 * item["_base_rank_score"]
                + 0.25 * min(retrieval_score, 1.0)
                + 0.45 * (len(new_goals) / max(len(goals), 1))
                - 0.18 * (len(duplicate_goals) / max(len(goals), 1))
            )

        winner = max(remaining, key=utility)
        winner["coverage_gain"] = sorted(set(winner["evidence_goals"]) - covered)
        covered.update(winner["evidence_goals"])
        winner.pop("_base_rank_score", None)
        selected.append(winner)
        remaining.remove(winner)
    return selected


def run_multi_hop(
    query: str,
    search: SearchFunction,
    read_content: ReadFunction,
    limit: int = 5,
    max_hops: int = 3,
    debug: bool = False,
    *,
    deadline: float | None = None,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], dict[str, Any]]:
    """Search until answer subgoals are covered or no useful frontier remains."""
    read_content = lru_cache(maxsize=256)(read_content)
    max_hops = max(1, min(int(max_hops), 5))
    goals = atomic_subgoals(query)
    try:
        try:
            from query_understanding import understand_query
        except ImportError:
            from .query_understanding import understand_query

        query_plan = understand_query(query)
    except (ImportError, TypeError, ValueError):
        query_plan = {}
    frontier = [
        {"query": subquery, "parent_score": 1.0, "parent": ""}
        for subquery in decompose_query(query)
    ]
    attempted: set[str] = set()
    accumulated: dict[str, dict[str, Any]] = {}
    original_query_key = re.sub(r"\s+", " ", query.strip()).casefold()
    topic_ids = tuple(dict.fromkeys(
        re.findall(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]{2,}(?:-[0-9]+)?(?![A-Za-z0-9])", query)
    ))
    hop_trace: list[dict[str, Any]] = []
    stop_reason = "max_hops_reached"
    first_hop_missing: set[str] | None = None
    first_pass: list[str] = []
    requested = (
        {goal.casefold(): index for index, goal in enumerate(goals)}
        if len(goals) > 1 and not query_plan.get("article_numbers")
        else {}
    )
    per_goal: dict[int, tuple[tuple[float, int], str]] = {}
    dependent = may_need_linked_evidence(query)

    for hop in range(1, max_hops + 1):
        hop_pages: list[dict[str, Any]] = []
        hop_queries: list[str] = []
        for frontier_item in frontier:
            subquery = str(frontier_item["query"])
            key = subquery.casefold()
            if key in attempted:
                continue
            if hop == 1 and first_hop_missing is not None and key not in first_hop_missing:
                continue
            if deadline is not None and attempted and monotonic() >= deadline:
                stop_reason = "time_budget"
                break
            attempted.add(key)
            search_query = subquery
            if (
                deadline is not None and hop == 1 and key != original_query_key
                and topic_ids and not any(topic.casefold() in key for topic in topic_ids)
            ):
                search_query = " ".join((*topic_ids, subquery))
            hop_queries.append(search_query)
            batch = search(search_query, max(limit, 5))
            # Use final single-hop relevance, not the pre-rerank fusion score.
            raw_scores = [
                float(item.get("rerank_score", item.get("score", 0)) or 0) for item in batch
            ]
            high = max(raw_scores, default=1.0)
            low = min(raw_scores, default=0.0)
            for rank, result in enumerate(batch, 1):
                item = dict(result)
                if item.get("article_match") and key != original_query_key:
                    item["article_match"] = False
                raw_score = float(item.get("rerank_score", item.get("score", 0)) or 0)
                raw_normalized = (raw_score - low) / (high - low) if high > low else 1.0 / rank
                rank_score = 1.0 / (1.0 + 0.20 * (rank - 1))
                search_score = 0.65 * rank_score + 0.35 * raw_normalized
                path_score = float(frontier_item.get("parent_score", 1.0)) * (0.82 ** (hop - 1))
                content = _page_evidence_text(item, read_content)
                goal_scores = [evidence_support_score(goal, content) for goal in goals]
                coverage_score = max(goal_scores, default=0.0)
                combined = 0.55 * search_score + 0.30 * coverage_score + 0.15 * path_score
                item["single_hop_score"] = raw_score
                item["score"] = round(combined, 4)
                item["multi_hop_score"] = round(combined, 4)
                item["retrieval_hop"] = hop
                item["retrieval_path_score"] = round(path_score, 4)
                item["retrieval_queries"] = [search_query]
                item["retrieval_parent"] = str(frontier_item.get("parent", ""))
                item["evidence_goal_scores"] = goal_scores
                item["evidence_goals"] = [
                    index
                    for index, score in enumerate(goal_scores)
                    if score >= DEFAULT_COVERAGE_THRESHOLD
                ]
                identity = str(item.get("path") or item.get("id"))
                if hop == 1 and key == original_query_key:
                    first_pass.append(identity)
                if key in requested:
                    slot = requested[key]
                    quote = item.get("evidence_excerpt")
                    witnessed = (
                        evidence_support_score(goals[slot], quote) if quote else goal_scores[slot]
                    )
                    grade = (witnessed, -rank)
                    previous = per_goal.get(slot)
                    if (witnessed >= DEFAULT_COVERAGE_THRESHOLD
                            and (previous is None or grade > previous[0])):
                        per_goal[slot] = grade, identity
                existing = accumulated.get(identity)
                if existing is None:
                    accumulated[identity] = item
                    hop_pages.append(item)
                else:
                    if combined > float(existing.get("multi_hop_score", 0)):
                        preserved_queries = existing.get("retrieval_queries", [])
                        if existing.get("article_match"):
                            item["article_match"] = True
                        accumulated[identity] = item
                        existing = item
                        existing["retrieval_queries"] = preserved_queries
                    for evidence_query in item["retrieval_queries"]:
                        if evidence_query not in existing["retrieval_queries"]:
                            existing["retrieval_queries"].append(evidence_query)
            if deadline is not None and len(frontier) > 1 and accumulated:
                selected = coverage_diverse_rank(
                    query, list(accumulated.values()), read_content, limit
                )
                current = retrieval_evidence_status(
                    query, selected, read_content, threshold=FOLLOWUP_COVERAGE_THRESHOLD
                )
                if hop == 1:
                    first_hop_missing = {goal.casefold() for goal in current["missing_subgoals"]}
                if current["status"] == "complete" and not dependent:
                    break

        evidence = retrieval_evidence_status(query, list(accumulated.values()), read_content)
        hop_trace.append(
            {
                "hop": hop,
                "queries": hop_queries,
                "new_pages": [page.get("id", "") for page in hop_pages],
                "coverage": evidence["coverage"],
                "missing_subgoals": evidence["missing_subgoals"],
            }
        )
        if evidence["status"] == "complete" and not dependent:
            stop_reason = "evidence_complete"
            break
        if stop_reason == "time_budget":
            break
        if not hop_pages:
            stop_reason = "no_new_pages"
            break
        if hop == max_hops:
            break

        followups = _linked_followup_candidates(
            hop_pages,
            attempted,
            read_content,
            goals=evidence["missing_subgoals"],
            limit=MAX_LINKED_QUERIES_PER_HOP,
            relation_types=query_plan.get("relation_types", []),
        )
        frontier = [
            {
                "query": item["query"],
                "parent_score": max(0.25, float(item["relevance"])),
                "parent": item["parent"],
            }
            for item in followups
        ]
        if dependent and len(frontier) < MAX_LINKED_QUERIES_PER_HOP:
            extra = _bridge_followups(query, hop_pages, read_content, attempted | {
                item["query"].casefold() for item in frontier
            })
            frontier.extend(extra[:MAX_LINKED_QUERIES_PER_HOP - len(frontier)])
        if not frontier:
            stop_reason = "no_relevant_frontier"
            break

    candidates = sorted(
        accumulated.values(),
        key=lambda item: (
            float(item.get("multi_hop_score", 0)),
            -int(item.get("retrieval_hop", 1)),
        ),
        reverse=True,
    )
    ranked = coverage_diverse_rank(query, candidates, read_content, limit)
    if dependent and first_pass:
        # A focused lookup for an explicit subquestion owns a place before
        # redundant high ranks from the combined search.
        retained = [
            first_pass[0],
            *(per_goal[slot][1] for slot in sorted(per_goal)),
        ] if per_goal else first_pass[:max(2, limit // 2)]
        unique = {
            str(row.get("path") or row.get("id")): row
            for row in [*(accumulated[key] for key in retained), *ranked]
        }
        ranked = list(unique.values())[:limit]
    final_evidence = retrieval_evidence_status(query, ranked, read_content)
    trace = {
        "strategy": "multi_hop",
        "query": query,
        "query_plan": query_plan,
        "max_hops": max_hops,
        "hops": hop_trace,
        "attempted_queries": sorted(attempted),
        "result_count": len(ranked),
        "stop_reason": stop_reason,
        "evidence": final_evidence,
    }
    return (ranked, trace) if debug else ranked
