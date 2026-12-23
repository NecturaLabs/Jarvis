"""`pc_power`: suspend, restart or shut down the PC, or log out, when the owner asks.

Every change is serious (ADR 0033): it is refused for a request heard in PC audio, one PC audio
played over, or a scheduled one; nothing asks first (ADR 0041). `jarvis-tools` sets the change as a
user timer that runs ten seconds after the call (`host-rs/tools-desktop/src/power.rs`), so Jarvis
can answer first and the owner can still call it off (`cancel`). logind decides whether the owner's
session may. Without the program nothing is set or called off.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel

from jarvis import contract, operationdata
from jarvis.operations import Operation, Result, current_request
from jarvis_host.pc import desktop
from jarvis_host.pc.ownerrequest import refuse_unless_owner

if TYPE_CHECKING:
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

PROGRAMS: Final = "/usr/bin"  # where `systemd-run`, `systemctl` and `uwsm` are
_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["power"]
ACTIONS = tuple(operationdata.limit("pc_power", "action", "enum"))
_WORDS = {action: _SAID[action] for action in ACTIONS}


class _MayPower(BaseModel):
    """The power may be changed so."""


class _Power(BaseModel):
    text: str
    ok: bool
    acted: bool


_CHECKS: Final = desktop.Call("check_power", _MayPower)
_CALLS: Final = desktop.Call("pc_power", _Power)


class PowerOps:
    """`pc_power`, whose timer the program sets and stops."""

    def __init__(self, program: ToolProgram) -> None:
        """Set and stop the timer through `program`."""
        super().__init__()
        self._program = program

    def allowed(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the call, unless the owner did not ask for it or this PC cannot do it."""
        refuse_unless_owner(current_request(), _SAID["action"])
        desktop.found(_CHECKS.look(self._program, args, _setting(), _SAID["unset"]))
        return args

    def set_change(self, args: dict[str, Any]) -> Result:
        """Set or call off the change."""
        refuse_unless_owner(current_request(), _SAID["action"])
        done = desktop.found(_CALLS.act(self._program, args, _setting(), _SAID["unset"]))
        return Result(done.text, ok=done.ok, acted=done.acted)

    @staticmethod
    def _serious(args: dict[str, Any]) -> str:
        return "" if args.get("action") == "cancel" else _SAID["serious"]

    def operations(self) -> list[Operation]:
        """Return `pc_power`."""
        return [
            Operation.of(
                "pc_power",
                self.set_change,
                spoken_summary=lambda a: _WORDS.get(str(a.get("action")), _SAID["action"]),
                prepare=self.allowed,
                serious=self._serious,
            ),
        ]


def power_ops(tools: ToolsConfig) -> PowerOps:
    """Return `pc_power` with the program that the settings name."""
    return PowerOps(desktop.shared(tools))


def _setting() -> dict[str, Any]:
    return {
        "caller": desktop.caller(),
        "programs": PROGRAMS,
        "environment": desktop.environment(desktop.SESSION_BUS),
    }
