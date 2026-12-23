"""`pc_watch`, `pc_watches` and `pc_watch_stop`: tell the owner when something shows on a screen.

The owner asks, in any words, to be told when something shows up in a window, a workspace or on
the screen; the model starts a watch with its own short description of what to look for. While
the voice service is idle it takes a picture now and then (the same capture as `pc_screenshot`:
`grim` only reads frames, nothing is focused, moved or resized) and asks the model one question
about it: no conversation, nothing run, the picture marked as outside data, an answer of YES or NO
(`Judge.glance`; the tools are sent only so the server keeps its pinned prompt, and no call is ever
run). Anything but a leading YES is a no. On a YES Jarvis says a fixed line built from the
condition (or the model's own short `say` line, written when the watch began), never words read off
the screen, and only when the condition starts to show: a line that stays up is said once.

The watch hashes the capture and asks the model only when the picture changed. A window watch
can also look for a freeze using the same capture and the process's state and CPU time.
Each watch is bounded: it checks at most every 10
seconds, ends after `for_min` minutes (at most 12 hours), and at most two run at once. A watch lives
in the voice service's process (`jarvisctl run`) and ends with it; the other channels do not offer
it. Checks are made only between requests, never while Jarvis speaks or is paused, and a check is
dropped when a request begins (`voice/` decides when). Times are the wall clock, which runs on
through a suspend: a watch whose time passed while the PC slept ends at the first look after it.
The time a freeze or a wait on a disk has lasted counts only awake time.

`ScreenWatch.look` is one look at what is watched, compared with the look before it. All the rest is
the list of watches, what the model is asked and when a line is said. The Rust program can make the
look (`rustwatch.py`).
"""

import hashlib
import threading
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, Protocol

from jarvis import contract, wording
from jarvis.operations import Operation, OperationError, Result, current_request
from jarvis.pictures import SHOWN_SIDE, PictureError, prepare
from jarvis.policy import Origin
from jarvis_host.pc.apps import BACKGROUND, SPECIAL, WORKSPACES
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.processes import ProcessOps
from jarvis_host.pc.windows import MAX_LISTED, Win, WindowOps, printable, shown, where

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.pictures import Picture
    from jarvis_host.pc.screenshot import ScreenshotOps

EVERY_DEFAULT_S = 20
EVERY_MIN_S = 10
EVERY_MAX_S = 300
FOR_DEFAULT_MIN = 120
FOR_MAX_MIN = 720
MAX_WATCHES = 2
COOL_DOWN_MIN_S = (
    60.0  # after an announcement: at least this long, or three checks, whichever is more
)
COOL_DOWN_CHECKS = 3
MAX_CONDITION = 120
MAX_SAY = 60  # the spoken line the model may give instead of the condition
FAILURES_END = 3  # checks that fail one after another end a watch
KINDS = ("window", "workspace", "screen", "process")
MAX_PROCESS_WATCHES = 4  # read from /proc: no picture, no model call
_FACTS: Final = contract.PROCESSES["watch"]
SAID: Final[dict[str, str]] = contract.PROCESSES["said"]["watch"]
STUCK_S: Final[float] = _FACTS["stuck_s"]  # waiting on a disk or device this long is stuck
# ... at this many checks in a row, and no other: two looks prove no wait between them.
STUCK_CHECKS: Final[int] = _FACTS["stuck_checks"]
_STOPPED = frozenset({"T", "t"})  # stopped by a signal, or held by a debugger
_ENDED = frozenset({"Z", "X", "x"})  # exited; a zombie only waits for its parent
FREEZE_CHANGES: Final[int] = _FACTS["freeze_changes"]
FREEZE_CHECKS: Final[int] = _FACTS["freeze_checks"]
FREEZE_S: Final[float] = _FACTS["freeze_s"]
FREEZE_CPU: Final[float] = _FACTS["freeze_cpu"]  # fraction of one core
FREEZE_LONG_S: Final[float] = _FACTS["freeze_long_s"]
NEEDS_PICTURES = (
    "a screen cannot be watched for a condition while the picture reader is off. "
    f"{wording.TELL_OWNER}"
)
NOT_HERE = "a watch runs only in the voice service, so it cannot be set from here."
_NO_PID = (
    "a process watch needs a PID that find_processes listed in this request. Call find_processes "
    "first."
)
_NO_WINDOW = (
    "a window watch needs a number that pc_windows listed in this request. Call pc_windows first."
)
_NO_WORKSPACE = "a workspace watch needs a workspace. Ask the owner which one."
_NO_CONDITION = "a screen watch needs something to look for. Ask the owner what to look for."


class Line(NamedTuple):
    """A line Jarvis says, which also knows how it reads written.

    `spoken` is what is said: names by program, times rounded, no PID. `written` is the same line
    for a screen, with the PID and the exact seconds.
    """

    spoken: str
    written: str

    @classmethod
    def plain(cls, text: str) -> Line:
        """Return a line that reads the same spoken and written."""
        return cls(text, text)


