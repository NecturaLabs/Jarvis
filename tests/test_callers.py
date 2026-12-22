"""What the people in a call may have the terminal client do (ADR 0078)."""

import json
from pathlib import Path

from jarvis.contract import CALLERS

CATALOG = json.loads(
    (Path(__file__).resolve().parent.parent / "contracts/catalog.json").read_text(encoding="utf-8")
)
TOOLS = {
    tool["schema"]["function"]["name"]: tool["schema"]["function"] for tool in CATALOG["tools"]
}


def test_every_tool_is_either_for_callers_or_refused_to_them() -> None:
    # A new tool fails here until somebody decides. Until then it is refused.
    allowed, refused = CALLERS["tools"], CALLERS["refused"]
    assert sorted([*allowed, *refused]) == sorted(TOOLS)


def test_callers_change_nothing_but_what_plays() -> None:
    changing = {tool["schema"]["function"]["name"] for tool in CATALOG["tools"] if tool["effect"]}
    assert changing.intersection(CALLERS["tools"]) == {
        "spotify_next",
        "spotify_pause",
        "spotify_play",
        "spotify_previous",
        "spotify_queue",
        "spotify_repeat",
        "spotify_resume",
        "spotify_seek",
        "spotify_shuffle",
    }


def test_the_rules_for_single_values_are_about_values_the_tools_have() -> None:
    for name, rules in CALLERS["values"].items():
        assert name in CALLERS["tools"]
        for field, allowed in rules.items():
            known = TOOLS[name]["parameters"]["properties"][field]
            assert set(allowed) < set(known.get("enum", [True, False])), (name, field)
    assert set(CALLERS["descriptions"]) == set(CALLERS["values"])
