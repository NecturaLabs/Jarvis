"""`pc_media`: play, pause and skip in the PC's other media players (MPRIS, through playerctl).

A video in the browser, VLC or mpv answers to it. Spotify has its own tools, through its Web API,
so it is left alone unless the owner means everything. Only a player's plain name is ever said
or returned, never a title: a browser's title is a web page's text. A player's name is another
program's word, so a result that names one carries the `process` origin.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.operations import (
    Operation,
    OperationError,
    OperationStoppedError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from jarvis.operations import Request

ACTIONS = ("status", "play", "pause", "next", "previous")
_OWN_TOOLS = frozenset({"spotify"})  # players Jarvis drives through their own tools
_NO_PLAYERS = "No players found"
_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["media"]
_STATUSES = frozenset({"Playing", "Paused", "Stopped"})
_PLAIN = re.compile(r"[a-z][a-z0-9_-]{0,23}")


def _said(name: str) -> str:
    """Return a player's bus name as said: its plain leading word ("firefox"), or "a player"."""
    match = _PLAIN.fullmatch(name.split(".", 1)[0])
    return match.group() if match else _SAID["a_player"]


def _names(players: list[str]) -> str:
    """Return how the players are said together, each name once."""
    return " and ".join(dict.fromkeys(_said(name) for name in players))


class MediaOps:
    """The `pc_media` operation over a `playerctl` runner (`jarvis_host.audio.playerctl`)."""

    def __init__(self, playerctl: Callable[[Sequence[str]], str]) -> None:
        """Send commands through `playerctl`, which raises OperationError when it cannot."""
        super().__init__()
        self._playerctl = playerctl

    def _players(self) -> list[tuple[str, str]]:
        """Return every player's bus name and status ("Playing", "Paused" or "Stopped").

        Raises:
            OperationError: playerctl failed other than by finding no player.
        """
        try:
            names = [line.strip() for line in self._playerctl(["-l"]).splitlines() if line.strip()]
        except UncertainOutcomeError as exc:
            raise OperationError(_SAID["unlisted"]) from exc
        except OperationError as exc:
            if _NO_PLAYERS in str(exc):
                return []
            raise
        players: list[tuple[str, str]] = []
        for name in names:
            try:
                status = self._playerctl(["-p", name, "status"]).strip()
            except OperationError, UncertainOutcomeError:
                continue  # closed since it was listed, or not answering: left out
            # The status is the player's own word: only MPRIS's three are kept.
            players.append((name, status if status in _STATUSES else "Unknown"))
        return players

    def _targets(self, action: str, *, everything: bool, player: str = "") -> list[str]:
        """Return the players `action` is for: the first that fits, or every playing one.

        `player` limits it to the players of that plain name ("firefox"), whatever its case.
        """
        mine = [
            (n, s)
            for n, s in self._players()
            if (everything or n.split(".", 1)[0] not in _OWN_TOOLS)
            and (not player or n.split(".", 1)[0].lower() == player.lower())
        ]
        wanted = "Paused" if action == "play" else "Playing"
        targets = [n for n, s in mine if s == wanted]
        return targets if action == "pause" and everything else targets[:1]

    def prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind a command to the players it is for, before it runs.

        It is then for those players, not for whatever plays when it runs.
        """
        if args["action"] == "status":
            return args
        return {
            **args,
            "players": self._targets(
                args["action"],
                everything=bool(args.get("everything")),
                player=str(args.get("player", "")).strip(),
            ),
        }

    def run(self, args: dict[str, Any]) -> Result:
        """Say what plays, or play, pause or skip, and say the outcome.

        Raises:
            OperationStoppedError: the request ended before a player was told.
        """
        action = str(args["action"])
        if action == "status":
            players = self._players()
            if not players:
                said = _SAID["none"]
            else:
                parts = [
                    _SAID["odd" if s == "Unknown" else "is"].format(name=_said(n), status=s.lower())
                    for n, s in players
                ]
                said = ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1] + "."
            return Result(said, Origin.PROCESS, spoken=said)
        prepared = args if "players" in args else self.prepare(args)
        targets = [str(name) for name in prepared["players"]]
        if not targets:
            what = "nobody" if prepared.get("player") else "nothing"
            said = _SAID[what].format(state="paused" if action == "play" else "playing")
            return Result(said, spoken=said)
        request = current_request()
        if request is not None and request.cancelled():
            raise OperationStoppedError(_SAID["stopped"])
        return self._tell(action, targets, request)

    def _tell(self, action: str, targets: list[str], request: Request | None) -> Result:
        """Send `action` to each player, and say which were told if not all were.

        Raises:
            OperationError: the first player refused, or did not answer a play or pause in time.
            UncertainOutcomeError: a skip was sent and not answered in time, so it may have run.
        """
        for done, name in enumerate(targets):
            if done and request is not None and request.cancelled():
                return self._in_part(action, targets[:done], _SAID["ended"], targets[done:])
            try:
                self._playerctl(["-p", name, action])
            except UncertainOutcomeError:
                if action in {"next", "previous"}:
                    raise  # a skip may have gone through: never sent twice
                why = _SAID["silent"].format(name=_said(name))
            except OperationError:
                why = _SAID["not_taken"].format(name=_said(name))  # never the player's own words
            else:
                continue
            if not done:
                raise OperationError(why, origin=Origin.PROCESS)
            return self._in_part(action, targets[:done], why, targets[done + 1 :])
        # The command was sent and taken; what the player then did is not read back.
        said = _SAID[action].format(names=_names(targets))
        return Result(said, Origin.PROCESS, spoken=said, acted=True)

    @staticmethod
    def _in_part(action: str, told: list[str], why: str, left: list[str]) -> Result:
        """Say which players were told before something ended it, and which were not."""
        done = _SAID[action].format(names=_names(told))
        rest = _SAID["left"].format(names=_names(left)) if left else ""
        text = _SAID["in_part"].format(done=done, why=why, left=rest)
        return Result(text, Origin.PROCESS, ok=False, acted=True)

    @staticmethod
    def summary(args: dict[str, Any]) -> str:
        """The words of a question about the call, naming the players it is bound to."""
        action = str(args["action"])
        if action == "status":
            return "say what plays"
        bound = [str(name) for name in args.get("players", [])]
        names = _names(bound) or "no player"
        return {
            "play": f"play {names} again",
            "pause": f"pause {names}",
            "next": f"skip to the next track in {names}",
            "previous": f"go back a track in {names}",
        }[action]

    def operations(self) -> list[Operation]:
        """Return `pc_media`."""
        return [
            Operation(
                "pc_media",
                "Play, pause or skip in other media players (a video in the browser, VLC), or "
                "say what plays. Spotify has its own tools; everything: true also pauses Spotify. "
                "player: a name pc_media said (firefox, vlc), to pick one when several are open.",
                {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": list(ACTIONS)},
                        "everything": {"type": "boolean"},
                        "player": {"type": "string", "maxLength": 24},
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
                self.run,
                spoken_summary=self.summary,
                prepare=self.prepare,
            )
        ]
