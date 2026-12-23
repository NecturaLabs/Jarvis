"""The `jarvisctl` command line, as `contracts/jarvisctl.json` describes it.

What a word on the line may be beyond a choice is in `TYPES`.
"""

import argparse
import math
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis import __version__, contract
from jarvis.bounds import MAX_SPEECH_SPEED, MIN_SPEECH_SPEED
from jarvis_host.choices import WAKE_SUFFIX

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from datetime import timedelta

_LINE: Final[Mapping[str, Any]] = contract.jarvisctl()
_COMMANDS: Final[dict[str, Mapping[str, Any]]] = {
    name: command for group in _LINE["groups"] for name, command in group["commands"].items()
}
# What `jarvisctl help` lists, by group, with each command's one-line summary.
COMMAND_GROUPS: Final = tuple(
    (
        str(group["title"]),
        tuple((str(name), str(one["summary"])) for name, one in group["commands"].items()),
    )
    for group in _LINE["groups"]
)
# Every command of `jarvisctl`, by name (`jarvis_host.cli.entry.COMMANDS` runs them).
COMMAND_NAMES: Final = frozenset(_COMMANDS)
_NAME_WIDTH = 15
HELP_WIDTH = 80


def _app_names(value: str) -> list[str]:
    names = [name.strip() for name in value.split(",")]
    if not all(names):
        msg = "name at least one app and no empty names (to hear all PC audio use --all-output)"
        raise argparse.ArgumentTypeError(msg)
    return names


def _wake_names(value: str) -> list[str]:
    names = [name.strip().removesuffix(WAKE_SUFFIX) for name in value.split(",")]
    if not all(names):
        msg = "name at least one wake word model and no empty names"
        raise argparse.ArgumentTypeError(msg)
    return names


def _speech_speed(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not MIN_SPEECH_SPEED <= value <= MAX_SPEECH_SPEED:  # NaN fails it too
        msg = f"a speed from {MIN_SPEECH_SPEED:g} to {MAX_SPEECH_SPEED:g}, such as 1.25"
        raise argparse.ArgumentTypeError(msg)
    return value


def _count(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        msg = f"not a count of at least 1: {text!r}"
        raise argparse.ArgumentTypeError(msg)
    return value


def _days(value: str) -> int:
    if not (value.isascii() and value.isdigit() and int(value) >= 1):
        msg = f"{value!r} is not a number of days, one or more"
        raise argparse.ArgumentTypeError(msg)
    return int(value)


def _path(text: str) -> Path:
    """Return a path; `.` is the folder the command runs in, as `Path` alone reads an empty one."""
    path = Path(text)
    return Path.cwd() if text and path == Path() else path


def _span(text: str) -> timedelta:
    from jarvis import logread  # ruff: ignore[import-outside-top-level] - loads pydantic, which `--help` never needs

    try:
        return logread.parse_since(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


# What a value on the line is read as; one it cannot be raises `ArgumentTypeError` with the reason.
TYPES: Final[dict[str, Callable[[str], object]]] = {
    "app_names": _app_names,
    "count": _count,
    "days": _days,
    "int": int,
    "lower": str.lower,
    "path": _path,
    "span": _span,
    "speed": _speech_speed,
    "wake_names": _wake_names,
}
_NARGS: Final = {"one": None, "optional": "?", "any": "*"}


def _commands_help() -> str:
    """Return the grouped list of commands `jarvisctl help` ends with."""
    lines = ["commands:"]
    for group, commands in COMMAND_GROUPS:
        lines.append(f"  {group}")
        lines.extend(f"    {name:{_NAME_WIDTH}} {summary}" for name, summary in commands)
        lines.append("")
    return "\n".join([*lines, *_LINE["closing"]])


def _description(command: Mapping[str, Any]) -> str:
    """Return a command's own help text: its summary as a sentence, then any details."""
    summary = command["summary"]
    text = summary[:1].upper() + summary[1:] + "."
    return f"{text} {command['details']}" if "details" in command else text


class _Formatter(argparse.HelpFormatter):
    """Help at most `HELP_WIDTH` columns wide, narrower on a narrow terminal."""

    def __init__(self, prog: str) -> None:
        width = min(HELP_WIDTH, shutil.get_terminal_size().columns)
        super().__init__(prog, width=width, max_help_position=30)


class _ListFormatter(argparse.RawDescriptionHelpFormatter, _Formatter):
    """The top-level help: the grouped list of commands keeps its own layout."""


def _add(parser: argparse.ArgumentParser, arguments: Iterable[Mapping[str, Any]]) -> None:
    """Add what a command takes to its parser."""
    either: dict[int, argparse._MutuallyExclusiveGroup] = {}
    for one in arguments:
        where: argparse._ActionsContainer = parser
        if group := one.get("one_of"):
            where = either.get(group) or either.setdefault(
                group, parser.add_mutually_exclusive_group()
            )
        how: dict[str, Any] = {"help": argparse.SUPPRESS if one.get("hidden") else one.get("help")}
        if one.get("version"):
            how |= {"action": "version", "version": f"jarvisctl {__version__}"}
        elif "takes" in one:
            how |= {"nargs": _NARGS[one["takes"]], "type": TYPES.get(one.get("type", ""))}
            names = {"bare": "const", "shown": "metavar"}
            keys = ("choices", "default", "bare", "shown")
            how |= {names.get(key, key): one[key] for key in keys if key in one}
        else:
            how["action"] = "store_true"
        if "options" in one:
            how["required"] = one.get("required", False)
            if "to" in one:
                how["dest"] = one["to"]
            if one.get("version"):
                del how["required"]
        where.add_argument(*(one.get("options") or (one["name"],)), **how)


def _add_actions(parser: argparse.ArgumentParser, actions: Mapping[str, Any]) -> None:
    """Add the actions of a command that has some, each with arguments of its own."""
    sub = parser.add_subparsers(
        dest=actions["to"], help=actions["help"], required=True, metavar=actions["shown"]
    )
    for name, action in actions["of"].items():
        _add(sub.add_parser(name, help=action["summary"], color=False), action["arguments"])


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser for the `jarvisctl` host command."""
    parser = argparse.ArgumentParser(
        prog="jarvisctl",
        usage=_LINE["usage"],
        description=_LINE["description"],
        epilog=_commands_help(),
        formatter_class=_ListFormatter,
        suggest_on_error=True,
        color=False,
    )
    _add(parser, _LINE["arguments"])
    sub = parser.add_subparsers(dest="command", metavar="<command>", help=argparse.SUPPRESS)
    made = {
        name: sub.add_parser(
            name,
            help=command["summary"],
            usage=command.get("usage"),
            description=_description(command),
            formatter_class=_Formatter,
            color=False,
        )
        for name, command in _COMMANDS.items()
    }
    for each in (parser, *made.values()):  # before or after the command, as an agent writes it
        each.add_argument(
            *_LINE["agent"]["options"],
            dest="agent",
            action="store_true",
            default=argparse.SUPPRESS,
            help=_LINE["agent"]["help"],
        )
    for name, command in _COMMANDS.items():
        _add(made[name], command.get("arguments", ()))
        if "actions" in command:
            _add_actions(made[name], command["actions"])
    return parser


def cmd_help(_args: argparse.Namespace) -> int:
    """Print the list of commands, as `jarvisctl --help` does."""
    build_parser().print_help()
    return 0
