"""`pc_windows`, `pc_window` and `pc_window_close`: the owner's windows, through Hyprland.

`pc_windows` lists the open windows by number; `pc_window` and `pc_window_close` act on a
program the owner named that has one window open, or on a number from the latest listing of the
same request, and only once the model has read it (a call written beside the listing, in the same
model message, is refused: the number would be a guess). The number is bound to that window's
Hyprland address, stable id, class and PID before it is changed.

`jarvis-tools` lists the windows, finds the one a call names, and looks at it once more before it
changes or closes it (`host-rs/tools-desktop/src/change.rs`). It says by itself what may not be
done: a fullscreen window that may be a game's is left alone, as a game can crash when it is moved,
resized, closed or covered. Every action is read back, and said as done only once the window shows
it. Without the program nothing is listed, changed or closed. Python keeps whose request it is,
which numbers it was shown, and which windows PC audio opened.
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Self

from pydantic import BaseModel, model_validator

from jarvis import contract, operationdata, wording
from jarvis.operations import (
    Operation,
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    Request,
    Result,
    current_request,
    inert,
)
from jarvis.policy import Origin
from jarvis_host.pc import desktop
from jarvis_host.pc.desktop import WORKSPACES, Failed, where
from jarvis_host.pc.ownerrequest import LISTING_OR_REMEMBERED, not_owner_because
from jarvis_host.pc.spawned import SPAWNS, CallerSpawns, WindowId

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["windows"]
_CHANGE: Final[dict[str, str]] = contract.DESKTOP["said"]["window"]
_CLOSE: Final[dict[str, str]] = contract.DESKTOP["said"]["close"]
MAX_APP: Final[int] = contract.DESKTOP["limits"]["app"]
ACTIONS = tuple(operationdata.limit("pc_window", "action", "enum"))


@dataclass(frozen=True, slots=True)
class Win:
    """One mapped window as Hyprland lists it, with where it is and how it is shown."""

    address: str
    stable: str  # Hyprland's stable id, what `grim -T` captures it by ("" when it gave none)
    klass: str
    title: str
    workspace: str  # its name: "3", or "special:jarvis" for the background
    monitor: int
    x: int
    y: int
    width: int
    height: int
    focused: bool = False
    fullscreen: bool = False
    floating: bool = False
    pid: int = 0
    game: bool = False  # Hyprland lists it as one

    @property
    def app(self) -> str:
        """The program's class as it may be said or shown: printable and bounded."""
        return printable(self.klass, MAX_APP) or _SAID["unnamed"]

    @property
    def identity(self) -> WindowId:
        """What tells this window apart from a later one at the same address."""
        return WindowId(self.address, self.stable, self.klass, self.pid)


class _Windows(BaseModel):
    """The list of windows, with the window and row of each number in it."""

    text: str
    note: str
    rows: list[str]
    windows: list[Win]
    open: list[desktop.Identity]  # every window, on any workspace

    @model_validator(mode="after")
    def _each_has_a_row(self) -> Self:
        if len(self.rows) != len(self.windows):
            msg = "as many rows as windows"
            raise ValueError(msg)
        return self


class _Bound(BaseModel):
    """The window that a call is about, as the owner is told of it."""

    address: str
    stable: str
    app: str
    title: str


class _MayChange(BaseModel):
    """The window may be changed or closed, unless the owner did not ask for what it `leaves`."""

    window: _Bound
    leaves: bool
    open: list[desktop.Identity]


class _Changed(BaseModel):
    """What came of changing or closing a window."""

    text: str
    note: str
    ok: bool
    acted: bool
    open: list[desktop.Identity]


_LISTS: Final = desktop.Call("pc_windows", _Windows)
_CHECKS: Final = desktop.Call("check_window", _MayChange)
_CHANGES: Final = desktop.Call("pc_window", _Changed)
_CHECKS_CLOSE: Final = desktop.Call("check_close", _MayChange)
_CLOSES: Final = desktop.Call("pc_window_close", _Changed)


def printable(text: str, limit: int) -> str:
    """Return `text` with control characters blanked, cut to `limit` characters."""
    clean = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


@dataclass(slots=True)
class _Listed:
    """The latest windows `pc_windows` listed in one request, by number, and in which message."""

    request: Request | None = None
    message: int = 0
    windows: dict[int, Win] = field(default_factory=dict[int, Win])


