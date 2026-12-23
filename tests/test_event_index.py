"""Grounded event-join invariants using independent source records."""

import sqlite3
from pathlib import Path

import pytest

from scripts import event_query
from scripts.event_facts import event_spans, witnessed_aliases
from scripts.event_index import current_index, index_path, rebuild
from scripts.event_query import search
from scripts.passage_bridges import PassageLink, discover
from scripts.raw_evidence import evidence_revisions, persist_raw_evidence, search_indexed_blocks
from scripts.retrieval_index import rebuild as rebuild_candidates


def _put(wiki: Path, identifier: str, name: str, content: str) -> None:
    persist_raw_evidence(content, name, wiki, source_id=identifier * 24)


def test_event_spans_keep_original_sentences_and_table_context() -> None:
    text = (
        "# Shorebird Office\n\n"
        "The office opened in 1993. A field station opened in 2001.\n\n"
        "| Location | Opened |\n| --- | --- |\n| North Island | 2012 |\n"
    )
    spans = list(event_spans(text))
    assert [text[span.start:span.end] for span in spans] == [
        "The office opened in 1993.", "A field station opened in 2001.",
        "| North Island | 2012 |",
    ]
    assert spans[-1].context == "| Location | Opened |"


def test_join_adds_unmentioned_title_and_preserves_source_offsets(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    _put(wiki, "a", "cedar.md",
         "# Cedar Switchyard\n\nThe maintainer of Cedar Switchyard is Harbor Survey Office.")
    _put(wiki, "b", "harbor.md",
         "# Harbor Survey Office\n\nThe office was established in 1982.")
    _put(wiki, "c", "cedar-work.md",
         "# Cedar Station\n\nCedar Station opened in 1959. The station is out of service.")
    _put(wiki, "d", "red-hill.md", "# Red Hill\n\nA communications depot was established in 1973.")
    assert rebuild(wiki)["locators"] == 4
    question = "When did the maintainer of Cedar Switchyard start operating?"
    hits = search(wiki, [question], [], 4)
    assert hits[0]["source_name"] == "cedar.md"
    joined = next(hit for hit in hits if hit["source_name"] == "harbor.md")
    assert joined["event_path"][0]["entity"] == "harbor survey office"
    assert joined["text"] == "The office was established in 1982."
    assert joined["end"] - joined["start"] == len(joined["text"])


def test_event_index_refresh_uses_current_revision(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    _put(wiki, "a", "north-yard.md", "# 北岸工场\n\n北岸工场于2012年开始运行。")
    rebuild(wiki)
    question = "北岸工场哪一年开始运行？"
    before = search(wiki, [question], [], 1)
    assert "2012" in before[0]["text"]
    _put(wiki, "a", "north-yard.md", "# 北岸工场\n\n北岸工场于2015年开始运行。")
    with current_index(wiki) as db:
        assert db is None
    assert not search(wiki, [question], [], 1)
    assert rebuild(wiki)["locators"] == 1
    after = search(wiki, [question], [], 1)
    assert "2015" in after[0]["text"]
    assert before[0]["locator"] != after[0]["locator"]


def test_passage_feedback_preserves_scoped_original_offsets(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    originals = {
        "cedar.md": "# Cedar Plant\n\nThe certificate for Cedar Plant mentions quartz.",
        "harbor.md": "# Harbor Archive\n\nA quartz certificate copy is stored in locker nine.",
        "other.md": "# Event Desk\n\nA quartz certificate was printed in 1992.",
    }
    for identifier, (name, text) in zip("abc", originals.items(), strict=True):
        _put(wiki, identifier, name, text)
    rebuild(wiki, passage_association=True)
    variants = ["Where is the certificate for Cedar Plant stored?"]
    hits = search(wiki, variants, [], 8, associate=True)
    assert hits
    for hit in hits:
        assert hit["text"] == originals[hit["source_name"]][hit["start"]:hit["end"]]
    allowed = (hits[0]["bundle"],)
    scoped = search(wiki, variants, [], 8, associate=True, bundles=allowed)
    assert scoped and {hit["bundle"] for hit in scoped} == set(allowed)
    with sqlite3.connect(index_path(wiki)) as connection:
        connection.execute("PRAGMA user_version=2")
    assert search(wiki, variants, [], 8, associate=True) == search(
        wiki, variants, [], 8, associate=False,
    )


def test_guided_passages_follow_new_evidence_without_question_words(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    _put(wiki, "a", "cedar.md",
         "# Cedar Workbench\n\nThe calibration routine is published under North Lantern.")
    _put(wiki, "b", "lantern.md",
         "# North Lantern\n\nThe registry entry points to Quartz Folio.")
    original = "# Quartz Folio\n\nThe envelope is in locker nine."
    _put(wiki, "c", "folio.md", original)
    rebuild(wiki, passage_association=True)
    trace = {}
    question = "Where is the Cedar Workbench calibration routine kept?"
    hits = search(wiki, [question], [], 10, guided=True, trace=trace)
    baseline = search(wiki, [question], [], 10, associate=False)
    assert hits[:len(baseline)] == baseline
    envelope = next(hit for hit in hits if hit["source_name"] == "folio.md")
    cedar = next(hit for hit in hits if hit["source_name"] == "cedar.md")
    with current_index(wiki) as connection:
        assert connection is not None
        _, rounds = discover(connection, [cedar["locator_id"]], [question])
    assert envelope["locator_id"] not in trace["lexical_ids"]
    assert envelope["locator_id"] in {item.locator for item in rounds[1]}
    assert envelope["text"] == original[envelope["start"]:envelope["end"]]
    assert [edge["entity"] for edge in envelope["event_path"]] == ["north lantern", "quartz folio"]


def test_guided_bridge_does_not_treat_table_header_as_original_witness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wiki = tmp_path / ".wiki"
    _put(wiki, "a", "source.md", "# Cedar Archive\n\nThe Cedar Archive opened in 1993.")
    _put(
        wiki, "b", "target.md",
        "# North Ledger\n\n| Hidden Bridge | Value |\n| --- | --- |\n| ordinary row | 2011 |",
    )
    rebuild(wiki, passage_association=True)
    with current_index(wiki) as db:
        assert db is not None
        locators = {row["source_name"]: row["id"] for row in db.execute(
            "SELECT id, source_name FROM locators",
        )}
        source = locators["source.md"]
        target = locators["target.md"]
        seed_row, _ = next(event_query._event_rows(db, [source]))
        destination, indexed = next(event_query._event_rows(db, [target]))
        assert indexed is not None and "hidden bridge" in indexed[1]
        assert "hidden bridge" not in destination["text"].casefold()

        link = PassageLink(target, source, seed_row["event_id"], "hidden bridge", 0.9, 1)
        monkeypatch.setattr(event_query, "discover", lambda *_: ([target], [[link]]))
        seed = event_query.Hit(seed_row, 1.0)
        ranked = event_query._guided_order(
            db, [seed], {seed_row["locator"]: seed}, ["Cedar archive"], {"cedar"}, set(),
            False, None,
        )
    result = next(hit for hit in ranked if hit.row["locator_id"] == target)
    assert not result.path


def test_source_aliases_require_explicit_attribution() -> None:
    assert witnessed_aliases("Harbor Survey Office", "Harbor Survey Office (HSO) opened.") == {
        ("hso",),
    }
    assert not witnessed_aliases(
        "Harbor Survey Office", "Harbor Survey Office opened. Cedar Quarry, also known as the Pit.",
    )


def test_event_text_is_citable_through_the_source_lookup(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    text = "# Gravel Inlet Office\n\nThe inspection desk opened in 1988."
    _put(wiki, "e", "inlet.md", text)
    rebuild_candidates(wiki, {}, evidence_revisions(wiki))
    rebuild(wiki)
    results = search_indexed_blocks(
        ["When did Gravel Inlet Office open?"], wiki, 4, {"intent": "fact"},
    )
    assert results and results[0]["event_id"]
    hit = results[0]
    span = hit["source_span"]
    assert hit["text"] == text[span["start"]:span["end"]]
