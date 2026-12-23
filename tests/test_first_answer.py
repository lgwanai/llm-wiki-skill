"""Synthetic one-shot tests never create or ingest Wiki content."""

import json
from pathlib import Path

import pytest

from scripts import benchmark_first_answer as qa
from scripts.benchmark_answer_report import paired, stats


def test_offsets_are_verbatim_and_missing_documents_are_not_replaced() -> None:
    body = "  First source.  Second  sentence!\nThird. "
    docs, source = qa.evidence(
        ["missing", "real"] + ["missing"] * 8 + ["late"],
        {"real": ("Drift", body), "late": ("Too late", "outside")},
    )
    assert len(docs) == 1
    assert list(source) == ["2.1", "2.2", "2.3"]
    for c in source.values():
        assert body[c["start"] : c["end"]] == c["text"]


def test_one_document_can_prove_everything_and_extra_bad_citation_fails() -> None:
    corpus = {"a": ("Log", "Aster runs the station.")}
    _, src = qa.evidence(["a"], corpus)
    row = dict(
        answer="Aster", accepted=["Aster"], cite=["1.1"], originals=[dict(id="1.1", **src["1.1"])]
    )
    review = dict(correct=True, sufficient=True, relevant=["1.1"])
    assert qa.assess(row, review, corpus)["first_pass"]
    assert not qa.assess(row, dict(review, sufficient=False), corpus)["first_pass"]
    assert not qa.assess(row, dict(review, relevant=[]), corpus)["first_pass"]
    assert not qa.assess(dict(row, cite=["1.1", "2.1"]), review, corpus)["first_pass"]
    edited = {"a": ("Log", "Atlas runs the station.")}
    m = qa.assess(row, review, edited)
    assert m["correct"] and not m["authentic"] and not m["first_pass"]


def test_first_answer_and_judge_are_separate_and_review_can_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = []

    def predict(prompt: str, data: dict, backend: str) -> tuple[str, str]:
        calls.append((prompt, data))
        if prompt == qa.READER:
            assert set(data) == {"question", "passages"}
            return json.dumps({"answer": "green", "cite": ["1.1"]}), "example"
        assert set(data) == {"question", "answer", "accepted", "citations"}
        assert len(data["citations"]) == 1
        if len(calls) == 2:
            raise ValueError("interrupted grading")
        return json.dumps(dict(correct=True, relevant=["1.1"], sufficient=True)), "example"

    monkeypatch.setattr(qa, "model_call", predict)
    path = tmp_path / "sample.json"
    job = dict(
        ds="test",
        method="unseen",
        id="q",
        accepted=["emerald"],
        question="Color?",
        ranked=["a", "b"],
        unmapped=0,
    )
    docs = {"a": ("Leaves", "Green."), "b": ("Sky", "Blue.")}
    with pytest.raises(ValueError, match="interrupted grading"):
        qa.trial(job, docs, path, "codex")
    first = path.with_suffix(".first").read_bytes()
    row = qa.trial(job, docs, path, "codex")
    assert path.with_suffix(".first").read_bytes() == first
    assert [p for p, _ in calls].count(qa.READER) == 1
    assert row["metrics"]["first_pass"] and not row["metrics"]["exact"]


@pytest.mark.parametrize("answer", ["", "invalid"])
def test_invalid_and_empty_attempts_count_in_denominator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: str
) -> None:
    def predict(prompt: str, data: dict, backend: str) -> tuple[str, str]:
        return answer or json.dumps(dict(answer="", cite=[])), "example"

    monkeypatch.setattr(qa, "model_call", predict)
    row = qa.trial(
        dict(
            id="1",
            ds="test",
            method="wiki",
            question="Color?",
            accepted=["red"],
            ranked=[],
            unmapped=0,
        ),
        {},
        tmp_path / "r.json",
        "codex",
    )
    summary = stats([row])
    assert summary["questions"] == 1 and not summary["first_pass"]
    assert summary["abstentions"] + summary["errors"] == 1
    assert paired([row, dict(row, method="sag2")], "first_pass")["neither"] == 1
    with pytest.raises(ValueError):
        paired([row], "first_pass")


def test_native_review_distinguishes_cherry_picked_excerpt_from_full_answer(tmp_path: Path) -> None:
    from scripts.benchmark_dialogue_review import packet, score

    originals = tmp_path / ".wiki/source/evidence"
    originals.mkdir(parents=True)
    (originals / "guide.md").write_text("A green flag requires a signature.")
    case = {"id": "a", "question": "Flag and condition?", "facts": ["green"]}
    row = dict(
        case,
        answer="Green [guide](./.wiki/source/evidence/guide.md)",
        audit={"citations": ["guide.md"]},
    )
    p = packet(tmp_path, row, case)
    review = dict(
        correct=False, sufficient=True, links=[dict(id=1, supports=True, quote="green flag")]
    )
    result = score(p, review)
    assert result["supported"] == 1 and result["sufficient"] and not result["first_pass"]
    review["correct"] = True
    assert score(p, review)["first_pass"]
    review["links"][0]["quote"] = "A blue flag"
    assert not score(p, review)["first_pass"]
    with pytest.raises(ValueError):
        score(p, dict(review, links=[]))
    (tmp_path / "elsewhere").write_text("Not a published source")
    row["answer"] = "Green [guide](./elsewhere)"
    with pytest.raises(ValueError):
        packet(tmp_path, row, case)


def test_not_retrieving_all_annotated_passages_cannot_veto_a_complete_answer(
    tmp_path: Path,
) -> None:
    from scripts.benchmark_answer_report import render

    corpus = {"a": ("Producer", "Lin made the crystal.")}
    _, sources = qa.evidence(["a"], corpus)
    review = dict(correct=True, sufficient=True, relevant=["1.1"])
    base = dict(
        ds="musique",
        id="unit",
        question="Who?",
        reader="reader",
        reviewer="reviewer",
        accepted=["Lin"],
        unmapped=0,
    )
    wiki = dict(
        base,
        method="wiki",
        answer="Lin",
        cite=["1.1"],
        originals=[dict(id="1.1", **sources["1.1"])],
        review=review,
        reference_complete=False,
        cited_all_reference=False,
    )
    other = dict(
        base,
        method="sag2",
        answer="",
        cite=[],
        originals=[],
        review={},
        reference_complete=True,
        cited_all_reference=False,
    )
    for r in [wiki, other]:
        r["metrics"] = qa.assess(r, r["review"], corpus)
    render([wiki, other], tmp_path)
    total = json.loads((tmp_path / "summary.json").read_text())["groups"]["all"]
    assert total["wiki"]["passed_without_all"] == 1
    assert total["sag2"]["retrieved_all_but_failed"] == 1
    assert total["paired_pass"]["wiki_only"] == 1
