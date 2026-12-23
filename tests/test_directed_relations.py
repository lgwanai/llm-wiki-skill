"""Grounded predicate extraction and source-citable directed composition."""

from pathlib import Path

import pytest

from scripts.directed_extract import extract
from scripts.directed_follow import Lead, _literal_follow, follow_in_index
from scripts.directed_index import current, key, rebuild, refresh_enabled
from scripts.directed_mentions import aliases, mentions
from scripts.directed_query import search
from scripts.event_index import current_index
from scripts.event_index import rebuild as rebuild_events
from scripts.proof_neighborhood import compile_neighborhood, expand
from scripts.raw_evidence import persist_raw_evidence


def test_passive_direction_and_original_condition_are_preserved() -> None:
    model = pytest.importorskip("en_core_web_sm")
    parser = model.load()
    source = "If the board approves, the Amber Theatre is operated by Ana Grey."
    claims = extract(parser(source), 7, "Amber Theatre")
    operated = next(fact for fact in claims if fact.key == "operate")
    assert key(operated.subject.text) == "ana grey"
    assert key(operated.object.text) == "amber theatre"
    assert operated.direction == "passive_agent_to_patient"
    assert any("If the board approves" in span.text for span in operated.conditions)
    for span in (operated.subject, operated.predicate, operated.object, operated.clause):
        assert (" " * 7 + source)[span.start:span.end] == span.text


def test_nominal_relations_keep_the_original_role_and_direction() -> None:
    model = pytest.importorskip("en_core_web_sm")
    parser = model.load()
    source = (
        "Nera Quill, an editor at Copper Guild, introduced this rule. "
        "Copper Guild’s parent is Amber Group."
    )
    claims = extract(parser(source), 0, "Copper Guild")
    expected = {
        "editor at": ("Nera Quill", "editor", "Copper Guild"),
        "parent": ("Copper Guild", "parent", "Amber Group"),
    }
    for predicate, values in expected.items():
        claim = next(fact for fact in claims if fact.key == predicate)
        pieces = (claim.subject, claim.predicate, claim.object)
        assert tuple(source[span.start:span.end] for span in pieces) == values


def test_original_alias_routes_to_a_distant_document(tmp_path: Path) -> None:
    pytest.importorskip("en_core_web_sm")
    wiki = tmp_path / ".wiki"
    originals = {
        "catalog.md": (
            "# Argent Index\n\nNora Quill donated the map to Copper Vale Laboratory (CVL)."
        ),
        "log.md": "# Storage schedule\n\nCVL keeps archival maps in Bay Twelve.",
        "other.md": "# Old maintenance ledger\n\nThe mobile racks are inspected on Fridays.",
    }
    for identifier, (filename, original) in zip("abc", originals.items(), strict=True):
        persist_raw_evidence(original, filename, wiki, source_id=identifier * 24)
    report = rebuild(wiki, ("en",))
    assert report["explicit_aliases"] >= 1
    assert report["mentions"] > 0
    with current(wiki) as db:
        assert db is not None
        catalog = db.execute(
            "SELECT id,locator FROM source WHERE source_name='catalog.md'",
        ).fetchone()
        witnesses = db.execute("SELECT * FROM attributed_alias WHERE key='cvl'").fetchall()
        assert {row["canonical"] for row in witnesses} == {"copper vale laboratory"}
        assert all(originals["catalog.md"][row["start"]:row["end"]] == row["excerpt"]
                   for row in witnesses)
        hits = follow_in_index(db, "Where does the group Nora Quill donated a map to keep it?",
                               [catalog["locator"]], 8)
        match = next(hit for hit in hits if hit["source_name"] == "log.md")
        assert match["source_bridge"]["alias_source"] == catalog["id"]
        assert match["source_bridge"]["name"] == "cvl"
        start, stop = match["source_bridge"]["destination_span"]
        assert "CVL" in originals["log.md"][start:stop]

    persist_raw_evidence(
        "# Cerulean Venture League\n\nCerulean Venture League (CVL) opened last June.",
        "other.md", wiki, source_id="c" * 24,
    )
    assert refresh_enabled(wiki)["reused_locators"] == 2
    with current(wiki) as db:
        assert db is not None
        # An ambiguous acronym is not expanded as an entity identity.
        hits = follow_in_index(db, "Where does the group store maps?", [catalog["locator"]], 8)
        assert all(hit["source_bridge"]["alias_source"] is None for hit in hits)


def test_chinese_alias_keeps_both_names_and_original_offsets() -> None:
    parser = pytest.importorskip("zh_core_web_sm").load()
    source = "青砂材料研究所，又称青砂中心，位于蓝湾。"
    names = mentions(parser(source), 5)
    pairs = list(aliases(source, 5, names))
    canonical, alternate = next((left, right) for left, right in pairs if right.text == "青砂中心")
    assert canonical.text == "青砂材料研究所"
    for item in (canonical, alternate):
        assert source[item.start - 5:item.end - 5] == item.text


