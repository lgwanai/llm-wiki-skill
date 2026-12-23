"""Independent structural invariants for parsing, publication, and discovery."""

from pathlib import Path
from typing import Any

from scripts.document_evidence import parse_blocks
from scripts.native_document import pdf_text_with_boundaries
from scripts.query_multihop import run_multi_hop
from scripts.raw_evidence import evidence_revisions, persist_raw_evidence, search_indexed_blocks
from scripts.retrieval_index import block_candidates, rebuild


def test_blocks_preserve_source_ranges_sections_and_column_labels() -> None:
    source = (
        "# 维护手册\r\n\r\n## 接口\r\n\r\n"
        "| 名称 | 容量 |\r\n| --- | --- |\r\n| 停泊位 | 8 |\r\n\r\n"
        "```ini\n# inside the fence\nmode=manual\n```\n\n![接线](diagram.png)\n"
    )
    leaves = parse_blocks(source)
    assert [leaf.kind for leaf in leaves] == [
        "heading", "heading", "table_header", "table_row", "code", "figure",
    ]
    assert leaves[3].original(source) == "| 停泊位 | 8 |"
    assert leaves[3].context == "| 名称 | 容量 |"
    assert leaves[3].section == ("维护手册", "接口")
    assert "# inside the fence" in leaves[4].original(source)
    assert all(a.end <= b.start for a, b in zip(leaves, leaves[1:]))


def test_pdf_paragraphs_preserve_native_reading_order() -> None:
    class Page:
        def __init__(self, order: list[str]) -> None:
            self.order = order

        def get_text(self, style: str, **_: Any) -> str | list[tuple]:
            if style == "text":
                return "First paragraph.\nSecond paragraph."
            return [(0, 0, 1, 1, text, index, 0) for index, text in enumerate(self.order)]

    assert pdf_text_with_boundaries(Page(["First paragraph.", "Second paragraph."]), None) == (
        "First paragraph.\n\nSecond paragraph."
    )
    assert pdf_text_with_boundaries(Page(["Second paragraph.", "First paragraph."]), None) == (
        "First paragraph.\nSecond paragraph."
    )


def test_large_paragraph_is_projected_as_contiguous_original_slices() -> None:
    text = "The maintenance window starts at dawn. " * 150
    blocks = parse_blocks(text)
    assert len(blocks) > 1
    assert "".join(block.original(text) for block in blocks) == text
    assert all(len(block.original(text)) <= 1600 for block in blocks)


def test_active_block_index_replaces_old_locator_and_rejects_stale_page(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    before = persist_raw_evidence(
        "# Dock manual\n\nThe gate controller is Azurecog.", "dock.md", wiki,
    )
    rebuild(wiki, {}, evidence_revisions(wiki))
    assert block_candidates(wiki, ["Azurecog"])[0]["kind"] == "paragraph"
    after = persist_raw_evidence(
        "# Dock manual\n\nThe gate controller is Cindercog.", "dock.md", wiki,
    )
    assert before["source_id"] == after["source_id"]
    assert not block_candidates(wiki, ["Azurecog"])
    plan = {"intent": "fact"}
    result = search_indexed_blocks(["Cindercog"], wiki, 3, plan)
    assert len(result) == 1
    assert result[0]["text"] == "The gate controller is Cindercog."
    assert Path(result[0]["path"]).is_relative_to(wiki)
    Path(result[0]["path"]).write_text("Manual edit", encoding="utf-8")
    assert not search_indexed_blocks(["Cindercog"], wiki, 3, plan)


def test_dependency_follows_an_introduced_identity_and_retains_initial_evidence() -> None:
    question = "Which team holds the permit of the operator of North Pump?"
    pages = {
        "pump": "The operator of North Pump is 《Harbor Branch》.",
        "branch": "The operating permit of Harbor Branch is held by Quay Services.",
        "dispatch": "North Pump dispatch records cover inspections and maintenance.",
    }

    def search(text: str, _: int) -> list[dict[str, Any]]:
        order = ["branch"] if "Harbor Branch" in text else ["pump", "dispatch"]
        return [{"id": key, "path": key, "score": 1 / (n + 1)} for n, key in enumerate(order)]

    ranked, trace = run_multi_hop(question, search, pages.__getitem__, limit=4, debug=True)
    assert {page["id"] for page in ranked} == set(pages)
    assert ranked[0]["id"] == "pump"
    assert any("harbor branch" in term for term in trace["attempted_queries"])
