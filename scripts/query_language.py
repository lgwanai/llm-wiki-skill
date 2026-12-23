"""No-model cross-language query bridge for compiled OKF knowledge.

The bridge learns names from page titles and explicit aliases. A small fallback glossary handles
common operational and education terms, and users can extend it through
``.wiki/query_lexicon.yaml`` without changing retrieval code.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

_BUILTIN_PAIRS: dict[str, tuple[str, ...]] = {
    "事故恢复": ("incident recovery",),
    "故障恢复": ("incident recovery", "failure recovery"),
    "事故处理": ("incident response",),
    "重试退避": ("retry backoff",),
    "重试": ("retry",),
    "水位标记": ("watermark", "recovery marker"),
    "水位线": ("watermark",),
    "恢复标记": ("recovery marker",),
    "运行手册": ("runbook",),
    "操作手册": ("runbook",),
    "应急手册": ("incident runbook",),
    "接口限流": ("API rate limit",),
    "接口限额": ("API rate limit",),
    "证据保留": ("evidence retention",),
    "审计日志": ("audit log",),
    "引用": ("citation",),
    "出处": ("citation", "source reference"),
    "工单": ("ticket",),
    "变更入口": ("change intake",),
    "发布冻结": ("release freeze",),
    "上线冻结": ("release freeze",),
    "灰度发布": ("canary release", "staged rollout"),
    "回滚审批": ("rollback approval",),
    "交付": ("deliver", "delivery", "deliverable", "deliverables"),
    "上线": ("rollout", "go live"),
    "移交": ("handoff", "handed off", "handover"),
    "知识点": ("knowledge point",),
    "前置知识": ("prerequisite",),
    "先修知识": ("prerequisite",),
    "同类题": ("similar question",),
    "试题": ("exam question",),
    "题目": ("question",),
    "易错点": ("common mistake",),
    "密度": ("density",),
    "质量": ("mass",),
    "体积": ("volume",),
    "并发读写": ("concurrent reads and writes",),
    "读写": ("read write",),
    "写入者": ("writer",),
    "读取者": ("reader",),
    "写入": ("write", "writing"),
    "读取": ("read", "reading"),
    "并发": ("concurrent", "concurrency"),
    "同时": ("at a time", "concurrently"),
    "超时": ("timeout", "time out"),
    "到期": ("expires", "expiry"),
    "等待": ("wait", "waiting"),
    "连接": ("connection",),
    "锁定": ("lock", "locked"),
    "返回": ("return", "returns"),
    "错误码": ("error code", "result code"),
    "错误": ("error",),
    "数据库": ("database",),
}

_QUESTION_FILLERS = (
    "请给出",
    "请说明",
    "请解释",
    "给出",
    "说明",
    "解释",
    "请问",
    "什么是",
    "是什么",
    "如何",
    "哪些",
    "哪个",
    "分别",
    "然后",
    "并且",
    "以及",
)
_LANGUAGE_PREFIX = re.compile(
    r"^\s*(?:(?:please\s+)?(?:answer\s+)?in\s+(?P<english>Chinese|English)(?:\s+please)?"
    r"\s*[,，:：]\s*|请?用(?P<chinese>中文|英文)回答\s*[,，:：。]?\s*)",
    re.I,
)


def answer_language(question: str) -> tuple[str, str]:
    """Separate an explicit output-language instruction from the lookup."""
    if match := _LANGUAGE_PREFIX.match(question):
        name = (match["english"] or match["chinese"]).casefold()
        return ("zh" if name in {"chinese", "中文"} else "en"), question[match.end():]
    return "", question


def _contains_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text))


def _contains_latin(text: str) -> bool:
    return bool(re.search(r"[a-zA-Z]", text))


def _as_strings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def _page_vocabulary(path: Path, parts: tuple[dict, str] | None = None) -> list[str]:
    if parts is not None:
        metadata, body = parts
        return _vocabulary(metadata, body)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    metadata: dict[str, Any] = {}
    if raw.startswith("---"):
        match = re.match(r"^---\s*\n(.*?)\n---", raw, flags=re.DOTALL)
        if match:
            try:
                parsed = yaml.load(
                    match.group(1), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader),
                ) or {}
                if isinstance(parsed, dict):
                    metadata = parsed
            except yaml.YAMLError:
                pass
    return _vocabulary(metadata, raw)


def _vocabulary(metadata: dict, body: str) -> list[str]:
    heading = re.search(r"^#\s+(.+)$", body, flags=re.MULTILINE)
    values: list[str] = []
    for key in ("title", "name", "aliases"):
        values.extend(_as_strings(metadata.get(key)))
    if heading:
        values.append(heading.group(1).strip())
    return list(dict.fromkeys(value for value in values if len(value) >= 2))


def _custom_pairs(glossary_path: Path) -> dict[str, list[str]]:
    if not glossary_path.is_file():
        return {}
    try:
        payload = yaml.safe_load(glossary_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    if isinstance(payload, dict) and isinstance(payload.get("terms"), dict):
        payload = payload["terms"]
    if not isinstance(payload, dict):
        return {}
    return {
        str(source).strip(): _as_strings(targets)
        for source, targets in payload.items()
        if str(source).strip() and _as_strings(targets)
    }


@lru_cache(maxsize=8)
def _language_pairs(
    pages_dir_text: str, glossary_path_text: str,
    pages_revision: str, glossary_revision: tuple[int, ...],
    page_paths: tuple[str, ...] | None = None,
) -> dict[str, tuple[str, ...]]:
    pages_dir = Path(pages_dir_text)
    forward: dict[str, list[str]] = {
        source: list(targets) for source, targets in _BUILTIN_PAIRS.items()
    }

    from okf import iter_concepts

    revisions = {}
    if page_paths is None:
        paths = iter_concepts(pages_dir) if pages_dir_text else []
    else:
        paths = [Path(path) for path in page_paths]
        if paths:
            from search import _focused_page, _page_snapshot

            _, revisions = _page_snapshot(pages_dir)
    for path in paths:
        revision = revisions.get(str(path))
        parts = _focused_page(str(path), pages_dir, revision).parts if revision else None
        vocabulary = _page_vocabulary(path, parts)
        cjk_values = [value for value in vocabulary if _contains_cjk(value)]
        latin_values = [
            value for value in vocabulary if _contains_latin(value) and not _contains_cjk(value)
        ]
        if not cjk_values or not latin_values:
            continue
        preferred_latin = latin_values[0]
        preferred_cjk = cjk_values[0]
        for value in cjk_values:
            forward.setdefault(value, []).append(preferred_latin)
        for value in latin_values:
            forward.setdefault(value, []).append(preferred_cjk)

    if glossary_path_text:
        for source, targets in _custom_pairs(Path(glossary_path_text)).items():
            forward.setdefault(source, []).extend(targets)

    # Built-in pairs are bidirectional too, but learned/custom mappings take
    # precedence through insertion order and phrase-length matching.
    for source, targets in list(forward.items()):
        for target in targets:
            forward.setdefault(target, []).append(source)
    return {source: tuple(dict.fromkeys(targets)) for source, targets in forward.items() if targets}


def _source_pattern(source: str) -> str:
    literal = re.escape(source)
    if source.isascii():
        return rf"(?<![a-zA-Z0-9]){literal}(?![a-zA-Z0-9])"
    return literal


def _keyword_variant(query: str, matches: list[tuple[str, str]]) -> str:
    translated = query
    targets: list[str] = []
    for source, target in matches:
        translated = re.sub(
            _source_pattern(source), lambda _: f" {target} ", translated, flags=re.IGNORECASE
        )
        targets.append(target)
    for filler in _QUESTION_FILLERS:
        translated = translated.replace(filler, " ")
    remaining_ascii = re.findall(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", translated)
    translated_tokens = [
        token for target in targets for token in re.findall(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", target)
    ]
    ordered = list(dict.fromkeys(translated_tokens + remaining_ascii))
    return " ".join(ordered).strip()


def cross_language_variants(
    query: str,
    pages_dir: str | Path | None,
    glossary_path: str | Path | None = None,
    limit: int = 3,
    *,
    page_paths: tuple[str, ...] | None = None,
    include_keywords: bool = True,
) -> list[str]:
    """Return controlled cross-language keyword variants for one query."""
    if pages_dir is None:
        root, revision = "", ""
        glossary = Path(glossary_path) if glossary_path else None
    else:
        if page_paths == ():
            # This call uses the built-in pairs and glossary without page aliases.
            root, revision = str(Path(pages_dir).resolve()), ""
        else:
            from search import _pages_signature

            root, revision = _pages_signature(pages_dir)
        glossary = (
            Path(glossary_path) if glossary_path else Path(root).parent / "query_lexicon.yaml"
        )
    if glossary is None:
        pairs = _language_pairs(root, "", revision, (), page_paths)
    else:
        try:
            stat = glossary.stat()
            glossary_revision = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
        except OSError:
            glossary_revision = ()
        pairs = _language_pairs(
            root, str(glossary.resolve()), revision, glossary_revision, page_paths
        )
    matches: list[tuple[str, str]] = []
    mixed_query = _contains_cjk(query)
    for source in sorted(pairs, key=len, reverse=True):
        match = re.search(_source_pattern(source), query, flags=re.IGNORECASE)
        if not match:
            continue
        if mixed_query and re.fullmatch(r"[A-Z][A-Z0-9]{2,}", match[0]):
            continue
        target = next(
            (
                candidate
                for candidate in pairs[source]
                if _contains_cjk(candidate) != _contains_cjk(source)
            ),
            "",
        )
        if target:
            matches.append((source, target))
    if not matches:
        return []

    # Do not translate a shorter phrase inside a longer phrase already used.
    selected: list[tuple[str, str]] = []
    occupied_sources: list[str] = []
    for source, target in matches:
        if any(source in longer for longer in occupied_sources):
            continue
        selected.append((source, target))
        occupied_sources.append(source)

    replaced = query
    for source, target in selected:
        replacement = f" {target} " if _contains_cjk(source) and target.isascii() else target
        replaced = re.sub(_source_pattern(source), lambda _: replacement, replaced, flags=re.I)
    variants = [re.sub(r"\s+", " ", replaced).strip()]
    if include_keywords:
        variants.append(_keyword_variant(query, selected))
    return list(dict.fromkeys(variant for variant in variants if variant and variant != query))[
        :limit
    ]
