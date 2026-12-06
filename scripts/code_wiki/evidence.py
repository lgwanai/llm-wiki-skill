"""Encode code snapshots and derive verifiable path-and-line evidence."""

from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import Any

from .model import Source, Span


def encode_snapshot(
    sources: dict[str, Source],
    spans: set[Span],
    routes: dict[Span, list[dict]],
) -> str:
    return json.dumps(
        {
            "files": {path: source.text for path, source in sources.items()},
            "spans": [
                [span.path, span.start, span.end, span.symbol, routes.get(span)]
                for span in sorted(spans)
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def evidence_units(content: str) -> list[dict[str, Any]]:
    snapshot = json.loads(content)
    files = {path: text.split("\n") for path, text in snapshot["files"].items()}
    for lines in files.values():
        if lines[-1] == "":
            lines.pop()
    units = []
    for path, start, end, symbol, routes in snapshot["spans"]:
        parts = PurePosixPath(path).parts
        if (
            not parts
            or ".." in parts
            or path.startswith("/")
            or any(c in path for c in "\r\n")
            or not 1 <= start <= end <= len(files[path])
        ):
            raise ValueError(f"Invalid code evidence span in {path!r}")
        span = Span(path, start, end, symbol)
        units.append(
            {
                "locator_type": "code",
                "locator": span.locator,
                "page_number": None,
                "code_locator": {
                    "path": path,
                    "start_line": start,
                    "end_line": end,
                    "symbol": symbol,
                },
                "code_routes": routes,
                "text": "\n".join(files[path][start - 1 : end]),
            }
        )
    locators = {unit["locator"] for unit in units}
    for unit in units:
        for route in unit["code_routes"] or ():
            if route["site"] not in locators or not locators.issuperset(route.get("evidence", ())):
                raise ValueError("Code call evidence refers to a missing source locator")
    return units
