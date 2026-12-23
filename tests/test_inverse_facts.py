"""Exercise open slots, reverse bindings and signed delivery without evaluation samples."""

import io
import json
import sqlite3
from pathlib import Path

import pytest

from scripts import directed_index, event_index, event_query, inverse_facts
from scripts.raw_evidence import persist_raw_evidence
from scripts.wiki_dialogue import WikiDialogue

QUESTION = "Where did the founder of the employer of the designer of the amber turbine study?"
TERMS = {"designer", "employer", "founder", "study", "amber", "turbine"}


def _build(wiki: Path) -> None:
    pytest.importorskip("en_core_web_sm")
    docs = [
        "Rafael Vega designed the amber turbine.",
        "Blue Cedar employed Rafael Vega.",
        "Lena Brooks founded Blue Cedar.",
        "Lena Brooks studied at Redwood University.",
        "North Creek does not employ Rafael Vega.",
        "Blue Cedar employed Mario Gomez only in 2020.",
    ]
    for i, doc in enumerate(docs):
        persist_raw_evidence(
            f"# Volume {i}\n\n{doc}", f"record{i}.md", wiki, source_id=f"{i + 1:024x}"
        )
    directed_index.rebuild(wiki, ("en",))
    assert event_index.rebuild(wiki)["fact_posting"] > 0


def test_unknown_values_are_bound_by_prior_literal_arguments(tmp_path: Path) -> None:
    _build(tmp_path)
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        solutions, used = inverse_facts.solve(
            db, event_query._ROW, QUESTION, set(), TERMS, set(), False, 10, 32
        )
        best = solutions[0]
        assert not best.missing
        assert 4 <= used <= 32
        assert [row["bound_role"] for row in best.rows] == ["object", "object", "object", "subject"]
        assert [row["result"] for row in best.rows] == [
            "rafael vega",
            "blue cedar",
            "lena brooks",
            "redwood university",
        ]
        for row in best.rows:
            for key in ("subject", "predicate", "object"):
                span = json.loads(row["span"])[key]
                a, b = span["start"] - row["start"], span["end"] - row["start"]
                assert row["text"][a:b] == span["text"] == row[key]
        for limit in (1, 2, 3):
            subset, debit = inverse_facts.solve(
                db, event_query._ROW, QUESTION, set(), TERMS, set(), False, 10, limit
            )
            assert debit <= limit and all(len(r.rows) <= limit for r in subset)
        assert not db.execute("SELECT 1 FROM bound_fact WHERE subject='North Creek'").fetchone()
        db.execute(
            "CREATE TEMP VIEW locators AS SELECT * FROM main.locators WHERE title!='Volume 1'"
        )
        assert not inverse_facts.solve(
            db, event_query._ROW, QUESTION, set(), TERMS, set(), False, 10, 32
        )[0]
    trace = {}
    event_query.search(tmp_path, [QUESTION], [], 10, trace=trace)
    assert len(trace["inverse_ids"]) == 4 and 4 <= trace["fact_debit"] <= 32
    with sqlite3.connect(event_index.index_path(tmp_path)) as db:
        db.execute("DROP TABLE fact_posting")
    assert event_query.search(tmp_path, [QUESTION], [], 10)


def test_agent_stream_sends_original_question_and_skips_local_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = WikiDialogue(io.StringIO())
    client.project = tmp_path
    client.agent_stream = True

    def request(method: str, params: dict) -> dict:
        assert method == "thread/start"
        assert params["serviceTier"] == "default"
        assert (
            params["config"]["shell_environment_policy"]["set"]["LLM_WIKI_CLIENT_KEY"] == client.key
        )
        return {"thread": {"id": "one"}}

    monkeypatch.setattr(client, "_request", request)
    client.thread = client._start_agent()["thread"]["id"]
    calls = []

    def run_turn(question: str, observe: object) -> None:
        calls.append(question)
        client._display("Previous")

    monkeypatch.setattr(client, "_agent_turn", run_turn)
    for question in ["What is the scope?", "And after that?"]:
        client.ask(question)
    assert calls == ["What is the scope?", "And after that?"]


def test_chinese_names_need_no_word_separators() -> None:
    keys = inverse_facts._arguments("谁接管了星湖研究所的项目？", {"星 湖 研 究 所"})
    assert keys[0] == "星湖研究所"
    assert "星湖研究所" in inverse_facts._arguments("谁接管了星湖研究所的项目？", set())


