"""Exercise native media compilation through the installed command workflow."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.source_versions import active_source

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TASK_ID = "media-0001"
REQUIRES_FFMPEG = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="FFmpeg is needed for the video compile integration tests",
)


def _run(
    project: Path,
    script: str,
    *args: str | Path,
) -> subprocess.CompletedProcess[str]:
    scratch = project / "private"
    scratch.mkdir(exist_ok=True)
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *map(str, args)],
        cwd=project,
        env={
            **os.environ,
            "LLM_WIKI_DIR": str(project / ".wiki"),
            "LLM_WIKI_CONFIG": str(project / "absent.yaml"),
            "TMPDIR": str(scratch),
            "TMP": str(scratch),
            "TEMP": str(scratch),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


def _success(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, result.stderr or result.stdout
    return result.stdout


def _result(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    return json.loads(_success(result))


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _payload(path: Path, value: dict[str, Any]) -> Path:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def _make_video(source: Path, *, seconds: int, with_audio: bool) -> None:
    args = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c=blue:s=96x72:r=8:d={seconds}",
    ]
    if with_audio:
        args.extend(
            [
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:sample_rate=16000:duration={seconds}",
                "-c:a",
                "pcm_s16le",
            ]
        )
    subprocess.run([*args, "-c:v", "ffv1", str(source)], check=True, timeout=30)


def _worklist(project: Path, source: Path, kind: str) -> tuple[Path, dict[str, Any]]:
    output = _success(_run(project, "wiki.py", "compile", source))
    assert "Agent compile task" in output
    (todo,) = (project / ".wiki" / "agent_tasks").glob("*/todolist.json")
    manifest = _read_json(todo)
    metadata = manifest["metadata"]
    task = manifest["items"][0]
    snapshot = Path(task["source_path"])
    assert metadata["media_kind"] == kind
    assert task["id"] == TASK_ID
    assert snapshot.is_relative_to((project / "private").resolve())
    assert snapshot.read_bytes() == source.read_bytes()
    assert metadata["source_version"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert not active_source(project / ".wiki", metadata["source_id"])
    return todo, manifest


def _published(
    project: Path,
    todo: Path,
    output: str,
    source: Path,
) -> tuple[dict[str, Any], Path]:
    verified = _result(_run(project, "compile_todo.py", "verify", todo))
    assert verified["coverage_complete"]
    metadata = verified["metadata"]
    wiki = project / ".wiki"
    active = active_source(wiki, metadata["source_id"])
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    assert active["revision"] == verified["published_revision"]
    assert active["source_version"] == metadata["source_version"] == source_digest
    evidence = _read_json(Path(metadata["evidence_manifest"]))
    assert evidence["source_version"] == source_digest
    published_page = wiki / "pages" / f"{output}.md"
    assert published_page.is_file()
    return verified, published_page


def test_agent_audio_reuses_original_snapshot_and_publishes_timed_transcript(
    tmp_path: Path,
) -> None:
    source = tmp_path / "recording.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8_000)
        audio.writeframes(b"\x00\x00" * (8_000 * 8))
    todo, manifest = _worklist(tmp_path, source, "audio")

    unset = _run(tmp_path, "media_compile.py", "prepare", todo)
    assert unset.returncode != 0
    assert "audio recognition" in unset.stderr
    prepared = _result(_run(tmp_path, "media_compile.py", "prepare", todo, "--audio-agent"))
    assert prepared["phase"] == "prepared"
    assert len(prepared["audio_inputs"]) == 1
    assert prepared["audio_inputs"][0]["path"] == manifest["items"][0]["source_path"]
    assert not (todo.parent / "audio").exists()

    _success(_run(tmp_path, "compile_todo.py", "start", todo, TASK_ID))
    incomplete = _run(
        tmp_path, "compile_todo.py", "complete", todo, TASK_ID, "--output", "concepts/unfinished"
    )
    assert incomplete.returncode != 0
    assert _run(tmp_path, "compile_todo.py", "verify", todo).returncode != 0
    assert not active_source(tmp_path / ".wiki", manifest["metadata"]["source_id"])

    transcript = {
        "duration_seconds": 8,
        "segments": [
            {"start": 0, "end": 2, "text": "The weekly reconciliation report is due Friday."},
            {"start": 6, "end": 8, "text": "Send it to the accounting team."},
        ],
        "silence": [],
    }
    transcript_path = _payload(tmp_path / "transcript.json", transcript)
    incomplete = _run(tmp_path, "media_compile.py", "transcript", todo, transcript_path)
    assert incomplete.returncode != 0
    assert "uncovered" in incomplete.stderr
    transcript["silence"] = [{"start": 2, "end": 6}]
    _payload(transcript_path, transcript)
    ready = _result(_run(tmp_path, "media_compile.py", "transcript", todo, transcript_path))
    assert ready["phase"] == "ready"
    output = ready["output"]
    _success(_run(tmp_path, "compile_todo.py", "complete", todo, TASK_ID, "--output", output))
    _, page = _published(tmp_path, todo, output, source)
    text = page.read_text(encoding="utf-8")
    assert "00:00:00.000–00:00:02.000" in text
    assert "weekly reconciliation report" in text
    assert "00:00:02.000–00:00:06.000" in text and "[No speech]" in text
    assert "Send it to the accounting team." in text


def test_reuses_capabilities_saved_at_init_for_the_same_agent_profile(tmp_path: Path) -> None:
    source = tmp_path / "sample.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8_000)
        audio.writeframes(b"\x00\x00" * 8_000)
    _success(
        _run(
            tmp_path,
            "wiki.py",
            "init",
            "--agent-name",
            "WorkBuddy",
            "--agent-profile",
            "native-v1",
            "--agent-audio",
            "supported",
            "--agent-image",
            "unsupported",
        )
    )
    cache = tmp_path / ".wiki" / "agent_capabilities.json"
    original = cache.read_bytes()
    todo, _ = _worklist(tmp_path, source, "audio")
    prepared = _result(
        _run(
            tmp_path,
            "media_compile.py",
            "prepare",
            todo,
            "--agent-name",
            "workbuddy",
            "--agent-profile",
            "native-v1",
        )
    )
    assert len(prepared["audio_inputs"]) == 1
    assert cache.read_bytes() == original

    for agent, profile in (("Codex", "native-v1"), ("WorkBuddy", "native-v2")):
        unknown = _run(
            tmp_path,
            "media_compile.py",
            "prepare",
            todo,
            "--agent-name",
            agent,
            "--agent-profile",
            profile,
        )
        assert unknown.returncode == 2 and "audio recognition is unknown" in unknown.stderr

    options = ("--agent-name", "WorkBuddy", "--agent-profile", "native-v1")
    for flags in (("--no-audio-agent",), ()):
        unsupported = _run(tmp_path, "media_compile.py", "prepare", todo, *options, *flags)
        assert unsupported.returncode == 2 and "recorded as unsupported" in unsupported.stderr
    payload = _read_json(cache)
    assert payload["agents"]["workbuddy"]["native-v1"] == {"audio": False, "image": False}
    provided = _result(
        _run(
            tmp_path,
            "media_compile.py",
            "prepare",
            todo,
            *options,
            "--transcript-provided",
        )
    )
    assert provided["phase"] == "prepared" and provided["audio_inputs"] == []


@REQUIRES_FFMPEG
def test_agent_video_publishes_reviewed_keyframes_and_blocks_damaged_assets(tmp_path: Path) -> None:
    source = tmp_path / "demo.mkv"
    _make_video(source, seconds=12, with_audio=True)
    todo, manifest = _worklist(tmp_path, source, "video")
    source_id = manifest["metadata"]["source_id"]
    wiki = tmp_path / ".wiki"
    unset = _run(tmp_path, "media_compile.py", "prepare", todo, "--audio-agent")
    assert unset.returncode != 0 and "--visual-agent" in unset.stderr
    prepared = _result(
        _run(tmp_path, "media_compile.py", "prepare", todo, "--audio-agent", "--visual-agent")
    )
    assert len(prepared["audio_inputs"]) == 1
    audio = Path(prepared["audio_inputs"][0]["path"])
    assert audio.suffix == ".wav"
    with wave.open(str(audio), "rb") as extracted_audio:
        assert extracted_audio.getnframes() == 12 * extracted_audio.getframerate()

    transcript_path = _payload(
        tmp_path / "transcript.json",
        {
            "duration_seconds": 12,
            "segments": [
                {"start": 0, "end": 3, "text": "Welcome to the project weekly review."},
                {"start": 3, "end": 8, "text": "请看屏幕上的审核流程。"},
                {"start": 8, "end": 12, "text": "This concludes the project overview."},
            ],
            "silence": [],
        },
    )
    planned = _result(
        _run(tmp_path, "media_compile.py", "transcript", todo, transcript_path, "--max-frames", "3")
    )
    assert planned["phase"] == "frames_ready"
    frames = planned["frames"]
    assert len(frames) == 3
    (cue,) = [frame for frame in frames if frame["reason"] == "visual_cue"]
    assert 3 < cue["timestamp"] < 8
    assert "审核流程" in cue["transcript"]
    assert all(Path(frame["path"]).read_bytes().startswith(b"\xff\xd8") for frame in frames)

    full_observations = [
        {"id": frame["id"], "description": f"A blue image at {frame['timestamp']:g} seconds."}
        for frame in frames
    ]
    observations = _payload(tmp_path / "review.json", {"frames": full_observations[:-1]})
    incomplete = _run(tmp_path, "media_compile.py", "review", todo, observations)
    assert incomplete.returncode != 0 and "keyframe IDs" in incomplete.stderr

    _payload(observations, {"frames": full_observations})
    ready = _result(_run(tmp_path, "media_compile.py", "review", todo, observations))
    assert ready["phase"] == "ready"
    output = ready["output"]
    assets = _read_json(todo)["metadata"]["media_assets"]
    assert len(assets) == len(frames)
    asset = wiki / next(iter(assets))
    image_data = asset.read_bytes()
    _success(_run(tmp_path, "compile_todo.py", "start", todo, TASK_ID))
    asset.unlink()
    missing = _run(tmp_path, "compile_todo.py", "complete", todo, TASK_ID, "--output", output)
    assert missing.returncode != 0
    assert not active_source(wiki, source_id)
    asset.write_bytes(image_data)
    _success(_run(tmp_path, "compile_todo.py", "complete", todo, TASK_ID, "--output", output))

    asset.write_bytes(image_data + b"altered")
    damaged = _run(tmp_path, "compile_todo.py", "verify", todo)
    assert damaged.returncode != 0
    assert "Preserved media asset has changed" in damaged.stdout + damaged.stderr
    assert not active_source(wiki, source_id)
    asset.write_bytes(image_data)

    _, page = _published(tmp_path, todo, output, source)
    text = page.read_text(encoding="utf-8")
    _, frontmatter, body = text.split("---", 2)
    visuals = yaml.safe_load(frontmatter)["visuals"]
    assert len(visuals) == len(frames)
    for visual, frame in zip(visuals, frames, strict=True):
        target = (page.parent / visual["image"]).resolve()
        assert target.is_relative_to(wiki.resolve() / "pages" / "assets")
        assert target.read_bytes() == Path(frame["path"]).read_bytes()
        assert visual["kind"] == "video_keyframe"
        assert visual["summary"] in body
        assert f"]({visual['image']})" in body
    assert "请看屏幕上的审核流程。" in body


@REQUIRES_FFMPEG
def test_video_without_audio_needs_only_native_visual_agent(tmp_path: Path) -> None:
    source = tmp_path / "silent-demo.mkv"
    _make_video(source, seconds=3, with_audio=False)
    todo, _ = _worklist(tmp_path, source, "video")

    missing_visual = _run(tmp_path, "media_compile.py", "prepare", todo)
    assert missing_visual.returncode != 0 and "--visual-agent" in missing_visual.stderr
    _success(
        _run(
            tmp_path,
            "wiki.py",
            "init",
            "--agent-name",
            "WorkBuddy",
            "--agent-audio",
            "unsupported",
            "--agent-image",
            "supported",
        )
    )
    prepared = _result(
        _run(tmp_path, "media_compile.py", "prepare", todo, "--agent-name", "WorkBuddy")
    )
    assert prepared["has_audio"] is False
    assert prepared["audio_inputs"] == []
    assert not (todo.parent / "audio").exists()

    transcript = _payload(
        tmp_path / "silence.json", {"duration_seconds": 3, "segments": [], "no_speech": True}
    )
    result = _result(_run(tmp_path, "media_compile.py", "transcript", todo, transcript))
    assert result["phase"] == "frames_ready"
    frames = result["frames"]
    assert frames and all(not frame["transcript"] for frame in frames)
    review = _payload(
        tmp_path / "visuals.json",
        {
            "frames": [
                {"id": frame["id"], "description": "The frame shows a blue color field."}
                for frame in frames
            ]
        },
    )
    output = _result(_run(tmp_path, "media_compile.py", "review", todo, review))["output"]
    _success(_run(tmp_path, "compile_todo.py", "start", todo, TASK_ID))
    _success(_run(tmp_path, "compile_todo.py", "complete", todo, TASK_ID, "--output", output))
    _, page = _published(tmp_path, todo, output, source)
    _, frontmatter, body = page.read_text(encoding="utf-8").split("---", 2)
    assert len(yaml.safe_load(frontmatter)["visuals"]) == len(frames)
    assert "The frame shows a blue color field." in body