def about(seconds: float) -> str:
    """Say a length of time roughly, as a voice would: "about 40 seconds", "about 3 minutes"."""
    if seconds < 50:  # ruff: ignore[magic-value-comparison] - nearly a minute
        return f"about {max(round(seconds / 10) * 10, 10)} seconds"
    if seconds < 90:  # ruff: ignore[magic-value-comparison] - a minute and a half
        return "about a minute"
    return f"about {round(seconds / 60)} minutes"


class Judge(Protocol):
    """The model's side of a watch: can it see pictures, and does one show a condition."""

    def sees(self) -> bool:
        """Whether the model can see pictures now."""
        ...

    def glance(self, picture: Picture, condition: str) -> bool:
        """Return whether `picture` shows `condition`, from one model call without tools."""
        ...


class _Audit(Protocol):
    def record(self, event: str, **fields: object) -> None: ...


type Trouble = Literal["stopped", "stuck"]
type Change = Literal["ended", "stopped", "stuck", "running"]
type Moves = Literal["frozen", "moving"]


@dataclass(slots=True)
class Wait:
    """How a watched process was at the last look, for the next one to go on from."""

    trouble: Trouble | None = None
    since: float = 0.0  # the first look of this wait on a disk or device (0: none)
    looks: int = 0  # looks in a row that found it waiting


@dataclass(slots=True)
class Freeze:
    """How long a window's pictures have been the same, for the next look to go on from."""

    frame: str = ""
    changes: int = 0
    identical: int = 0
    elapsed: float = 0.0
    ticks: int = 0  # of its process, over the same pictures
    last: tuple[float, int] | None = None  # when the last one was taken, and the ticks by then
    alarmed: bool = False
    explained: bool = False  # what was said of its process explains this streak already

    def observe(self, frame: str, now: float, ticks: int, ticks_per_s: int) -> Moves | None:
        """Update the shown streak and return the new freeze or recovery state, if any."""
        previous, self.last = self.last, (now, ticks)
        if self.frame != frame:
            if self.frame:
                self.changes = min(self.changes + 1, FREEZE_CHANGES)
            self.frame = frame
            self.identical = 0
            self.elapsed = 0.0
            self.ticks = 0
            self.explained = False
            if self.alarmed:
                self.alarmed = False
                return "moving"
            return None
        self.identical += 1
        if previous is not None:
            self.elapsed += max(now - previous[0], 0)
            self.ticks += max(ticks - previous[1], 0)
        if self.alarmed or self.explained or self.changes < FREEZE_CHANGES:
            return None
        if self.elapsed >= FREEZE_LONG_S or (
            self.elapsed >= FREEZE_S
            and self.identical >= FREEZE_CHECKS
            and self.ticks < self.elapsed * (FREEZE_CPU * ticks_per_s)
        ):
            self.alarmed = True
            self.changes = 0
            return "frozen"
        return None


@dataclass(slots=True)
class Look:
    """What one look at a watch found, before the model is asked about its picture."""

    wait: Wait
    freeze: Freeze | None
    change: Change | None = None  # what is new of its process
    waited: float = 0.0  # how long that has waited, when it is stuck
    gone: bool = False  # its window is closed, or another program's by now
    compared: bool = False  # this look compared a picture for the freeze
    moves: Moves | None = None  # what is new of its picture
    frame: str = ""  # the picture's hash; empty when none was taken
    picture: bytes | None = None  # the picture, when the model has not judged it yet
    failed: str | None = None  # why the look did not get to its end


@dataclass(slots=True)
class Watch:
    """One running watch: what it looks at, for what, how often and until when."""

    ident: int
    kind: str
    condition: str
    every_s: float
    repeat: bool
    ends_at: float
    next_at: float
    window: Win | None = None
    workspace: str = ""
    quiet_until: float = 0.0
    failures: int = 0
    announced: int = 0
    active: bool = True
    pid: int = 0  # a process watch's process: its PID, program and start time
    program: str = ""
    started: int = 0
    wait: Wait = field(default_factory=Wait)  # its trouble is what was last said about it
    showing: bool = False  # the last check saw the condition: the next YES is not new
    say: str = ""  # the model's own short line for a YES; empty says the condition
    condition_frame: str = ""
    condition_pending: bool = False  # a new YES observed during the announcement cool-down
    freeze: Freeze | None = None

    def judged(self, now: float) -> bool:
        """Whether the model is to look for the condition now."""
        return bool(self.condition) and (self.freeze is not None or now >= self.quiet_until)

    def of(self) -> str:
        """Return what it looks at, in words."""
        if self.kind == "window" and self.window is not None:
            return f"the {self.program or self.window.app} window"
        if self.kind == "workspace":
            return f"the windows {where(self.workspace)}"
        if self.kind == "process":
            return self.process_name()
        return "the screen"

    def process_name(self) -> str:
        """Return the process's name and PID, as it is written."""
        return f"{self.program} (PID {self.pid})"

    def said_name(self) -> str:
        """Return what a process is called aloud: its program, without the PID."""
        return self.program

    def looking_for(self) -> str:
        """Return the condition, a freeze, or both."""
        return " and ".join(
            part for part in (self.condition, "a freeze" if self.freeze else "") if part
        )


