#!/usr/bin/env python3
"""Time untagged Codex questions through delivery of the complete cited answer."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from time import monotonic_ns, perf_counter
from urllib.parse import unquote

from benchmark_knowledge import _latency, _lines
from query_display import VERIFIED_REPLY_HEADER
from query_once import CodexSelector
from wiki_dialogue import WikiDialogue

_DEFAULT_CASES = Path(__file__).resolve().parents[1] / "evals/knowledge_benchmarks/fde.jsonl"
_STANDARD_TIER = "default"
_LINK = re.compile(r"\]\((\./[^)\n]+)\)")
_HOOK_SEPARATOR = "-----BEGIN VERIFIED WIKI MARKDOWN-----\n"
_JIEBA_STARTUP = re.compile(
    r"^.*?Prefix dict has been built successfully\.\n",
    re.DOTALL,
)
_PYENV_STARTUP = re.compile(r"\A(?:pyenv: cannot rehash: [^\n]*\n)+")


def _normalized(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _audit(answer: str, proof: str, case: dict, project: Path) -> dict:
    links = [unquote(path.split("#", 1)[0]) for path in _LINK.findall(answer)]
    missing = [fact for fact in case["facts"] if _normalized(fact) not in _normalized(answer)]
    resolved = []
    broken = []
    for link in links:
        try:
            path = (project / link).resolve(strict=True)
            if not path.is_file() or not path.is_relative_to(project):
                broken.append(link)
            else:
                resolved.append(path.relative_to(project).as_posix())
        except (OSError, RuntimeError):
            broken.append(link)
    missing_sources = [marker for marker in case["sources"]
                       if not any(marker in path for path in resolved)]
    verified = bool(proof and _normalized(proof) == _normalized(answer))
    return {
        "passed": bool(verified and links and not (broken or missing or missing_sources)),
        "verified_body": verified,
        "exact_markdown": bool(proof and proof.strip() == answer.strip()),
        "citations": links,
        "resolved_citations": resolved,
        "broken": broken,
        "missing_facts": missing,
        "missing_sources": missing_sources,
    }


def _command_proof(item: dict) -> str:
    output = item.get("aggregatedOutput") or ""
    if item.get("exitCode") != 0 or "query.py" not in item.get("command", ""):
        return ""
    if match := re.search(r"(?m)^Verification: pass[ \t]*$", output):
        header = VERIFIED_REPLY_HEADER + "\n"
        body = output[: match.start()]
        if header in body:
            return body.split(header, 1)[1].strip()
        body = body.rsplit("\nOutput:\n", 1)[-1].removeprefix("Output:\n")
        if "Building prefix dict from the default dictionary ..." in body:
            body = _JIEBA_STARTUP.sub("", body, count=1)
        return _PYENV_STARTUP.sub("", body, count=1).strip()
    if "--verify-agent-answer" in item.get("command", "") and "{" in output:
        try:
            result, _ = json.JSONDecoder().raw_decode(output[output.index("{") :])
            if result["verification"]["status"] == "pass":
                return result.get("answer", "")
        except (ValueError, KeyError, TypeError):
            pass
    return ""


def _turn(host: CodexSelector, question: str) -> dict:
    started = perf_counter()
    request = host._send(
        "turn/start",
        {
            "threadId": host.thread,
            "input": [{"type": "text", "text": question, "text_elements": []}],
            "serviceTierForTurn": _STANDARD_TIER,
        },
    )
    answer, proof, commands = "", "", 0
    tool_outputs = []
    command_started: dict[str, float] = {}
    message_first_delta: dict[str, float] = {}
    prompt_hooks = []
    complete_ms = None
    proof_ready_ms = None
    final_visible_ms = None
    while True:
        message = host._receive()
        method = message.get("method")
        params = message.get("params", {})
        if message.get("id") == request and "error" in message:
            raise RuntimeError(message["error"]["message"])
        if params.get("threadId") != host.thread:
            continue
        if method == "hook/completed" and params["run"]["eventName"] == "userPromptSubmit":
            prompt_hooks.append(params["run"].get("status"))
            for entry in params["run"]["entries"]:
                if _HOOK_SEPARATOR in entry["text"]:
                    proof = entry["text"].split(_HOOK_SEPARATOR, 1)[1]
                    proof_ready_ms = (perf_counter() - started) * 1000
        if method == "item/started" and params["item"]["type"] == "commandExecution":
            command_started[params["item"]["id"]] = perf_counter()
        if method == "item/agentMessage/delta" and params.get("delta"):
            message_first_delta.setdefault(params["itemId"], (perf_counter() - started) * 1000)
        if method == "item/completed":
            item = params["item"]
            if item["type"] == "commandExecution":
                commands += 1
                if verified := _command_proof(item):
                    proof = verified
                    proof_ready_ms = (perf_counter() - started) * 1000
                tool_outputs.append(
                    {
                        "command": item.get("command"),
                        "status": item.get("exitCode"),
                        "output": item.get("aggregatedOutput"),
                        "duration_ms": item.get("durationMs"),
                        "since_submit_ms": round((perf_counter() - started) * 1000, 2),
                        "started_ms": round(
                            (command_started.get(item["id"], started) - started) * 1000, 2
                        ),
                    }
                )
            elif item["type"] == "agentMessage" and item.get("phase") != "commentary":
                answer = item["text"]
                complete_ms = (perf_counter() - started) * 1000
                final_visible_ms = message_first_delta.get(item["id"])
        if method == "turn/completed":
            return {
                "answer": answer,
                "proof": proof,
                "tool_calls": commands,
                "tool_outputs": tool_outputs,
                "prompt_hooks": prompt_hooks,
                "first_command_ms": (
                    (min(command_started.values()) - started) * 1000 if command_started else None
                ),
                "proof_ready_ms": proof_ready_ms,
                "final_visible_ms": final_visible_ms,
                "after_proof_ms": (
                    complete_ms - proof_ready_ms
                    if complete_ms is not None and proof_ready_ms is not None
                    and proof_ready_ms <= complete_ms else None
                ),
                "complete_ms": complete_ms,
                "turn_ms": (perf_counter() - started) * 1000,
                "status": params["turn"]["status"],
            }


class _Transcript(io.StringIO):
    """Capture the same Markdown written to the client output stream."""

    def write(self, text: str) -> int:
        sys.stdout.write(text)
        return super().write(text)

    def flush(self) -> None:
        sys.stdout.flush()
        super().flush()


def _client_turn(client: WikiDialogue, question: str) -> dict:
    """Measure actual flushed Markdown separately from the host's final message."""
    started = monotonic_ns()
    stream = _Transcript()
    client.stream = stream
    proof = ""
    receipt_ms = None
    receipt = ""
    commands = []

    def observe(event: dict) -> None:
        nonlocal proof, receipt, receipt_ms
        now = (monotonic_ns() - started) / 1e6
        local = event["method"] == "wiki/localCommand"
        if not local and event["method"] != "item/completed":
            return
        item = event["params"] if local else event["params"]["item"]
        if local or item["type"] == "commandExecution":
            commands.append({"command": item["command"], "since_submit_ms": now,
                             "duration_ms": item.get("durationMs"), "status": item["exitCode"],
                             "local": local})
            if verified := _command_proof(item):
                proof = verified
        elif item["type"] == "agentMessage" and item.get("phase") != "commentary":
            receipt = item["text"]
            receipt_ms = now

    client.ask(question, observe)
    turn_ms = (monotonic_ns() - started) / 1e6
    complete = (client.displayed_ns - started) / 1e6 if client.displayed_ns else turn_ms
    proof_ready = (client.verified_ns - started) / 1e6 if client.verified_ns else None
    return {
        "answer": stream.getvalue().rstrip("\n"), "proof": proof,
        "direct": proof_ready is not None, "complete_ms": complete,
        "after_proof_ms": complete - proof_ready if proof_ready is not None else None,
        "proof_ready_ms": proof_ready, "turn_ms": turn_ms, "host_message": receipt,
        "host_message_ms": receipt_ms, "tool_outputs": commands, "tool_calls": len(commands),
        "reader_calls": client.model_calls, "reader_ms": client.model_ms,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("--cases", type=Path, default=_DEFAULT_CASES)
    parser.add_argument("--only", action="append", default=[])
    delivery = parser.add_mutually_exclusive_group()
    delivery.add_argument("--agent-stream", action="store_true",
                          help="Normal Agent input with a signed output stream")
    delivery.add_argument("--direct-client", action="store_true",
                        help="Measure the interactive Wiki client separately from native chat")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh"))
    parser.add_argument("--cold", action="store_true",
                        help="Submit the first question without a model connection check")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    project = args.project.resolve()
    cases = [row for row in _lines(args.cases) if not args.only or row["id"] in args.only]
    if not project.is_dir() or not cases or (set(args.only) - {row["id"] for row in cases}):
        parser.error("Use an existing Wiki project and known case IDs")
    command = ["codex", "app-server", "-c", f"service_tier={json.dumps(_STANDARD_TIER)}"]
    if args.effort:
        command += ["-c", f"model_reasoning_effort={json.dumps(args.effort)}"]
    for name in ("LLM_WIKI_TAXONOMY", "LLM_WIKI_TAXONOMY_TRACE"):
        if name in os.environ:
            command += ["-c", f"shell_environment_policy.set.{name}={json.dumps(os.environ[name])}"]
    opening = perf_counter()
    client = args.direct_client or args.agent_stream
    with WikiDialogue(io.StringIO()) if client else CodexSelector() as host:
        if isinstance(host, WikiDialogue):
            thread = host.start_dialogue(
                project, effort=args.effort, direct=args.direct_client,
                agent_stream=args.agent_stream,
            )
            run_turn = _client_turn
        else:
            host.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            host._request(
                "initialize", {"clientInfo": {"name": "wiki-dialogue-benchmark", "version": "1"}}
            )
            host._send("initialized", {}, notification=True)
            thread = host._request("thread/start", {
                "cwd": str(project), "ephemeral": True, "serviceTier": _STANDARD_TIER,
            })
            host.thread = thread["thread"]["id"]
            run_turn = _turn
        if thread.get("serviceTier") != _STANDARD_TIER:
            raise RuntimeError(f"Expected Standard speed, got {thread.get('serviceTier')!r}")
        startup_ms = (perf_counter() - opening) * 1000
        print("Codex service tier:", thread["serviceTier"], flush=True)
        check = None if args.cold else _turn(host, "请只回复 READY。")
        rows = []
        for case in cases:
            result = run_turn(host, case["question"])
            proof = result.pop("proof")
            audit = _audit(result["answer"], proof, case, project)
            rows.append({"id": case["id"], "question": case["question"], **result, "audit": audit})
            print(case["id"], result["complete_ms"], audit["passed"], flush=True)
    times = [row["complete_ms"] for row in rows if row["complete_ms"] is not None]
    report = {
        "delivery": ("signed_agent_stream" if args.agent_stream else
                     "wiki_client" if args.direct_client else "native_agent_message"),
        "startup_ms": startup_ms, "connection_check_ms": check["turn_ms"] if check else None,
        "reader_setup_ms": host.reader_setup_ms if args.direct_client else None,
        "model": thread.get("model"),
        "effort": thread.get("reasoningEffort"),
        "service_tier": thread["serviceTier"],
        "questions": len(rows),
        "verified": sum(row["audit"]["passed"] for row in rows),
        "verified_under_10s": sum(
            row["audit"]["passed"] and row["complete_ms"] is not None and row["complete_ms"] < 10000
            for row in rows
        ),
        "latency_ms": _latency(times),
        "rows": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if report["verified"] != len(rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
