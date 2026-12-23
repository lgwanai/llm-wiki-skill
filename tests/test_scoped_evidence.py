"""Exercise scope-aware evidence selection and verified localized scalar display."""

from pathlib import Path

from scripts.localized_evidence import zh_evidence_field
from scripts.query_language import answer_language, cross_language_variants
from scripts.query_multihop import atomic_subgoals, focused_source_queries
from scripts.query_once_evidence import (
    Passage,
    _with_callable_identity,
    localized_selection,
    missing_selection_goals,
    passages,
)
from scripts.raw_evidence import evidence_revisions, persist_raw_evidence
from scripts.retrieval_index import block_candidates, rebuild


def test_compound_focus_preserves_language_independent_subject_and_phrase() -> None:
    question = "In Chinese please, 网关可以同时接多少名读取者？断线后如何重连？"
    assert answer_language(question)[0] == "zh"
    assert atomic_subgoals(question) == ["网关可以同时接多少名读取者", "断线后如何重连"]
    focus, nearby = focused_source_queries(
        "What can parse_file do, and why does it fail on an expired token?",
        "why does it fail on an expired token",
    )
    assert focus == "why does parse_file fail on an expired token"
    assert nearby == ("expired", "token")
    variants = cross_language_variants("等待超时", None, include_keywords=False)
    assert variants == ["wait timeout"]


def test_nearby_original_lookup_finds_reversed_noun_phrase(tmp_path: Path) -> None:
    wiki = tmp_path / ".wiki"
    target = persist_raw_evidence("## Validation\n\nThe token has expired.", "server.md", wiki)
    persist_raw_evidence(
        "## Options\n\nAn expired password is different from a token.", "client.md", wiki,
    )
    persist_raw_evidence("## Response\n\nThe token is missing.", "network.md", wiki)
    rebuild(wiki, {}, evidence_revisions(wiki))
    hits = block_candidates(wiki, ["expired token"], nearby=("expired", "token"))
    assert target["source_key"] in {hit["bundle"] for hit in hits}
    assert all(hit["source_name"] != "network.md" for hit in hits)


def test_option_context_stays_attached_to_its_continuation() -> None:
    body = """# Run parse_file

## Options

`--batch`
:   Import the source records by groups.

    Only ZIP archives are accepted. The input must be a regular file.

`--single`
:   Read input from a pipe.
"""
    items = passages(1, body)
    right = next(row for row in items if "regular file" in row.text)
    assert "parse_file" in right.section
    assert "--batch" in right.section
    pipe = next(row for row in items if "a pipe" in row.text)
    assert "--single" in pipe.section and "--batch" not in pipe.section
    goal = "what kind of input can parse_file read with batch enabled"
    assert missing_selection_goals([goal], [right], {"E1": right, "E2": pipe}) == {}


def test_localized_fields_keep_numbers_and_symbols_scoped() -> None:
    goal = "服务最多同时有几个读取者"
    quote = "There can only be two readers at a time; there is one configuration file."
    assert zh_evidence_field(goal, quote) == "在原文所述条件下，读取者上限为 2"
    assert not zh_evidence_field(goal, "Connect one folder. There is only one reader installed.")
    query = "连接失败时 open_socket 返回哪个错误码"
    result = "If the endpoint is closed, open_socket() returns ERR_CLOSED."
    assert zh_evidence_field(query, result).endswith("open_socket 返回 ERR_CLOSED")
    assert not zh_evidence_field(query, result.replace("open_socket", "read_socket"))
    first = Passage(1, "Capacity", quote, 1, quote)
    second = Passage(2, "Capacity", quote.replace("two", "three"), 1, quote.replace("two", "three"))
    question = f"请用中文回答，{goal}？"
    assert localized_selection(question, {goal: ["E1"]}, {"E1": first}) == [first]
    assert not localized_selection(question, {goal: ["E1", "E2"]}, {"E1": first, "E2": second})


def test_compact_localized_fields_require_explicit_scope() -> None:
    goal = "服务最多同时有几个读取者"
    quote = "There can only be two readers at a time."
    assert zh_evidence_field(goal, quote, compact=True) == "同一时刻最多允许 2 个读取者"
    assert not zh_evidence_field(goal, f"{quote} This applies only when paired.", compact=True)
    query = "连接等待到期时 open_socket 返回哪个错误码"
    context = "After thirty seconds of waiting, open_socket returns ERR_CLOSED."
    assert zh_evidence_field(query, context, compact=True) == (
        "连接等待到期时，`open_socket()` 返回 `ERR_CLOSED`"
    )
    assert not zh_evidence_field(query, f"If isolated, {context}", compact=True)


def test_named_api_keeps_only_its_unique_declared_entry_point() -> None:
    body = (
        "## Using the Transit API\n\nThe Transit API submits scheduled trips.\n\n"
        "## Getting started\n\n1. Function transit_begin() initializes a booking.\n"
        "2. Function transit_submit() submits a booking.\n\n"
        "## Reporting\n\n1. Function metrics_start() begins reporting.\n"
    )
    proposed = next(item for item in passages(1, body) if "submits scheduled trips" in item.text)
    sources = [{"id": "guide"}]
    goals = ["Which API submits scheduled trips?"]
    augmented = _with_callable_identity(goals, [proposed], sources, {"guide": body})
    assert len(augmented) == 2 and "transit_begin()" in augmented[1].text
    conflicting = body + "\n## Other entry\n\n1. Function transit_start() opens a booking.\n"
    assert _with_callable_identity(goals, [proposed], sources, {"guide": conflicting}) == [proposed]
