"""Persist confirmed media input capabilities for each host Agent profile."""

from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if __package__:
    from .source_versions import atomic_bytes, json_bytes, publication_write, read_json
else:
    from source_versions import atomic_bytes, json_bytes, publication_write, read_json

CONFIG_NAME = "agent_capabilities.json"


@dataclass(frozen=True)
class AgentProfile:
    name: str
    profile: str


def resolve_agent(
    name: str | None = None,
    profile: str | None = None,
) -> AgentProfile | None:
    """Use the caller's host identity, never infer it from a model's name."""
    name = name if name is not None else os.environ.get("LLM_WIKI_AGENT_NAME", "")
    profile = profile if profile is not None else os.environ.get("LLM_WIKI_AGENT_PROFILE", "")
    name = " ".join(unicodedata.normalize("NFC", name).split()).casefold()
    profile = " ".join(unicodedata.normalize("NFC", profile).split())
    if not name:
        if profile:
            raise ValueError("An Agent profile requires --agent-name or LLM_WIKI_AGENT_NAME")
        return None
    if len(name) > 128 or len(profile) > 256:
        raise ValueError("Use a short Agent name and profile label")
    return AgentProfile(name, profile)


def _profiles(path: Path) -> dict[str, Any]:
    stored = read_json(path)
    if stored == {}:
        return {}
    if (
        not isinstance(stored, dict)
        or stored.get("version") != 1
        or not isinstance(stored.get("agents"), dict)
    ):
        raise ValueError(f"Invalid Agent capabilities configuration: {path}")
    agents = stored["agents"]
    if any(
        not isinstance(profiles, dict)
        or any(not isinstance(capabilities, dict) for capabilities in profiles.values())
        for profiles in agents.values()
    ):
        raise ValueError(f"Invalid Agent profiles: {path}")
    return agents


def capabilities_for(wiki: Path, agent: AgentProfile | None) -> dict[str, bool]:
    """Return only confirmed booleans for an exact name and profile."""
    if agent is None:
        return {}
    entry = _profiles(wiki / CONFIG_NAME).get(agent.name, {}).get(agent.profile, {})
    return {key: entry[key] for key in ("audio", "image") if isinstance(entry.get(key), bool)}


def remember_capabilities(
    wiki: Path,
    agent: AgentProfile,
    *,
    audio: bool | None = None,
    image: bool | None = None,
) -> dict[str, bool]:
    """Merge confirmed results without erasing other inputs or other profiles."""
    path = wiki / CONFIG_NAME
    with publication_write(wiki):
        agents = _profiles(path)
        capabilities = agents.setdefault(agent.name, {}).setdefault(agent.profile, {})
        for key, value in (("audio", audio), ("image", image)):
            if value is not None:
                capabilities[key] = value
        atomic_bytes(path, json_bytes({"version": 1, "agents": agents}))
        return dict(capabilities)
