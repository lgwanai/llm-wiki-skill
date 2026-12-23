"""Lossless source-evidence coverage and retrieval tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import unquote

import scripts.raw_evidence as raw_evidence
from scripts.raw_evidence import (
    evidence_publication,
    persist_raw_evidence,
    reindex_raw_evidence,
    repair_evidence_image_links,
    search_raw_evidence,
    verify_evidence_bundle,
)
from scripts.source_versions import active_source, publish_changes


def test_english_rollout_query_returns_chinese_topic_evidence(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "# FDE分级判定\n\nFDE 上线后采集运行数据，移交时写清维护人和接手步骤。",
        "FDE分级判定.md", wiki,
    )
    persist_raw_evidence(
        "# Channels\n\nHow to deliver a deployment after rollout and handle a handoff.",
        "Channels.md", wiki,
    )
    hits = search_raw_evidence(
        "What does FDE deliver after rollout, and how is it handed off?",
        wiki, language_page_paths=(),
    )
    assert hits[0]["source_name"] == "FDE分级判定.md"
    assert "维护人和接手步骤" in hits[0]["text"]


def test_repair_legacy_images_preserves_original_evidence_after_moving_wiki(tmp_path, monkeypatch):
    wiki = tmp_path / "original" / ".wiki"
    assets = wiki / "pages" / "assets"
    assets.mkdir(parents=True)
    (assets / "原 图.png").write_bytes(b"image")
    content = (
        '# 原文标题\n\n![原图][figure]\n\n[figure]: <../assets/原 图.png> "原图说明"\n\n'
        '<img src="page-001/imgs/missing.jpg" alt="Image" />\n\n原文里的证据仍可检索。\n'
    )
    with monkeypatch.context() as legacy:
        legacy.setattr(raw_evidence, "_portable_evidence_images", lambda text, *_: text)
        manifest = persist_raw_evidence(content, "captured.md", wiki)
    bundle = Path(manifest["raw_path"]).parent
    relative_page = (bundle / "pages" / "page-0001.md").relative_to(wiki)

    assert repair_evidence_image_links(wiki) == {
        "pages_repaired": 1, "rebased_images": 1, "missing_images": 1,
    }
    assert repair_evidence_image_links(wiki)["pages_repaired"] == 0
    moved = tmp_path / "moved"
    wiki.rename(moved)
    page = moved / relative_page
    text = page.read_text(encoding="utf-8")
    target = text.split("![原图](", 1)[1].split(" ", 1)[0]
    assert (page.parent / unquote(target)).read_bytes() == b"image"
    assert '"原图说明")' in text
    assert "missing.jpg" not in text
    assert verify_evidence_bundle(page.parent.parent / "manifest.json")["coverage_complete"]
    assert (page.parent.parent / "raw.md").read_text(encoding="utf-8") == content
    assert search_raw_evidence("仍可检索", moved)[0]["citation_title"] == "原文标题"


def test_ingested_evidence_keeps_a_local_copy_of_source_images(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    image = source / "picture.png"
    image.write_bytes(b"image")
    markdown = source / "notes.md"
    markdown.write_text(
        '![](picture.png)\n\n<img alt="原图" src="picture.png">\n', encoding="utf-8"
    )
    wiki = tmp_path / "wiki"
    manifest = raw_evidence.ingest_source_evidence(markdown, wiki)
    image.unlink()
    page = Path(manifest["raw_path"]).parent / "pages" / "page-0001.md"
    text = page.read_text(encoding="utf-8")
    target = text.split("![](", 1)[1].split(")", 1)[0]
    assert (page.parent / target).read_bytes() == b"image"
    assert f'src="{target}"' in text


SOURCE = """## Page 1

# Applicant guide

Contact Ada Lovelace at ada@example.org or +1 212-555-0198.

| Item | Amount |
|---|---:|
| Grant | $12,500 |

[^1]: Applications close on 2026-10-31.

## Page 2

# Submission

