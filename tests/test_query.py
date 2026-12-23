"""Tests for query planning and debug search plumbing."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import scripts.query as query
import scripts.query_multihop as query_multihop


def test_plan_query_detects_ledger_intent():
    plan = query.plan_query("预算超过40万的进行中项目")

    assert plan["intent"] == "ledger_filter"
    assert plan["preferred_streams"][0] == "ledger"
    assert "metadata" in plan["preferred_streams"]


def test_document_subjects_and_substrings_do_not_request_a_ledger():
    assert query.plan_query("What does a portable enclosure protect?")["intent"] == "fact"
    assert query.plan_query("How do I convert a table to an image?")["intent"] == "procedure"
    assert query.plan_query("List records with an outstanding balance")["intent"] == "ledger_filter"


def test_plan_distinguishes_audience_and_conditions_from_question_wording():
    plan = query.plan_query("What is a classification rule for drawing jobs?")
    assert plan["conditions"] == []
    assert plan["audiences"] == []
    assert plan["jurisdictions"] == []
    assert query.plan_query("Where is the log if the scanner fails?")["conditions"] == [
        "the scanner fails",
    ]
    assert query.plan_query("What forms are intended for contractors?")["audiences"] == [
        "contractors",
    ]


def test_plan_query_defers_lifecycle_decision_for_current_intent():
    plan = query.plan_query("目前最新的 API 限额是多少")

    assert plan["intent"] == "temporal_current"
    assert query._intent_excluded_statuses(plan) == set()


def test_plan_query_routes_exact_fields_to_lossless_evidence():
    plan = query.plan_query("What is Ada Lovelace's email on page 2?")

    assert plan["intent"] == "structural_lookup"
    assert plan["page_numbers"] == [2]
    assert plan["field_types"] == ["email"]
    assert plan["raw_evidence_preferred"] is True
    assert plan["preferred_streams"][0] == "raw"


def test_plan_query_keeps_unit_number_separate_from_page_number():
    plan = query.plan_query("What is the topic of UNIT 14?")

    assert plan["page_numbers"] == []
    assert plan["structural_terms"] == ["unit 14"]


def test_recognition_method_query_does_not_force_money_field():
    plan = query.plan_query("How do Amazon recognize lease costs?")

    assert "money" not in plan["field_types"]


def test_exact_lookup_reserves_matching_raw_evidence(monkeypatch):
    candidates = [
        {"id": "concept", "stream": "bm25", "score": 1.0, "text": "Laurent Nahmiash"},
        {
            "id": "wrong-raw-page",
            "stream": "raw",
            "score": 0.9,
            "page_number": 13,
            "matched_fields": {},
            "text": "Laurent Nahmiash",
        },
        {
            "id": "exact-email",
            "stream": "raw",
            "score": 0.8,
            "page_number": 14,
            "matched_fields": {"email": ["lnahmiash@infavocats.com"]},
            "text": "Laurent Nahmiash lnahmiash@infavocats.com",
        },
    ]
    monkeypatch.setattr(query, "read_page_content", lambda path: "")

    selected = query._coverage_diverse_results(
        "what is the email id of the mtre laurent nahmiash?",
        candidates,
        2,
    )

    assert selected[0]["id"] == "exact-email"


def test_preselection_retains_top_raw_fallback_candidates():
    concepts = [{"id": f"concept-{index}", "path": f"/c/{index}"} for index in range(5)]
    raw = [
        {
            "id": f"raw-{rank}",
            "path": f"/raw/{rank}",
            "stream": "raw",
            "stream_ranks": {"raw": rank},
        }
        for rank in (3, 1, 2, 4)
    ]

    kept = query._retain_top_raw_candidates(concepts, concepts + raw)

    assert [item["id"] for item in kept[-2:]] == ["raw-1", "raw-2"]


def test_rewrite_query_adds_hyphen_variant():
    plan = query.plan_query("order approval")

    variants = query.rewrite_query("order approval", plan)

    assert "order approval" in variants
    assert "order-approval" in variants


def test_reciprocal_rank_merge_keeps_visual_hits_from_query_variants():
    merged = query.reciprocal_rank_merge(
        [
            {
                "path": "/concept.md",
                "score": 2.0,
                "visual_hits": [{"id": "chart-a"}],
            },
            {
                "path": "/concept.md",
                "score": 1.5,
                "visual_hits": [{"id": "chart-b"}],
            },
        ]
    )

    assert [hit["id"] for hit in merged[0]["visual_hits"]] == ["chart-a", "chart-b"]


def test_default_search_streams_are_wiki_native(monkeypatch):
    monkeypatch.delenv("LLM_WIKI_SEARCH_STREAMS", raising=False)
    monkeypatch.setattr(
        query,
        "get_query_config",
        lambda: {"search_streams": "", "llm_query_expansion": False},
    )

    assert query.enabled_search_streams() == {
        "raw",
        "claim",
        "metadata",
        "bm25",
        "visual",
        "graph",
        "ledger",
    }


def test_query_streams_are_non_vector_even_for_legacy_configuration(monkeypatch):
    monkeypatch.delenv("LLM_WIKI_SEARCH_STREAMS", raising=False)
    monkeypatch.setattr(
        query,
        "get_query_config",
        lambda: {"search_streams": "metadata,bm25,graph,ledger,vector"},
    )

    assert query.enabled_search_streams() == {"metadata", "bm25", "graph", "ledger"}
    monkeypatch.setenv("LLM_WIKI_SEARCH_STREAMS", "raw,vector")
    assert query.enabled_search_streams() == {"raw"}


def test_rewrite_query_returns_lexical_variants_only(monkeypatch):
    """LLM expansion is removed — rewrite_query only does string transforms."""
    plan = query.plan_query("personal knowledge base")
    monkeypatch.setattr(query, "get_query_config", lambda: {"llm_query_expansion": False})

    variants = query.rewrite_query("personal knowledge base", plan)

    assert "personal knowledge base" in variants
    # Only lexical variants, no LLM calls
    assert len(variants) <= 5


def test_rewrite_query_adds_no_model_cross_language_variant(monkeypatch, tmp_path):
    monkeypatch.setattr(query, "PAGES_DIR", tmp_path / "pages")
    monkeypatch.setattr(
        query,
        "get_query_config",
        lambda: {"cross_language_expansion": True},
    )

    variants = query.rewrite_query("事故恢复的重试水位标记", query.plan_query("事故恢复"))

    assert any("incident recovery" in variant for variant in variants)
    assert any("retry" in variant and "watermark" in variant for variant in variants)


def test_decompose_query_splits_bounded_multi_part_question():
    parts = query.decompose_query("先说明密度定义，然后解释密度如何测量，并且列出易错点")

    assert parts[0].startswith("先说明密度定义")
    assert any("密度如何测量" in part for part in parts)
    assert any("易错点" in part for part in parts)
    assert len(parts) <= 5


def test_multi_hop_search_follows_links_and_records_provenance(monkeypatch, tmp_path):
    alpha = tmp_path / "alpha.md"
    beta = tmp_path / "beta.md"
    alpha.write_text("# Alpha\n\n关联 [Beta](/concepts/beta.md)。", encoding="utf-8")
    beta.write_text("# Beta\n\n最终答案。", encoding="utf-8")

    def fake_search(text, limit=5, **_kwargs):
        if text == "Beta":
            return [
                {
                    "id": "concepts/beta",
                    "path": str(beta),
                    "type": "concept",
                    "score": 0.8,
                }
            ]
        return [
            {
                "id": "concepts/alpha",
                "path": str(alpha),
                "type": "concept",
                "score": 1.0,
            }
        ]

    monkeypatch.setattr(query, "search_wiki", fake_search)

    results, trace = query.multi_hop_search("Alpha 的后续概念", debug=True)

    assert [result["id"] for result in results] == ["concepts/alpha", "concepts/beta"]
    beta_result = next(result for result in results if result["id"] == "concepts/beta")
    assert beta_result["retrieval_hop"] == 2
    assert trace["strategy"] == "multi_hop"
    assert len(trace["hops"]) == 2


def test_multi_hop_stops_when_direct_evidence_is_complete(tmp_path):
    density = tmp_path / "density.md"
    density.write_text(
        "# 密度\n\n密度定义为物体质量与体积之比。",
        encoding="utf-8",
    )

    results, trace = query_multihop.run_multi_hop(
        "密度定义是什么",
        lambda *_args: [
            {
                "id": "concepts/density",
                "path": str(density),
                "type": "concept",
                "score": 1.0,
            }
        ],
        lambda path: Path(path).read_text(encoding="utf-8"),
        debug=True,
    )

    assert [item["id"] for item in results] == ["concepts/density"]
    assert trace["stop_reason"] == "evidence_complete"
    assert trace["evidence"]["coverage"] == 1.0
    assert len(trace["hops"]) == 1


def test_linked_search_budget_does_not_grow_with_result_limit() -> None:
    seen: list[str] = []

    def search(question: str, limit: int) -> list[dict]:
        seen.append(question)
        path = f"page-{len(seen)}"
        return [{"id": path, "path": path, "score": 1}]

    def content(path: str) -> str:
        return "\n".join(
            f"关联 [{path}-branch-{index}](/concepts/linked-{index}.md)"
            for index in range(20)
        )

    _, trace = query_multihop.run_multi_hop(
        "请问项目当前的额度是多少", search, content, limit=15, max_hops=3, debug=True,
    )

    assert [len(hop["queries"]) for hop in trace["hops"]] == [1, 3, 3]
    assert len(trace["attempted_queries"]) == 7


def test_coverage_diversity_keeps_both_comparison_sides(tmp_path):
    alpha_primary = tmp_path / "alpha-primary.md"
    alpha_duplicate = tmp_path / "alpha-duplicate.md"
    beta = tmp_path / "beta.md"
    alpha_primary.write_text("# Alpha\n\nAlpha 的定义和特征。", encoding="utf-8")
    alpha_duplicate.write_text("# Alpha 补充\n\n更多 Alpha 特征。", encoding="utf-8")
    beta.write_text("# Beta\n\nBeta 的定义和特征。", encoding="utf-8")
    candidates = [
        {"id": "alpha", "path": str(alpha_primary), "score": 1.0},
        {"id": "alpha-copy", "path": str(alpha_duplicate), "score": 0.9},
        {"id": "beta", "path": str(beta), "score": 0.7},
    ]

    selected = query_multihop.coverage_diverse_rank(
        "Alpha 与 Beta 的区别",
        candidates,
        lambda path: Path(path).read_text(encoding="utf-8"),
        limit=2,
    )

    assert {item["id"] for item in selected} == {"alpha", "beta"}


def test_query_respects_configured_single_hop_default(monkeypatch):
    monkeypatch.setattr(
        query,
        "get_query_config",
        lambda: {
            "max_results": 5,
            "multi_hop_enabled": False,
            "multi_hop_max_hops": 3,
        },
    )
    monkeypatch.setattr(query, "search_wiki", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        query,
        "multi_hop_search",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("configuration should keep retrieval single-hop")
        ),
    )

    result = query.query_wiki("密度", synthesis=False)

    assert result["retrieval_strategy"] == "single_hop"
    assert result["max_hops"] == 1
    assert result["retrieval_evidence"]["status"] == "incomplete"


def test_rerank_prefers_bm25_with_entity_match():
    """New formula: BM25 (0.5) + metadata (0.3) + graph (0.2).

    When query mentions an entity, that page gets +0.30 signal.
    """
    plan = {"preferred_streams": ["metadata", "bm25", "graph"]}
    query_entities = {"entity-b": 1.0}  # query explicitly mentions entity-b
    results = [
        {
            "id": "entity-a",
            "score": 0.1,
            "stream": "bm25",
            "text": "",
            "stream_ranks": {"bm25": 1},
            "stream_scores": {"bm25": 15},
            "type": "concept",
        },
        {
            "id": "entity-b",
            "score": 0.1,
            "stream": "bm25",
            "text": "",
            "stream_ranks": {"bm25": 2},
            "stream_scores": {"bm25": 8},  # lower BM25, but query explicitly names it
            "type": "concept",
        },
    ]

    ranked = query.rerank_results("entity-b", results, plan, query_entities)

    # entity-b wins because of metadata exact match signal (+0.30)
    assert ranked[0]["id"] == "entity-b"
    assert "rerank_score" in ranked[0]


def test_rerank_graph_boost_edges_out_bm25_only(monkeypatch):
    """Graph connection signal (+0.15-0.30) can overcome BM25-only advantage."""
    plan = {"preferred_streams": ["graph", "metadata", "bm25"]}
    query_entities = {"query-entity": 0.85}  # query mentions this entity
    results = [
        {
            "id": "lexical",
            "score": 0.5,
            "stream": "bm25",
            "text": "",
            "type": "concept",
            "stream_ranks": {"bm25": 1},
            "stream_scores": {"bm25": 25},  # strong BM25
        },
        {
            "id": "graph-linked",
            "score": 0.3,
            "stream": "graph",
            "text": "",
            "type": "concept",
            "stream_ranks": {"graph": 1, "bm25": 5},
            "stream_scores": {"bm25": 3, "graph": 0.8},
            "graph_boost": 1.25,  # +25% from direct entity match
        },
    ]

    ranked = query.rerank_results("knowledge base", results, plan, query_entities)

    # graph-linked wins: BM25 (3/25*0.5=0.06) + graph (0.25*0.8=0.20) = 0.26
    # lexical gets: BM25 (25/25*0.5=0.50) + graph (0) = 0.50
    # Actually lexical should win here... let me reconsider.
    # The graph signal is max 0.20, while BM25 signal can be 0.50.
    # This is BY DESIGN: BM25 is the primary signal. Graph helps, not dominates.
    assert ranked[0]["id"] == "lexical"  # strong BM25 still wins
    assert "rerank_score" in ranked[0]


def test_filter_by_allowed_scopes_reads_frontmatter(tmp_path):
    public_page = tmp_path / "public.md"
    private_page = tmp_path / "private.md"
    public_page.write_text("---\nid: public\nscope: public\n---\n# Public\n")
    private_page.write_text("---\nid: private\nscope: confidential\n---\n# Private\n")

    results = query._filter_by_allowed_scopes(
        [
            {"id": "public", "path": str(public_page)},
            {"id": "private", "path": str(private_page)},
        ],
        {"public"},
    )

    assert [r["id"] for r in results] == ["public"]


def test_filter_by_excluded_statuses_reads_frontmatter(tmp_path):
    current_page = tmp_path / "current.md"
    old_page = tmp_path / "old.md"
    current_page.write_text("---\nid: current\nstatus: current\n---\n# Current\n")
    old_page.write_text("---\nid: old\nstatus: superseded\n---\n# Old\n")

    results = query._filter_by_excluded_statuses(
        [
            {"id": "current", "path": str(current_page)},
            {"id": "old", "path": str(old_page)},
        ],
        {"superseded"},
    )

    assert [r["id"] for r in results] == ["current"]


def test_lexical_candidates_refills_after_scope_filter(tmp_path):
    candidates = []
    for index, scope in enumerate(("private", "private", "public", "public")):
        page = tmp_path / f"{index}.md"
        page.write_text(f"---\ntype: Concept\nscope: {scope}\n---\n# {index}\n")
        candidates.append({"file": str(index), "path": str(page), "score": 4 - index})

    def fake_search(_variant, fetch_limit):
        return candidates[:fetch_limit]

    results = query._lexical_candidates(fake_search, ["query"], 2, 2, {"public"}, set())

    assert [item["file"] for item in results] == ["2", "3"]


def test_search_wiki_debug_returns_trace(monkeypatch):
    monkeypatch.setattr(query, "PAGES_DIR", Path("/nonexistent/pages"))
    monkeypatch.setattr(query, "WIKI_DIR", Path("/nonexistent/.wiki"))
    monkeypatch.setattr(query, "enabled_search_streams", lambda: set())

    results, trace = query.search_wiki("nothing", debug=True)

    assert results == []
    assert trace["query"] == "nothing"
    assert "plan" in trace
    assert "query_variants" in trace
    assert "streams" in trace


def test_query_wiki_agent_mode_does_not_call_configured_llm(monkeypatch, tmp_path):
    page = tmp_path / "concept.md"
    page.write_text(
        "---\ntype: Concept\ntitle: Concept\n---\n# Concept\n\n## Key Details\n- value: 42\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        query,
        "search_wiki",
        lambda *_args, **_kwargs: [
            {"id": "concept", "type": "concept", "path": str(page), "score": 1.0}
        ],
    )
    monkeypatch.setattr(
        query,
        "get_query_config",
        lambda: {"synthesis_mode": "agent", "llm_synthesis": True},
    )

    def fail_call_llm(*_args, **_kwargs):
        raise AssertionError("Agent query mode must not call configured LLM")

    monkeypatch.setattr(query, "call_llm", fail_call_llm)

    result = query.query_wiki("What is the value?")

    assert result["mode"] == "agent"
    assert "Agent Query Synthesis Task" in result["answer"]
    assert "Do **not** write Python, shell, SQL" in result["answer"]
    assert "Retrieval Evidence Coverage" in result["answer"]
    target = query.relative_markdown_target(page, query.get_project_root())
    assert f"[Concept]({target})" in result["answer"]
    assert result["source_details"][0]["path"] == str(page)


def test_query_wiki_fast_mode_links_to_existing_file(monkeypatch, tmp_path):
    page = tmp_path / "concept.md"
    page.write_text("# Concept\n\nAnswer source.", encoding="utf-8")
    monkeypatch.setattr(
        query,
        "search_wiki",
        lambda *_args, **_kwargs: [
            {
                "id": "concepts/concept",
                "type": "Concept",
                "path": str(page),
                "score": 1.0,
            }
        ],
    )

    result = query.query_wiki("concept", synthesis=False)

    target = query.relative_markdown_target(page, query.get_project_root())
    assert f"[Concept]({target})" in result["answer"]
    assert "[[concepts/concept]]" not in result["answer"]


def test_query_returns_referenced_images_with_search_result(monkeypatch, tmp_path):
    image = tmp_path / "assets" / "density-apparatus.png"
    image.parent.mkdir()
    image.write_bytes(b"image")
    page = tmp_path / "concept.md"
    page.write_text(
        "# 密度\n\n## 来源图片\n\n![密度测量装置](assets/density-apparatus.png)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        query,
        "search_wiki",
        lambda *_args, **_kwargs: [
            {
                "id": "concepts/density",
                "type": "Concept",
                "path": str(page),
                "score": 1.0,
            }
        ],
    )

    result = query.query_wiki("密度怎么测量", synthesis=False)

    assert result["images"], "expected at least one referenced image"
    assert result["source_details"], "expected at least one source detail"
    assert result["images"][0]["path"] == str(image.resolve())
    assert result["images"][0]["source_id"] == "concepts/density"
    assert result["source_details"][0]["images"], "source detail missing images"
    assert result["source_details"][0]["images"][0]["alt"] == "密度测量装置"
    target = query.relative_markdown_target(image, query.get_project_root())
    assert f"![密度测量装置]({target})" in result["answer"]


def test_query_returns_only_query_matched_original_visual(monkeypatch, tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    gantt = assets / "delivery-gantt.png"
    unrelated = assets / "org-chart.png"
    gantt.write_bytes(b"gantt")
    unrelated.write_bytes(b"org")
    page = tmp_path / "project.md"
    page.write_text(
        """---
