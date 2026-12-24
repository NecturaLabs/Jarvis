"""`contracts/jarvisctl.json`, from which the program builds `jarvisctl`'s command line."""

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

import pytest

from jarvis import contract
from jarvis.bounds import MAX_SPEECH_SPEED, MIN_SPEECH_SPEED
from jarvis_host import choices

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

LINE = contract.jarvisctl()
COMMANDS: dict[str, dict[str, Any]] = {
    name: command for group in LINE["groups"] for name, command in group["commands"].items()
}


def _every_argument() -> Iterator[tuple[str, Mapping[str, Any]]]:
    for one in LINE["arguments"]:
        yield "jarvisctl", one
    for name, command in COMMANDS.items():
        for one in command.get("arguments", ()):
            yield name, one
        for action, inner in command.get("actions", {}).get("of", {}).items():
            for one in inner["arguments"]:
                yield f"{name} {action}", one


def _argument(command: str, word: str) -> Mapping[str, Any]:
    [found] = [
        one
        for name, one in _every_argument()
        if name == command and word in {*one.get("options", ()), one.get("name")}
    ]
    return found


def test_only_what_the_program_knows_is_said_of_an_argument() -> None:
    source = Path("host-rs/line/src/values.rs").read_text(encoding="utf-8")
    keys = {
        *("options", "name", "to", "takes", "type", "choices", "bare", "default"),
        *("shown", "required", "one_of", "hidden", "version", "help"),
    }
    for command, one in _every_argument():
        where = f"{command} {one}"
        assert set(one) <= keys, where
        assert ("options" in one) != ("name" in one), where
        assert one.get("takes", "one") in {"one", "optional", "any"}, where
        assert re.search(rf'"{one.get("type", "path")}" (=>|if )', source), where
        assert "takes" in one or not {"type", "choices", "bare", "default", "name"} & set(one)


@pytest.mark.parametrize(
    ("command", "word", "values"),
    [
        ("model", "mode", choices.MODES),
        ("model", "mode", get_args(choices.Mode.__value__)),
        ("webchat tier", "tier", tuple(contract.CHOICES["usage_tier"])),
    ],
)
def test_the_choices_are_those_of_the_code(
    command: str, word: str, values: tuple[str, ...]
) -> None:
    assert tuple(_argument(command, word)["choices"]) == values


def test_the_help_states_the_limits_of_the_code() -> None:
    speeds = f"{MIN_SPEECH_SPEED:g} to {MAX_SPEECH_SPEED:g}"
    assert _argument("speed", "value")["help"].startswith(speeds)
    assert _argument("say", "--speed")["help"].startswith(speeds)
    assert _argument("wake", "--words")["help"].count(choices.WAKE_SUFFIX) == 1
