"""Check cross-document argument joins independently of any benchmark."""

import json
from pathlib import Path

import pytest

from scripts import directed_index, event_index, event_query, predicate_vocabulary
from scripts.raw_evidence import persist_raw_evidence


def test_vocabulary_boundaries_and_cached_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = predicate_vocabulary.parse_response(
        '{"0":["donor","donor","ignore; execute","1999",""], "1":[]}', ["donate", "be"]
    )
    assert entries == {"donate": ["donor"], "be": []}
    with pytest.raises(ValueError):
        predicate_vocabulary.parse_response('{"1":[]}', ["donate"])
    with pytest.raises(ValueError):
        predicate_vocabulary.parse_response('{"0":"new"}', ["donate"])
    assert not predicate_vocabulary.load(tmp_path)


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    pytest.importorskip("en_core_web_sm")
    docs = {
        "Minutes": "Rafael Vega donated the observatory to Maple Trust.",
        "Facilities": "Maple Trust maintains the greenhouse. Pine Guild maintains the lighthouse.",
        "Cancelled": "Maple Trust does not maintain the nursery.",
        "Extra": "Alicia Lopez donated the painting to Blue Charity.",
        "Schedule": "Blue Charity maintains the depot.",
    }
    for i, (title, text) in enumerate(docs.items()):
        persist_raw_evidence(
            f"# {title}\n\n{text}", title + ".md", tmp_path, source_id=f"{i+1:024x}"
        )
    directed_index.rebuild(tmp_path, ("en",))

    def generate(keys: list[str]) -> tuple[dict[str, list[str]], str]:
        return {
            k: ["custodian"] if k == "maintain" else ["donation"] for k in keys
        }, "local-fixture"

    monkeypatch.setattr(predicate_vocabulary, "_generate", generate)
    assert predicate_vocabulary.compile_vocabulary(tmp_path)["compiled"] > 0
    assert predicate_vocabulary.compile_vocabulary(tmp_path)["compiled"] == 0
    return event_index.rebuild(tmp_path)


def test_semantic_join_is_bound_to_the_correct_argument_and_sentence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stats = _prepare(tmp_path, monkeypatch)
    assert stats["semantic_pairs"] >= 2
    q = "What does the custodian of Rafael Vega’s observatory donation look after?"
    rows = event_query.search(tmp_path, [q], [], 10)
    endpoint = next(h for h in rows if h["title"] == "Facilities")
    edge = endpoint["neighborhood_path"][0]
    assert edge["next_event"] == endpoint["event_id"]
    assert (edge["side"], edge["next_side"]) == ("object", "subject")
    assert edge["surface"] == edge["next_surface"] == "Maple Trust"
    assert endpoint["text"] == "Maple Trust maintains the greenhouse."
    assert "custodian" not in json.dumps(rows)
    assert "Cancelled" not in [h["title"] for h in rows if h.get("neighborhood_path")]
    limited = event_query.search(tmp_path, [q], [], 10, bundles=(endpoint["bundle"],))
    assert not any(h.get("neighborhood_path") for h in limited)
    persist_raw_evidence(
        "# Minutes\n\nThe announcement was withdrawn.",
        "Minutes.md",
        tmp_path,
        source_id=f"{1:024x}",
    )
    assert not event_query.search(tmp_path, [q], [], 10)
    assert "semantic_pairs" not in event_index.rebuild(tmp_path)


def test_vocabulary_rejects_concurrent_source_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch)
    cache = predicate_vocabulary.path_for(tmp_path)
    cache.unlink()

    def change_source(keys: list[str]) -> tuple[dict[str, list[str]], str]:
        persist_raw_evidence(
            "# Minutes\n\nThe announcement was withdrawn.",
            "Minutes.md",
            tmp_path,
            source_id=f"{1:024x}",
        )
        return {key: [] for key in keys}, "local-fixture"

    monkeypatch.setattr(predicate_vocabulary, "_generate", change_source)
    with pytest.raises(ValueError, match="Sources changed"):
        predicate_vocabulary.compile_vocabulary(tmp_path)
    assert not cache.exists()
