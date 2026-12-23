"""`pc_volume`: the PC's own output volume (PipeWire's default output), read, set or muted.

Everything the PC plays goes through it: a game, a video, a call, Spotify and Jarvis's own voice.
`jarvis-tools` reads and changes it through PipeWire's `wpctl`
(`host-rs/tools-desktop/src/volume.rs`). Without it the volume is neither read nor changed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel

from jarvis import contract
from jarvis.operations import Operation, OperationError, Result
from jarvis_host.pc import desktop

if TYPE_CHECKING:
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["volume"]
_WAYS = ("percent", "delta", "mute")


class _Step(BaseModel):
    """What a change of the volume starts from and leads to."""

    current: int
    target: int


class _Volume(BaseModel):
    text: str
    spoken: str
    acted: bool


_CHECKS: Final = desktop.Call("check_volume", _Step)
_CALLS: Final = desktop.Call("pc_volume", _Volume)


class VolumeOps:
    """`pc_volume`, whose `wpctl` the program runs."""

    def __init__(self, program: ToolProgram) -> None:
        """Read and change the volume through `program`."""
        super().__init__()
        self._program = program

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
        step = {"delta": int(args["delta"])}
        found = _CHECKS.look(self._program, step, _setting(), desktop.unanswered("sound"))
        return {**args, **desktop.found(found).model_dump()}

    def run(self, args: dict[str, Any]) -> Result:
        """Read, set, change or mute the output volume and say the outcome."""
        way, missing = self._way(args), desktop.unanswered("sound")
        if not way:
            done = _CALLS.look(self._program, {}, _setting(), missing)
        else:
            args = self.prepare(args) if way == "delta" and "target" not in args else args
            name = "target" if way == "delta" else way
            done = _CALLS.act(self._program, {name: args[name]}, _setting(), missing)
        done = desktop.found(done)
        return Result(done.text, spoken=done.spoken, acted=done.acted)

    @staticmethod
    def summary(args: dict[str, Any]) -> str:
        """The words of a question about the call."""
        if "mute" in args:
            return _SAID["asked_mute" if args["mute"] else "asked_unmute"]
        if "target" in args:
            return _SAID["asked_change"].format(current=args["current"], target=args["target"])
        if "percent" in args:
            return _SAID["asked_set"].format(percent=args["percent"])
        return _SAID["asked_is"]

    def operations(self) -> list[Operation]:
        """Return `pc_volume`."""
        return [
            Operation.of(
                "pc_volume",
                self.run,
                spoken_summary=self.summary,
                prepare=self.prepare,
            )
        ]


def volume_ops(tools: ToolsConfig) -> VolumeOps:
    """Return `pc_volume` with the program that the settings name."""
    return VolumeOps(desktop.shared(tools))


def _setting() -> dict[str, Any]:
    return {"environment": desktop.environment(desktop.SOUND)}