Submit at https://example.org/apply. The approval rate is 42%.
"""


def test_persist_raw_evidence_is_lossless_and_complete(tmp_path: Path) -> None:
    manifest = persist_raw_evidence(SOURCE, "guide.md", tmp_path / ".wiki")

    raw_path = Path(manifest["raw_path"])
    records = [
        json.loads(line)
        for line in Path(manifest["records_path"]).read_text(encoding="utf-8").splitlines()
    ]

    assert raw_path.read_text(encoding="utf-8") == SOURCE
    assert manifest["coverage_complete"] is True
    assert manifest["locator_units_expected"] == 2
    assert manifest["locator_units_indexed"] == 2
    assert manifest["tables_indexed"] == 1
    assert manifest["footnotes_indexed"] == 1
    assert manifest["exact_fields_indexed"]["email"] == 1
    assert records[0]["page_number"] == 1
    assert records[1]["exact_fields"]["percentage"] == ["42%"]


def test_article_inventory_covers_a_large_single_file_and_fails_if_a_record_is_missing(
    tmp_path: Path,
) -> None:
    articles = [
        f"第{number}条 " + f"第{number}号示例规定用于验证全文证据。" * 7
        for number in range(1, 1261)
    ]
    source = "# 示例条例\n\n## 第一编 总则\n\n" + "\n".join(articles)
    assert len(source.encode()) >= 320_000
    manifest = persist_raw_evidence(source, "示例条例.md", tmp_path)
    path = Path(manifest["raw_path"]).with_name("manifest.json")
    assert manifest["articles_indexed"] == 1260
    assert verify_evidence_bundle(path)["coverage_complete"]

    hits = search_raw_evidence("示例条例第６２６、六百二十一条原文", tmp_path, limit=2)
    assert [hit["article_number"] for hit in hits] == [626, 621]
    assert [hit["evidence_excerpt"] for hit in hits] == [articles[625], articles[620]]

    records_path = Path(manifest["records_path"])
    records = records_path.read_bytes().splitlines(keepends=True)
    records = b"".join(
        record for record in records if json.loads(record).get("article_number") != 621
    )
    records_path.write_bytes(records)
    manifest["records_sha256"] = hashlib.sha256(records).hexdigest()
    manifest["locator_units_expected"] -= 1
    manifest["locator_units_indexed"] -= 1
    manifest["articles_indexed"] -= 1
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert not verify_evidence_bundle(path)["coverage_complete"]


def test_reindex_retains_publication_and_full_article_across_page_breaks(
    tmp_path: Path, monkeypatch,
) -> None:
    source = (
        "## Page 1\n\n## 第一章 总则\n\n**第六百二十一条** 首段。\n\n"
        "## Page 2\n\n续段，依据第六百二十六条处理。\n\n"
        "## 第二章 其他\n\n### 第六百二十六条\n\n该条正文。\n"
    )
    with monkeypatch.context() as patch:
        patch.setattr(raw_evidence, "EVIDENCE_SCHEMA_VERSION", 1)
        old = persist_raw_evidence(
            source, "中华人民共和国民法典_全文.md", tmp_path,
            visual_notes={1: "Reviewed figure."}, staged=True,
        )
    old_path = Path(old["raw_path"]).with_name("manifest.json")
    publish_changes(
        tmp_path, lambda: evidence_publication(tmp_path, old_path, ["concepts/overview"])
    )
    assert verify_evidence_bundle(old_path)["coverage_complete"]
    persist_raw_evidence("第621条 制度内容。\n第626条 制度细节。", "公司制度.md", tmp_path)

    upgraded = reindex_raw_evidence(old_path, tmp_path)
    new_path = Path(upgraded["raw_path"]).with_name("manifest.json")
    assert verify_evidence_bundle(new_path)["coverage_complete"]
    assert reindex_raw_evidence(new_path, tmp_path)["revision"] == upgraded["revision"]
    assert upgraded["source_version"] == old["source_version"]
    assert upgraded["visual_locators_indexed"] == 1
    assert Path(upgraded["raw_path"]).read_bytes() == Path(old["raw_path"]).read_bytes()
    active = active_source(tmp_path, old["source_id"])
    assert active["outputs"] == ["concepts/overview"]
    assert active["compiled_revision"] == old["revision"]
    hits = search_raw_evidence("民法典第621条和第六百二十六条", tmp_path, limit=2)
    assert all(hit["source_id"] == old["source_id"] for hit in hits)
    assert [hit["article_number"] for hit in hits] == [621, 626]
    assert hits[0]["evidence_excerpt"].split() == [
        "**第六百二十一条**", "首段。", "续段，依据第六百二十六条处理。",
    ]
    assert hits[1]["evidence_excerpt"] == "### 第六百二十六条\n\n该条正文。"


def test_verify_evidence_bundle_detects_tampering(tmp_path: Path) -> None:
    manifest = persist_raw_evidence(SOURCE, "guide.md", tmp_path / ".wiki")
    manifest_path = Path(manifest["raw_path"]).with_name("manifest.json")
    Path(manifest["raw_path"]).write_text("changed", encoding="utf-8")

    result = verify_evidence_bundle(manifest_path)

    assert result["coverage_complete"] is False
    assert result["raw_copy_sha256_matches"] is False


def test_verify_rejects_invalid_evidence_records_with_unchanged_count(tmp_path: Path) -> None:
    manifest = persist_raw_evidence(SOURCE, "guide.md", tmp_path)
    records = Path(manifest["records_path"])
    lines = records.read_text(encoding="utf-8").splitlines()
    records.write_text("\n".join(["invalid record"] * len(lines)) + "\n", encoding="utf-8")

    checked = verify_evidence_bundle(Path(manifest["raw_path"]).with_name("manifest.json"))
    assert checked["raw_copy_sha256_matches"]
    assert not checked["coverage_complete"]


def test_recompile_retains_previous_bundle_for_same_source(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    first = persist_raw_evidence("old policy", "policy.md", wiki)
    second = persist_raw_evidence("new policy", "policy.md", wiki)

    assert Path(first["raw_path"]).read_text(encoding="utf-8") == "old policy"
    assert Path(second["raw_path"]).read_text(encoding="utf-8") == "new policy"
    assert first["source_id"] == second["source_id"]
    assert first["source_version"] != second["source_version"]
    assert search_raw_evidence("policy", wiki)[0]["source_version"] == second["source_version"]
    assert len(list((wiki / "source" / "evidence").glob("*/manifest.json"))) == 2


def test_search_raw_evidence_returns_exact_field_and_locator(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(SOURCE, "guide.md", wiki)

    results = search_raw_evidence(
        "What is Ada Lovelace's email on page 1?",
        wiki,
        plan={"page_numbers": [1], "field_types": ["email"]},
    )

    assert results
    assert results[0]["page_number"] == 1
    assert results[0]["matched_fields"]["email"] == ["ada@example.org"]
    assert "Ada Lovelace" in results[0]["evidence_excerpt"]


def test_search_raw_evidence_preserves_table_values(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(SOURCE, "guide.md", wiki)

    result = search_raw_evidence("What is the Grant amount?", wiki, limit=1)[0]

    assert "$12,500" in result["evidence_excerpt"]
    assert result["tables"] == ["| Item | Amount |\n|---|---:|\n| Grant | $12,500 |"]


def test_search_corrects_high_confidence_query_typos(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "## Page 1\nAdvertising expenses were $714.3 million for Netflix.\n"
        "## Page 2\nOther marketing information.\n",
        "annual-report.md",
        wiki,
    )

    result = search_raw_evidence(
        "What is the advertsing expense of Neflix?",
        wiki,
        limit=1,
    )[0]

    assert result["page_number"] == 1
    assert "$714.3 million" in result["evidence_excerpt"]


def test_search_boosts_semantic_unit_without_treating_it_as_page(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "## Page 7\nUNIT 8: Human Resources\n## Page 8\nUNIT 10: Operations\n",
        "course.md",
        wiki,
    )

    result = search_raw_evidence(
        "What is the topic of UNIT 8?",
        wiki,
        limit=1,
        plan={"structural_terms": ["unit 8"]},
    )[0]

    assert result["page_number"] == 7


def test_search_attaches_adjacent_context_for_continued_evidence(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "## Page 1\nProcedure starts here.\n"
        "## Page 2\nMatching procedure details.\n"
        "## Page 3\nThe final numbered step.\n",
        "manual.md",
        wiki,
    )

    result = search_raw_evidence("matching procedure", wiki, limit=1)[0]

    assert result["page_number"] == 2
    assert {item["page_number"] for item in result["neighbor_evidence"]} == {1, 3}
    assert any("final numbered step" in item["text"] for item in result["neighbor_evidence"])


def test_citation_count_query_returns_first_author_reference(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "## Page 1\nOther Author, Long Ouyang. A 2022 paper. (Cited on page 9)\n"
        "## Page 2\nLong Ouyang, Jane Doe. Main paper, 2022. "
        "(Cited on page 1, 2, 5, 7, 32, 47)\n",
        "paper.md",
        wiki,
    )

    result = search_raw_evidence(
        "For the paper by Long Ouyang published in 2022, how many times was it cited?",
        wiki,
        limit=1,
    )[0]

    assert result["page_number"] == 2
    assert "Long Ouyang, Jane Doe. Main paper, 2022." in result["evidence_excerpt"]
    assert "(Cited on page 1, 2, 5, 7, 32, 47)" in result["evidence_excerpt"]


def test_search_preserves_cross_page_list_and_section_boundary(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "## Page 1\nUNIT 8: People\nSWBAT TO ANSWER THESE LEARNING OUTCOMES:\n"
        "• Question one?\n• Question two?\n"
        "## Page 2\n• Question three?\nUnit 8 Key Assignments:\n",
        "course.md",
        wiki,
    )

    result = search_raw_evidence(
        "How many learning outcomes should be answered in UNIT 8?",
        wiki,
        limit=1,
    )[0]

    assert result["page_number"] == 1
    assert "• Question one?\n• Question two?" in result["evidence_excerpt"]
    (continued,) = result["neighbor_evidence"]
    assert continued["page_number"] == 2
    assert "• Question three?\nUnit 8 Key Assignments:" in continued["text"]


def test_search_preserves_regulation_identifiers_and_authorities(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "## Page 1\nRegulation 9 HSCA Regulations\nRegulation 10 HSCA Regulations\n"
        "## Page 2\nRegulation 10 HSCA Regulations\nRegulation 18 CQC Regulations\n",
        "inspection.md",
        wiki,
    )

    result = search_raw_evidence(
        "How many regulations of the HSCA are breached?",
        wiki,
        limit=1,
    )[0]

    assert result["page_number"] == 1
    excerpt = result["evidence_excerpt"]
    assert "Regulation 9 HSCA Regulations\nRegulation 10 HSCA Regulations" in excerpt
    (continued,) = result["neighbor_evidence"]
    assert continued["page_number"] == 2
    assert "Regulation 10 HSCA Regulations\nRegulation 18 CQC Regulations" in continued["text"]


def test_search_preserves_hours_range_and_yearly_lease_series(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "## Page 1\nMonday to Thursday: 8.30am – 5.00pm\n"
        "## Page 2\nRent expense associated with the operating leases was "
        "$34.7 million, $26.6 million and $27.9 million for the years ended "
        "December 31, 2015, 2014 and 2013, respectively.\n",
        "report.md",
        wiki,
    )

    closing = search_raw_evidence("When is the counter closed on Tuesday?", wiki, limit=1)[0]
    lease = search_raw_evidence(
        "What is operating leases expense in FY 2015 in millions?",
        wiki,
        limit=1,
    )[0]

    available_pages = {page["page_number"]: page["text"] for page in closing["neighbor_evidence"]}
    available_pages[closing["page_number"]] = closing["evidence_excerpt"]
    assert "Monday to Thursday: 8.30am – 5.00pm" in available_pages[1]
    assert lease["page_number"] == 2
    assert (
        "$34.7 million, $26.6 million and $27.9 million for the years ended "
        "December 31, 2015, 2014 and 2013, respectively."
    ) in lease["evidence_excerpt"]


def _retrieved_excerpt(tmp_path: Path, source: str, query: str) -> str:
    wiki = tmp_path / query.split()[0]
    persist_raw_evidence(source, "source.md", wiki)
    result = search_raw_evidence(query, wiki, limit=1)[0]
    return result["evidence_excerpt"]


def test_search_preserves_definition_method_and_qualified_date(tmp_path: Path) -> None:
    definition = _retrieved_excerpt(
        tmp_path,
        "A sentence maps to [NA] and sub-graph knowledge if it can be partially "
        "verified by the knowledge graph G.",
        "When can a sentence map to both [NA] and a list of sub-graph knowledge?",
    )
    method = _retrieved_excerpt(
        tmp_path,
        "PKG introduces an innovative method for integrating knowledge into "
        "white-box models via directive fine-tuning.",
        "Which method integrates knowledge via directive fine-tuning?",
    )
    year = _retrieved_excerpt(
        tmp_path,
        "I have been involved with child nutrition since about 1954, when I became a teacher.",
        "Since what year has Mr. Kildee been involved with child nutrition?",
    )

    assert "if it can be partially verified by the knowledge graph G" in definition
    assert (
        "PKG introduces an innovative method for integrating knowledge into "
        "white-box models via directive fine-tuning"
    ) in method
    assert "since about 1954, when I became a teacher" in year


def test_search_preserves_attribution_definitions_and_dated_amounts(
    tmp_path: Path,
) -> None:
    judge = _retrieved_excerpt(
        tmp_path,
        "E. SCOTT BRADLEY, Judge. This is my decision.",
        "The document represents which judges' opinions?",
    )
    codon = _retrieved_excerpt(
        tmp_path,
        "A point mutation of the codon (TTT) or thymine-thymine-thymine that "
        "defines phenylalanine may change it to another codon.",
        "What does a point mutation of the codon TTT define?",
    )
    gift_card = _retrieved_excerpt(
        tmp_path,
        "As of December 31, 2016 and 2017, our liabilities for unredeemed gift "
        "cards was $2.4 billion and $3.0 billion.",
        "What amount is liabilities for unredeemed gift cards in FY2017 in billion?",
    )

    assert "E. SCOTT BRADLEY, Judge. This is my decision." in judge
    assert "codon (TTT) or thymine-thymine-thymine that defines phenylalanine" in codon
    assert (
        "As of December 31, 2016 and 2017, our liabilities for unredeemed gift "
        "cards was $2.4 billion and $3.0 billion."
    ) in gift_card


def test_search_preserves_interleaved_footnote_marker_and_target(
    tmp_path: Path,
) -> None:
    excerpt = _retrieved_excerpt(
        tmp_path,
        "PIC also never determined if Hanson's qualified immunity defense would "
        "overcome her conflicts of interest. FN54 More discussion. "
        "FN54. Wong v. Allison, 208 F.3d 224, 2000 WL 206572, FN3 (9th Cir.2000).",
        'Which case is related to the statement that "PIC also never determined if '
        "Hanson's qualified immunity defense would overcome her conflicts of interest.\"?",
    )

    assert "overcome her conflicts of interest. FN54" in excerpt
    assert "FN54. Wong v. Allison, 208 F.3d 224" in excerpt


def test_search_preserves_numbered_steps_and_sales_statement(tmp_path: Path) -> None:
    steps = _retrieved_excerpt(
        tmp_path,
        "Customizing the function of the Down button "
        "1 Press the Up button to open Settings. "
        "2 Select an app and customize the function. "
        "After you have finished, return to the home screen.",
        "How many steps are needed to customize the function of the Down Button?",
    )
    channel = _retrieved_excerpt(
        tmp_path,
        "We sell the majority of our products through a software subscription model "
        "where our customers purchase access for a specific period.",
        "What channel is the majority of the products sold through?",
    )

    assert (
        "1 Press the Up button to open Settings. 2 Select an app and customize the function. "
        "After you have finished"
    ) in steps
    assert "the majority of our products through a software subscription model" in channel


def test_search_preserves_dated_balance_and_reporting_unit_amount(tmp_path: Path) -> None:
    excerpt = _retrieved_excerpt(
        tmp_path,
        "The goodwill balance was $1,383 million as of January 28, 2023, of which "
        "$891 million related to the health reporting unit.",
        "What goodwill does the company have for the fiscal year ending January 28, 2023?",
    )

    assert "$1,383 million as of January 28, 2023" in excerpt
    assert "$891 million related to the health reporting unit" in excerpt


def test_ocr_angle_does_not_promote_unrelated_money_page(tmp_path: Path) -> None:
    from scripts.query_understanding import requested_field_types
    from scripts.raw_evidence import extract_exact_fields

    assert extract_exact_fields(r"视图为 $ 360^{\circ} $，市场规模252.7亿元，预算$400。")[
        "money"
    ] == ["252.7亿元", "$400"]
    assert requested_field_types("新一代 AI 的采纳率是多少？") == ["percentage"]
    assert requested_field_types("市场规模是多少亿元？") == ["money"]

    manifest = persist_raw_evidence("## Page 1\n画像为 $ 360^{\\circ} $。", "report.pdf", tmp_path)
    records = Path(manifest["records_path"])
    old_record = json.loads(records.read_text())
    old_record["exact_fields"]["money"] = ["$ 360"]
    records.write_text(json.dumps(old_record) + "\n")
    hit = search_raw_evidence("第1页画像的金额是多少？", tmp_path)[0]
    assert "money" not in hit["matched_fields"]


def test_named_source_leads_and_its_excerpt_keeps_its_own_hours(tmp_path: Path) -> None:
    source_keys = {}
    for title, name, text in (
        ("枯蒲集市器材窗口", "a-market.md", "Monday to Thursday: 9.00am–2.15pm"),
        ("潮桥工坊借具窗口", "z-workshop.md", "Monday to Thursday: 10.00am–7.40pm"),
        ("鹭湾外借台须知", "quay.md", "凭卡预约取件。"),
    ):
        manifest = persist_raw_evidence(f"## Page 1\n### {title}\n{text}\n", name, tmp_path)
        source_keys[name] = manifest["source_key"]

    results = search_raw_evidence("潮桥工坊借具窗口的 Tuesday close 时间？", tmp_path)
    assert results[0]["source_name"] == "z-workshop.md"
    assert source_keys["z-workshop.md"] in results[0]["id"]
    assert "7.40pm" in results[0]["evidence_excerpt"]
    assert "2.15pm" not in results[0]["evidence_excerpt"]

    results = search_raw_evidence("鹭湾外借台 Tuesday close 时间？", tmp_path)
    quay = next(row for row in results if row["source_name"] == "quay.md")
    assert source_keys["quay.md"] in quay["id"]
    assert "凭卡预约取件" in quay["evidence_excerpt"]
    assert "2.15pm" not in quay["evidence_excerpt"]
    assert "7.40pm" not in quay["evidence_excerpt"]


def test_ambiguous_same_name_results_keep_distinct_source_evidence(tmp_path: Path) -> None:
    for source_id, hours in (("a" * 24, "2.15pm"), ("b" * 24, "7.40pm")):
        persist_raw_evidence(
            f"Monday to Thursday: 9.00am–{hours}", "manual.md", tmp_path,
            source_id=source_id,
        )
    results = search_raw_evidence("When does the counter in manual.md close on Tuesday?", tmp_path)
    assert {row["source_id"]: row["evidence_excerpt"].strip() for row in results} == {
        "a" * 24: "Monday to Thursday: 9.00am–2.15pm",
        "b" * 24: "Monday to Thursday: 9.00am–7.40pm",
    }