class WindowOps:
    """The window tools, whose windows the program lists, changes and closes."""

    def __init__(self, program: ToolProgram, *, spawns: CallerSpawns = SPAWNS) -> None:
        """Ask `program`; `spawns` is what PC audio opened."""
        super().__init__()
        self._program = program
        self._spawns = spawns
        self._lock = threading.Lock()
        self._listed = _Listed()

    # --- pc_windows -------------------------------------------------------------------------

    def list_windows(self, args: dict[str, Any]) -> Result:
        """List the open windows by number, for the other window tools and `pc_screenshot`.

        Each listing replaces the one before it in the request: its numbers are the ones that
        count.
        """
        setting = {"socket": desktop.hyprland_socket()}
        seen = self.known(_LISTS.look(self._program, args, setting, _SAID["unreadable"]))
        listed = dict(enumerate(seen.windows, start=1))
        rows = dict(zip(listed, seen.rows, strict=True))
        request = current_request()
        with self._lock:
            message = request.message if request is not None else 0
            self._listed = record = _Listed(request, message, listed)
        reached = self._reached(record, rows) if rows else None
        return Result(seen.text, Origin.PROCESS, delivered=reached, note=seen.note)

    def keep_open(self, windows: Iterable[desktop.Identity] | None) -> None:
        """Forget which windows PC audio opened that are not among `windows`, all that are open.

        None: it is not known which are.
        """
        if windows is not None:
            self._spawns.keep_only(itertools.starmap(WindowId, windows))

    def known[T: _Windows | _MayChange | _Changed](self, found: T | Failed) -> T:
        """Return what the program did; what it did not do is raised.

        What PC audio opened and is closed now is forgotten as soon as the windows are known, also
        when it did nothing.
        """
        self.keep_open(found.open)
        return desktop.found(found, Origin.PROCESS)

    def _reached(self, record: _Listed, rows: dict[int, str]) -> Callable[[str], None]:
        """Return what keeps only the numbers whose whole row reached the model.

        The agent cuts a long result to its cap: a number in a row it cut, or cut short, was
        never read, so no window tool takes it.
        """

        def reached(body: str) -> None:
            with self._lock:
                for number, row in rows.items():
                    if f"\n{inert(row)}" not in body:
                        record.windows.pop(number, None)

        return reached

    def listed(self, number: int) -> Win:
        """Return the window the latest `pc_windows` of this request listed as `number`.

        Raises:
            OperationError: no listing in this request holds the number, or the model has not
                read it yet (the call was written beside the listing).
        """
        request = current_request()
        with self._lock:
            mine = request is not None and self._listed.request is request
            found = self._listed.windows.get(number) if mine else None
            unread = mine and request is not None and request.message <= self._listed.message
        if found is None:
            raise OperationError(_SAID["unlisted"].format(number=number))
        if unread:
            raise OperationError(_SAID["unread"])
        return found

    # --- pc_window --------------------------------------------------------------------------

    @staticmethod
    def owner_request(action: str = _CHANGE["action"]) -> Request:
        """Return the request, unless it is neither the owner's own nor may act for them.

        Raises:
            OperationRefusedError: it may not do `action`.
        """
        request = current_request()
        if request is None or not request.may_act_for_owner:
            raise OperationRefusedError(wording.owner_only(action, not_owner_because(request)))
        return request

    def _whose(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the window a call names, for the program: as it was listed, or by its program.

        A program names the one window of it that is open now, with no listing needed: the owner
        says a program, never a number.

        Raises:
            OperationError: it names none, or a number that this request was not shown.
        """
        if "window" not in args:
            if "program" not in args:
                raise OperationError(_CHANGE["which"])
            return {"program": str(args["program"])}
        listed = self.listed(int(args["window"])).identity
        return {"window": [listed.address, listed.stable, listed.klass, listed.pid]}

    def _setting(self, request: Request) -> dict[str, Any]:
        opened = self._spawns.opened() if request.foreign else []
        return {
            "caller": desktop.caller(),
            "socket": desktop.hyprland_socket(),
            "opened": [[one.address, one.stable, one.klass, one.pid] for one in opened],
            "outside": bool(request.outside - LISTING_OR_REMEMBERED),
            **desktop.folders(),
        }

    def _asked(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the change that a call asks for, for the program.

        Raises:
            OperationError: it names no window, or a move no workspace.
        """
        action = str(args["action"])
        if action != "move":
            return {"named": self._whose(args), "action": action}
        if args.get("workspace") is None:
            raise OperationError(_CHANGE["which_workspace"])
        return {
            "named": self._whose(args),
            "action": action,
            "workspace": str(args["workspace"]),
        }

    def bind(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind the window the call names to it, checked against what it may do.

        Refused are what is not the owner's own request, a window not named as `_whose` takes it, a
        window closed since, a move without a workspace, and one a fullscreen window forbids.
        """
        request = self.owner_request()
        asked = self._asked(args)
        setting = self._setting(request)
        found = self.known(_CHECKS.look(self._program, asked, setting, _SAID["unreadable"]))
        if found.leaves:
            self._asked_for(request, found.window)
        change = {name: asked[name] for name in ("action", "workspace") if name in asked}
        return {**naming(args), **change, **found.window.model_dump()}

    @staticmethod
    def _asked_for(request: Request, window: _Bound) -> None:
        """Have the model read once that a game leaves fullscreen only when the owner asked.

        Another tool refused for a fullscreen game is no reason to change that window: a step of
        Jarvis's own choosing, and one that can crash the game.

        Raises:
            OperationNudgeError: the first time in a request once an action was tried in it.
        """
        if request.acted and request.refuse_once(f"fullscreen_off:{window.address}"):
            msg = _CHANGE["leaves"].format(app=window.app)
            raise OperationNudgeError(msg, origin=Origin.PROCESS, note=_CHANGE["leaves_step"])

    def act(self, args: dict[str, Any]) -> Result:
        """Do the bound action, if the window is still the one listed, and read it back."""
        bound = args if "address" in args else self.bind(args)
        request = self.owner_request()
        asked = {**self._asked(bound), "bound": _bound(bound)}
        return self._do(_CHANGES, asked, request, _CHANGE)

    # --- pc_window_close --------------------------------------------------------------------

    def _may_close(self) -> Request:
        """Return the request, unless it may not close a window: text of others may steer it.

        Raises:
            OperationRefusedError: it is not the owner's, or read outside text that is no listing.
        """
        request = self.owner_request(_CLOSE["action"])
        if outside := request.outside - LISTING_OR_REMEMBERED:
            raise OperationRefusedError(
                wording.owner_only(_CLOSE["action"], wording.read_outside(outside))
            )
        return request

    def bind_close(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind the number to the window it named; only on the owner's own words.

        Refused are what is not the owner's own request, outside text in it, a call from PC audio on
        a window it did not open, a fullscreen window, and one beside a fullscreen window.
        """
        request = self._may_close()
        asked, setting = {"named": self._whose(args)}, self._setting(request)
        found = _CHECKS_CLOSE.look(self._program, asked, setting, _SAID["unreadable"])
        return {**naming(args), **self.known(found).window.model_dump()}

    def close(self, args: dict[str, Any]) -> Result:
        """Ask the bound window to close, as its close button does, and say whether it went."""
        bound = args if "address" in args else self.bind_close(args)
        request = self._may_close()
        asked = {"named": self._whose(bound), "bound": _bound(bound)}
        return self._do(_CLOSES, asked, request, _CLOSE)

    def _do(
        self,
        call: desktop.Call[_Changed],
        asked: dict[str, Any],
        request: Request,
        said: dict[str, str],
    ) -> Result:
        """Have the program change or close a window."""
        missing = said["not_taken"].format(app=_CHANGE["listed"])  # it names no program
        # The summary of the call holds the window's title.
        whose = Origin.PROCESS
        done = self.known(
            call.act(self._program, asked, self._setting(request), missing, whose=whose)
        )
        return Result(done.text, Origin.PROCESS, ok=done.ok, acted=done.acted, note=done.note)

    def operations(self) -> list[Operation]:
        """Return `pc_windows`, `pc_window` and `pc_window_close`."""
        return [
            Operation.of(
                "pc_windows",
                self.list_windows,
                {"workspaces": WORKSPACES},
            ),
            Operation.of(
                "pc_window",
                self.act,
                {"workspaces": WORKSPACES},
                spoken_summary=_summary,
                prepare=self.bind,
            ),
            Operation.of(
                "pc_window_close",
                self.close,
                spoken_summary=lambda a: _titled(
                    _CLOSE["asked"].format(app=a.get("app", _CHANGE["listed"])), a
                ),
                prepare=self.bind_close,
            ),
        ]


def window_ops(tools: ToolsConfig) -> WindowOps:
    """Return the window tools with the program that the settings name."""
    return WindowOps(desktop.shared(tools))


def naming(args: dict[str, Any]) -> dict[str, Any]:
    """Return how a call named its window, `window` or `program`, to bind and check it again."""
    if "window" in args:
        return {"window": int(args["window"])}
    return {"program": str(args["program"])}


def _bound(args: dict[str, Any]) -> dict[str, str]:
    """Return the window that a call was looked at for, as the program gave it."""
    return {name: str(args.get(name, "")) for name in _Bound.model_fields}


def _summary(args: dict[str, Any]) -> str:
    action, app = str(args.get("action", "")), str(args.get("app", _CHANGE["listed"]))
    place = where(str(args.get("workspace"))) if action == "move" else ""
    known = action in ACTIONS
    said = _CHANGE[f"{action}_asked" if known else "action"].format(app=app, place=place)
    return _titled(said, args)


def _titled(asked: str, args: dict[str, Any]) -> str:
    """Return what is asked of a window, with the window's title if it has one."""
    title = args.get("title")
    return _CHANGE["titled"].format(asked=asked, title=title) if title else asked