def _over(watch: Watch) -> Line:
    """Return what Jarvis says when a watch's time is up."""
    if watch.kind == "process":
        return Line(
            f"My watch on {watch.said_name()} is over.", f"My watch on {watch.of()} is over."
        )
    return Line.plain(f"My watch for {watch.looking_for()} is over.")


def _summary(args: dict[str, Any]) -> str:
    """Return what the owner is asked to allow: what is watched and, when given, the line said."""
    if args.get("of") == "process":
        program = printable(str(args.get("program", "")), MAX_SAY) or "a program"
        return f"watch {program} and say if it exits, stops or gets stuck"
    condition = _condition(str(args.get("condition", "")))
    if args.get("frozen"):
        program = args.get("program") or args.get("app")
        asked = f"watch {f'the {program} window' if program else 'a window'} for a freeze"
        if condition:
            asked += f" and for {condition}"
    elif app := args.get("app"):
        asked = f"watch the {app} window for {condition or 'something'}"
    else:
        asked = f"watch for {condition or 'something'}"
    say = printable(str(args.get("say", "")), MAX_SAY).rstrip(" .!?,;:")
    if condition and say:
        asked += f" and then say heads up, {say}"
    return asked


def window_identity(window: Win) -> tuple[str, str, str, int]:
    """Return what tells a window apart from a later one at the same address."""
    return window.address, window.stable, window.klass, window.pid


def _watches_freeze(args: dict[str, Any]) -> bool:
    """Whether this is a freeze watch, which requires a window target.

    Raises:
        OperationError: frozen was requested for another kind of watch.
    """
    frozen = bool(args.get("frozen"))
    if frozen and args["of"] != "window":
        msg = "a freeze watch needs a window."
        raise OperationError(msg)
    return frozen


def _heads_up(watch: Watch) -> str:
    """Return the line said when a screen watch's condition starts to show."""
    return f"Heads up: {watch.say or watch.condition}."


def _owner_only() -> None:
    """Refuse unless the owner's own request is being handled (not PC audio, not a job)."""
    refuse_unless_owner(current_request(), "set a watch", allow_delegated=True)


def _condition(text: str) -> str:
    """Return the model's description of what to look for as one short line."""
    return printable(text, MAX_CONDITION).rstrip(" .!?,;:")


class AbandonedError(Exception):
    """A check was dropped because the voice service stopped being idle; it is not a failure."""


@dataclass(slots=True)
class _Shared:
    watches: dict[int, Watch] = field(default_factory=dict[int, Watch])
    free: int = 1
    checking: bool = False


