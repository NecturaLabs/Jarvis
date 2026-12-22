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


def test_every_argument_of_their_tools_is_decided() -> None:
    # A new argument, or a new value of one with rules, fails here until somebody decides. Until
    # then it is refused.
    for name, rules in CALLERS["tools"].items():
        fields = TOOLS[name]["parameters"]["properties"]
        withheld = CALLERS["withheld"].get(name, {})
        assert set(rules) | set(withheld) == set(fields), name
        for field in fields:
            theirs, kept = rules.get(field), withheld.get(field)
            assert (theirs is True) + (kept is True) + isinstance(theirs, list) == 1, (name, field)
            if isinstance(theirs, list):
                assert sorted([*theirs, *kept]) == sorted(fields[field]["enum"]), (name, field)
    assert set(CALLERS["withheld"]) <= set(CALLERS["tools"])


def test_what_is_withheld_is_not_in_the_words_either() -> None:
    assert set(CALLERS["descriptions"]) == set(CALLERS["withheld"])
    words = " ".join(CALLERS["descriptions"].values()).lower()
    assert not [word for word in ("liked", "device", "more", "volume") if word in words]
    assert set(CALLERS["done"]) <= set(CALLERS["tools"])
