"""Original-source integrity and query scopes for lightweight Wiki cards."""

import hashlib
import json
from pathlib import Path

import pytest

from scripts.event_index import _published_records
from scripts.event_index import rebuild as rebuild_events
from scripts.raw_evidence import evidence_revisions, persist_raw_evidence
from scripts.retrieval_index import catalog_revision, ranked_source_locators
from scripts.retrieval_index import rebuild as rebuild_candidates
from scripts.taxonomy_retrieval import prepare, rebuild
from scripts.wiki_taxonomy import VERSION


def _card(record: dict, category: str, entities: list[str], *, related: bool = False) -> dict:
    reference = {
        "locator": record["id"], "start": 0, "end": len(record["text"]), "text": record["text"],
        "digest": hashlib.sha256(record["text"].encode()).hexdigest(),
    }
    return {
        "bundle": record["bundle"], "categories": [category], "name": record["source_name"],
        "titles": [record["title"]], "summary": record["text"], "references": [reference],
        "entities": entities, "relationships": [{
            "left": entities[0], "predicate": "维护方", "right": entities[1], "evidence": reference,
        }] if related else [],
    }


def test_class_then_relation_scope_and_source_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wiki = tmp_path / ".wiki"
    monkeypatch.delenv("LLM_WIKI_TAXONOMY", raising=False)
    persist_raw_evidence(
        "# 青杉站交接\n\n青杉站的交接流程由海湾处维护。", "cedar.md", wiki, source_id="a" * 24,
    )
    persist_raw_evidence(
        "# 海湾处\n\n海湾处于1982年开始运行。", "harbor.md", wiki, source_id="b" * 24,
    )
    records = {row["source_name"]: row for row in _published_records(wiki)}
    cedar = records["cedar.md"]["bundle"]
    harbor = records["harbor.md"]["bundle"]
    cards = tmp_path / "cards.json"
    data = {
        "catalog": catalog_revision(wiki), "taxonomy_version": VERSION, "wiki": str(wiki),
        "cards": [
            _card(records["cedar.md"], "dflow", ["青杉站", "海湾处"], related=True),
            _card(records["harbor.md"], "gpeople", ["海湾处"]),
        ],
    }
    cards.write_text(json.dumps(data), encoding="utf-8")
    assert rebuild(wiki, cards)["relationships"] == 1
    rebuild_candidates(wiki, {}, evidence_revisions(wiki))
    rebuild_events(wiki)
    variants = ["青杉站交接流程由谁维护？维护方哪一年开始运行？"]
    scope = prepare(wiki, variants)
    assert scope and scope.primary_bundles == (cedar,) and not scope.expanded
    assert {hit["bundle"] for hit in scope.search(12)} == {cedar}
    assert not scope.expanded
    lexical = ranked_source_locators(wiki, variants, 12, bundles=(cedar,))
    assert {hit["bundle"] for hit in lexical} == {cedar}
    assert set(scope.bundles(expand=True)) == {cedar, harbor}
    assert scope.linked_bundles == 1
    assert all(hit["bundle"] in {cedar, harbor} for hit in scope.search(12, expand=True))
    with monkeypatch.context() as environment:
        environment.setenv("LLM_WIKI_TAXONOMY", "0")
        assert prepare(wiki, variants) is None

    data["cards"][0]["references"][0]["text"] += "篡改"
    cards.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="no longer matches"):
        rebuild(wiki, cards)
    assert prepare(wiki, variants)
    persist_raw_evidence("# 海湾处\n\n新版本。", "harbor.md", wiki, source_id="b" * 24)
    assert prepare(wiki, variants) is None
