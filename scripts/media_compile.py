"""Prepare native Agent media input and stage timestamped Wiki evidence."""

from __future__ import annotations

import argparse
import json
import os
from collections import defaultdict
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

if __package__:
    from .agent_capabilities import capabilities_for, remember_capabilities, resolve_agent
    from .compile_todo import create_manifest, load_manifest, sha256_file
    from .media_tools import extract_frames, prepare_audio, probe_media, validate_transcript
    from .raw_evidence import persist_raw_evidence
    from .source_versions import (
        active_source,
        atomic_bytes,
        json_bytes,
        publication_view,
        strip_secrets,
    )
    from .video_keyframes import plan_keyframes
else:
    from agent_capabilities import capabilities_for, remember_capabilities, resolve_agent
    from compile_todo import create_manifest, load_manifest, sha256_file
    from media_tools import extract_frames, prepare_audio, probe_media, validate_transcript
    from raw_evidence import persist_raw_evidence
    from source_versions import (
        active_source,
        atomic_bytes,
        json_bytes,
        publication_view,
        strip_secrets,
    )
    from video_keyframes import plan_keyframes

AUDIO_EXTENSIONS = {
    ".aac",
    ".aif",
    ".aiff",
    ".amr",
    ".flac",
    ".m4a",
    ".mp3",
    ".oga",
    ".ogg",
    ".opus",
    ".wav",
    ".wma",
}
VIDEO_EXTENSIONS = {
    ".avi",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".ogv",
    ".webm",
    ".wmv",
}
DEFAULT_MAX_FRAMES = 12
MAX_FRAMES = 24


def media_kind(path: Path) -> str:
    suffix = path.suffix.casefold()
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    return "audio" if suffix in AUDIO_EXTENSIONS else ""