def test_directed_join_retrieves_a_second_original_source(tmp_path: Path) -> None:
    pytest.importorskip("en_core_web_sm")
    wiki = tmp_path / ".wiki"
    persist_raw_evidence(
        "# Rana Miro\n\nRana Miro worked for Copper Guild.",
        "roster.md", wiki, source_id="a" * 24,
    )
    persist_raw_evidence(
        "# Copper Guild\n\nCopper Guild was based in Juniper Town.",
        "office.md", wiki, source_id="b" * 24,
    )
    assert rebuild(wiki, ("en",))["locators"] == 2
    trace = {}
    hits = search(wiki, ["Where is the organization Rana Miro worked for based?"], [], trace=trace)
    assert trace["directed"]
    assert {row["source_name"] for row in hits} == {"roster.md", "office.md"}
    assert any(row.get("relation_path") for row in hits)
    original = [row for row in hits if row["source_name"] == "roster.md"]
    closed = search(
        wiki, ["Where is the organization Rana Miro worked for based?"],
        original, closed=True,
    )
    assert {row["source_name"] for row in closed} == {"roster.md", "office.md"}
    assert all(len(row.get("relation_path", [])) >= 2 for row in closed)
    persist_raw_evidence(
        "# Copper Guild\n\nCopper Guild was based in West Birch.",
        "office.md", wiki, source_id="b" * 24,
    )
    with current(wiki) as db:
        assert db is None
    refreshed = refresh_enabled(wiki)
    assert refreshed is not None
    assert refreshed["reused_locators"] == 1
    with current(wiki) as db:
        assert db is not None
        objects = {row[0] for row in db.execute("SELECT object_key FROM relation")}
        assert "west birch" in objects
        assert "juniper town" not in objects
        predicates = db.execute("SELECT predicate FROM edge_terms").fetchall()
        assert {"worked", "based"} <= {word for row in predicates for word in row[0].split()}


def test_literal_follow_requires_the_name_in_the_original_clause(tmp_path: Path) -> None:
    pytest.importorskip("en_core_web_sm")
    wiki = tmp_path / ".wiki"
    original = "Only during a trial, the Orchid Meter Kit is calibrated every Friday."
    persist_raw_evidence(
        f"# Trial record\n\n{original}", "calibration.md", wiki, source_id="a" * 24,
    )
    persist_raw_evidence(
        "# Orchid Meter Kit\n\nA different kit is calibrated on Tuesday.",
        "other.md", wiki, source_id="b" * 24,
    )
    rebuild(wiki, ("en",))
    rebuild_events(wiki)
    with current(wiki) as db, current_index(wiki) as events:
        assert db is not None and events is not None
        lead = Lead(10, "orchid meter kit", 0, 16, 1.0)
        hits = _literal_follow(db, events, [lead], "When is the kit calibrated?", [], set(), 4)
        assert [item["source_name"] for item in hits] == ["calibration.md"]
        assert hits[0]["source_bridge"]["matched_role"] == "clause"
        start, end = hits[0]["source_bridge"]["destination_span"]
        assert f"# Trial record\n\n{original}"[start:end] == original


def test_neighborhood_preserves_both_witnesses_and_ignores_a_stale_revision(tmp_path: Path) -> None:
    pytest.importorskip("en_core_web_sm")
    wiki = tmp_path / ".wiki"
    originals = {
        "transfers.md": "# Norah Dale\n\nNorah Dale entrusted the key to Silver Brook Guild.",
        "office.md": "# Silver Brook Guild\n\nSilver Brook Guild reports to Amber Coast Trust.",
        "register.md": (
            "# Amber Coast Trust\n\nAmber Coast Trust keeps the registry at Oak Harbour."
        ),
    }
    for identifier, (filename, original) in zip("abc", originals.items(), strict=True):
        persist_raw_evidence(original, filename, wiki, source_id=identifier * 24)
    rebuild(wiki, ("en",))
    with current(wiki) as db:
        assert db is not None
        seed = db.execute(
            "SELECT locator FROM source WHERE source_name='transfers.md'",
        ).fetchone()[0]
    question = (
        "Where does the organization overseeing the group entrusted by Norah Dale "
        "keep its registry?"
    )
    hits = expand(wiki, question, [{"locator": seed}], 4)
    endpoint = next(hit for hit in hits if hit["source_name"] == "register.md")
    route = endpoint["neighborhood_path"]
    assert len(route) == 2
    assert route[0]["from"] == seed and route[0]["to"] == route[1]["from"]
    assert route[1]["to"] == endpoint["locator"]
    assert [hop["name"] for hop in route] == ["silver brook guild", "amber coast trust"]
    assert compile_neighborhood(wiki)
    assert expand(wiki, question, [{"locator": seed}], 4) == hits
    assert not expand(wiki, question, [{"locator": seed}], 4, exclude={
        hit["locator"] for hit in hits
    })
    persist_raw_evidence(
        "# Amber Coast Trust\n\nThe registry moved.", "register.md", wiki, source_id="c" * 24,
    )
    assert not compile_neighborhood(wiki)
    assert expand(wiki, question, [{"locator": seed}], 4) == []
