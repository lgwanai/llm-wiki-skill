"""Question variables must bind to exact, current original evidence."""

from pathlib import Path

import pytest

from scripts.directed_index import current
from scripts.directed_index import rebuild as rebuild_relations
from scripts.event_index import current_index
from scripts.event_index import rebuild as rebuild_events
from scripts.proof_lookup import Binding, Proof, ProofLookup, anchored_sources
from scripts.proof_planner import Slot, decode_plan
from scripts.proof_program import close_from_value, compose
from scripts.raw_evidence import persist_raw_evidence


def test_plan_preserves_explicit_bindings() -> None:
    question = "谁批准琥珀库房的所属档案馆交接？"
    expected = "琥珀库房 | 琥珀库房所属档案馆是什么？ | $1\n$1 | 谁批准$1的交接？ | answer"
    plan = decode_plan(question, expected)
    assert len(plan) == 2
    assert plan[-1].bind({"$1": "青砂档案馆"}) == "谁批准青砂档案馆的交接？"
    assert not decode_plan(question, expected.replace("$1的", "该档案馆的"))
    assert not decode_plan(question, expected.replace("琥珀库房", "青砂库房"))
    assert not decode_plan(question, expected.replace("是什么？", "与$2有什么关系？"))


def test_missing_next_slot_preserves_its_source_branch() -> None:
    class Lookup(ProofLookup):
        def __init__(self) -> None:
            pass

        def find(
            self, subject: str, question: str, limit: int = 12, *, exact_roles: bool = False,
        ) -> list[Proof]:
            if subject == "Alder Loom":
                return [
                    Proof({"locator": "operations"}, "Cedar Trust", (0, 11), 1.1,
                          (Binding("Cedar Trust", (0, 11), True),), False),
                    Proof({"locator": "registry"}, "Mist Guild", (0, 10), 1.2,
                          (Binding("Mist Guild", (0, 10), True),), False),
                ]
            if subject == "Cedar Trust":
                return [Proof({"locator": "address"}, "Plum Reach", (0, 10), 1.0, (), False)]
            return []

    plan = [Slot("Alder Loom", "Who operates Alder Loom?", "$1"),
            Slot("$1", "Where is $1 headquartered?", "answer")]
    full, partial = compose(Lookup(), plan)
    assert full.steps[-1].proof.source["locator"] == "address"
    assert len(partial.steps) == 1 and partial.bindings() == {"$1": "Mist Guild"}


def test_program_rereads_a_condition_and_binds_an_original_name(tmp_path: Path) -> None:
    pytest.importorskip("en_core_web_sm")
    wiki = tmp_path / ".wiki"
    inputs = {
        "a": ("transfer.md", "# Alder Loom\n\nAlder Loom is operated by Juniper Works."),
        "b": ("address.md", "# Juniper Works\n\nJuniper Works is headquartered in Plum Reach."),
        "c": ("proposal.md",
              "# Proposal\n\nIf approved, Alder Loom would be operated by Copper Office."),
    }
    for prefix, (filename, original) in inputs.items():
        persist_raw_evidence(original, filename, wiki, source_id=prefix * 24)
    rebuild_relations(wiki, ("en",))
    rebuild_events(wiki)
    question = "Where is the company that operates Alder Loom headquartered?"
    plan = decode_plan(question, (
        "Alder Loom | Which company operates Alder Loom? | $1\n"
        "$1 | Where is $1 headquartered? | answer"
    ))
    with current(wiki) as relations, current_index(wiki) as events:
        assert relations is not None and events is not None
        lookup = ProofLookup(relations, events)
        witnesses = lookup.find("Alder Loom", plan[0].question)
        marked = [proof for proof in witnesses if proof.source["source_name"] == "proposal.md"]
        assert marked and all(proof.constrained and not proof.options for proof in marked)
        paths = compose(lookup, plan)
        complete = next(path for path in paths if len(path.steps) == 2)
        assert complete.steps[0].bound == complete.steps[1].anchor == "Juniper Works"
        sources = {filename: original for filename, original in inputs.values()}
        for step in complete.steps:
            excerpt = step.proof
            first, last = excerpt.span
            assert sources[excerpt.source["source_name"]][first:last] == excerpt.excerpt
        assert "Plum Reach" in complete.steps[-1].proof.excerpt
        reverse = close_from_value(lookup, plan, "Plum Reach")
        assert reverse and reverse[0].steps[0].bound == "Juniper Works"
        assert not close_from_value(lookup, plan, "Copper Office")
        title_hits = lookup._title_bindings(lookup._events(("alder loom",), ["operated"], 12))
        title = next(binding for group in title_hits.values() for binding in group
                     if binding.value == "Juniper Works")
        begin, end = title.span
        assert sources["transfer.md"][begin:end] == title.value
    hits = anchored_sources(wiki, [plan[0].question], limit=1, exclude=set())
    assert [item["source_name"] for item in hits] == ["transfer.md"]
