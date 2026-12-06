"""Select a bounded set of video stills from timestamped speech."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import islice
from math import isfinite
from typing import TypedDict


class Keyframe(TypedDict):
    timestamp: float
    reason: str
    transcript: str


@dataclass(frozen=True)
class _Segment:
    start: float
    end: float
    text: str


_VISUAL_CUE = re.compile(
    r"屏幕上?|界面|看这里|请看|画面|图表|截图|展示|演示|点击|切换到|打开(?:页面|文件|设置)"
    r"|\b(?:on (?:your|the) screen|you can see|look at|let me show|click (?:on|here)|"
    r"switch to|chart|diagram|slide|demo)\b",
    re.IGNORECASE,
)
_TRANSITION = re.compile(
    r"(?:接下来|下一[步节]|然后|回顾|总结|最后)" r"|\b(?:next|then|finally|in summary|moving on)\b",
    re.IGNORECASE,
)
_WORDS = re.compile(r"[a-z0-9]{3,}|[\u3400-\u9fff]+")
_COMMON_WORDS = {"and", "the", "for", "you", "this", "that", "are", "with"}


def _segments_for_video(
    duration: float,
    segments: Sequence[Mapping[str, object]],
) -> list[_Segment]:
    cleaned = []
    for segment in segments:
        try:
            start, end = float(str(segment["start"])), float(str(segment["end"]))
            text = segment["text"]
        except (KeyError, TypeError, ValueError):
            continue
        if not (isfinite(start) and isfinite(end) and isinstance(text, str) and text.strip()):
            continue
        start, end = max(0.0, start), min(end, duration)
        if start < end:
            cleaned.append(_Segment(start, end, " ".join(text.split())))
    return sorted(cleaned, key=lambda segment: (segment.start, segment.end, segment.text))


def _lexical_signature(text: str) -> set[str]:
    terms = set()
    for word in _WORDS.findall(text.casefold()):
        if not word.isascii() and len(word) > 1:
            terms.update(word[index : index + 2] for index in range(len(word) - 1))
        elif word not in _COMMON_WORDS:
            terms.add(word)
    return terms


def _excerpt_at(timestamp: float, segments: list[_Segment]) -> str:
    nearest = min(
        segments,
        key=lambda s: (max(s.start - timestamp, timestamp - s.end, 0), abs(s.start - timestamp)),
        default=None,
    )
    if nearest is None or max(nearest.start - timestamp, timestamp - nearest.end) > 2.5:
        return ""
    return nearest.text[:240]


def _speech_candidates(
    last_seekable: float, segments: list[_Segment]
) -> list[tuple[float, Keyframe]]:
    candidates: list[tuple[float, Keyframe]] = []
    previous_terms: set[str] = set()
    previous_end = 0.0
    for segment in segments:
        text = segment.text
        terms = _lexical_signature(text)
        novelty = 1 - len(terms & previous_terms) / max(1, len(terms | previous_terms))
        pause = max(0.0, segment.start - previous_end)
        visual_cues = list(islice(_VISUAL_CUE.finditer(text), 5))
        transition = _TRANSITION.search(text)
        if visual_cues:
            span = segment.end - segment.start
            for visual in visual_cues:
                # Follow the spoken reference slightly to give the visual time to appear.
                fraction = (visual.start() + len(visual[0]) / 2) / len(text)
                offset = min(span, span * fraction + 0.4)
                frame: Keyframe = {
                    "timestamp": min(segment.start + offset, last_seekable),
                    "reason": "visual_cue",
                    "transcript": text[max(0, visual.start() - 85) : visual.start() + 155],
                }
                candidates.append((2.0 + 0.3 * novelty, frame))
        elif (previous_terms and novelty >= 0.65) or pause >= 1.5 or transition:
            timestamp = min(
                segment.start + min(0.6, (segment.end - segment.start) / 2), last_seekable
            )
            score = novelty + min(pause / 4, 0.4) + (0.6 if transition else 0)
            candidates.append(
                (
                    score,
                    {
                        "timestamp": timestamp,
                        "reason": "topic_change",
                        "transcript": text[:240],
                    },
                )
            )
        previous_terms, previous_end = terms, max(segment.end, previous_end)
    return candidates


def plan_keyframes(
    duration_seconds: float,
    segments: Sequence[Mapping[str, object]],
    *,
    max_frames: int = 12,
) -> list[Keyframe]:
    """Select timestamp, rationale, and speech excerpt for each retained still.

    Transcript segments use start/end in seconds relative to the original video.
    Opening and closing each have an extra slot on longer clips. The remaining
    slots prioritize spoken visual cues and topic changes across the timeline.
    """
    if not isfinite(duration_seconds) or duration_seconds <= 0 or max_frames <= 0:
        return []
    duration = duration_seconds
    budget = min(max_frames, 1 + int(min(duration / 3, 3)) + int(min(duration / 20, max_frames)))
    transcript = _segments_for_video(duration, segments)
    minimum_gap = max(0.25, min(2.0, duration * 0.018))
    selected: list[Keyframe] = []

    def distance(timestamp: float) -> float:
        return min((abs(frame["timestamp"] - timestamp) for frame in selected), default=duration)

    def keep_anchor(timestamp: float, reason: str) -> None:
        if len(selected) < budget and distance(timestamp) >= minimum_gap:
            selected.append(
                {
                    "timestamp": timestamp,
                    "reason": reason,
                    "transcript": _excerpt_at(timestamp, transcript),
                }
            )

    selected.append(
        {"timestamp": 0.0, "reason": "opening", "transcript": _excerpt_at(0, transcript)}
    )
    last_seekable = duration - min(1.0, duration / 12)
    keep_anchor(last_seekable, "closing")
    if budget >= 5:
        edge_offset = min(6.0, duration / 10)
        keep_anchor(edge_offset, "opening")
        keep_anchor(duration - edge_offset, "closing")

    candidates = _speech_candidates(last_seekable, transcript) if len(selected) < budget else []
    while len(selected) < budget and candidates:
        candidates = [item for item in candidates if distance(item[1]["timestamp"]) >= minimum_gap]
        if not candidates:
            break
        winner = max(
            candidates,
            key=lambda item: (
                item[0] + 0.7 * min(distance(item[1]["timestamp"]) / (duration / 5), 1.0),
                -item[1]["timestamp"],
            ),
        )
        selected.append(winner[1])
        candidates.remove(winner)

    # Sparse overview anchors keep silent or low-signal interiors visible.
    if all(frame["reason"] in {"opening", "closing"} for frame in selected):
        for fraction in (0.5, 0.31, 0.72):
            keep_anchor(duration * fraction, "overview")
    return sorted(selected, key=lambda frame: frame["timestamp"])
