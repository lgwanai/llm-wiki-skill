"""Replay both original mixed-Wiki answer sets against current retrieval."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

EVAL = Path(__file__).resolve().parents[1] / "evals" / "p1_mixed_wiki"
CORPUS_SHA256 = "039769d6d95c52829bc3ea806a6fbc69918d4ea07f61d672d4bc4b0afb7d02bf"
REPLAYS = ("replay-on", "replay-off")


@pytest.fixture(scope="module")
def fixed_answer_report(tmp_path_factory: pytest.TempPathFactory) -> dict:
    root = tmp_path_factory.mktemp("p1-mixed-wiki")
    report = root / "report.json"
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("LLM_WIKI_") and not name.endswith("_API_KEY")
    }
    for command in (
        ("prepare", "--rounds", "2"),
        ("score", "--replay-baseline", str(EVAL / "results.json"), "--output", str(report)),
    ):
        process = subprocess.run(
            [sys.executable, str(EVAL / "run.py"), *command, "--workspace", str(root / "run")],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert process.returncode == 0, f"{command[0]} failed\n{process.stdout}\n{process.stderr}"

    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["corpus_sha256"] == CORPUS_SHA256
    assert result["timed_rounds"] == 2
    assert set(result["runs"]) == set(REPLAYS)
    return result


@pytest.mark.parametrize("replay", REPLAYS)
def test_fixed_answers_retrieve_and_pass_verification(
    fixed_answer_report: dict,
    replay: str,
) -> None:
    rows = fixed_answer_report["runs"][replay]["rows"]
    assert len(rows) == 27
    failures = []
    for row in rows:
        case = f"{row['id']} ({replay})"
        if row["answerable"]:
            if row["evidence_hits"] != len(row["expected"]):
                failures.append(f"{case}: missing evidence")
            if not row["fully_supported"]:
                failures.append(f"{case}: unsupported citations {row['claims']}")
            if row["local_verify_status"] != "pass":
                failures.append(f"{case}: verification failed {row['local_verify_reasons']}")
        elif not row["correct_refusal"]:
            failures.append(f"{case}: expected refusal, got {row['status']} {row['claims']}")
    assert not failures, "\n" + "\n".join(failures)


@pytest.mark.parametrize("replay", REPLAYS)
def test_legacy_question_hints_are_absent_from_agent_context(
    fixed_answer_report: dict,
    replay: str,
) -> None:
    rows = fixed_answer_report["runs"][replay]["rows"]
    exposed = {row["id"]: row["visible_hints"] for row in rows if row["hint_exposed"]}
    assert not exposed
