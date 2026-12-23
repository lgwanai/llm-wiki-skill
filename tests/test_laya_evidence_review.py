from pathlib import Path
from unittest.mock import Mock

from scripts import laya_evidence_review as review


def test_local_review_uses_only_the_claims_cited_sources(tmp_path, monkeypatch) -> None:
    agent = object()
    evaluate = Mock(return_value={"supported": 0.94, "contradicted": 0.01, "unknown": 0.05})
    monkeypatch.setattr(review, "_load_local", lambda _: agent)
    monkeypatch.setattr(review, "score_claim", evaluate)

    result = review.review_cited_claims(
        "The office opened in 1981. [[note]]\nThe office closed in 2014. [[missing]]",
        {"note": "The office opened in 1981.", "other": "The office closed in 2014."},
        tmp_path,
    )
    evaluate.assert_called_once_with(
        agent, "The office opened in 1981.", "The office opened in 1981",
    )
    assert result["status"] == "partial"
    assert result["reviewed"][0]["citation_ids"] == ["note"]
    assert result["skipped_statements"] == 1


def test_local_review_abstains_when_model_would_truncate() -> None:
    class Agent:
        cfg = {"max_len": 64, "head_max_len": 20}
        tok = Mock(return_value={"input_ids": [0] * 41})
        tok.mask_token = "[MASK]"
        predict = Mock()

    agent = Agent()
    assert review.score_claim(agent, "Source text", "Statement") is None
    agent.predict.assert_not_called()


def test_local_review_unavailable_for_missing_runtime(tmp_path: Path, monkeypatch) -> None:
    def unavailable(_: Path) -> None:
        raise ImportError("Laya MLX runtime")

    monkeypatch.setattr(review, "_load_local", unavailable)
    result = review.review_cited_claims(
        "The gate opens at noon. [[gate]]", {"gate": "Noon."}, tmp_path,
    )
    assert result["status"] == "unavailable"
