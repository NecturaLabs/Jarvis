"""`pc_media`: play, pause and skip in the PC's other media players (MPRIS, through playerctl).

A video in the browser, VLC or mpv answers to it. Spotify has its own tools, through its Web API,
so it is left alone unless the owner means everything. `jarvis-tools` finds the players and tells
them (`host-rs/tools-desktop/src/players.rs`); without it nothing plays, pauses or skips. Only a
player's plain name is ever said or returned, never a title: a browser's title is a web page's text.
A player's name is another program's word, so a result that names one carries the `process` origin.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel

from jarvis import contract
from jarvis.operations import Operation, Result
from jarvis.policy import Origin
from jarvis_host.pc import desktop

if TYPE_CHECKING:
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["media"]
_PLAIN = re.compile(r"[a-z][a-z0-9_-]{0,23}")


class _Players(BaseModel):
    """The media players that a command is for."""

    players: list[str]


class _Media(BaseModel):
    text: str
    outside: bool  # it names a player, by the player's own word
    acted: bool
    ok: bool


_CHECKS: Final = desktop.Call("check_media", _Players)
_CALLS: Final = desktop.Call("pc_media", _Media)


def _said(name: str) -> str:
    """Return a player's bus name as said: its plain leading word ("firefox"), or "a player"."""
    match = _PLAIN.fullmatch(name.split(".", 1)[0])
    return match.group() if match else _SAID["a_player"]


def _names(players: list[str]) -> str:
    """Return how the players are said together, each name once."""
    return " and ".join(dict.fromkeys(_said(name) for name in players))


class MediaOps:
    """`pc_media`, whose `playerctl` the program runs."""

    def __init__(self, program: ToolProgram) -> None:
        """Find and tell the players through `program`."""
        super().__init__()
        self._program = program

    def prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind a command to the players it is for, before it runs.

        It is then for those players, not for whatever plays when it runs.
        """
        if args["action"] == "status":
            return args
        found = _CHECKS.look(self._program, args, _setting(), desktop.unanswered("players"))
        return {**args, **desktop.found(found).model_dump()}

    def run(self, args: dict[str, Any]) -> Result:
        """Say what plays, or play, pause or skip, and say the outcome."""
        missing, whose = desktop.unanswered("players"), Origin.PROCESS
        if args["action"] == "status":
            done = _CALLS.look(self._program, args, _setting(), missing)
        else:
            args = args if "players" in args else self.prepare(args)
            # The summary of the call has the players' names.
            done = _CALLS.act(self._program, args, _setting(), missing, whose=whose)
        done = desktop.found(done, whose)
        origin = Origin.PROCESS if done.outside else Origin.TOOL_STATUS
        spoken = done.text if done.ok else ""
        return Result(done.text, origin, ok=done.ok, spoken=spoken, acted=done.acted)

    @staticmethod
    def summary(args: dict[str, Any]) -> str:
        """The words of a question about the call, naming the players it is bound to."""
        action = str(args["action"])
        names = _names([str(name) for name in args.get("players", [])]) or _SAID["no_player"]
        return _SAID[f"asked_{action}"].format(names=names)

    def operations(self) -> list[Operation]:
        """Return `pc_media`."""
        return [
            Operation.of(
                "pc_media",
                self.run,
                spoken_summary=self.summary,
                prepare=self.prepare,
            )
        ]


def media_ops(tools: ToolsConfig) -> MediaOps:
    """Return `pc_media` with the program that the settings name."""
    return MediaOps(desktop.shared(tools))


def _setting() -> dict[str, Any]:
    return {"environment": desktop.environment(desktop.SOUND)}
