"""`pc_volume`: the PC's own output volume (PipeWire's default output), read, set or muted.

Everything the PC plays goes through it: a game, a video, a call, Spotify and Jarvis's own voice.
The volume is changed through PipeWire's `wpctl`, run by `jarvis_host.audio.wpctl` with a fixed
argument list; this module only builds the arguments and reads the answer.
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
    current_request,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

SINK = "@DEFAULT_AUDIO_SINK@"  # wpctl's name for the default output, whichever device it is
MAX_PERCENT = 100  # never above full: wpctl allows more, and that distorts
MAX_DELTA = MAX_PERCENT  # a step as large as the whole range, so any asked step reaches an end
_VOLUME = re.compile(r"Volume:\s*([0-9]+(?:\.[0-9]+)?)(\s*\[MUTED\])?")
_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["volume"]
_WAYS = ("percent", "delta", "mute")


def _clamp(percent: int) -> int:
    return max(0, min(MAX_PERCENT, percent))


class VolumeOps:
    """Run pc_volume through wpctl or its test double."""

    def __init__(self, wpctl: Callable[[Sequence[str]], str]) -> None:
        """Change the volume through `wpctl`, which raises OperationError when it cannot."""
        super().__init__()
        self._wpctl = wpctl

    def _read(self) -> tuple[int, bool]:
        """Return the output's volume in percent and whether it is muted.

        Raises:
            OperationError: wpctl failed or answered something else.
        """
        match = _VOLUME.search(self._wpctl(["get-volume", SINK]))
        if match is None:
            raise OperationError(_SAID["unread"])
        return round(float(match.group(1)) * 100), bool(match.group(2))

    @staticmethod
    def _way(args: dict[str, Any]) -> str:
        """Return the one way the call changes the volume, or "" for a reading.

        Raises:
            OperationError: more than one way was given.
        """
        given = [way for way in _WAYS if way in args]
        if len(given) > 1:
            raise OperationError(_SAID["one_way"])
        return given[0] if given else ""

    def prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind a change ("up 10") to the volume it starts from and ends at, before it runs.

        The audit then names that exact volume, not whatever the volume is when it runs.
        """
        if self._way(args) != "delta":
            return args
        current, _ = self._read()
        # Above the usual top (another program set it), turning up keeps it rather than lowering it.
        top = max(MAX_PERCENT, current)
        target = max(0, min(current + int(args["delta"]), top))
        return {**args, "current": current, "target": target}

    def run(self, args: dict[str, Any]) -> Result:
        """Read, set, change or mute the output volume and say the outcome."""
        way = self._way(args)
        if not way:
            percent, muted = self._read()
            said = _SAID["is_muted" if muted else "is"].format(percent=percent)
            return Result(said, spoken=said)
        if way == "mute":
            self._change("set-mute", "1" if args["mute"] else "0")
            what = "muted" if args["mute"] else "unmuted"
            return Result(_SAID[what], spoken=_SAID[f"{what}_spoken"], acted=True)
        if way == "delta":
            prepared = args if "target" in args else self.prepare(args)
            target = int(prepared["target"])
        else:
            target = _clamp(int(args["percent"]))
        self._change("set-volume", f"{target / 100:.2f}")
        said = _SAID["set_muted" if self._still_muted() else "set"].format(percent=target)
        return Result(said, spoken=said, acted=True)

    def _change(self, how: str, to: str) -> None:
        """Tell wpctl to change the output.

        Raises:
            OperationStoppedError: the request ended before, so nothing was changed.
        """
        request = current_request()
        if request is not None and request.cancelled():
            raise OperationStoppedError(_SAID["stopped"])
        self._wpctl([how, SINK, to])

    def _still_muted(self) -> bool:
        """Whether the output is muted after a change: a new level does not lift the mute.

        A mute that cannot be read back counts as none; the level was set either way.
        """
        try:
            return self._read()[1]
        except OperationError:
            return False

    @staticmethod
    def summary(args: dict[str, Any]) -> str:
        """The words of a question about the call."""
        if "mute" in args:
            return "mute the PC's sound" if args["mute"] else "unmute the PC's sound"
        if "target" in args:
            return f"change the PC's volume from {args['current']} to {args['target']} percent"
        if "percent" in args:
            return f"set the PC's volume to {args['percent']} percent"
        return "read the PC's volume"

    def operations(self) -> list[Operation]:
        """Return `pc_volume`."""
        return [
            Operation(
                "pc_volume",
                "The PC's own output volume, not Spotify's: everything it plays (games, videos, "
                "calls, Spotify). No argument reads it; percent sets it; delta turns it up "
                "(positive) or down; mute true or false. When the owner names Spotify, or "
                "Spotify plays and they mean the music, use Spotify's own volume instead "
                "(spotify_change_volume, or spotify_set_volume for a level), unless they name "
                "the PC, a game or a video.",
                {
                    "type": "object",
                    "properties": {
                        "percent": {"type": "integer", "minimum": 0, "maximum": MAX_PERCENT},
                        "delta": {"type": "integer", "minimum": -MAX_DELTA, "maximum": MAX_DELTA},
                        "mute": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
                self.run,
                clamped=frozenset({"delta", "percent"}),
                spoken_summary=self.summary,
                prepare=self.prepare,
            )
        ]
