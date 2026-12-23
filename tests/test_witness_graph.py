"""Synthetic source-only graph tests. The evaluator supplies no graph inputs."""

from pathlib import Path

import pytest

from scripts import directed_index, event_index, event_query, event_routes, witness_graph
from scripts.raw_evidence import persist_raw_evidence


def _library(wiki: Path) -> None:
    pytest.importorskip("en_core_web_sm")
    docs = [
        ("Festival Ledger", "Festival curator: Maple Trust."),
        ("Maple Trust", "Maple Trust reserved the theatre. It commissioned Cedar Workshop."),
        ("Cedar Workshop", "Cedar Workshop hired Rafael Vega."),
        ("Rafael Vega", "Rafael Vega was an engineer. He studied astronomy in Lisbon."),
        ("Other", "Maple Trust did not hire Hector Barker."),
        ("Hector Barker", "Hector Barker studied astronomy in Oslo."),
    ]
    for n, (title, text) in enumerate(docs, 1):
        persist_raw_evidence(f"# {title}\n\n{text}", f"record{n}.md", wiki, source_id=f"{n:024x}")
    directed_index.rebuild(wiki, ("en",))
    assert event_index.rebuild(wiki)["witness_arcs"] > 0


def test_named_hops_retain_source_spans_and_scoped_antecedent(tmp_path: Path) -> None:
    _library(tmp_path)
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        seed = dict(
            db.execute(
                f"SELECT {event_query._ROW} FROM events JOIN locators "
                "ON locators.id=events.locator_id WHERE title='Festival Ledger'"
            ).fetchone()
        )

        def walk(budget: int) -> tuple[list[witness_graph.Trail], int]:
            return witness_graph.walk(
                db,
                event_query._ROW,
                [seed],
                "festival study astronomy",
                {"festival", "commissioned", "hired", "astronomy"},
                set(),
                False,
                10,
                budget,
            )

        paths, cost = walk(48)
        assert cost <= 48
        for path in paths:
            assert all(row["title"] not in {"Other", "Hector Barker"} for row in path.rows)
        chain = next(p for p in paths if p.rows[-1]["title"] == "Rafael Vega")
        assert [r["via"] for r in chain.rows] == ["maple trust", "cedar workshop", "rafael vega"]
        assert chain.rows[-1]["binding"]["antecedent"]
        assert chain.rows[-1]["text"] == "He studied astronomy in Lisbon."
        # If the first intermediate document was also a direct lexical
        # match, it must remain available as a bridge for this same trail.
        seeds = [seed, chain.rows[0]]
        paths, paid = witness_graph.walk(
            db,
            event_query._ROW,
            seeds,
            "festival astronomy",
            {"festival", "commissioned", "hired", "astronomy"},
            set(),
            False,
            10,
            48,
        )
        assert paid <= 48
        assert any(
            p.root == seed["locator_id"]
            and p.visited == chain.visited
            and p.rows[-1]["title"] == "Rafael Vega"
            for p in paths
        )
        for row in chain.rows:
            for role in ("origin", "target"):
                item = row["binding"][role]
                offset, text = db.execute(
                    "SELECT start,text FROM events WHERE id=?", (item["event"],)
                ).fetchone()
                assert text[item["start"] - offset : item["end"] - offset] == item["text"]
        for cap in (0, 1, 2, 3, 5):
            limited, used = walk(cap)
            assert used <= cap and not any(p.rows[-1]["title"] == "Rafael Vega" for p in limited)
        db.execute(
            "CREATE TEMP VIEW locators AS SELECT * FROM main.locators "
            "WHERE title!='Cedar Workshop'"
        )
        assert not any(p.rows[-1]["title"] == "Rafael Vega" for p in walk(48)[0])


def test_graph_charged_to_prior_join_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _library(tmp_path)
    charges = []
    original = event_query._join

    def record(*args: object, budget: int, **kwargs: object) -> list[dict]:
        charges.append(budget)
        return original(*args, budget=budget, **kwargs)

    monkeypatch.setattr(event_query, "_join", record)
    trace = {}
    result = event_query.search(
        tmp_path, ["Who was commissioned by the festival curator?"], [], 5, trace=trace
    )
    assert len(result) <= 5 and charges
    assert trace["witness_debit"] <= 2 * event_routes._DEPTH * event_routes._BEAM
    if len(charges) == 2:
        assert (
            sum(charges) + trace["witness_debit"] + trace["fact_debit"] + trace["compiled_debit"]
            == 2 * event_routes.JOIN_ROWS
        )


