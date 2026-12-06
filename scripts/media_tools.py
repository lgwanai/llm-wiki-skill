"""Prepare local audio and still images for native Agent inspection."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

_WORKERS = 3
_MAX_UNMARKED_GAP = 2.0
_TIMESTAMP_TOLERANCE = 0.05


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number of seconds")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} must be a finite number of seconds") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number of seconds")
    return number


def _command(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        raise ValueError(f"{tool} is needed to prepare this media. Use an environment with {tool}.")
    return path


def _run(program: str, arguments: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        process = subprocess.run(
            [program, *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{Path(program).name} timed out after {timeout:g}s") from exc
    except OSError as exc:
        raise ValueError(f"Could not run {Path(program).name}: {exc}") from exc
    if process.returncode:
        detail = process.stderr.strip()[-2000:] or f"exit status {process.returncode}"
        raise ValueError(f"{Path(program).name} could not process the media: {detail}")
    return process


def probe_media(source: Path, *, required: bool) -> dict[str, Any]:
    """Inspect container streams with ffprobe when available."""
    unknown = {"duration_seconds": None, "has_audio": None, "has_video": None}
    ffprobe = _command("ffprobe") if required else shutil.which("ffprobe")
    if not ffprobe:
        return unknown
    output = _run(
        ffprobe,
        [
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,duration:stream_disposition=attached_pic",
            "-of",
            "json",
            "-i",
            str(source.resolve()),
        ],
        timeout=30,
    )
    try:
        metadata = json.loads(output.stdout)
        streams = metadata.get("streams", [])
        container_duration = metadata.get("format", {}).get("duration")
        audio = [stream for stream in streams if stream["codec_type"] == "audio"]
        video = [
            stream
            for stream in streams
            if stream["codec_type"] == "video"
            and not stream.get("disposition", {}).get("attached_pic")
        ]
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("ffprobe returned invalid stream metadata") from exc
    if not audio and not video:
        raise ValueError("The media contains no audio or video stream")

    def duration_value(raw: Any) -> float:
        try:
            value = float(raw)
        except (ValueError, TypeError, OverflowError):
            return 0.0
        return value if math.isfinite(value) and value > 0 else 0.0

    duration = duration_value(container_duration) or max(
        duration_value(stream.get("duration")) for stream in audio + video
    )
    if required and not duration:
        raise ValueError("ffprobe could not determine media duration for timestamped extraction")
    return {
        "duration_seconds": duration or None,
        "has_audio": bool(audio),
        "has_video": bool(video),
    }


def _render(
    ffmpeg: str, arguments: list[str], target: Path, *, timeout: float, loglevel: str = "error"
) -> str | None:
    """Render into a private temporary file, then expose the completed asset."""
    descriptor, name = tempfile.mkstemp(
        prefix=f".{target.stem}-", suffix=target.suffix, dir=target.parent
    )
    os.close(descriptor)
    temporary = Path(name)
    try:
        result = _run(
            ffmpeg,
            ["-nostdin", "-hide_banner", "-loglevel", loglevel, "-y", *arguments, str(temporary)],
            timeout,
        )
        if not temporary.stat().st_size:
            return None
        temporary.replace(target)
        return result.stderr
    finally:
        temporary.unlink(missing_ok=True)


def prepare_audio(
    source: Path,
    audio_dir: Path,
    *,
    duration_seconds: float | None,
    extract: bool,
    chunk_seconds: float | None,
) -> list[dict[str, Any]]:
    """Reuse the native audio input or extract bounded mono audio segments."""
    source = source.resolve()
    if not source.is_file():
        raise ValueError(f"Audio source does not exist: {source}")
    duration = _number(duration_seconds, "Audio duration") if duration_seconds is not None else None
    if duration is not None and duration <= 0:
        raise ValueError("Audio duration must be positive")
    if not extract and chunk_seconds is None:
        return [{"path": str(source), "start": 0.0, "end": duration}]

    parts: list[tuple[float, float | None]] = [(0.0, duration)]
    if chunk_seconds is not None:
        step = _number(chunk_seconds, "Audio chunk size")
        if step <= 0:
            raise ValueError("Audio chunk size must be positive")
        if duration is None:
            raise ValueError("Audio duration is needed to split the source into time ranges")
        if step < duration / 256:
            raise ValueError("Use a larger audio chunk size to stay within 256 chunks per source")
        parts = [
            (index * step, min((index + 1) * step, duration))
            for index in range(math.ceil(duration / step))
            if index * step < duration
        ]
    ffmpeg = _command("ffmpeg")
    audio_dir = audio_dir.resolve()
    audio_dir.mkdir(parents=True, exist_ok=True)

    def render_part(entry: tuple[int, tuple[float, float | None]]) -> dict[str, Any]:
        index, (start, end) = entry
        target = audio_dir / f"audio-{index:03d}.wav"
        arguments = ["-ss", f"{start:.6f}", "-i", str(source), "-map", "0:a:0", "-vn"]
        if end is not None:
            # Audio can begin late or end early within a video. Keep those
            # silent intervals in every WAV so Agent offsets match the video.
            arguments += ["-t", f"{end - start:.6f}", "-af", "aresample=async=1:first_pts=0,apad"]
        arguments += ["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le"]
        if _render(ffmpeg, arguments, target, timeout=600) is None:
            raise ValueError(f"ffmpeg returned no audio for the range beginning at {start:g}s")
        return {"path": str(target), "start": start, "end": end}

    with ThreadPoolExecutor(max_workers=min(_WORKERS, len(parts))) as pool:
        return list(pool.map(render_part, enumerate(parts, start=1)))


def extract_frames(
    source: Path, frames_dir: Path, plan: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Render the selected timestamps in a bounded pool and retain plan provenance."""
    if not plan:
        return []
    requests = [
        _number(item.get("timestamp"), f"Frame {index} timestamp")
        for index, item in enumerate(plan, 1)
    ]
    if any(timestamp < 0 for timestamp in requests):
        raise ValueError("Frame timestamps must be non-negative")
    if any(left >= right for left, right in zip(requests, requests[1:])):
        raise ValueError("Frame timestamps must be ordered and distinct")
    ffmpeg = _command("ffmpeg")
    source = source.resolve()
    frames_dir = frames_dir.resolve()
    frames_dir.mkdir(parents=True, exist_ok=True)

    def render_frame(entry: tuple[int, float]) -> dict[str, Any]:
        index, timestamp = entry
        identifier = f"frame-{index:03d}"
        target = frames_dir / f"{identifier}.jpg"
        # Accurate input seeking decodes up to the requested frame from the prior keyframe.
        # A stream with infrequent frames can end before the container's final instant.
        used_timestamp = timestamp
        for candidate in dict.fromkeys(
            (timestamp, max(0.0, timestamp - 0.25), max(0.0, timestamp - 1.0))
        ):
            arguments = [
                "-copyts",
                "-start_at_zero",
                "-ss",
                f"{candidate:.6f}",
                "-i",
                str(source),
                "-map",
                "0:V:0",
                "-frames:v",
                "1",
                "-filter_threads",
                "1",
                "-vf",
                "showinfo,scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease",
                "-pix_fmt",
                "yuvj420p",
                "-q:v",
                "3",
                "-update",
                "1",
            ]
            try:
                diagnostics = _render(ffmpeg, arguments, target, timeout=45, loglevel="info")
            except ValueError as exc:
                if "no packets" not in str(exc):
                    raise
                continue
            if diagnostics is not None:
                used_timestamp = candidate
                break
        else:
            raise ValueError(f"ffmpeg returned no frame at {timestamp:g}s")
        record = {**plan[index - 1], "id": identifier, "path": str(target)}
        if used_timestamp != timestamp:
            record["seek_timestamp"] = used_timestamp
        if capture := re.search(r"\bpts_time:([\d.eE+-]+)", diagnostics):
            record["frame_timestamp"] = float(capture[1])
        return record

    with ThreadPoolExecutor(max_workers=min(_WORKERS, len(requests))) as pool:
        return list(pool.map(render_frame, enumerate(requests, start=1)))