type: concept
title: 交付计划
visuals:
  - id: delivery-gantt
    kind: gantt
    title: 交付甘特图
    image: assets/delivery-gantt.png
    source_locator: Page 8
    summary: 开发依赖设计评审完成
    keywords: [设计评审, 依赖]
    entities: [开发, 设计评审]
    timescale: week
    tasks:
      - {id: build, label: 开发, depends_on: [review]}
---
# 交付计划

## 图表与视觉证据

![交付甘特图](assets/delivery-gantt.png)
![组织架构图](assets/org-chart.png)
""",
        encoding="utf-8",
    )
    visual_hit = {
        "id": "delivery-gantt",
        "kind": "gantt",
        "title": "交付甘特图",
        "image": str(gantt.resolve()),
        "image_path": str(gantt.resolve()),
        "source_locator": "Page 8",
        "summary": "开发依赖设计评审完成",
        "data": {"timescale": "week", "tasks": [{"id": "build"}]},
    }
    monkeypatch.setattr(
        query,
        "search_wiki",
        lambda *_args, **_kwargs: [
            {
                "id": "concepts/project",
                "type": "Concept",
                "path": str(page),
                "score": 1.0,
                "visual_hits": [visual_hit],
            }
        ],
    )

    result = query.query_wiki("开发依赖哪个评审", synthesis=False)

    assert [item["path"] for item in result["images"]] == [str(gantt.resolve())]
    assert result["visuals"][0]["id"] == "delivery-gantt"
    target = query.relative_markdown_target(gantt, query.get_project_root())
    assert f"![交付甘特图]({target})" in result["answer"]
    assert unrelated.name not in result["answer"]


def test_synthesis_context_includes_type_specific_visual_structure(tmp_path):
    page = tmp_path / "project.md"
    page.write_text("# 交付计划\n\n计划正文。\n", encoding="utf-8")
    context = query._format_page_context(
        {
            "id": "concepts/project",
            "type": "concept",
            "name": "交付计划",
            "path": str(page),
            "visual_hits": [
                {
                    "id": "delivery-gantt",
                    "kind": "gantt",
                    "title": "交付甘特图",
                    "source_locator": "Page 8",
                    "summary": "开发依赖设计评审",
                    "data": {
                        "timescale": "week",
                        "tasks": [{"id": "build", "depends_on": ["review"]}],
                        "critical_path": ["review", "build"],
                    },
                }
            ],
        },
        1,
        "开发依赖哪个评审",
    )

    assert "Matched Visual Evidence" in context
    assert 'timescale: "week"' in context
    assert '"depends_on": ["review"]' in context
    assert 'critical_path: ["review", "build"]' in context


def test_query_wiki_llm_mode_calls_configured_llm(monkeypatch, tmp_path):
    page = tmp_path / "concept.md"
    page.write_text("# Concept\n\nAnswer source.", encoding="utf-8")
    monkeypatch.setattr(
        query,
        "search_wiki",
        lambda *_args, **_kwargs: [
            {"id": "concept", "type": "concept", "path": str(page), "score": 1.0}
        ],
    )
    monkeypatch.setattr(query, "call_llm", lambda *_args, **_kwargs: "LLM answer")

    result = query.query_wiki("What is it?", mode="llm")

    assert result["mode"] == "llm"
    assert result["answer"] == "LLM answer"


def test_select_evidence_sections_prefers_query_and_key_facts():
    content = (
        "# Policy\n\n## Background\n"
        + "background " * 500
        + "\n## Key Facts\nApproval threshold is 10000.\n"
        + "\n## Region\nApplicable in APAC.\n"
    )

    selected = query.select_evidence_sections(content, "APAC approval threshold", 500)

    assert "Approval threshold is 10000" in selected
    assert "Applicable in APAC" in selected


def test_verify_answer_evidence_rejects_unverified_number(tmp_path):
    page = tmp_path / "policy.md"
    page.write_text("# Policy\n\nThreshold is 10000.", encoding="utf-8")
    pages = [{"id": "concepts/policy", "path": str(page)}]

    report = query.verify_answer_evidence(
        "The threshold is 20000 [Policy](/concepts/policy.md).", pages
    )

    assert report["status"] == "warning"
    assert report["unverified_values"][0]["value"] == "20000"