def test_implicit_terminal_is_local_and_cannot_bind_another_name(tmp_path: Path) -> None:
    _build(tmp_path)
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        state = inverse_facts.Solution("rafael vega", (), frozenset({"employ"}), 1)
        found, debit = inverse_facts._complete(db, event_query._ROW, [state], set(), 2)
        assert 1 <= debit <= 2
        assert len(found) == 1
        terminal = found[0]
        assert not terminal.name and not terminal.missing
        assert terminal.rows[0]["bound_role"] == "mention"
        assert "Blue Cedar" in terminal.rows[0]["text"]
        db.execute(
            "CREATE TEMP VIEW locators AS SELECT * FROM main.locators WHERE title!='Volume 1'"
        )
        assert not inverse_facts._complete(db, event_query._ROW, [state], set(), 2)[0]


def test_replacement_preserves_unique_quoted_terms(tmp_path: Path) -> None:
    _build(tmp_path)
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        paths, _ = inverse_facts.solve(
            db, event_query._ROW, QUESTION, set(), TERMS, set(), False, 10, 32
        )
    solved = paths[0]
    head = [{**r, "score": 1.0} for r in solved.rows[:3]]
    last = {"title": "", "text": "polished silver", "locator": "spare", "score": 0.1}
    rows = [*head, last]
    assert inverse_facts.promote(rows, [solved], [], 4, {}, QUESTION + " polished silver") == rows
    replaced = inverse_facts.promote(rows, [solved], [], 4, {}, QUESTION)
    assert [r["locator"] for r in replaced] == [r["locator"] for r in solved.rows]


def test_list_reference_can_seed_a_later_fact(tmp_path: Path) -> None:
    pytest.importorskip("en_core_web_sm")
    for i, (title, body) in enumerate(
        [
            ("Signal Museum", "Curator roster — Rafael Vega."),
            ("Rafael Vega", "Blue Cedar employed Rafael Vega."),
        ]
    ):
        persist_raw_evidence(
            f"# {title}\n\n{body}", f"section{i}.md", tmp_path, source_id=f"{i+1:024x}"
        )
    directed_index.rebuild(tmp_path, ("en",))
    event_index.rebuild(tmp_path)
    with event_index.current_index(tmp_path) as db:
        assert db is not None
        seed = dict(
            db.execute(
                f"SELECT {event_query._ROW} FROM events JOIN locators "
                "ON locators.id=events.locator_id "
                "WHERE events.text LIKE '%roster%'"
            ).fetchone()
        )
        paths, used = inverse_facts.solve(
            db,
            event_query._ROW,
            "Who employed the curator?",
            set(),
            {"curator", "employed"},
            set(),
            False,
            10,
            2,
            seeds=[seed],
        )
        assert paths and used <= 2
        start, end = paths[0].rows
        assert start["direction"] == "mention" and start["predicate"] == ""
        assert start["result"] == end["bound_value"] == "rafael vega"
        assert end["result"] == "blue cedar"
        assert json.loads(start["span"])["mention"]["text"] == "Rafael Vega"
        question = "Who employed the curator?"
        ranked = [{**seed, "score": 1.0}]
        extended = inverse_facts.promote(ranked, paths, [], 2, {}, question)
        assert extended[-1]["locator"] == end["locator"]
        full = [*ranked, {"title": "", "text": "", "locator": "original", "score": 0.1}]
        assert inverse_facts.promote(full, paths, [], 2, {}, question) == full


def test_two_independent_unknowns_meet_only_with_compatible_scopes() -> None:
    def arm(root: str, doc: int, missing: str, year: str) -> inverse_facts.Solution:
        rows = tuple({"locator_id": i, "bound_value": root, "pred_hits": 1} for i in [doc, doc + 1])
        return inverse_facts.Solution("blue cedar", rows, frozenset({missing}), 2, year)

    a = arm("delta", 1, "own", "2020")
    b = arm("sigma", 3, "employ", "2020")
    both = inverse_facts._meet(a, b, 4)
    assert both is not None and not both.missing
    assert [r["arm"] for r in both.rows] == [0, 0, 1, 1]
    assert inverse_facts._meet(a, b, 3) is None
    assert inverse_facts._meet(a, arm("sigma", 3, "employ", "2021"), 4) is None
    assert inverse_facts._meet(a, arm("sigma", 2, "employ", "2020"), 4) is None
