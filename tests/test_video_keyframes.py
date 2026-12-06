"""Regression coverage for transcript-driven frame selection."""

from __future__ import annotations

from scripts.video_keyframes import plan_keyframes


def test_retains_screen_references_with_extra_opening_and_closing_frames() -> None:
    transcript = [
        {"start": 0, "end": 5, "text": "欢迎学习合同管理。"},
        {"start": 26, "end": 32, "text": "请看屏幕上的合同审批流程。"},
        {"start": 74, "end": 86, "text": "Next, we cover delivery and warranty terms."},
        {"start": 126, "end": 132, "text": "Let me show the final approval screen."},
        {"start": 173, "end": 180, "text": "最后回顾本节。"},
    ]

    frames = plan_keyframes(180.0, transcript)
    times = [frame["timestamp"] for frame in frames]
    assert times[:2] == [0.0, 6.0]
    assert times[-2:] == [174.0, 179.0]
    assert any(
        26 < frame["timestamp"] < 32 and "合同审批" in frame["transcript"]
        for frame in frames
        if frame["reason"] == "visual_cue"
    )
    assert any(
        126 < frame["timestamp"] < 132 and "final approval" in frame["transcript"]
        for frame in frames
        if frame["reason"] == "visual_cue"
    )
    assert any(
        74 < frame["timestamp"] < 86 for frame in frames if frame["reason"] == "topic_change"
    )
    assert frames == plan_keyframes(180.0, list(reversed(transcript)))


def test_collapses_nearby_candidates_and_enforces_cap() -> None:
    transcript = [
        {"start": 50 + index / 12, "end": 55, "text": "点击此处保存。"} for index in range(12)
    ]
    transcript.extend(
        [
            {"start": 99, "end": 101, "text": "请看质量报告。"},
            {"start": 155.1, "end": 155.8, "text": "请看最后一页。"},
        ]
    )

    frames = plan_keyframes(156.0, transcript, max_frames=6)
    times = [frame["timestamp"] for frame in frames]
    assert len(times) == 6
    assert all(b - a >= 2 for a, b in zip(times, times[1:]))
    assert sum(50 < timestamp < 55 for timestamp in times) == 1
    assert sum(99 < timestamp < 101 for timestamp in times) == 1
    assert times[-1] == 155.0


def test_silent_video_overview_has_a_small_nonuniform_frame_set() -> None:
    frames = plan_keyframes(3600.0, [])
    times = [frame["timestamp"] for frame in frames]

    assert len(times) == 7
    assert times[:2] == [0.0, 6.0]
    assert times[-2:] == [3594.0, 3599.0]
    assert len(set(round(b - a, 1) for a, b in zip(times, times[1:]))) > 1
    assert all(not frame["transcript"] for frame in frames)


def test_five_frame_budget_keeps_both_edge_pairs_and_a_visual_cue() -> None:
    frames = plan_keyframes(30.0, [{"start": 12, "end": 15, "text": "请看图表。"}], max_frames=5)

    assert [frame["reason"] for frame in frames] == [
        "opening",
        "opening",
        "visual_cue",
        "closing",
        "closing",
    ]


def test_invalid_segments_and_short_video() -> None:
    transcript = [
        {"start": "bad", "end": 1, "text": "ignored"},
        {"start": 0, "end": float("inf"), "text": "ignored"},
        {"start": 4, "end": 5, "text": "out of bounds"},
        {"start": -0.1, "end": 5, "text": "  实际\n开场  "},
    ]

    assert plan_keyframes(0.5, transcript) == [
        {"timestamp": 0.0, "reason": "opening", "transcript": "实际 开场"},
    ]
    assert plan_keyframes(float("nan"), transcript) == []
    assert plan_keyframes(10.0, transcript, max_frames=0) == []
