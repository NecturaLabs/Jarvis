"""Switching the mode and the profile by the Rust program `jarvis-tools` (`[tools] switching`).

The program makes the whole switch under the locks that Python takes too (`modes.py`), and decides
again whose request it is. Python says whether the voice service is in a request, takes its own mark
back, shows the lines and keeps the audit log. A call the program never had is Python's to do.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING, Any, Final, override

from jarvis import paths, profiles
from jarvis.audit import AuditLog
from jarvis.gatewire import request_fields
from jarvis.operations import OperationError, OperationRefusedError, Result, current_request
from jarvis_host.modes import Switched, Switcher, read_state
from jarvis_host.services import said

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from jarvis.config import Config, ToolsConfig
    from jarvis_host.modes import By, Mode
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "switching"  # the program keeps nothing between two calls
# A load may take as long as Strata lets an engine start (`jarvis.model.LOAD_TIMEOUT_S`), and one
# that fails is followed by the old model's.
SWITCH_S: Final = 2 * 2820.0 + 600.0
PROFILE_S: Final = 10.0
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


class RustSwitcher(Switcher):
    """The switch of modes, which the program makes when the model asks for it."""

    program: ToolProgram | None = None

    @override
    def switch(
        self,
        to: Mode,
        by: By,
        say: Callable[[str], None] = lambda _line: None,
        *,
        rehold: Callable[[], None] = lambda: None,
        only_if: Callable[[], bool] = lambda: True,
        waiting: Callable[[Mode], AbstractContextManager[object]] | None = None,
    ) -> Switched:
        """Make the model's switch by the program, and any other as `Switcher` does."""
        more = {} if waiting is None else {"waiting": waiting}
        if by != "model" or self.program is None:
            return super().switch(to, by, say, rehold=rehold, only_if=only_if, **more)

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
            done = self.program.call(
                "switch_model",
                {"mode": to},
                session=SESSION,
                within=SWITCH_S,
                setting=_setting("switch_model") | {"values": values},
                back=back,
            )
        except TimeoutError:
            done = {}
        if done is None:
            return super().switch(to, by, say, rehold=rehold, only_if=only_if, **more)
        if done:
            error = str(done["done"]["error"])
            return Switched(read_state().mode, changed=not error, error=error)
        # It ended in the middle of it, and nothing is known of how far it came.
        LOG.warning("jarvis-tools ended during a switch of the mode")
        self.mend()
        mode = read_state().mode
        return Switched(mode, error="" if mode == to else said("switch_cut_off", mode=mode))


def switcher_for(config: Config, *args: Any, **how: Any) -> Switcher:  # ruff: ignore[any-type] - as `Switcher` takes them
    """Return the switch of modes, as `[tools] switching` says."""
    if (program := _program(config.tools)) is None:
        return Switcher(config, *args, **how)
    made = RustSwitcher(config, *args, **how)
    made.program = program
    return made


def switch_profile(tools: ToolsConfig | None, to: str) -> Result | None:
    """Switch the profile by the program; None when Python must.

    Raises:
        OperationRefusedError: the request is not the owner's own, or does not name the choice.
        OperationError: the choice could not be written.
    """
    if tools is None or (program := _program(tools)) is None:
        return None
    asked, was = {"profile": to}, profiles.chosen()
    try:
        done = program.call(
            "switch_profile",
            asked,
            session=SESSION,
            within=PROFILE_S,
            setting=_setting("switch_profile"),
        )
    except TimeoutError:
        done = {}
    if done is None:
        return None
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


def _program(tools: ToolsConfig) -> ToolProgram | None:
    if tools.switching != "rust":
        return None
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools))
