"""Resolve and rebase local Markdown image references."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from html import unescape
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

_DESTINATION = r"(?:<[^<>\n]+>|(?:\\.|\([^()\n]*\)|[^\s()<>\\])+?)"
_TITLE = r'''(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?'''
_INLINE_IMAGE = re.compile(
    rf"(?<!\\)!\[(?P<alt>(?:\\.|[^\]\\\n])*)\]\([ \t]*(?P<target>{_DESTINATION}){_TITLE}[ \t]*\)"
)
_HTML_IMAGE = re.compile(r"<img\b(?:[^'\">]|\"[^\"]*\"|'[^']*')*>", re.I)
_REFERENCE_DEFINITION = re.compile(
    rf"^ {{0,3}}\[(?P<id>[^\]\n]+)\]:[ \t]+(?P<target>{_DESTINATION}){_TITLE}[ \t]*$", re.M
)
_REFERENCE_IMAGE = re.compile(r"(?<!\\)!\[(?P<alt>[^\]\n]*)\](?:\[(?P<id>[^\]\n]*)\]|(?!\(|\[))")
_CODE = re.compile(
    r"^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n(?:.*\n)*?^ {0,3}(?P=fence)[`~]*[ \t]*$"
    r"|(?P<ticks>`+)[^`\n]*?(?P=ticks)",
    re.M,
)


def relative_markdown_target(path: Path, base_dir: Path) -> str:
    """Encode a file link relative to a document directory or chat workspace."""
    relative = Path(os.path.relpath(path, base_dir)).as_posix()
    prefix = "" if relative.startswith("../") else "./"
    return prefix + quote(relative, safe="/")


def local_image_target(target: str) -> Path | None:
    """Decode a local image destination. Remote and inline images need no rebasing."""
    target = unescape(target.strip().removeprefix("<").removesuffix(">"))
    target = re.sub(r"\\([() #])", r"\1", target)
    if re.match(r"^[a-zA-Z]:[/\\]", target):
        return Path(unquote(target))
    try:
        parts = urlsplit(target)
    except ValueError:
        return None
    if parts.scheme not in {"", "file"} or parts.netloc not in {"", "localhost"}:
        return None
    return Path(unquote(parts.path)).expanduser()


def _html_attribute(tag: str, name: str) -> re.Match[str] | None:
    pattern = rf"\s{name}\s*=\s*(?P<quote>['\"]?)(?P<value>[^\n]*?)(?P=quote)(?=\s|/?>)"
    return re.search(pattern, tag, re.I)


def rewrite_markdown_images(text: str, rewrite: Callable[[str, str], str | None]) -> str:
    """Rewrite image destinations, preserving captions, code and non-image links."""
    code = [match.span() for match in _CODE.finditer(text)]

    def in_code(match: re.Match[str]) -> bool:
        return any(start <= match.start() < end for start, end in code)

    def replace_inline(match: re.Match[str]) -> str:
        alt, target = match["alt"], match["target"]
        new = rewrite(target, alt)
        if new is None:
            return "" if not alt.strip() else f"*图片缺失：{alt}*"
        start, end = (position - match.start() for position in match.span("target"))
        return match[0][:start] + new + match[0][end:]

    def replace_html(match: re.Match[str]) -> str:
        src = _html_attribute(match[0], "src")
        if not src:
            return match[0]
        caption = _html_attribute(match[0], "alt")
        alt = caption["value"] if caption else ""
        new = rewrite(src["value"], alt)
        if new is None:
            return "" if alt.strip().casefold() in {"", "image"} else unescape(alt)
        start, end = src.span("value")
        return match[0][:start] + new + match[0][end:]

    def normalize_label(value: str) -> str:
        return " ".join(value.casefold().split())

    definitions: dict[str, re.Match[str]] = {}
    for match in _REFERENCE_DEFINITION.finditer(text):
        if not in_code(match):
            definitions.setdefault(normalize_label(match["id"]), match)

    def replace_reference(match: re.Match[str]) -> str:
        definition = definitions.get(normalize_label(match["id"] or match["alt"]))
        if not definition:
            return match[0]
        alt = match["alt"]
        new = rewrite(definition["target"], alt)
        if new is None:
            return "" if not alt.strip() else f"*图片缺失：{alt}*"
        if new == definition["target"]:
            return match[0]
        title = text[definition.end("target") : definition.end()]
        return f"![{alt}]({new}{title})"

    edits = []
    for pattern, replace in (
        (_INLINE_IMAGE, replace_inline),
        (_HTML_IMAGE, replace_html),
        (_REFERENCE_IMAGE, replace_reference),
    ):
        edits.extend(
            (match.start(), match.end(), replace(match))
            for match in pattern.finditer(text)
            if not in_code(match)
        )
    cursor = 0
    pieces = []
    for start, end, replacement in sorted(edits):
        if start >= cursor:
            pieces.extend((text[cursor:start], replacement))
            cursor = end
    return "".join([*pieces, text[cursor:]])
