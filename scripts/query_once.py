#!/usr/bin/env python3
"""Run a cited, extractive Wiki query with one Codex synthesis turn."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from time import monotonic
from typing import Any

import query
from config import get_project_root, get_wiki_dir
from query_cache import QueryWorkerDisconnectedError, query_with_cached_index, start_query_worker

if __package__:
    from .query_once_evidence import (
        INSTRUCTIONS,
        build_packet,
        exact_table_answer,
        indexed_task,
        render_selection,
        selected_passages,
    )
else:
    from query_once_evidence import (
        INSTRUCTIONS,
        build_packet,
        exact_table_answer,
        indexed_task,
        render_selection,
        selected_passages,
    )

_SHELL_KINDS = {"commandExecution", "mcpToolCall", "dynamicToolCall", "fileChange", "webSearch"}


class CodexSelector:
    """Keep the user's authenticated Codex connection ready between questions."""

    def __init__(self) -> None:
        self.process: subprocess.Popen[bytes] | None = None
        self.sequence = 0
        self.thread = ""

    def __enter__(self) -> CodexSelector:
        return self

    def __exit__(self, *_: object) -> None:
        if self.process is None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None:
                stream.close()

    def _send(self, method: str, params: dict, *, notification: bool = False) -> int:
        self.sequence += 1
        message = {"method": method, "params": params}
        if not notification:
            message["id"] = self.sequence
        assert self.process is not None and self.process.stdin is not None
        self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        self.process.stdin.flush()
        return self.sequence

    def _receive(self) -> dict[str, Any]:
        assert self.process is not None and self.process.stdout is not None
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("The Codex connection closed during Wiki query.")
        return json.loads(line)

    def _request(self, method: str, params: dict) -> dict:
        request = self._send(method, params)
        while (message := self._receive()).get("id") != request:
            pass
        if "error" in message:
            raise RuntimeError(f"Codex {method} failed: {message['error']['message']}")
        return message["result"]

    def start(self, *, instructions: str = INSTRUCTIONS, standard: bool = False) -> None:
        executable = shutil.which("codex")
        if not executable:
            raise RuntimeError("The authenticated Codex CLI is required for single-pass answers.")
        self.process = subprocess.Popen(
            [
                executable, "app-server", "--disable", "apps", "--disable", "plugins",
                "--disable", "remote_plugin", "--disable", "shell_tool",
                "--disable", "skill_mcp_dependency_install", "-c", "features.codex_hooks=false",
            ],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self._request("initialize", {
            "clientInfo": {"name": "llm-wiki-query-once", "version": "1.0"},
        })
        self._send("initialized", {}, notification=True)
        cwd = str(get_project_root())
        config = self._request("config/read", {"cwd": cwd, "includeLayers": False})
        servers = config["config"].get("mcp_servers") or {}
        thread = self._request("thread/start", {
            "cwd": cwd, "approvalPolicy": "never", "sandbox": "read-only",
            "ephemeral": True, "baseInstructions": instructions,
            "developerInstructions": instructions,
            **({"serviceTier": "default"} if standard else {}),
            "config": {"mcp_servers": {name: {"enabled": False} for name in servers}},
        })
        if standard and thread.get("serviceTier") != "default":
            raise RuntimeError("Standard tier unavailable for source review")
        self.thread = thread["thread"]["id"]

    def select(
        self, prompt: str, *, thread_id: str | None = None, effort: str | None = "low",
        service_tier: str | None = None,
    ) -> str:
        thread = thread_id or self.thread
        request = {
            "threadId": thread,
            "input": [{"type": "text", "text": prompt, "text_elements": []}],
        }
        if effort:
            request["effort"] = effort
        if service_tier:
            request["serviceTierForTurn"] = service_tier
        turn = self._request("turn/start", request)["turn"]["id"]
        answer = ""
        try:
            while True:
                message = self._receive()
                params = message.get("params", {})
                if params.get("threadId") != thread:
                    continue
                method = message.get("method")
                if method == "turn/completed" and params["turn"]["id"] == turn:
                    if params["turn"]["status"] != "completed":
                        raise RuntimeError("The Codex synthesis turn did not complete.")
                    return answer
                if params.get("turnId") != turn:
                    continue
                if method == "error" and not params.get("willRetry"):
                    raise RuntimeError(params["error"]["message"])
                if method not in {"item/started", "item/completed"}:
                    continue
                item = params["item"]
                if item["type"] in _SHELL_KINDS:
                    raise RuntimeError("The selection turn attempted an additional tool call.")
                if (
                    method == "item/completed" and item["type"] == "agentMessage"
                    and item.get("phase") != "commentary"
                ):
                    answer = item["text"]
        except RuntimeError:
            self._send("turn/interrupt", {"threadId": thread, "turnId": turn})
            raise


def answer_once(question: str, host: CodexSelector, started: float) -> dict:
    """Retrieve, select once, verify the original evidence, and return a complete answer."""
    wiki_dir = get_wiki_dir().resolve()
    if not wiki_dir.is_dir():
        raise ValueError(f"Wiki directory not found: {wiki_dir}")
    task = indexed_task(question, wiki_dir)
    route = "source_index" if task else "hybrid"
    handoff = ""
    if task is None:
        options = {
            "query": question, "mode": "agent", "interactive_search": True,
            "indexed_dialogue": False,
        }
        try:
            result = query_with_cached_index(options, None)
        except QueryWorkerDisconnectedError:
            result = None
        if result is None:
            result = query.query_wiki(**options)
        if result.get("direct_answer"):
            return {
                "answer": result["answer"], "verification": result["verification"],
                "retrieval_route": "exact",
                "retrieval_seconds": monotonic() - started, "synthesis_seconds": 0.0,
                "preparation_seconds": 0.0, "verification_seconds": 0.0,
                "total_seconds": monotonic() - started,
            }
        if not result.get("answer_task"):
            raise ValueError("No evidence was found for this query.")
        task_path = Path(result["answer_task"])
        try:
            task = json.loads(task_path.read_text(encoding="utf-8"))
        finally:
            task_path.unlink(missing_ok=True)
        handoff = result["answer"]
    retrieval = monotonic() - started
    if any(task.get(key) for key in ("temporal", "code_dispatch", "calculation")):
        raise ValueError("This question requires the standard Wiki evidence verifier.")
    if route == "source_index" and (exact := exact_table_answer(task)):
        verification_start = monotonic()
        output = render_selection(task, exact, get_project_root(), wiki_dir)
        output.update(
            retrieval_route="exact_table", retrieval_seconds=retrieval,
            preparation_seconds=verification_start - started - retrieval,
            synthesis_seconds=0.0, verification_seconds=monotonic() - verification_start,
            total_seconds=monotonic() - started,
        )
        return output
    prompt, packet = build_packet(task, handoff)
    if not packet:
        raise ValueError("No usable source excerpts were found for this query.")
    model_start = monotonic()
    if not host.thread:
        host.start()
    selection = host.select(prompt)
    verification_start = monotonic()
    output = render_selection(
        task, selected_passages(selection, packet), get_project_root(), wiki_dir,
    )
    if not output["answer"]:
        raise ValueError("The selected evidence was insufficient to answer the question.")
    output.update(
        retrieval_route=route, retrieval_seconds=retrieval,
        preparation_seconds=model_start - started - retrieval,
        synthesis_seconds=verification_start - model_start,
        verification_seconds=monotonic() - verification_start,
        total_seconds=monotonic() - started,
    )
    return output


def run(question: str | None, *, json_output: bool) -> None:
    submitted = monotonic()
    with CodexSelector() as host:
        if question is None:
            # Initialize the host before announcing readiness and accepting questions.
            start_query_worker()
            host.start()
            host.select("Connection check before accepting Wiki questions. Reply READY.")
            print("Wiki ready.", file=sys.stderr, flush=True)
        questions = [question] if question is not None else sys.stdin
        for entry in questions:
            if not (entry := entry.strip()):
                continue
            started = submitted if question is not None else monotonic()
            try:
                output = answer_once(entry, host, started)
            except (TimeoutError, ValueError, RuntimeError, OSError) as exc:
                output = {"error": str(exc), "total_seconds": monotonic() - started}
            if json_output:
                print(json.dumps(output, ensure_ascii=False), flush=True)
            else:
                print(output.get("answer") or output["error"], flush=True)
            if question is not None and "error" in output:
                raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("question", nargs="?")
    parser.add_argument("--json", action="store_true", help="Write one result object per question.")
    args = parser.parse_args()
    run(args.question, json_output=args.json)


if __name__ == "__main__":
    main()
