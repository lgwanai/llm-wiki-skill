"""Tests for bounded local media preparation and transcript validation."""

import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from scripts import media_tools


def test_native_audio_needs_neither_media_tool(tmp_path, monkeypatch):
    source = tmp_path / "audio.m4a"
    source.write_bytes(b"original")
    monkeypatch.setattr(media_tools.shutil, "which", lambda name: None)

    assert media_tools.probe_media(source, required=False) == {
        "duration_seconds": None,
        "has_audio": None,
        "has_video": None,
    }
    with pytest.raises(ValueError, match="ffprobe is needed"):
        media_tools.probe_media(source, required=True)
    assert media_tools.prepare_audio(
        source, tmp_path / "audio", duration_seconds=None, extract=False, chunk_seconds=None
    ) == [{"path": str(source.resolve()), "start": 0.0, "end": None}]
    assert not (tmp_path / "audio").exists()


def test_transcript_checks_timing_coverage_and_observed_silence():
    segments = [
        {"start": 0, "end": 5, "text": " Opening."},
        {"start": 11, "end": 20, "text": "Conclusion."},
    ]
    payload = {"duration_seconds": 20, "segments": segments, "silence": [{"start": 5, "end": 11}]}
    parsed = media_tools.validate_transcript(payload, 20.0, has_audio=True)
    assert [item["text"] for item in parsed["segments"]] == ["Opening.", "Conclusion."]
    assert parsed["silence"] == [{"start": 5.0, "end": 11.0}]
    with pytest.raises(ValueError, match="uncovered"):
        media_tools.validate_transcript({**payload, "silence": []}, 20.0, has_audio=True)
    with pytest.raises(ValueError, match="ranges overlap"):
        media_tools.validate_transcript(
            {**payload, "silence": [{"start": 4, "end": 11}]}, 20.0, has_audio=True
        )
    with pytest.raises(ValueError, match="no-speech or no-audio"):
        media_tools.validate_transcript(payload, 20.0, has_audio=False)
    with pytest.raises(ValueError, match="requires reviewed no_speech"):
        media_tools.validate_transcript({"duration_seconds": 20}, 20.0, has_audio=True)
    assert media_tools.validate_transcript(
        {"duration_seconds": 20, "no_speech": True}, 20.0, has_audio=False
    )["no_speech"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, True, "20"])
def test_transcript_rejects_invalid_duration(value):
    with pytest.raises(ValueError, match="duration_seconds"):
        media_tools.validate_transcript({"duration_seconds": value}, None, has_audio=True)


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="FFmpeg command-line tools are needed for this integration test",
)
def test_probe_split_audio_and_extract_frames(tmp_path):
    source = tmp_path / "video.mkv"
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x240:r=10:d=3",
            "-itsoffset",
            "0.5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000:duration=1.5",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            str(source),
        ],
        check=True,
        timeout=30,
    )
    assert media_tools.probe_media(source, required=True) == {
        "duration_seconds": 3.0,
        "has_audio": True,
        "has_video": True,
    }
    audio = media_tools.prepare_audio(
        source, tmp_path / "audio", duration_seconds=3, extract=True, chunk_seconds=1.25
    )
    assert [(item["start"], item["end"]) for item in audio] == [(0, 1.25), (1.25, 2.5), (2.5, 3)]
    for item in audio:
        with wave.open(item["path"], "rb") as converted:
            assert converted.getnchannels() == 1
            assert converted.getframerate() == 16_000
            assert converted.getnframes() == (item["end"] - item["start"]) * 16_000
            if item["start"] == 0:
                assert not any(converted.readframes(7_900))
                assert any(converted.readframes(1_000))
            if item["start"] == 2.5:
                assert not any(converted.readframes(converted.getnframes()))

    plan = [
        {"timestamp": 0.12, "reason": "opening", "transcript": "Introduction"},
        {"timestamp": 2.95, "reason": "closing", "transcript": "Conclusion"},
    ]
    frames = media_tools.extract_frames(source, tmp_path / "frames", plan)
    assert [item["id"] for item in frames] == ["frame-001", "frame-002"]
    for actual, requested in zip(frames, plan, strict=True):
        assert {key: actual[key] for key in requested} == requested
        assert Path(actual["path"]).read_bytes().startswith(b"\xff\xd8")
    assert frames[0]["frame_timestamp"] == pytest.approx(0.2)
    assert frames[1]["seek_timestamp"] == pytest.approx(2.7)
    assert frames[1]["frame_timestamp"] == pytest.approx(2.7)
