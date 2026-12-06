"""Source snapshots, locators, and the reverse dependency walk."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tokenize
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

try:
    from ..source_versions import strip_secrets
except ImportError:
    from source_versions import strip_secrets

CODE_EXTENSIONS = frozenset(
    ".py .pyi .js .jsx .mjs .cjs .ts .tsx .go .rs .java .kt .kts .scala "
    ".c .h .cc .hh .cpp .hpp .cxx .hxx .cs .rb .php .swift .sql .sh .bash .zsh "
    ".lua .r .dart .ex .exs .erl .hs .vue .svelte .css .scss .less .ps1 .bat".split()
)
IGNORED_DIRECTORIES = frozenset(
    "node_modules vendor third_party __pycache__ site-packages build dist target "
    "__pypackages__ venv _build".split()
)
Graph: TypeAlias = dict[str, dict]


@dataclass(frozen=True, order=True)
class Span:
    path: str
    start: int
    end: int
    symbol: str

    @property
    def locator(self) -> str:
        end = f"-L{self.end}" if self.end != self.start else ""
        return f"{self.path}:L{self.start}{end}"


@dataclass(frozen=True)
class Source:
    text: str
    lines: tuple[str, ...]

    @classmethod
    def from_path(cls, path: Path) -> Source:
        raw = path.read_bytes()
        encoding = (
            tokenize.detect_encoding(io.BytesIO(raw).readline)[0]
            if path.suffix.lower() in {".py", ".pyi"}
            else "utf-8-sig"
        )
        try:
            source = raw.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeError as exc:
            raise ValueError(f"Cannot decode source file {path}: {exc}") from exc
        if "\0" in source:
            raise ValueError(f"Source file contains NUL bytes: {path}")
        clean = strip_secrets(source, preserve_lines=True)
        physical_lines = clean.split("\n")
        if physical_lines[-1] == "":
            physical_lines.pop()
        return cls(clean, tuple(physical_lines))

    def excerpt(self, span: Span) -> str:
        return "\n".join(self.lines[span.start - 1 : span.end])


def digest(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def eligible_files(path: Path, wiki: Path, depth: int | None) -> list[Path]:
    """Return the source code files in the requested scope."""
    if depth is not None and depth < 0:
        raise ValueError("--depth must be >= 0")
    if path.is_file():
        return [path] if path.suffix.lower() in CODE_EXTENSIONS else []
    files = []

    def fail(error: OSError) -> None:
        raise error

    for root, dirs, names in os.walk(path, onerror=fail):
        folder = Path(root)
        level = len(folder.relative_to(path).parts)
        dirs[:] = sorted(
            name
            for name in dirs
            if (depth is None or level < depth)
            and not name.startswith(".")
            and name not in IGNORED_DIRECTORIES
            and not (folder / name).is_symlink()
            and (folder / name).resolve() != wiki.resolve()
        )
        for name in sorted(names):
            child = folder / name
            if name.startswith(".") or child.is_symlink() or not child.is_file():
                continue
            suffix = child.suffix.lower()
            if suffix in CODE_EXTENSIONS:
                files.append(child)
    return sorted(files)


def impacted(previous: Graph, current: Graph) -> dict[str, str]:
    """Map each affected vertex to the changed dependency that reached it."""
    callers: dict[str, set[str]] = defaultdict(set)
    for graph in (previous, current):
        for caller, node in graph.items():
            for callee in node["callees"]:
                callers[callee].add(caller)
    changed = sorted(
        key for key in previous.keys() | current.keys() if previous.get(key) != current.get(key)
    )
    origins = {key: key for key in changed}
    queue = deque(changed)
    while queue:
        callee = queue.popleft()
        for caller in sorted(callers[callee]):
            if caller not in origins:
                origins[caller] = origins[callee]
                queue.append(caller)
    return origins