def create_media_worklist(
    wiki: Path,
    source: Path,
    snapshot: Path,
    source_id: str,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    """Build a one-source Agent worklist tied to the original binary identity."""
    wiki = wiki.resolve()
    kind = media_kind(source)
    run = wiki / "agent_tasks" / f"media-{uuid4().hex}"
    todo = run / "todolist.json"
    task = run / "task.md"
    stage = run / "pages"
    result = {
        "mode": "agent",
        "media_kind": kind,
        "source": str(source),
        "readable": True,
        "tasks_total": 1,
        "todo": str(todo),
        "agent_task": str(task),
        "needs_agent": True,
        "dry_run": dry_run,
    }
    if dry_run:
        return result

    snapshot = snapshot.resolve()
    digest = sha256_file(snapshot)
    with publication_view(wiki):
        base = active_source(wiki, source_id).get("revision", "")
    create_manifest(
        todo,
        source=str(source),
        mode="agent",
        items=[
            {
                "id": "media-0001",
                "label": strip_secrets(source.name),
                "source_path": str(snapshot),
                "artifact_path": str(snapshot),
                "artifact_sha256": digest,
            }
        ],
        metadata={
            "wiki_dir": str(wiki),
            "staged_pages": str(stage),
            "task_file": str(task),
            "source_id": source_id,
            "source_version": digest,
            "base_revision": base,
            "media_kind": kind,
            "media_source_name": strip_secrets(source.name),
        },
    )
    helper = Path(__file__).resolve()
    audio_flags = "--audio-agent --visual-agent" if kind == "video" else "--audio-agent"
    video_steps = (
        f"""
3. Open the JPEGs listed by `transcript`. When the host supports subagents, delegate
   disjoint groups of frames to Agents with image input. Give each Agent the timestamps
   and transcript context from the frame inventory. Agents inspect the actual images
   and return separate notes. The parent merges an exact inventory of
   `{{"frames": [{{"id": "frame-001", "description": "visually observed content"}}]}}`
   into a local JSON file and runs
   `python "{helper}" review "{todo}" "<observations.json>"`.
   Use `--max-frames N` on `transcript` to adjust the default budget of 12 (up to 24).
"""
        if kind == "video"
        else ""
    )
    notes = f"""# Agent Media Compile

Source: `{strip_secrets(source.name)}` ({kind})
Original read-only media: `{snapshot}`

1. Start with the confirmed capabilities saved for your current host Agent:
   `python "{helper}" prepare "{todo}" --agent-name "<host Agent name>"`.
   Include `--agent-profile` if the Wiki uses a model/tool profile label. Reuse the same
   identity on subsequent tasks. Check actual native input only for capabilities the
   command reports as unknown. Record the newly confirmed support with {audio_flags}
   as applicable, or use `--no-audio-agent` / `--no-visual-agent` for a confirmed
   unsupported input. Use the existing FFmpeg for conversion, chunking, or frame exports.
   Do not install an ASR model or send media to a separate service.
   Use `--transcript-provided` in place of `--audio-agent` when the user supplied a
   timestamped transcript. A video confirmed by probing to contain no audio can be
   prepared with `--visual-agent` alone. If the host cannot read audio and speech input
   is required, ask for a timestamped transcript or report the capability blocker.
2. Read each returned audio input with the host. Use `--chunk-seconds 120` on
   `prepare` for long recordings when audio-capable subagents are available or
   the native reader needs smaller files. Delegate separate chunks
   to audio-capable subagents where supported, using clipping offsets to put every
   segment on the original media timeline. Submit the complete, chronological
   transcription in short timestamped segments, including extended silences,
   using global seconds:
   ```json
   {{
     "duration_seconds": 60,
     "segments": [{{"start": 0, "end": 52, "text": "..."}}],
     "silence": [{{"start": 52, "end": 60}}]
   }}
   ```
   Use `no_speech: true` with an empty segment list only for confirmed speech-free media.
   Record what was audibly recognized and mark unintelligible speech explicitly.
   Run `python "{helper}" transcript "{todo}" "<transcript.json>"`.
{video_steps}
The final media step returns a staged `output` with the timestamped transcript and
the verified visual inventory where applicable. The parent alone starts and completes
`media-0001` with that `--output` and any additional cited Concept pages it authored.
Subagents return evidence or notes only. Run
`python "{helper.with_name('compile_todo.py')}" verify "{todo}"` and confirm publication.
"""
    atomic_bytes(task, notes.encode("utf-8"))
    return result


def _json_object(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return payload


def _media_manifest(path: Path) -> dict[str, Any]:
    manifest = load_manifest(path)
    metadata = manifest.get("metadata", {})
    wiki = Path(metadata.get("wiki_dir") or ".").resolve()
    if (
        metadata.get("media_kind") not in {"audio", "video"}
        or manifest.get("mode") != "agent"
        or len(manifest["items"]) != 1
        or not path.parent.is_relative_to(wiki / "agent_tasks")
        or Path(metadata.get("staged_pages", "")).resolve() != path.parent / "pages"
    ):
        raise ValueError("Expected a media compile worklist in this Wiki's agent_tasks")
    if manifest.get("published_revision") or manifest["items"][0]["status"] == "completed":
        raise ValueError("This media worklist is already completed")
    return manifest


def _write_state(path: Path, state: dict[str, Any]) -> None:
    atomic_bytes(path.parent / "media.json", json_bytes(state))


def _read_state(path: Path) -> dict[str, Any]:
    state_path = path.parent / "media.json"
    if not state_path.is_file():
        raise ValueError("Run media_compile.py prepare after checking host capabilities")
    return _json_object(state_path)


def prepare(
    path: Path,
    *,
    audio_agent: bool | None,
    visual_agent: bool | None,
    transcript_provided: bool,
    chunk_seconds: float | None,
    agent_name: str | None = None,
    agent_profile: str | None = None,
) -> dict[str, Any]:
    """Prepare only the media inputs the host has confirmed it can consume."""
    path = path.resolve()
    manifest = _media_manifest(path)
    metadata = manifest["metadata"]
    source = Path(manifest["items"][0]["source_path"])
    video = metadata["media_kind"] == "video"
    if (path.parent / "media.json").is_file():
        existing = _read_state(path)
        if existing["phase"] != "prepared":
            raise ValueError("This worklist already has a transcript")
    agent = resolve_agent(agent_name, agent_profile)
    wiki = Path(metadata["wiki_dir"])
    if agent is not None and (audio_agent is not None or visual_agent is not None):
        confirmed = remember_capabilities(wiki, agent, audio=audio_agent, image=visual_agent)
    else:
        confirmed = capabilities_for(wiki, agent)
    audio = confirmed.get("audio", audio_agent)
    image = confirmed.get("image", visual_agent)
    if video and not image:
        if image is False:
            raise ValueError("Host image input is recorded as unsupported for this Agent profile")
        raise ValueError("Host image input is unknown. Confirm it with --visual-agent")
    if not video and not (audio or transcript_provided):
        _missing_audio(audio)
    if sha256_file(source) != metadata["source_version"]:
        raise ValueError("Media snapshot checksum changed")

    probe_required = video or chunk_seconds is not None
    try:
        media = probe_media(source, required=probe_required)
    except ValueError:
        if probe_required:
            raise
        media = {"duration_seconds": None, "has_audio": None}
    if video and media["has_video"] is not True:
        raise ValueError("No video stream found in the supplied video")
    has_audio = media["has_audio"] is not False
    if not video and not has_audio:
        raise ValueError("No audio stream found in the supplied audio")
    if has_audio and not (audio or transcript_provided):
        _missing_audio(audio)
    duration = media["duration_seconds"]
    if chunk_seconds is not None and (not has_audio or transcript_provided):
        raise ValueError("Audio chunking is available for media read by the host Agent")
    audio_inputs = (
        prepare_audio(
            source,
            source.parent / path.parent.name / "audio",
            duration_seconds=duration,
            extract=video,
            chunk_seconds=chunk_seconds,
        )
        if has_audio and not transcript_provided
        else []
    )
    state = {
        "phase": "prepared",
        "duration_seconds": duration,
        "has_audio": has_audio,
        "audio_inputs": audio_inputs,
        "transcript_from_user": transcript_provided,
    }
    _write_state(path, state)
    return state


def _missing_audio(audio: bool | None) -> None:
    if audio is False:
        raise ValueError("Host audio recognition is recorded as unsupported. Supply a transcript")
    raise ValueError("Host audio recognition is unknown. Confirm it or supply a timed transcript")


def _timestamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    whole, ms = divmod(milliseconds, 1000)
    minutes, second = divmod(whole, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}.{ms:03d}"


def _clean(value: str) -> str:
    return " ".join(strip_secrets(value).split())


def _timeline(
    source_name: str,
    transcript: dict[str, Any],
    frames: list[dict[str, Any]],
) -> str:
    windows = defaultdict(list)
    for item in transcript["segments"]:
        label = f"{_timestamp(item['start'])}–{_timestamp(item['end'])}"
        windows[int(item["start"] // 60)].append(
            (item["start"], f"- **{label}** {_clean(item['text'])}")
        )
    for item in transcript.get("silence", []):
        label = f"{_timestamp(item['start'])}–{_timestamp(item['end'])}"
        windows[int(item["start"] // 60)].append((item["start"], f"- **{label}** [No speech]"))
    for frame in frames:
        time = frame.get("frame_timestamp", frame["timestamp"])
        stamp = _timestamp(time)
        windows[int(time // 60)].append(
            (time, f"- **{stamp} · {frame['id']}** {frame['description']}")
        )
    duration = transcript["duration_seconds"]
    if not windows or (transcript.get("no_speech") and not transcript.get("silence")):
        windows[0].append((0, f"- **00:00:00.000–{_timestamp(duration)}** [No speech]"))
    headings = [f"# {source_name}", f"Duration: {_timestamp(duration)}"]
    for window, entries in sorted(windows.items()):
        headings.append(
            f"## Media window {window + 1} — {_timestamp(window * 60)}\n\n"
            + "\n".join(text for _, text in sorted(entries))
        )
    return "\n\n".join(headings) + "\n"


def _asset_image(wiki: Path, destination: Path, output_page: Path) -> str:
    return Path(os.path.relpath(destination, (wiki / "pages" / output_page).parent)).as_posix()


def _stage(
    path: Path,
    manifest: dict[str, Any],
    transcript: dict[str, Any],
    frames: list[dict[str, Any]],
) -> dict[str, Any]:
    metadata = manifest["metadata"]
    wiki = Path(metadata["wiki_dir"])
    source_id = metadata["source_id"]
    source_name = metadata["media_source_name"]
    artifact = path.parent / "timeline.md"
    timeline = _timeline(source_name, transcript, frames)
    atomic_bytes(artifact, timeline.encode("utf-8"))
    digest = sha256_file(artifact)
    citation = f"compile:{source_id}:{digest}"
    output = f"concepts/media-{source_id}"
    output_page = Path(f"{output}.md")
    visual_records = []
    assets = {}
    images = []
    for frame in frames:
        timestamp = _timestamp(frame.get("frame_timestamp", frame["timestamp"]))
        image_title = f"{timestamp} · {frame['id']}"
        asset = Path("pages/assets") / path.parent.name / f"{frame['id']}.jpg"
        destination = wiki / asset
        atomic_bytes(destination, Path(frame["path"]).read_bytes())
        assets[asset.as_posix()] = sha256_file(destination)
        target = _asset_image(wiki, destination, output_page)
        visual_records.append(
            {
                "id": f"{output}#{frame['id']}",
                "kind": "video_keyframe",
                "title": image_title,
                "image": target,
                "source_locator": timestamp,
                "summary": frame["description"],
                "keywords": [frame["reason"]],
                "entities": [],
                "transcript_context": _clean(frame.get("transcript", "")),
                "planned_timestamp": _timestamp(frame["timestamp"]),
            }
        )
        images.append(f"### {image_title}\n\n![{image_title}]({target})\n\n{frame['description']}")
    frontmatter = {
        "id": output,
        "type": "concept",
        "title": source_name,
        "source_citations": [{"artifact": citation, "quote": timeline.splitlines()[0]}],
    }
    if visual_records:
        frontmatter["visuals"] = visual_records
        timeline += "\n## Video keyframes\n\n" + "\n\n".join(images) + "\n"
    staged_page = Path(metadata["staged_pages"]) / output_page
    content = "---\n" + yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)
    atomic_bytes(staged_page, strip_secrets(content + "---\n\n" + timeline).encode("utf-8"))
    evidence = persist_raw_evidence(
        artifact.read_text(encoding="utf-8"),
        source_name,
        wiki,
        source_id=source_id,
        source_version=metadata["source_version"],
        base_revision=metadata["base_revision"],
        staged=True,
        media_timeline=True,
    )
    metadata.update(
        {
            "evidence_manifest": str(Path(evidence["raw_path"]).with_name("manifest.json")),
            "media_output": output,
            "media_output_sha256": sha256_file(staged_page),
            "media_assets": assets,
        }
    )
    manifest["items"][0].update(
        {
            "artifact_path": str(artifact),
            "artifact_sha256": digest,
            "source_citation": citation,
            "source_chars": len(timeline),
        }
    )
    atomic_bytes(path, json_bytes(manifest))
    return {"phase": "ready", "output": output, "artifact": str(artifact), "todo": str(path)}


def transcript(
    path: Path,
    payload: Path,
    *,
    max_frames: int = DEFAULT_MAX_FRAMES,
) -> dict[str, Any]:
    path = path.resolve()
    manifest = _media_manifest(path)
    state = _read_state(path)
    if state["phase"] != "prepared":
        raise ValueError("This worklist already has a transcript")
    if not 1 <= max_frames <= MAX_FRAMES:
        raise ValueError(f"Frame budget must be between 1 and {MAX_FRAMES}")
    normalized = validate_transcript(
        _json_object(payload),
        state["duration_seconds"],
        has_audio=state["has_audio"],
    )
    normalized["segments"] = [
        {**item, "text": _clean(item["text"])} for item in normalized["segments"]
    ]
    if manifest["metadata"]["media_kind"] == "video":
        source = Path(manifest["items"][0]["source_path"])
        plan = plan_keyframes(
            normalized["duration_seconds"],
            normalized["segments"],
            max_frames=max_frames,
        )
        if not plan:
            raise ValueError("Video must have at least one planned keyframe")
        frames = extract_frames(source, source.parent / path.parent.name / "frames", plan)
        state.update(
            {
                "phase": "frames_ready",
                "transcript": normalized,
                "frames": [{**frame, "sha256": sha256_file(frame["path"])} for frame in frames],
            }
        )
        _write_state(path, state)
        return {"phase": state["phase"], "frames": state["frames"]}
    result = _stage(path, manifest, normalized, [])
    _write_state(path, result)
    return result


def review(path: Path, payload: Path) -> dict[str, Any]:
    path = path.resolve()
    manifest = _media_manifest(path)
    state = _read_state(path)
    if state["phase"] != "frames_ready":
        raise ValueError("Run transcript and extract the video keyframes before review")
    expected = {frame["id"] for frame in state["frames"]}
    observations = _json_object(payload).get("frames")
    if not isinstance(observations, list):
        raise ValueError("Frame observations must be a JSON list under frames")
    descriptions = {}
    for item in observations:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ValueError("Each frame observation needs an id and a visual description")
        identity = item["id"]
        description = item.get("description")
        if identity in descriptions or not isinstance(description, str) or not description.strip():
            raise ValueError(f"Expected one nonempty description for {identity}")
        descriptions[identity] = _clean(description)
    if expected != descriptions.keys():
        raise ValueError("Review must cover exactly the extracted keyframe IDs")
    if any(sha256_file(frame["path"]) != frame["sha256"] for frame in state["frames"]):
        raise ValueError("An extracted keyframe changed before review")
    frames = [{**frame, "description": descriptions[frame["id"]]} for frame in state["frames"]]
    result = _stage(path, manifest, state["transcript"], frames)
    _write_state(path, result)
    return result


def check_media_output(
    manifest: dict[str, Any],
    outputs: list[str],
    *,
    verify_source: bool = False,
) -> None:
    """Enforce the transcript, final timeline page, and preserved image assets."""
    metadata = manifest["metadata"]
    if not metadata.get("media_kind"):
        return
    output = metadata.get("media_output")
    if not output or output not in outputs or not metadata.get("evidence_manifest"):
        raise ValueError("Complete native media preparation and include its staged timeline output")
    if verify_source:
        snapshot = manifest["items"][0]["source_path"]
        if sha256_file(snapshot) != metadata["source_version"]:
            raise ValueError("Media snapshot checksum changed")
    staged_page = Path(metadata["staged_pages"]) / f"{output}.md"
    if sha256_file(staged_page) != metadata["media_output_sha256"]:
        raise ValueError("The staged media timeline has changed")
    wiki = Path(metadata["wiki_dir"])
    assets = metadata["media_assets"]
    if metadata["media_kind"] == "video" and not assets:
        raise ValueError("A video requires preserved and reviewed keyframes")
    for asset, digest in assets.items():
        if sha256_file(wiki / asset) != digest:
            raise ValueError(f"Preserved media asset has changed: {asset}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    prepare_parser = actions.add_parser("prepare")
    prepare_parser.add_argument("todo", type=Path)
    prepare_parser.add_argument("--agent-name")
    prepare_parser.add_argument("--agent-profile")
    prepare_parser.add_argument(
        "--audio-agent", action=argparse.BooleanOptionalAction, default=None
    )
    prepare_parser.add_argument(
        "--visual-agent", action=argparse.BooleanOptionalAction, default=None
    )
    prepare_parser.add_argument("--transcript-provided", action="store_true")
    prepare_parser.add_argument("--chunk-seconds", type=float)
    transcript_parser = actions.add_parser("transcript")
    transcript_parser.add_argument("todo", type=Path)
    transcript_parser.add_argument("payload", type=Path)
    transcript_parser.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES)
    review_parser = actions.add_parser("review")
    review_parser.add_argument("todo", type=Path)
    review_parser.add_argument("payload", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            result = prepare(
                args.todo,
                audio_agent=args.audio_agent,
                visual_agent=args.visual_agent,
                transcript_provided=args.transcript_provided,
                chunk_seconds=args.chunk_seconds,
                agent_name=args.agent_name,
                agent_profile=args.agent_profile,
            )
        elif args.action == "transcript":
            result = transcript(args.todo, args.payload, max_frames=args.max_frames)
        else:
            result = review(args.todo, args.payload)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(2, f"Media compile: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
