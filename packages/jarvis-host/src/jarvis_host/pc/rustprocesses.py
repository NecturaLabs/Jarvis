"""Listing and stopping programs through the Rust program `jarvis-tools` (ADR 0080).

The program reads the processes and Hyprland's windows, says which of them are never stopped, and
stops one. It also finds what a watch is to be set on. Python keeps whose request it is, which PIDs
a request was shown, and all of it for when there is no program.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Final, override

from pydantic import BaseModel, TypeAdapter, ValidationError

from jarvis import contract
from jarvis.operations import OperationError, OperationRefusedError, UncertainOutcomeError
from jarvis.policy import Origin
from jarvis_host.pc import hyprland
from jarvis_host.pc.desktopapps import application_dirs
from jarvis_host.pc.processes import (
    STOP_WAIT_S,
    UNREADABLE,
    Listing,
    NoNameError,
    ProcessOps,
)
from jarvis_host.pc.windows import Win  # ruff: ignore[typing-only-first-party-import] - pydantic reads it

if TYPE_CHECKING:
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "processes"  # the program keeps nothing between two calls
WITHIN_S: Final = 10.0  # for a program that hangs: a listing of all measures for half a second
_LISTING: Final = TypeAdapter(Listing)
_UNCERTAIN: Final[str] = contract.PROCESSES["said"]["stop"]["uncertain"]
_ENDED: Final = frozenset({"Z", "X"})  # states of a process of which only the number is left


class _Process(BaseModel):
    program: str
    started: int
    own: bool  # the user's


class Target(BaseModel):
    """What a watch is to be set on, as it is now. None: it is gone."""

    window: Win | None
    process: _Process | None


class RustProcesses(ProcessOps):
    """The process tools, whose lists and stops are the program's."""

    def __init__(self, program: ToolProgram, **given: Any) -> None:  # ruff: ignore[any-type] - as `ProcessOps` takes them
        """Use `program`; the rest is as for `ProcessOps`."""
        super().__init__(**given)
        self.tools = program

    @override
    def look(self, args: dict[str, Any]) -> Listing:
        # It only reads, so what the program had when it ended is read again here.
        said = self.ask("find_processes", args, WITHIN_S)
        if not said:
            return super().look(args)
        try:
            if "failed" in said:
                raise NoNameError(str(said["failed"]["text"]))
            return _LISTING.validate_python(said.get("done"))
        except ValidationError:  # its message may hold a window's title
            LOG.warning("a list of processes from jarvis-tools has another form; Python lists them")
            return super().look(args)

    @override
    def check(self, pid: int, program: str, start: int, *, foreign: bool) -> None:
        listed = self._as_listed(pid, program, start, foreign=foreign)
        said = self.ask("check_process", listed, WITHIN_S)
        if not said:
            super().check(pid, program, start, foreign=foreign)
            return
        _raise_failed(said)

    @override
    def end(self, pid: int, program: str, start: int, *, force: bool, foreign: bool) -> bool:
        # The program tells the process nothing after this, long before nobody waits any more. The
        # clock is the one that runs on while the program is stopped.
        until = time.clock_gettime(time.CLOCK_BOOTTIME) + WITHIN_S / 2
        listed = self._as_listed(pid, program, start, foreign=foreign)
        asked = listed | {"force": force, "until": until}
        said = self.ask("stop_process", asked, WITHIN_S + STOP_WAIT_S)
        if said is None:  # it never had the call
            return super().end(pid, program, start, force=force, foreign=foreign)
        _raise_failed(said)
        if said:
            return said["done"]["ended"] is True
        # It ended or hung with the call. What was told to stop once is not told again.
        left = self.sample(pid, start, strict=False)
        if left is None or left[0] in _ENDED:
            return True
        raise UncertainOutcomeError(_UNCERTAIN.format(program=program))

    def target(
        self, window: tuple[str, str, str, int] | None = None, pid: int | None = None
    ) -> Target | None:
        """Return this window and this process as they are now, None when Python must look.

        Raises:
            OperationError: the windows are not known.
        """
        said = self.ask("watch_target", {"window": window, "pid": pid}, WITHIN_S)
        if not said:
            return None
        if (failed := said.get("failed")) is not None:
            raise OperationError(str(failed["text"]))
        try:
            return Target.model_validate(said.get("done"))
        except ValidationError:  # its message may hold a window's title
            LOG.warning("what jarvis-tools found for a watch has another form; Python looks")
            return None

    @override
    def runs(self, pid: int, start: int) -> bool:
        if (found := self.target(pid=pid)) is None:
            return super().runs(pid, start)
        return found.process is not None and found.process.started == start

    @override
    def window_target(self, pid: int) -> tuple[str, int]:
        if pid <= 1 or (found := self.target(pid=pid)) is None:
            return super().window_target(pid)
        if found.process is None or not found.process.own:
            raise OperationError(UNREADABLE)
        return found.process.program, found.process.started

    def _as_listed(self, pid: int, program: str, start: int, *, foreign: bool) -> dict[str, Any]:
        """Return the process as it was listed, and what a request heard in PC audio may close."""
        opened = self._spawns.opened() if foreign else []
        return {
            "pid": pid,
            "program": program,
            "started": start,
            "foreign": foreign,
            "opened": [(one.address, one.stable, one.klass, one.pid) for one in opened],
        }

    def ask(self, name: str, args: dict[str, Any], within: float) -> dict[str, Any] | None:
        """Return the program's answer: None when it never had the call, an empty one for none."""
        try:
            return self.tools.call(name, args, session=SESSION, within=within, setting=self.place())
        except TimeoutError:
            return {}

    def place(self) -> dict[str, Any]:
        """Return what the program must know of this PC."""
        path = hyprland.socket_path()
        return {
            "processes": str(self._proc),
            "user": self._uid,
            "own": self._self,
            "now": self._clock(),
            "ticks": self._ticks,
            "page": self._page,
            "processors": self._cpus,
            "socket": None if path is None else str(path),
            "entries": [str(folder.absolute()) for folder in application_dirs()],
        }


def _raise_failed(said: dict[str, Any]) -> None:
    """Raise what the program refused or could not do, as Python raises it."""
    if (failed := said.get("failed")) is None:
        return
    kind = OperationRefusedError if failed["kind"] == "refused" else OperationError
    raise kind(failed["text"], origin=Origin(failed["origin"]), note=failed["note"])


def process_ops(tools: ToolsConfig) -> ProcessOps:
    """Return the process tools as `[tools] processes` says."""
    if tools.processes != "rust":
        return ProcessOps()
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return RustProcesses(toolprogram.shared(toolprogram.chosen(tools)))