def validate_transcript(
    payload: dict[str, Any], media_duration: float | None, *, has_audio: bool
) -> dict[str, Any]:
    """Check timed speech and reviewed silence across the entire recorded duration."""
    if not isinstance(payload, dict):
        raise ValueError("Transcript JSON must be an object")
    duration = _number(payload.get("duration_seconds"), "Transcript duration_seconds")
    if duration <= 0:
        raise ValueError("Transcript duration_seconds must be positive")
    if media_duration is not None:
        actual = _number(media_duration, "Media duration")
        if actual <= 0 or abs(duration - actual) > min(2.0, max(0.25, actual * 0.01)):
            raise ValueError("Transcript duration_seconds does not match the media duration")
        duration = actual
    no_speech = payload.get("no_speech", False)
    if not isinstance(no_speech, bool):
        raise ValueError("Transcript no_speech must be a boolean")

    def intervals(key: str, *, with_text: bool) -> list[dict[str, Any]]:
        values = payload.get(key, [])
        if not isinstance(values, list):
            raise ValueError(f"Transcript {key} must be an array")
        previous = 0.0
        ranges: list[dict[str, Any]] = []
        for index, value in enumerate(values, 1):
            label = f"Transcript {key}[{index}]"
            if not isinstance(value, dict):
                raise ValueError(f"{label} must be an object")
            start = _number(value.get("start"), f"{label}.start")
            end = _number(value.get("end"), f"{label}.end")
            if (
                start < 0
                or start < previous
                or start >= duration
                or end <= start
                or end > duration + _TIMESTAMP_TOLERANCE
            ):
                raise ValueError(
                    f"{label} is unordered, overlapping, or outside the media duration"
                )
            end = min(end, duration)
            record = {"start": start, "end": end}
            if with_text:
                transcript = value.get("text")
                if not isinstance(transcript, str) or not transcript.strip():
                    raise ValueError(f"{label}.text must contain recognized speech")
                record["text"] = transcript.strip()
            ranges.append(record)
            previous = end
        return ranges

    segments = intervals("segments", with_text=True)
    silence = intervals("silence", with_text=False)
    if segments and (no_speech or not has_audio):
        raise ValueError("Transcript speech conflicts with the no-speech or no-audio state")
    if not segments and not no_speech and not silence:
        raise ValueError("An empty transcript requires reviewed no_speech or silence ranges")

    previous = 0.0
    for interval in sorted(segments + silence, key=lambda item: item["start"]):
        if interval["start"] < previous:
            raise ValueError("Speech and silence ranges overlap")
        if not no_speech and interval["start"] - previous > _MAX_UNMARKED_GAP:
            raise ValueError(f"Transcript has an uncovered time range after {previous:g}s")
        previous = interval["end"]
    if not no_speech and duration - previous > _MAX_UNMARKED_GAP:
        raise ValueError(f"Transcript has an uncovered time range after {previous:g}s")
    return {
        "duration_seconds": duration,
        "segments": segments,
        "silence": silence,
        "no_speech": not segments,
    }