def test_ranker_keeps_middle_source_and_unique_phrase(tmp_path: Path) -> None:
    _library(tmp_path)
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        pages = {}
        for row in db.execute(
            f"SELECT {event_query._ROW} FROM events JOIN locators "
            "ON locators.id=events.locator_id ORDER BY events.id"
        ):
            pages.setdefault(row["title"], dict(row, score=1.0))
        seed = pages["Festival Ledger"]
        middle = pages["Maple Trust"]
        other = pages["Other"]
        q = "Which workshop was commissioned by the curator?"
        paths, _ = witness_graph.walk(
            db, event_query._ROW, [seed], q, {"commissioned", "hired"}, set(), False, 3, 48
        )
        candidates = [p for p in paths if p.rows[-1]["title"] == "Cedar Workshop"]
        assert candidates
        ranked = [seed, other, middle]
        result = witness_graph.promote(ranked, candidates, q, 3, {}, db)
        assert [r["title"] for r in result] == ["Festival Ledger", "Maple Trust", "Cedar Workshop"]
        other["text"] = "North tower."
        seed["text"] += " North entrance at tower."
        assert witness_graph.promote(ranked, candidates, q + " North tower", 3, {}, db) == ranked


def test_independent_branch_must_add_an_unanswered_property(tmp_path: Path) -> None:
    _library(tmp_path)
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        pages = {}
        for row in db.execute(
            f"SELECT {event_query._ROW} FROM events JOIN locators "
            "ON locators.id=events.locator_id ORDER BY events.id"
        ):
            pages.setdefault(row["title"], dict(row, score=1.0))
        seed = pages["Festival Ledger"]
        q = "Who commissioned this workshop?"
        paths, _ = witness_graph.walk(
            db, event_query._ROW, [seed], q, {"commissioned"}, set(), False, 6, 48
        )
        first = paths[0]
        second = dict(
            pages["Other"],
            matched=first.rows[-1]["matched"],
            gain=1.0,
            via=first.rows[0]["via"],
            binding={},
        )
        duplicate = witness_graph.Trail(
            first.root,
            (second,),
            first.missing,
            first.value,
            frozenset({first.root, second["locator_id"]}),
            None,
        )
        out = witness_graph.promote([seed], [first, duplicate], q, 6, {}, db)
        assert len(out) == 2 and out[1]["locator_id"] == first.rows[0]["locator_id"]


def test_alias_requires_local_declaration_and_matching_scope(tmp_path: Path) -> None:
    pytest.importorskip("en_core_web_sm")
    docs = [
        ("Register", "The NLC approved the project only in 2020."),
        ("Northern Lantern Council", "Northern Lantern Council (NLC) granted scholarships."),
    ]
    for n, (title, text) in enumerate(docs, 1):
        persist_raw_evidence(
            f"# {title}\n\n{text}", f"entry{n}.md", tmp_path, source_id=f"{n:024x}"
        )
    directed_index.rebuild(tmp_path, ("en",))
    event_index.rebuild(tmp_path)
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        seed = dict(
            db.execute(
                f"SELECT {event_query._ROW} FROM events JOIN locators "
                "ON locators.id=events.locator_id WHERE title='Register'"
            ).fetchone()
        )

        def solve(year: int) -> list[witness_graph.Trail]:
            return witness_graph.walk(
                db,
                event_query._ROW,
                [seed],
                f"Scholarships in {year}",
                {"scholarships"},
                set(),
                False,
                3,
                48,
            )[0]

        paths = solve(2020)
        assert paths and "NLC" in paths[0].rows[0]["binding"]["target"]["alias"]
        assert not solve(2021)
    persist_raw_evidence(
        "# National Lighting Club\n\nNational Lighting Club (NLC) granted funding.",
        "club.md",
        tmp_path,
        source_id=f"{3:024x}",
    )
    directed_index.rebuild(tmp_path, ("en",))
    event_index.rebuild(tmp_path)
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        assert not db.execute("SELECT 1 FROM witness_arc WHERE via='nlc'").fetchone()
