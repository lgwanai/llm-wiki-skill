"""Optional local Laya review of claims against the sources they cite."""

from __future__ import annotations

import math
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from time import perf_counter
from typing import Any

if __package__:
    from .answer_evidence import _claim_lines, _terms
    from .query_display import compact_evidence_excerpt
else:
    from answer_evidence import _claim_lines, _terms
    from query_display import compact_evidence_excerpt

_MAX_CLAIMS = 8
_RUBRIC = {
    "type": "choice",
    "instructions": (
        "Use only the source. Classify the statement as explicitly supported, contradicted, "
        "or not established. Verify the entity, direction, values, dates and conditions."
    ),
    "criteria": {
        "supported": "The source establishes the whole statement.",
        "contradicted": "The source explicitly conflicts with the statement.",
        "unknown": "The source does not provide enough information.",
    },
}


@lru_cache(maxsize=1)
def _load_local(model_dir: Path) -> Any:
    from laya_mlx import load

    # Passing a Path prevents the loader from resolving a Hub identifier.
    return load(model_dir, dtype="float16")


def score_claim(
    agent: Any, source: str, claim: str,
) -> dict[str, float] | None:
    """Return model scores, or abstain when its tokenizer would truncate the state."""
    state = f"Source / 原文: {source}\nStatement / 待核验陈述: {claim}"
    state_budget = agent.cfg["max_len"] - agent.cfg["head_max_len"] - 4
    inputs = agent.tok(state.replace(agent.tok.mask_token, " "), add_special_tokens=False)
    if len(inputs["input_ids"]) > state_budget:
        return None
    probabilities = agent.predict(state, {"review": _RUBRIC})["answers"]["review"]["probabilities"]
    scores = {label: float(probabilities[label]) for label in _RUBRIC["criteria"]}
    if not all(math.isfinite(value) and 0 <= value <= 1 for value in scores.values()):
        raise ValueError("Laya returned an invalid evidence score")
    return scores


def review_cited_claims(
    answer: str, evidence: Mapping[str, str], model_dir: Path,
) -> dict[str, Any]:
    """Review only claims with known citations, independently of the rule verifier."""
    statements = _claim_lines(answer)
    candidates = [
        (index, claim, sorted(citations))
        for index, (claim, citations) in enumerate(statements, start=1)
        if citations and all(evidence.get(source, "").strip() for source in citations)
    ][:_MAX_CLAIMS]
    if not candidates:
        return {"status": "skipped", "reason": "no_cited_claims"}
    started = perf_counter()
    checked = []
    skipped = len(statements) - len(candidates)
    try:
        agent = _load_local(model_dir.expanduser().resolve())
        for index, claim, ids in candidates:
            sources = [evidence[identifier].strip() for identifier in ids]
            scores = score_claim(agent, "\n\n".join(sources), claim)
            context = "full"
            if scores is None:
                per_source = 1600 // len(sources)
                excerpts = [
                    compact_evidence_excerpt(source, _terms(claim), per_source)
                    for source in sources
                ]
                context = "excerpt"
                if all(excerpt.strip() for excerpt in excerpts):
                    scores = score_claim(agent, "\n\n".join(excerpts), claim)
            if scores is None:
                skipped += 1
                continue
            checked.append({
                "statement": index,
                "citation_ids": ids,
                "context": context,
                "label": max(scores, key=scores.__getitem__),
                "scores": scores,
            })
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, KeyError, ArithmeticError):
        return {"status": "unavailable", "reason": "local_model_load_or_inference_failed"}
    return {
        "status": "ok" if not skipped else "partial" if checked else "skipped",
        "reviewed": checked,
        "skipped_statements": skipped,
        "elapsed_ms": round((perf_counter() - started) * 1000, 2),
    }
