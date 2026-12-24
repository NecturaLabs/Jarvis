"""The switch of the mode and of the profile, which the program `jarvis-tools` makes.

It makes the whole switch under the locks that every process of Jarvis takes (`modes.py`): the model
server's files, the server itself and the mode that is saved. It decides again whose request it is.
Python says for whom it is, and whether the voice service is in a request; it takes its own mark
back, shows the lines and keeps the audit log. Without the program nothing is switched.
"""

from __future__ import annotations

import logging
import math
import os
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from jarvis import paths, profiles
from jarvis.audit import AuditLog
from jarvis.gatewire import request_fields
from jarvis.operations import OperationError, OperationRefusedError, Result, current_request
from jarvis_host.modes import BUSY, idle_too_long, read_state
from jarvis_host.services import said

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import Config, ToolsConfig
    from jarvis_host.modes import By, Mode
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "switching"  # the program keeps nothing between two calls
# A load may take as long as Strata lets an engine start (`jarvis.model.LOAD_TIMEOUT_S`), and one
# that fails is followed by the old model's.
SWITCH_S: Final = 2 * 2820.0 + 600.0
PROFILE_S: Final = 10.0
MEND_AGAIN_S: Final = 60.0  # after a mend that failed; doubled after each further one
MEND_MOST_S: Final = 900.0
# What the program reads of the settings: the model server's, coding mode's and where it is.
_SECTIONS: Final = {"strata", "coding", "model"}


def _setting(tool: str) -> dict[str, Any]:
    """Return which Jarvis this is, and whose request it answers."""
    request = current_request()
    return {
        "python": sys.executable,
        "search": os.environ.get("PATH", os.defpath),
        "sandbox": paths.profile() == paths.SANDBOX,
        "request": None if request is None else request_fields(request, tool),
    }


@dataclass(frozen=True, slots=True)
class Switched:
    """How a switch ended: the mode now, and `error` when it could not be made.

    `changed` is false when Jarvis was in that mode already. `line` is what the user is told of it.
    """

    mode: Mode
    changed: bool = False
    error: str = ""
    line: str = ""


