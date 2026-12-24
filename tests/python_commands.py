"""Ask the Python part of `jarvisctl` for a command, as `jarvis-ctl` does once it read the line."""

from __future__ import annotations

import json
from typing import Any

from jarvis import contract
from jarvis_host.cli.__main__ import main

__all__ = ["by_name", "main", "spoken"]


def _command(name: str) -> dict[str, Any]:
    groups: list[dict[str, Any]] = contract.jarvisctl()["groups"]
    return next(group["commands"][name] for group in groups if name in group["commands"])


def by_name(command: str, given: dict[str, object]) -> dict[str, object]:
    """Return every argument of `command`: what is `given`, else its default as the line has it.

    Raises:
        TypeError: the command takes no such argument.
    """
    all_of_them: dict[str, object] = {}
    for argument in _command(command)["arguments"]:
        name = argument.get("options", [argument.get("name")])[0].lstrip("-").replace("-", "_")
        nothing = {None: False, "any": []}.get(argument.get("takes"))
        all_of_them[name] = argument.get("default", nothing)
    if unknown := given.keys() - all_of_them.keys():
        msg = f"{command} takes no {unknown}"
        raise TypeError(msg)
    return all_of_them | given


def spoken(command: str, **given: object) -> int:
    """Run `say` or `speech-test` with these arguments; the others are as when none is given.

    `agent` is whether an agent asks.
    """
    agent = given.pop("agent", False)
    values = by_name(command, given) | {"agent": agent}
    return main([command, json.dumps(values, default=str)])
