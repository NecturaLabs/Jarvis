"""`find_processes` and `stop_process`: stop one of the owner's programs, chosen by its PID.

Never by name or pattern (docs/plan.md, Boundaries). `find_processes` lists the owner's own
processes whose names match a spoken name, with PIDs, and `stop_process` stops only a PID that
listing returned in the same request. Before it runs, the PID is bound to its program and start
time, so the call stops that exact process. A request heard in PC audio may stop only what was
opened from PC audio (`pc/spawned.py`): the program, and every window that closes with it.

Without a name, `find_processes` lists every running program of the owner's instead, with its
processes' resident memory and CPU added up. That listing shows no PID and binds none: a program in
it is stopped only after a by-name find.

`jarvis-tools` reads the processes and Hyprland's windows, says which of them are never stopped,
and stops one (ADR 0080): it holds the process by a pidfd and checks it again before the signal, so
a PID that ended and was reused in between is never signalled. It also finds what a watch is to be
set on. Without the program nothing is listed, watched or stopped. Python keeps whose request it is
and which PIDs a request was shown. Program names and window titles are other programs' words: the
listing carries the `process` origin and reaches the model as data.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, TypeAdapter

from jarvis import contract, wording
from jarvis.jsonutil import answered
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    UncertainOutcomeError,
    current_request,
    inert,
)
from jarvis.policy import Origin
from jarvis_host.pc import hyprland
from jarvis_host.pc.desktopapps import application_dirs
from jarvis_host.pc.ownerrequest import LISTING_OR_REMEMBERED, refuse_unless_owner
from jarvis_host.pc.spawned import SPAWNS, CallerSpawns
from jarvis_host.pc.windows import Win  # ruff: ignore[typing-only-first-party-import] - pydantic reads it

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config_tools import ToolsConfig
    from jarvis.operations import Request
    from jarvis_host.toolprogram import ToolProgram

log = logging.getLogger(__name__)

_FACTS: Final = contract.PROCESSES
_SAID: Final[dict[str, dict[str, str]]] = _FACTS["said"]
STOP_WAIT_S: Final[float] = _FACTS["limits"]["stop_wait_s"]
SESSION: Final = "processes"  # the program keeps nothing between two calls
WITHIN_S: Final = 10.0  # for a program that hangs: a listing of all measures for half a second
UNREADABLE: Final = "the process of that window cannot be read."


class NoNameError(ValueError):
    """What was said names no program; the message says so."""


@dataclass(frozen=True, slots=True)
class Shown:
    """A process a listing shows: its program, start time and row.

    `title` is the window title it matched by, when nothing else of it did.
    """

    pid: int
    program: str
    started: int
    title: str
    row: str


@dataclass(frozen=True, slots=True)
class Listing:
    """What `find_processes` says, and the processes it shows."""

    text: str
    note: str
    shown: list[Shown] = field(default_factory=list[Shown])


@dataclass(slots=True)
class _Shown:
    """The PIDs `find_processes` listed in one request.

    Each with its program, start time and, for a match by a window title alone, that title.
    """

    request: Request | None = None
    targets: dict[int, tuple[str, int, str]] = field(
        default_factory=dict[int, tuple[str, int, str]]
    )
    message: int = 0  # the model message whose call listed them last (a watch needs it read)


_LISTING: Final = TypeAdapter(Listing)


class _Process(BaseModel):
    program: str
    started: int
    own: bool  # the user's


class Target(BaseModel):
    """What a watch is to be set on, as it is now. None: it is gone."""

    window: Win | None
    process: _Process | None


def _said(about: str, what: str, **with_: object) -> str:
    """Return one of the texts that the Rust program says as well."""
    return _SAID[about][what].format(**with_)


def _refusal(failed: dict[str, Any]) -> OperationError:
    """Return what the program refused or could not do."""
    kind = OperationRefusedError if failed["kind"] == "refused" else OperationError
    return kind(failed["text"], origin=Origin(failed["origin"]), note=failed["note"])


class ProcessOps:
    """`find_processes` and `stop_process`, whose lists and stops are the program's."""

    def __init__(  # ruff: ignore[too-many-parameters] - what the program is told of the PC, all keyword-only
        self,
        program: ToolProgram,
        *,
        proc: Path = Path("/proc"),
        uid: int | None = None,
        self_pid: int | None = None,
        clock: Callable[[], float] = time.time,
        ticks_per_s: int | None = None,
        page_size: int | None = None,
        cpus: int | None = None,
        spawns: CallerSpawns = SPAWNS,
    ) -> None:
        """Have `program` read `proc` as the owner `uid`; Jarvis's own PID is `self_pid`.

        `spawns` is what requests heard in PC audio opened: all that such a request may stop.
        """
        super().__init__()
        self.tools = program
        self._spawns = spawns
        self._proc = proc
        self._uid = os.getuid() if uid is None else uid
        self._self = os.getpid() if self_pid is None else self_pid
        self._clock = clock
        self._ticks = ticks_per_s or os.sysconf("SC_CLK_TCK")
        self._page = page_size or os.sysconf("SC_PAGE_SIZE")
        self._cpus = cpus or os.cpu_count() or 1
        self._lock = threading.Lock()
        self._shown = _Shown()

    # --- the program ----------------------------------------------------------------------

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

    def look(self, args: dict[str, Any]) -> Listing:
        """List the owner's stoppable processes that match the spoken name, or every program.

        What was said may name no program: that is a `NoNameError`.

        Raises:
            OperationError: there is no list.
        """

        def no_name(failed: dict[str, Any]) -> NoNameError:
            return NoNameError(str(failed["text"]))

        said = self.ask("find_processes", args, WITHIN_S)
        if (found := answered(said or {}, _LISTING.validate_python, no_name)) is None:
            raise OperationError(_said("stop", "unlistable"))
        return found

    def check(self, pid: int, program: str, start: int, *, foreign: bool) -> None:
        """Refuse unless `pid` is still the listed process and may be stopped with its windows.

        `foreign` is a request heard in PC audio. A process that is protected, or that has a window
        which must stay, is an `OperationRefusedError`.

        Raises:
            OperationError: the process ended or is another one now, or nobody could look.
        """
        listed = self._as_listed(pid, program, start, foreign=foreign)
        said = self.ask("check_process", listed, WITHIN_S)
        if not answered(said or {}, lambda _done: True, _refusal):
            raise OperationError(_said("stop", "no_windows"))

    def end(self, pid: int, program: str, start: int, *, force: bool, foreign: bool) -> bool:
        """Tell the listed process to end, and return whether it did in `STOP_WAIT_S`.

        Raises:
            OperationError: it ended before, could not be reached, or may not be stopped.
            UncertainOutcomeError: it may have been told, and still runs as far as is known.
        """
        # The program tells the process nothing after this, long before nobody waits any more. The
        # clock is the one that runs on while the program is stopped.
        until = time.clock_gettime(time.CLOCK_BOOTTIME) + WITHIN_S / 2
        listed = self._as_listed(pid, program, start, foreign=foreign)
        asked = listed | {"force": force, "until": until}
        said = self.ask("stop_process", asked, WITHIN_S + STOP_WAIT_S)
        if said is None:  # it never had the call
            raise OperationError(_said("stop", "no_windows"))
        ended = answered(said, lambda done: done["ended"] is True, _refusal)
        if ended is not None:
            return ended
        # It ended or hung with the call. What was told to stop once is not told again.
        with contextlib.suppress(OperationError):
            if not self.runs(pid, start):
                return True
        raise UncertainOutcomeError(_said("stop", "uncertain", program=program))

    def target(
        self, window: tuple[str, str, str, int] | None = None, pid: int | None = None
    ) -> Target:
        """Return this window and this process as they are now.

        Raises:
            OperationError: that is not known.
        """

        def unknown(failed: dict[str, Any]) -> OperationError:
            return OperationError(str(failed["text"]))

        said = self.ask("watch_target", {"window": window, "pid": pid}, WITHIN_S)
        if (found := answered(said or {}, Target.model_validate, unknown)) is None:
            missing = ("stop", "unlistable") if window is None else ("watch", "windows_hang")
            raise OperationError(_said(*missing))
        return found

    def runs(self, pid: int, start: int) -> bool:
        """Whether the process started at `start` still has this PID."""
        found = self.target(pid=pid).process
        return found is not None and found.started == start

    def window_target(self, pid: int) -> tuple[str, int]:
        """Return the program and start time of a PID from a bound window.

        Raises:
            OperationError: the PID cannot be read or does not belong to the owner.
        """
        found = self.target(pid=pid).process if pid > 1 else None
        if found is None or not found.own:
            raise OperationError(UNREADABLE)
        return found.program, found.started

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

    # --- find_processes -------------------------------------------------------------------

    def find(self, args: dict[str, Any]) -> Result:
        """List what `look` finds, and keep which PIDs this request was shown."""
        try:
            listing = self.look(args)
        except NoNameError as exc:
            no_name = wording.line(wording.FAILED, str(exc), wording.ASK_WHICH)
            return Result(no_name, ok=False)
        if "name" not in args:
            return Result(listing.text, Origin.PROCESS, note=listing.note)
        with self._lock:
            request = current_request()
            if self._shown.request is not request:
                self._shown = _Shown(request)
            self._shown.message = request.message if request is not None else 0
            for item in listing.shown:
                self._shown.targets[item.pid] = (item.program, item.started, item.title)
        rows = {item.pid: inert(item.row) for item in listing.shown}
        return Result(
            listing.text,
            Origin.PROCESS,
            delivered=self._reached(request, rows),
            note=listing.note,
        )

    def _reached(self, request: Request | None, rows: dict[int, str]) -> Callable[[str], None]:
        """Return what keeps only the PIDs whose whole row reached the model.

        The agent cuts a long result to its cap: a PID in a row it cut, or cut short, was never
        read, so it may not be stopped or watched.
        """

        def reached(body: str) -> None:
            with self._lock:
                if self._shown.request is not request:
                    return
                for pid, row in rows.items():
                    if f"\n{row}" not in body:
                        self._shown.targets.pop(pid, None)

        return reached

    # --- stop_process ---------------------------------------------------------------------

    @staticmethod
    def _owner_request() -> Request:
        return refuse_unless_owner(
            current_request(),
            _said("stop", "action"),
            allow_delegated=True,
            allow_scheduled=True,
            allowed_outside=LISTING_OR_REMEMBERED,
        )

    def _listed(self, request: Request, pid: int, verb: str = "stop") -> tuple[str, int, str]:
        """Return what `find_processes` listed for `pid` in `request`, read by the model.

        A PID written beside its listing, in the same model message, is a guess: refused, as a
        window number is.

        Raises:
            OperationError: the PID was not listed in this request, or not read yet.
        """
        with self._lock:
            target = self._shown.targets.get(pid) if self._shown.request is request else None
            unread = target is not None and request.message <= self._shown.message
        if target is None:
            raise OperationError(_said("stop", "unlisted", pid=pid, verb=verb))
        if unread:
            raise OperationError(_said("stop", "unread"))
        return target

    def watched(self, pid: int) -> tuple[str, int]:
        """Return the program and start time of a PID `find_processes` listed in this request.

        The listing must have been read: a PID written beside it, in the same model message, is
        a guess, as for the window tools.

        Raises:
            OperationError: no owner's request is being handled, it holds outside text, the PID
                was not listed in it or not read yet, or it is no longer the process listed.
        """
        request = refuse_unless_owner(
            current_request(),
            "watch a process",
            allow_delegated=True,
            allowed_outside=LISTING_OR_REMEMBERED,
        )
        program, start, _ = self._listed(request, pid, "watch")
        if not self.runs(pid, start):
            msg = f"PID {pid} is no longer the {program} that was listed."
            raise OperationError(msg, origin=Origin.PROCESS)
        return program, start

    def prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind the PID to the program and start time `find_processes` listed in this request.

        Raises:
            OperationRefusedError: the request is not the owner's own, or one heard in PC audio
                asks to stop a program that was not opened from PC audio, or that has a window
                which was not.
        """
        pid = int(args["pid"])
        request = self._owner_request()
        program, start, window = self._listed(request, pid)
        # By PID and start time: a PID the call's program had may be the owner's program now.
        if request.foreign and not self._spawns.opened_process(pid, start):
            raise OperationRefusedError(_said("stop", "not_heards"))
        self.check(pid, program, start, foreign=request.foreign)
        return {
            "pid": pid,
            "force": bool(args["force"]),
            "program": program,
            "started": start,
            "window": window,
        }

    def stop(self, args: dict[str, Any]) -> Result:
        """Stop the bound process, if it is still that process, and say whether it ended.

        What `prepare` refuses is refused here too: it is checked again with the process held.
        """
        bound = args if "started" in args else self.prepare(args)
        pid, program, start = int(bound["pid"]), str(bound["program"]), int(bound["started"])
        request = self._owner_request()
        self._listed(request, pid)
        force, foreign = bool(bound["force"]), request.foreign
        try:
            ended = self.end(pid, program, start, force=force, foreign=foreign)
        except UncertainOutcomeError as exc:
            # Said here, and not by the caller: the program's name is not Jarvis's own words.
            log.warning("a stop may or may not have gone through: %s", exc)
            text = wording.line(wording.UNCERTAIN, str(exc))
            return Result(text, Origin.PROCESS, ok=False, uncertain=True)
        if ended:
            return Result(_said("stop", "ended", program=program), Origin.PROCESS)
        return Result(
            wording.line(
                wording.FAILED,
                _said("stop", "goes_on", program=program, seconds=f"{STOP_WAIT_S:g}"),
            ),
            Origin.PROCESS,
            ok=False,
            acted=True,
            note=_said("stop", "force"),
        )

    def operations(self) -> list[Operation]:
        """Return `find_processes` and `stop_process`."""
        return [
            Operation.of(
                "find_processes",
                self.find,
            ),
            Operation.of(
                "stop_process",
                self.stop,
                spoken_summary=_stop_summary,
                prepare=self.prepare,
            ),
        ]


def _stop_summary(args: dict[str, Any]) -> str:
    what = "summary_forced" if args.get("force") else "summary"
    target = _said("stop", what, program=args.get("program", _said("stop", "unnamed")))
    if window := args.get("window"):
        return _said("stop", "summary_windows", asked=target, window=window)
    return target


def process_ops(tools: ToolsConfig) -> ProcessOps:
    """Return the process tools with the program that the settings name."""
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return ProcessOps(toolprogram.shared(toolprogram.chosen(tools)))
