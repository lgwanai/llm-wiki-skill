"""Synthetic cross-archive chains, independent of evaluation materials."""

import pytest

from scripts.event_chains import rerank
from scripts.event_routes import Route, promote


def _event(i: int, text: str) -> dict:
    return dict(
        locator=f"archive-{i}",
        title=f"Title {i}",
        event_id=i,
        text=text,
        predicates="",
        start=0,
        end=len(text),
        year=0,
        score=1 / i,
    )


def _run(rows: list[dict], limit: int = 6, direct: list[str] | None = None) -> list[dict]:
    filler = [_event(i, "The exhibit has a catalogue.") for i in range(5, 10)]
    ranked = [rows[0], rows[-1], *filler][:limit]
    return rerank(
        ranked,
        rows,
        [],
        "exhibit catalogue registration licence grant 2026",
        set(),
        {"exhibit", "catalogue", "registration", "licence", "grant"},
        set(),
        False,
        direct or [],
        limit,
        {},
    )


def _archives() -> list[dict]:
    return [
        _event(1, "The exhibit was purchased by Hazel Grove."),
        _event(2, "Hazel Grove sends registration to Elm Harbour."),
        _event(3, "Elm Harbour receives a grant from Raven Heights."),
        _event(4, "Raven Heights issued the licence."),
    ]


def test_joins_two_arms_and_preserves_originals_without_an_extra_lookup() -> None:
    rows = _archives()
    result = _run(rows)
    assert len(result) == len({r["locator"] for r in result}) == 6
    path = next(item["joint_chain"] for item in result if "joint_chain" in item)
    assert [step["text"] for step in path] == [r["text"] for r in rows]
    assert [step["via"] for step in path] == ["", "hazel grove", "elm harbour", "raven heights"]
    assert not any(r.get("neighborhood_path") for r in result)
    assert not any(r.get("joint_chain") for r in _run(rows, 3))


@pytest.mark.parametrize(
    "clause",
    [
        "Elm Harbour does not receive a grant from Raven Heights.",
        "Elm Harbour receives a grant from Raven Heights only in 2024.",
        "Clover Field receives a grant from Raven Heights.",
    ],
)
def test_no_join_through_conflicting_or_unrelated_clauses(clause: str) -> None:
    rows = _archives()
    rows[2] = _event(3, clause)
    result = _run(rows)
    assert not any(r.get("joint_chain") for r in result)


def test_two_independent_branches_from_the_same_original_can_both_fit() -> None:
    root = _event(1, "The exhibition opened in May.")
    original = [root] + [_event(i, "Duplicate") for i in range(2, 11)]
    paths = []
    for i, cue in [(11, "issuer"), (12, "contractor"), (13, "issuer")]:
        row = _event(i, cue)
        step = dict(event_id=1, entity=cue, predicate="disclosed", to=row["locator"])
        step["from"] = root["locator"]
        path = Route(
            (1, i),
            (step,),
            frozenset(),
            1.0,
            (root,),
            covered=frozenset({cue}),
            terminal=frozenset({cue}),
        )
        paths.append((2.0, path, row))
    winners = promote(original, paths, 10, [])
    assert {r["event_id"] for r in winners if r.get("neighborhood_path")} == {11, 12}


def test_repeated_verified_quotes_keep_both_source_links() -> None:
    from query_once_evidence import Passage, _render_grouped

    text = "Issued only when authorised."
    rows = [(Passage(i, "Rules", text, 1, text), f"[v{i}](./{i}.md)") for i in (1, 2)]
    reply = _render_grouped(rows)
    assert reply.count(text) == 1
    assert "[v1](./1.md)" in reply and "[v2](./2.md)" in reply


@pytest.mark.parametrize(
    "text",
    [
        "  Inspection ABC-25_01's note, item C++ / section-22.   ",
        "中文标题 with a résumé and Straße 128.  工作单",
        "Bridge & ARCHIVE " * 201,
        " \n\tA\x00Z_9 è K São-Tomé ſ",
    ],
)
def test_token_shortcut_preserves_normalization(text: str) -> None:
    import unicodedata

    from scripts import event_facts as facts

    folded = unicodedata.normalize("NFKD", text).casefold()
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    words = tuple(facts._WORDS.findall(facts._CJK.sub(lambda m: f" {m[0]} ", folded)))
    assert facts.words(text) == words
    expected = []
    for word in words:
        if facts._CJK.fullmatch(word):
            expected.extend(word[i : i + 2] for i in range(max(1, len(word) - 1)))
        elif word not in facts._STOP and 1 < len(word) <= 60:
            expected.append(word)
    assert facts.index_terms(text) == tuple(expected)