class Switcher:
    """Has the mode of one Jarvis switched. `busy` says whether another request is in flight."""

    def __init__(
        self,
        config: Config,
        audit: AuditLog,
        *,
        busy: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], float] = time.time,
    ) -> None:
        """Switch `config`'s Jarvis; `clock` times the mends, `now` the idle time."""
        super().__init__()
        self.config = config
        self.audit = audit
        self.busy = busy
        self._clock = clock
        self._now = now
        self._mend_wait = 0.0  # after the last mend, which failed
        self._mend_at = -math.inf  # no mend by `mend_when_due` before this

    def switch(
        self,
        to: Mode,
        by: By,
        say: Callable[[str], None] = lambda _line: None,
        *,
        rehold: Callable[[], None] = lambda: None,
    ) -> Switched:
        """Put Jarvis in mode `to`; `say` gets the line for the user before a restart.

        `rehold` is called once requests may begin again and before another switch can: a request
        that makes the switch itself takes its mark back there (`Answering.hold`), so it goes on
        in the mode it switched to.

        Nothing changes when Jarvis is in that mode with all its files, when a request is in flight
        in any Jarvis process, or when the mode's model cannot be served or does not fit into
        memory. A server that does not come back gets its old files again. One that is off is not
        started.
        """
        done = self._asked(to, by, say, rehold)
        if done is not None:
            return done
        # It ended in the middle of it, and nothing is known of how far it came.
        LOG.warning("jarvis-tools ended during a switch of the mode")
        self.mend()
        mode = read_state().mode
        return Switched(mode, error="" if mode == to else said("switch_cut_off", mode=mode))

    def _asked(
        self,
        to: Mode,
        by: By | Literal["mend"],
        say: Callable[[str], None],
        rehold: Callable[[], None],
    ) -> Switched | None:
        """Ask the program for a switch; None when it ended or hung in the middle."""

        def back(told: dict[str, Any]) -> dict[str, Any] | None:
            match told.get("what"):
                case "busy":
                    return {"go": self.busy()}
                case "hold":
                    rehold()
                    return {"go": True}
                case "audit":
                    # As `ramguard` writes its refusals: in the log without who asked.
                    refused = told["event"] == "ram_refused"
                    privacy = self.config.privacy
                    log = AuditLog(paths.audit_file(), privacy=privacy) if refused else self.audit
                    log.record(told["event"], **told["about"])
                case _ if told["type"] == "started":
                    say(told["text"])
                case _:
                    pass
            return None

        values = self.config.model_dump(mode="json", include=_SECTIONS)
        try:
            answer = _program(self.config.tools).call(
                "switch_model",
                {"mode": to},
                session=SESSION,
                within=SWITCH_S,
                setting=_setting("switch_model") | {"values": values, "by": by},
                back=back,
            )
        except TimeoutError:
            return None
        if answer is None:
            return Switched(read_state().mode, error=said("switch_no_program"))
        if not answer:
            return None
        done = answer["done"]
        return Switched(
            done.get("mode") or read_state().mode,
            changed=bool(done.get("changed")),
            error=str(done["error"]),
            line=str(done.get("line", "")),
        )

    def mend(self) -> Switched | None:
        """Make a switch that was killed whole, in the mode in force; None when there is none.

        A switch under way holds the lock the program waits for, and has ended then.
        """
        state = read_state()
        if state.pending is None or self.config.strata.mode != "local":
            return None
        done = self._asked(state.mode, "mend", lambda _line: None, lambda: None)
        mode = read_state().mode
        return done or Switched(mode, error=said("switch_cut_off", mode=mode))

    def mend_when_due(self) -> None:
        """Mend as the voice service does each minute, waiting ever longer after one that failed.

        A server that does not answer on the files of the mode in force either would else be
        restarted each minute, and no request begins meanwhile.
        """
        if self._clock() < self._mend_at:
            return
        done = self.mend()
        if done is None or done.error in {"", BUSY}:
            self._mend_wait = 0.0
            return
        self._mend_wait = min(max(2 * self._mend_wait, MEND_AGAIN_S), MEND_MOST_S)
        self._mend_at = self._clock() + self._mend_wait
        LOG.warning("a switch that was killed could not be mended: %s", done.error)

    def idle(self) -> bool:
        """Whether coding mode went unused too long, so `back_if_idle` would leave it."""
        return idle_too_long(self.config, self._now())

    def back_if_idle(
        self,
        say: Callable[[str], None] = lambda _line: None,
        *,
        rehold: Callable[[], None] = lambda: None,
    ) -> Switched | None:
        """Go back to the normal mode when coding mode went unused too long; else do nothing.

        `say` gets the line for the user and `rehold` is called as in `switch`. The program looks at
        the time again with the locks held: a request that ended meanwhile stamped its use.
        """
        return self.switch("normal", "idle", say, rehold=rehold) if self.idle() else None


def switch_profile(tools: ToolsConfig, to: str) -> Result:
    """Switch the profile.

    Raises:
        OperationRefusedError: the request is not the owner's own, or does not name the choice.
        OperationError: the choice could not be written, or the program did not answer.
    """
    asked, was = {"profile": to}, profiles.chosen()
    try:
        done = _program(tools).call(
            "switch_profile",
            asked,
            session=SESSION,
            within=PROFILE_S,
            setting=_setting("switch_profile"),
        )
    except TimeoutError:
        done = {}
    if done is None:
        raise OperationError(said("profile_failed"))
    if not done:
        # It ended in the middle of it. The profile that is chosen now holds, and the voice service
        # restarts into it, also without the note.
        LOG.warning("jarvis-tools ended during a switch of the profile")
        if profiles.chosen() != to:
            raise OperationError(said("profile_failed"))
        if was == to:
            return Result(said("profile_same", to=to))
        return Result(said("profile_switched", to=to), spoken=said("profile_spoken", to=to))
    if (failed := done.get("failed")) is not None:
        if failed["kind"] == "refused":
            raise OperationRefusedError(failed["text"])
        raise OperationError(failed["text"])
    return Result(done["done"]["text"], spoken=done["done"]["spoken"])


def _program(tools: ToolsConfig) -> ToolProgram:
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools))
