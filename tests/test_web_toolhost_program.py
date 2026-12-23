"""What `jarvis-web tools` says of a request's tools, next to what Python says."""

import json
import random
from typing import TYPE_CHECKING, Any

import pytest
from web_tools_hosts import PYTHON, RUST, Profile, Tools, require_programs

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

CHAT = {
    "max_seconds": (0, 60, 900.5, -1, "9", True),
    "max_steps": (3, 500),
    "max_tool_calls": (7, 10**8),
    "reply_tokens": (256, 1000, 4096),
    "tool_text_chars": (1500, 3000, 12000),
    "memory_tokens": (None, 9000),
    "auto_compact_percent": (0, 70, 101),
    "thinking_tokens": (100, 4000),
    "response_format": ("concise", "normal", "verbose", "loud"),
    "tools": ("routed",),
}
CLASSES = (
    "browser_preview",
    "calculate",
    "memory_search",
    "read_file",
    "remember",
    "run_command",
    "search_transcripts",
    "set_owner_details",
    "site_manage",
    "web_search",
    "write_file",
)
STYLES = ("like a pirate", 'with "quotes" and {braces}', "")


def _some(dice: random.Random, of: Mapping[str, tuple[object, ...]]) -> dict[str, object]:
    return {name: dice.choice(values) for name, values in of.items() if dice.random() < 0.4}


def _config(dice: random.Random) -> str:
    lines = list[str]()
    persona = {
        "name": ("Ada", "Jarvis"),
        "tone": ("dry.", ""),
        "personality": ("A patient teacher.", ""),
        "address": ("captain",),
        "addendum": ("Never use emoji.", "  "),
        "traits": (["curious", "kind"], []),
    }
    owner = {"name": ("Sam",), "pronouns": ("they/them",), "about": ("Likes tides.",)}
    chat = {"thinking": ("none", "low"), "thinking_max": ("low", "high"), "max_steps": (9,)}
    form = {"thousands_separator": (",", "", "'")}
    sections = {"persona": persona, "owner": owner, "chat": chat, "format": form}
    for section, of in sections.items():
        if some := _some(dice, of):
            lines += [f"[{section}]", *(f"{k} = {json.dumps(v)}" for k, v in some.items())]
    if denied := [name for name in CLASSES if dice.random() < 0.15]:
        lines += ["[boundaries.classes]", *(f'{name} = "deny"' for name in denied)]
    return "\n".join(lines) + "\n"


def _first(dice: random.Random) -> dict[str, object]:
    return {
        "describe": True,
        "words": "Save the tides.",
        "run_id": "ab" * 16,
        "vision": dice.random() < 0.5,
        "videos": dice.random() < 0.5,
        "web_owner": dice.random() < 0.5,
        "effort": dice.choice(("", "low", "medium", "high", "none", "odd")),
        "window": dice.choice((None, 7, 8192, 65536, 262144)),
        "spotify": dice.choice(("", "client")),
        "search_url": dice.choice(("", "http://127.0.0.1:8888")),
        "limits": {
            "chat": _some(dice, CHAT),
            "coding": _some(dice, CHAT),
            "shell_s": dice.choice((None, 60, 0, 3601)),
        },
    }


def _profile(root: Path, seed: int) -> tuple[Profile, dict[str, object]]:
    dice = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - so that a case can be repeated
    profile = Profile(root)
    if seed:  # the first is as it ships
        profile.write("config/jarvis/config.toml", _config(dice))
        if dice.random() < 0.5:
            style = {"version": 1, "style": dice.choice(STYLES), "language": "de"}
            profile.write("state/jarvis/persona.json", json.dumps(style))
        if dice.random() < 0.5:
            notes = {"version": 1, "notes": ["Use metric units.", "Call me Sam."]}
            profile.write("state/jarvis/notes.json", json.dumps(notes))
        if dice.random() < 0.5:
            profile.write("state/jarvis/spotify-token.json", '{"version": 1}')
    return profile, _first(dice)


def _told(profile: Profile, program: tuple[str, ...], first: dict[str, object]) -> dict[str, Any]:
    with Tools.start(profile, program, first) as tools:
        return tools.next()["ready"]


@pytest.mark.parametrize("seed", range(24))
def test_the_engine_is_told_what_python_tells_it(tmp_path: Path, seed: int) -> None:
    """Of any profile and any limits of the server: the instructions and every tool."""
    require_programs()
    profile, first = _profile(tmp_path / "profile", seed)
    python = _told(profile, PYTHON, first)
    from jarvis import __version__  # ruff: ignore[import-outside-top-level] - what the server says

    rust = _told(profile, RUST, {**first, "version": __version__})
    assert rust["prompt"].splitlines() == python["prompt"].splitlines()
    assert [tool["schema"]["function"]["name"] for tool in rust["tools"]] == [
        tool["schema"]["function"]["name"] for tool in python["tools"]
    ]
    for ours, theirs in zip(rust["tools"], python["tools"], strict=True):
        assert ours == theirs
    assert rust == python


@pytest.mark.parametrize("name", ["create_document", "no_such_tool"])
def test_a_setting_that_names_no_tool_ends_both(tmp_path: Path, name: str) -> None:
    """Neither answers a request under settings that cannot be meant."""
    require_programs()
    profile = Profile(tmp_path / "profile")
    profile.write("config/jarvis/config.toml", f'[boundaries.classes]\n{name} = "deny"\n')
    for program in (PYTHON, RUST):
        with Tools.start(profile, program, {"describe": True}) as tools:
            assert tools.said.get(timeout=60) is None