class ScreenWatch:
    """Builds the watch operations and makes the checks the voice service asks for."""

    def __init__(  # ruff: ignore[too-many-parameters] - wall time for expiry and awake time for frames
        self,
        windows: WindowOps,
        shots: ScreenshotOps,
        processes: ProcessOps | None = None,
        *,
        clock: Callable[[], float] = time.time,
        freeze_clock: Callable[[], float] = time.monotonic,
        audit: _Audit | None = None,
    ) -> None:
        """Capture through `shots`, find windows through `windows`, read time from `clock`.

        Wall time runs through suspend. The freeze clock counts only awake time, for a freeze and
        for a wait on a disk.
        """
        super().__init__()
        self._windows = windows
        self._shots = shots
        self._processes = ProcessOps() if processes is None else processes
        self._clock = clock
        self._freeze_clock = freeze_clock
        self._audit = audit
        self._judge: Judge | None = None
        self.written_lines: list[str] = []
        self._lock = threading.Lock()
        self._shared = _Shared()

    @property
    def windows(self) -> WindowOps:
        """The window tools the watches bind their windows through (shared with `pc_windows`)."""
        return self._windows

    @property
    def processes(self) -> ProcessOps:
        """The process tools a process watch binds its PID through (`find_processes`'s)."""
        return self._processes

    def attach(self, judge: Judge) -> None:
        """Let the model judge the pictures (it is built after the operations)."""
        self._judge = judge

    def _record(self, event: str, watch: Watch, **fields: object) -> None:
        if self._audit is not None:
            self._audit.record(
                event,
                watch=watch.ident,
                of=watch.kind,
                condition=watch.condition,
                frozen=watch.freeze is not None,
                **fields,
            )

    # --- the operations ---------------------------------------------------------------------

    def start(self, args: dict[str, Any]) -> Result:
        """Start a watch on a window, a workspace or the screen.

        Raises:
            OperationError: not the owner's own request, the model cannot see pictures, two
                watches already run, or the window or workspace is not given (or not listed in
                this request, as for the window tools).
        """
        _owner_only()
        frozen = _watches_freeze(args)
        if str(args["of"]) == "process":
            return self._start_process(args)
        condition = self._screen_condition(args, frozen=frozen)
        kind = str(args["of"])
        window: Win | None = None
        workspace = ""
        if kind == "window":
            if "window_identity" not in args:
                args = self._bind_window(args, frozen=frozen)
            window = self._bound_window(args)
        elif kind == "workspace":
            wanted = args["workspace"]
            workspace = SPECIAL if wanted == BACKGROUND else str(wanted)
        say = printable(str(args.get("say", "")), MAX_SAY).rstrip(" .!?,;:") if condition else ""
        now = self._clock()
        every_s = float(args["every_s"])
        with self._lock:
            if self._screens() >= MAX_WATCHES:
                msg = "two watches already run. Stop one with pc_watch_stop first."
                raise OperationError(msg)
            watch = Watch(
                self._shared.free,
                kind,
                condition,
                every_s,
                bool(args["repeat"]),
                now + float(args["for_min"]) * 60,
                now,  # the first look is at once
                window,
                workspace,
                say=say,
                freeze=Freeze() if frozen else None,
                pid=window.pid if frozen and window is not None else 0,
                program=str(args.get("program", "")),
                started=int(args.get("started", 0)),
            )
            self._shared.free += 1
            self._shared.watches[watch.ident] = watch
        self._record(
            "watch_started",
            watch,
            every_s=every_s,
            for_min=args["for_min"],
            repeat=watch.repeat,
            say=say,
            **({"pid": watch.pid} if frozen else {}),
        )
        again = "each time it starts to show" if watch.repeat else "the first time it shows"
        announcement = f' It will say "{_heads_up(watch)}" {again}.' if condition else ""
        return Result(
            f"Watching {watch.of()} for: {watch.looking_for()}.{announcement}",
            Origin.PROCESS if kind == "window" else Origin.TOOL_STATUS,
            note=(
                f"It checks every {every_s:g} seconds for {args['for_min']} minutes. To stop it, "
                f"call pc_watch_stop with watch {watch.ident}; the owner does not know that number."
            ),
        )

    def _prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind a listed target before the owner can be asked about the watch.

        Raises:
            OperationError: the request cannot set this watch or its target is unavailable.
        """
        _owner_only()
        frozen = _watches_freeze(args)
        if args["of"] == "process":
            if args.get("pid") is None:
                raise OperationError(_NO_PID)
            program, _ = self._processes.watched(int(args["pid"]))
            return {**args, "program": program}
        self._screen_condition(args, frozen=frozen)
        return self._bind_window(args, frozen=frozen) if args["of"] == "window" else args

    def _screen_condition(self, args: dict[str, Any], *, frozen: bool) -> str:
        """Return the condition after checking whether the requested screen watch can run.

        Raises:
            OperationError: the watch has no condition, model vision or workspace when required.
        """
        condition = _condition(str(args.get("condition", "")))
        if (condition or not frozen) and (self._judge is None or not self._judge.sees()):
            raise OperationError(NEEDS_PICTURES)
        if args["of"] == "workspace" and args.get("workspace") is None:
            raise OperationError(_NO_WORKSPACE)
        if not condition and not frozen:
            raise OperationError(_NO_CONDITION)
        return condition

    def _bind_window(self, args: dict[str, Any], *, frozen: bool) -> dict[str, Any]:
        """Bind a window from the read listing and, for a freeze watch, its process.

        Raises:
            OperationError: the request has no window number or its target is unavailable.
        """
        if args.get("window") is None:
            raise OperationError(_NO_WINDOW)
        listed = self._windows.listed(int(args["window"]))
        bound = {**args, "window_identity": window_identity(listed), "app": listed.app}
        self._bound_window(bound)
        if frozen:
            program, started = self._processes.window_target(listed.pid)
            bound.update(program=program, started=started)
        return bound

    def _bound_window(self, args: dict[str, Any]) -> Win:
        """Find the exact window the owner was asked about, even if the listing changed.

        Raises:
            OperationError: the bound window or process is no longer there.
        """
        window = self.find(args["window_identity"])
        if window is None or (
            "started" in args and not self._processes.runs(window.pid, args["started"])
        ):
            msg = "the window that was listed is no longer open, so no watch was set."
            raise OperationError(msg)
        return window

    def find(self, identity: tuple[str, str, str, int]) -> Win | None:
        """Return the window with this `window_identity` as it is now, None once it is closed."""
        windows = self._windows.desktop.windows()
        return next((w for w in windows if window_identity(w) == identity), None)

    def _screens(self) -> int:
        """Return how many watches look at the screen (the lock held)."""
        return sum(w.kind != "process" for w in self._shared.watches.values())

    def _start_process(self, args: dict[str, Any]) -> Result:
        """Start watching a process `find_processes` listed in this request.

        Raises:
            OperationError: no PID, not listed, no longer that process, already watched, or
                `MAX_PROCESS_WATCHES` already run.
        """
        if args.get("pid") is None:
            raise OperationError(_NO_PID)
        pid = int(args["pid"])
        program, started = self._processes.watched(pid)
        now = self._clock()
        every_s = float(args["every_s"])
        with self._lock:
            mine = [w for w in self._shared.watches.values() if w.kind == "process"]
            if any(w.pid == pid and w.started == started for w in mine):
                msg = f"{program} is already being watched."
                raise OperationError(msg, origin=Origin.PROCESS)
            if len(mine) >= MAX_PROCESS_WATCHES:
                msg = f"{MAX_PROCESS_WATCHES} process watches already run. Stop one first."
                raise OperationError(msg)
            watch = Watch(
                ident=self._shared.free,
                kind="process",
                condition=f"{program} exits, is stopped or gets stuck",
                every_s=every_s,
                repeat=True,
                ends_at=now + float(args["for_min"]) * 60,
                next_at=now,
                pid=pid,
                program=program,
                started=started,
            )
            self._shared.free += 1
            self._shared.watches[watch.ident] = watch
        self._record("watch_started", watch, every_s=every_s, for_min=args["for_min"], pid=pid)
        return Result(
            f"Watching {watch.said_name()}: it will say if the program exits, is stopped or gets "
            "stuck.",
            origin=Origin.PROCESS,
            note=(
                f"It checks every {every_s:g} seconds for {args['for_min']} minutes. To stop it, "
                f"call pc_watch_stop with watch {watch.ident}; the owner does not know that number."
            ),
        )

    @staticmethod
    def _left(watch: Watch, now: float) -> str:
        minutes = max(round((watch.ends_at - now) / 60), 1)
        return f"{minutes} minutes left"

    def list_watches(self, _args: dict[str, Any]) -> Result:
        """List the running watches."""
        now = self._clock()
        with self._lock:
            watches = list(self._shared.watches.values())
        if not watches:
            return Result("No watches are running.")
        lines = [
            f"{w.ident}. {w.said_name() if w.kind == 'process' else w.of()} for: {w.looking_for()} "
            f"(every {w.every_s:g} seconds, {self._left(w, now)}, "
            + (f"{'each time' if w.repeat else 'once'}, " if w.condition else "")
            + f"announced {w.announced} times"
            + (f', saying "{_heads_up(w)}"' if w.say else "")
            + ")"
            for w in watches
        ]
        return Result("\n".join(lines), Origin.PROCESS)

    def stop(self, args: dict[str, Any]) -> Result:
        """Stop one watch, or all when none is named."""
        wanted = args.get("watch")
        with self._lock:
            found = [
                w for w in self._shared.watches.values() if wanted is None or w.ident == wanted
            ]
            found = [w for w in found if self._end(w)]
        if not found:
            reason = "no watch has that number" if wanted is not None else "no watches are running"
            return Result(wording.line(wording.FAILED, reason), ok=False)
        for watch in found:
            self._record("watch_stopped", watch, reason="owner")
        names = ", ".join(str(w.ident) for w in found)
        return Result(f"Stopped watch {names}.")

    def _end(self, watch: Watch) -> bool:
        """Take `watch` out (the lock is held); False when it was out already."""
        watch.active = False
        return self._shared.watches.pop(watch.ident, None) is not None

    def operations(self) -> list[Operation]:
        """Return `pc_watch`, `pc_watches` and `pc_watch_stop`."""
        return [
            Operation(
                "pc_watch",
                "Watch a listed window, workspace or the screen, and say aloud when something "
                "shows (a condition, which needs the picture reader) or when a window freezes "
                "(frozen=true; leave the condition out for a freeze alone). Or watch a process "
                "(of=process, with a PID find_processes listed) and say when it exits, stops or "
                "gets stuck.",
                {
                    "type": "object",
                    "properties": {
                        "of": {
                            "type": "string",
                            "enum": list(KINDS),
                            "description": "What to watch.",
                        },
                        "window": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_LISTED,
                            "description": "A number pc_windows listed in this request; for "
                            "of=window.",
                        },
                        "pid": {
                            "type": "integer",
                            "minimum": 2,
                            "description": "A PID find_processes listed in this request; for "
                            "of=process.",
                        },
                        "workspace": {
                            "type": "string",
                            "enum": [*WORKSPACES, BACKGROUND],
                            "description": "The workspace to watch; for of=workspace.",
                        },
                        "condition": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_CONDITION,
                            "description": "What to look for, as a short phrase about what is "
                            "on the screen (a finished download, an error dialog). It is judged "
                            "from a picture, so it needs the picture reader.",
                        },
                        "frozen": {
                            "type": "boolean",
                            "default": False,
                            "description": "Also say if the window's picture stops changing.",
                        },
                        "say": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_SAY,
                            "description": "A few words to say instead of the condition when it "
                            "shows; written when the watch begins, never read off the screen.",
                        },
                        "every_s": {
                            "type": "integer",
                            "minimum": EVERY_MIN_S,
                            "maximum": EVERY_MAX_S,
                            "default": EVERY_DEFAULT_S,
                            "description": "Seconds between looks.",
                        },
                        "for_min": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": FOR_MAX_MIN,
                            "default": FOR_DEFAULT_MIN,
                            "description": "Minutes until the watch ends by itself.",
                        },
                        "repeat": {
                            "type": "boolean",
                            "default": True,
                            "description": "Say it each time the condition starts to show; "
                            "false says it once and ends the watch.",
                        },
                    },
                    "required": ["of"],
                    "additionalProperties": False,
                },
                self.start,
                clamped=frozenset({"every_s", "for_min"}),
                spoken_summary=_summary,
                prepare=self._prepare,
                hashed=frozenset({"window_identity"}),
            ),
            Operation(
                "pc_watches",
                "List the running watches.",
                {"type": "object", "properties": {}, "additionalProperties": False},
                self.list_watches,
                side_effect=False,
                spoken_summary=lambda _a: "list the watches",
            ),
            Operation(
                "pc_watch_stop",
                "Stop a watch by its number, or all of them.",
                {
                    "type": "object",
                    "properties": {"watch": {"type": "integer", "minimum": 1}},
                    "additionalProperties": False,
                },
                self.stop,
                spoken_summary=lambda _a: "stop watching",
            ),
        ]

    # --- the checks, for the voice service --------------------------------------------------

    def ready(self) -> bool:
        """Whether a watch is due a check or its end now (cheap: asked between audio frames)."""
        now = self._clock()
        with self._lock:
            return not self._shared.checking and any(
                w.next_at <= now or w.ends_at <= now for w in self._shared.watches.values()
            )

    def check_due(self, stop: Callable[[], bool] = lambda: False) -> list[str]:
        """Check every watch that is due; return the lines Jarvis is to say, in order.

        The lines are as they are said; `written_lines` holds the same lines as they read written
        (with the PID and the exact seconds), in the same order, for a screen.

        `stop` says the voice service is no longer idle (the wake word, speech, a request).
        It is asked before each picture and
        model call, and a check it stops is dropped, not counted as a failure; the watch is due
        again at once.
        """
        now = self._clock()
        with self._lock:
            if self._shared.checking:
                return []
            due = [w for w in self._shared.watches.values() if w.next_at <= now or w.ends_at <= now]
            self._shared.checking = True
        lines: list[Line] = []
        try:
            for watch in due:
                if stop():
                    break
                lines.extend(self._check(watch, stop))
        finally:
            with self._lock:
                self._shared.checking = False
        self.written_lines = [line.written for line in lines]
        return [line.spoken for line in lines]

    def _finish(self, watch: Watch, reason: str) -> bool:
        """End `watch` and audit why; False when it had already ended (nothing is audited)."""
        with self._lock:
            ended = self._end(watch)
        if ended:
            self._record("watch_stopped", watch, reason=reason)
        return ended

    def _check(self, watch: Watch, stop: Callable[[], bool]) -> list[Line]:
        """Make one check of `watch` and return the lines to say.

        Whatever goes wrong in it counts as a failed check, never as a crash of the voice loop.
        """
        if not watch.active:  # stopped while an earlier watch was being checked
            return []
        due_at = watch.next_at
        lines: list[Line] = []
        try:
            self._checked(watch, stop, lines)
        except AbandonedError:
            watch.next_at = due_at
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - a failed capture or model call is a failed check, never a crash of the voice loop
            if watch.freeze is not None:
                watch.freeze.last = None
            if (line := self._failed(watch, str(exc))) is not None:
                lines.append(line)
        return lines

    def _checked(self, watch: Watch, stop: Callable[[], bool], lines: list[Line]) -> None:
        now = self._clock()
        if now >= watch.ends_at:
            if self._finish(watch, "expired"):
                lines.append(_over(watch))
            return
        watch.next_at = now + watch.every_s
        judged = watch.judged(now)
        seen = self.look(watch, stop, judged=judged)
        if watch.active:  # not stopped while it was looked at
            self._took(watch, seen, stop, lines, now=now if judged else None)

    def _took(
        self,
        watch: Watch,
        seen: Look,
        stop: Callable[[], bool],
        lines: list[Line],
        *,
        now: float | None,
    ) -> None:
        """Keep what a look found and add its lines; `now` when the condition was due.

        Raises:
            PictureError: the look did not get to its end.
        """
        watch.wait = seen.wait
        if not seen.compared:
            watch.freeze = seen.freeze
        if seen.change is not None:
            lines.extend(self._process_line(watch, seen.change, seen.waited))
            if seen.change == "ended":
                return
        if seen.failed is not None:
            raise PictureError(seen.failed)
        if seen.gone:
            if self._finish(watch, "window_gone") and not lines:
                gone = f"The window I was watching for {watch.looking_for()} is gone, "
                lines.append(Line.plain(gone + "so I've stopped."))
            return
        if not seen.frame:
            watch.failures = 0  # it got to its end, and there was no picture to take
        else:
            lines.extend(self._picture_lines(watch, seen, stop, now=now))

    def _picture_lines(
        self, watch: Watch, seen: Look, stop: Callable[[], bool], *, now: float | None
    ) -> list[Line]:
        """Ask the model about a picture it has not judged, and return what there is to say."""
        verdict = watch.showing if seen.picture is None else self._judged(watch, seen.picture, stop)
        if not watch.active:
            return []
        watch.failures = 0
        lines: list[Line] = []
        watch.freeze = seen.freeze
        if seen.moves is not None and seen.freeze is not None:
            lines.append(self._freeze_line(watch, seen.freeze, seen.moves))
        if now is not None:
            watch.condition_frame = seen.frame
            if line := self._condition_line(watch, now, verdict=verdict):
                lines.append(line)
        return lines

    def _judged(self, watch: Watch, data: bytes, stop: Callable[[], bool]) -> bool:
        """Return whether a picture shows the condition, as the model sees it.

        Raises:
            PictureError: the model cannot see pictures now.
            AbandonedError: `stop` says the service is busy; the answer, if any, is dropped.
        """
        if self._judge is None:
            raise PictureError(SAID["reader_off"])
        picture = prepare(data, "watch.png", max_side=SHOWN_SIDE)
        verdict = self._judge.glance(picture, watch.condition)
        if stop():
            raise AbandonedError  # a request began meanwhile: this answer is not worth saying
        return verdict

    # --- one look ---------------------------------------------------------------------------

    def sees(self) -> bool:
        """Whether the model can see pictures now."""
        return self._judge is not None and self._judge.sees()

    def awake(self) -> float:
        """Return the time by the clock that stands still while the PC sleeps."""
        return self._freeze_clock()

    def look(self, watch: Watch, stop: Callable[[], bool], *, judged: bool) -> Look:
        """Look at what is watched, and compare it with the last look.

        It changes nothing of `watch`. With `judged` a picture that the model has not judged yet
        is handed over with it. A process fact that was found before the look failed is kept.

        Raises:
            AbandonedError: `stop` says the service is busy.
        """
        seen = Look(replace(watch.wait), None if watch.freeze is None else replace(watch.freeze))
        try:
            self._looked(watch, seen, stop, judged=judged)
        except AbandonedError:
            raise
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - whatever keeps a look from its end is a failed look
            seen.failed = str(exc)
        return seen

    def _looked(self, watch: Watch, seen: Look, stop: Callable[[], bool], *, judged: bool) -> None:
        ticks = self._process_looked(watch, seen) if watch.pid else 0
        if ticks is None:
            return
        freeze = seen.freeze
        if watch.kind == "process":
            return
        window = watch.window
        if window is not None:
            window = self.find(window_identity(window))
            if window is None:
                seen.gone = True
                return
        if freeze is not None and (
            seen.change is not None
            or seen.wait.trouble is not None
            or window is None
            or not shown(window, self._windows.desktop.monitors())
        ):
            freeze.last = None
            freeze = None
        if freeze is None and not judged:
            return
        self._pictured(watch, seen, stop, window=window, ticks=ticks, freeze=freeze, judged=judged)

    def _process_looked(self, watch: Watch, seen: Look) -> int | None:
        """Look at the process; return its CPU ticks, None when the look ends with it.

        Raises:
            OSError: nothing is known of it, not even whether it runs.
        """
        try:
            sample = self._processes.sample(watch.pid, watch.started)
        except OSError:
            seen.wait.since, seen.wait.looks = 0.0, 0  # nobody saw it wait this time
            raise
        state, ticks = sample if sample is not None else (None, 0)
        self._follow(seen, state)
        if seen.change == "ended":
            return None
        if seen.freeze is not None and seen.wait.trouble is not None:
            seen.freeze.explained = True
        if seen.change is not None and not watch.condition:
            if seen.freeze is not None:
                seen.freeze.last = None
            return None
        return ticks

    def _pictured(  # ruff: ignore[too-many-parameters] - what the look knows by now
        self,
        watch: Watch,
        seen: Look,
        stop: Callable[[], bool],
        *,
        window: Win | None,
        ticks: int,
        freeze: Freeze | None,
        judged: bool,
    ) -> None:
        """Take one picture for the checks that are due, and compare it with the last one.

        Raises:
            PictureError: the model cannot see pictures now.
            AbandonedError: `stop` says the service is busy.
        """
        if judged and not self.sees():
            raise PictureError(SAID["reader_off"])
        if stop():
            raise AbandonedError
        awake_at = self.awake()
        data = self._shots.capture(watch.kind, workspace=watch.workspace, window=window)
        if stop():
            raise AbandonedError
        seen.frame = hashlib.sha256(data).hexdigest()
        if freeze is not None:
            seen.compared = True
            seen.moves = freeze.observe(seen.frame, awake_at, ticks, self._processes.ticks_per_s)
        if judged and seen.frame != watch.condition_frame:
            seen.picture = data

    def _follow(self, seen: Look, state: str | None) -> None:
        """Find out what is new of a process: it ended, stopped, got stuck or runs again.

        A wait on a disk is timed with the awake clock: a suspend is not time spent waiting.
        """
        if state is None or state in _ENDED:
            seen.change = "ended"
            return
        wait, before = seen.wait, seen.wait.trouble
        if state == "D":
            now = self.awake()
            wait.since = wait.since or now
            wait.looks += 1
            seen.waited = now - wait.since
            waited = seen.waited >= STUCK_S and wait.looks >= STUCK_CHECKS
            # Still stuck, newly stuck, or not yet: a stopped program waiting again was resumed.
            wait.trouble = "stuck" if waited or before == "stuck" else None
        else:
            wait.since, wait.looks = 0.0, 0  # any other state breaks the wait
            wait.trouble = "stopped" if state in _STOPPED else None
        if wait.trouble != before:
            seen.change = wait.trouble or "running"

    # --- the lines --------------------------------------------------------------------------

    def _condition_line(self, watch: Watch, now: float, *, verdict: bool) -> Line | None:
        was, watch.showing = watch.showing, verdict
        watch.condition_pending = verdict and (not was or watch.condition_pending)
        if not watch.condition_pending or now < watch.quiet_until:
            return None
        watch.condition_pending = False
        watch.announced += 1
        watch.quiet_until = now + max(COOL_DOWN_MIN_S, COOL_DOWN_CHECKS * watch.every_s)
        self._record("watch_announced", watch, count=watch.announced)
        if not watch.repeat:
            self._finish(watch, "done")
        return Line.plain(_heads_up(watch))

    def _freeze_line(self, watch: Watch, freeze: Freeze, state: Moves) -> Line:
        watch.announced += 1
        self._record("watch_announced", watch, count=watch.announced, state=state)
        if state == "moving":
            return Line.plain(f"{watch.program} is moving again.")
        return Line(
            f"Heads up: {watch.program}'s picture has not changed for {about(freeze.elapsed)}, "
            "so it may be frozen.",
            f"Heads up: {watch.program}'s picture has not changed for "
            f"{freeze.elapsed:.0f} seconds, so it may be frozen.",
        )

    def _process_line(self, watch: Watch, change: Change, waited: float) -> list[Line]:
        """Return the line for what is new of a process. One that ended ends its watch."""
        name, said = watch.process_name(), watch.said_name()
        if change == "ended":
            line = Line(
                f"Heads up: {said} has exited. It closed, crashed or was killed.",
                f"Heads up: {name} has exited: it closed, crashed or was killed.",
            )
            return [line] if self._finish(watch, "process_ended") else []
        watch.announced += 1
        self._record("watch_announced", watch, count=watch.announced, state=change)
        if change == "stopped":
            line = Line(
                f"Heads up: {said} is stopped, frozen until something resumes it.",
                f"Heads up: {name} is stopped, frozen until something resumes it.",
            )
        elif change == "stuck":
            line = Line(
                f"Heads up: {said} has been stuck for {about(waited)}, waiting on a disk or a "
                "device.",
                f"Heads up: {name} has been stuck for {waited:.0f} seconds, waiting on a disk or "
                "a device at every check.",
            )
        else:
            line = Line(f"{said} is running again.", f"{name} is running again.")
        return [line]

    def _failed(self, watch: Watch, why: str) -> Line | None:
        """Count a check that did not finish; three in a row end the watch, said once."""
        if not watch.active:
            return None
        watch.failures += 1
        self._record("watch_check_failed", watch, error=why[:200], failures=watch.failures)
        if watch.failures < FAILURES_END:
            return None
        if not self._finish(watch, "failed"):
            return None
        if watch.kind == "process":
            return Line(
                f"I can't check on {watch.said_name()} any more, so I've stopped.",
                f"I can't check on {watch.of()} any more, so I've stopped.",
            )
        return Line.plain(
            f"I can't check the screen for {watch.looking_for()} any more, so I've stopped."
        )
