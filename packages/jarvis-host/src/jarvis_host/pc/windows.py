"""`pc_windows`, `pc_window` and `pc_window_close`: the owner's windows, through Hyprland.

`pc_windows` lists the open windows by number; `pc_window` and `pc_window_close` act on a
program the owner named that has one window open, or on a number from the latest listing of the
same request, and only once the model has read it (a call written beside the listing, in the same
model message, is refused: the number would be a guess).
The number is bound to that window's Hyprland address, stable id, class and PID before any
question (its title too, for a close of a window with no stable id), and checked again when
the call runs. Everything goes through Hyprland's socket (`pc/hyprland.py`):
no program is started. A window list Hyprland does not give is an error, never "no windows".

Hyprland answers `ok` to some dispatches aimed at a window that is gone, so every action is
read back, and said as done only once the window shows the change.

A fullscreen window that may be a game's (`crashrisk`) is left alone: a game can crash when it is
moved, resized, closed or covered, or when a window is moved onto, laid out beside or focused over
it. So nothing but focusing the fullscreen window itself, taking it out of fullscreen, or moving it
on the owner's own words just now (out of fullscreen, moved, fullscreen again) is done to it;
nothing is done to another window on its workspace, no window is moved there, and no special
workspace is opened over a monitor that shows one. Fullscreen is Hyprland's live state
(`fullscreen` or `fullscreenClient` above 0), read when acting, on any workspace.
"""

import re
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, NoReturn, Protocol

from jarvis import contract, wording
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
from jarvis_host.pc import hyprland
from jarvis_host.pc.apps import BACKGROUND, SPECIAL, WORKSPACES
from jarvis_host.pc.crashrisk import marked_game, may_be_game
from jarvis_host.pc.ownerrequest import LISTING_OR_REMEMBERED, not_owner_because
from jarvis_host.pc.spawned import SPAWNS, CallerSpawns, WindowId

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

_LIMITS: Final = contract.DESKTOP["limits"]
_PLACE: Final[dict[str, str]] = contract.DESKTOP["said"]["place"]
_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["windows"]
MAX_LISTED: Final[int] = _LIMITS["listed"]
MAX_TITLE: Final[int] = _LIMITS["title"]
MAX_APP: Final[int] = _LIMITS["app"]
VERIFY_S = 1.5  # how long an action is read back before it is said not to have shown
CLOSE_WAIT_S = 3.0
POLL_S = 0.1
_ADDRESS: Final = re.compile(contract.DESKTOP["address"])
STABLE_ID = hyprland.STABLE_ID
ACTIONS = ("focus", "move", "fullscreen_on", "fullscreen_off", "float_on", "float_off")
UNREADABLE: Final = _SAID["unreadable"]
FULLSCREEN_SAFE = frozenset({"focus", "fullscreen_off"})  # all that may be done to a fullscreen one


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
    game: bool = False  # Hyprland lists it as one (`crashrisk.marked_game`)

    @property
    def app(self) -> str:
        """The program's class as it may be said or shown: printable and bounded."""
        return printable(self.klass, MAX_APP) or _SAID["unnamed"]

    @property
    def identity(self) -> WindowId:
        """What tells this window apart from a later one at the same address."""
        return WindowId(self.address, self.stable, self.klass, self.pid)


@dataclass(frozen=True, slots=True)
class Monitor:
    """One monitor: its place in the layout, its scale and the workspaces it shows now."""

    id: int
    name: str
    x: int
    y: int
    width: int  # in layout units (pixels divided by the scale)
    height: int
    focused: bool
    workspace: str
    special: str  # the special workspace shown over it, "" when none
    scale: float = 1.0


class Desktop(Protocol):
    """What the window tools need of the compositor."""

    def windows(self) -> list[Win]:
        """Return the mapped windows; raise `OperationError` when they cannot be read."""
        ...

    def monitors(self) -> list[Monitor]:
        """Return the monitors; raise `OperationError` when they cannot be read."""
        ...

    def run(self, lua: str) -> bool:
        """Run one Lua statement; True when the compositor answered `ok`."""
        ...


def _pair(value: object) -> tuple[int, int] | None:
    match value:
        case [int() as first, int() as second]:
            return first, second
        case _:
            return None


def _above_zero(value: object) -> bool:
    return isinstance(value, int) and value > 0


def _win(client: dict[str, object]) -> Win | None:
    """Return one listed window, or None for one that cannot be acted on.

    That is one unmapped (not shown at all) or without an address or workspace. Any other
    field Hyprland leaves out takes a harmless default rather than dropping the
    window, so a fullscreen window is not missed by the guard for an odd field.
    """
    address = client.get("address")
    workspace = hyprland.workspace_of(client.get("workspace"))
    if not (
        isinstance(address, str)
        and _ADDRESS.fullmatch(address)
        and workspace is not None
        and client.get("mapped") is True
    ):
        return None
    stable, klass, title = client.get("stableId"), client.get("class"), client.get("title")
    monitor, pid = client.get("monitor"), client.get("pid")
    x, y = _pair(client.get("at")) or (0, 0)
    width, height = _pair(client.get("size")) or (0, 0)
    return Win(
        address,
        stable if isinstance(stable, str) and STABLE_ID.fullmatch(stable) else "",
        klass if isinstance(klass, str) else "",
        title if isinstance(title, str) else "",
        workspace,
        monitor if isinstance(monitor, int) else -1,
        x,
        y,
        width,
        height,
        focused=client.get("focusHistoryID") == 0,
        fullscreen=_above_zero(client.get("fullscreen"))
        or _above_zero(client.get("fullscreenClient")),
        floating=client.get("floating") is True,
        pid=pid if isinstance(pid, int) else 0,
        game=marked_game(client),
    )


def _monitor(found: dict[str, object]) -> Monitor | None:
    ident, name, scale = found.get("id"), found.get("name"), found.get("scale")
    numbers = [found.get(key) for key in ("x", "y", "width", "height")]
    if not (
        isinstance(ident, int)
        and isinstance(name, str)
        and isinstance(scale, int | float)
        and scale > 0
        and all(isinstance(n, int) for n in numbers)
    ):
        return None
    x, y, width, height = (int(n) for n in numbers if isinstance(n, int))
    transform = found.get("transform")
    if isinstance(transform, int) and transform % 2 == 1:  # turned a quarter: sides swap
        width, height = height, width
    return Monitor(
        ident,
        name,
        x,
        y,
        round(width / scale),
        round(height / scale),
        found.get("focused") is True,
        hyprland.workspace_of(found.get("activeWorkspace")) or "",
        hyprland.workspace_of(found.get("specialWorkspace")) or "",
        float(scale),
    )


class HyprlandDesktop:
    """Hyprland, through its socket."""

    @staticmethod
    def windows() -> list[Win]:
        """Return Hyprland's mapped windows.

        Raises:
            OperationError: Hyprland did not answer, so what is open is unknown.
        """
        found = hyprland.listing(b"j/clients")
        if found is None:
            raise OperationError(UNREADABLE)
        return [w for w in map(_win, found) if w is not None]

    @staticmethod
    def monitors() -> list[Monitor]:
        """Return Hyprland's monitors.

        Raises:
            OperationError: Hyprland did not answer, or described a monitor it can't be read
                from, so what is on screen is unknown.
        """
        found = hyprland.listing(b"j/monitors")
        monitors = [m for m in map(_monitor, found or []) if m is not None]
        if not found or len(monitors) != len(found):
            raise OperationError(_SAID["screens"])
        return monitors

    @staticmethod
    def run(lua: str) -> bool:
        """Run `lua` through `hyprctl eval`'s socket request."""
        return hyprland.run_lua(lua)


def _deny(reason: str, step: str = "", *, refused: bool = False) -> NoReturn:
    """Raise the error for a reason that holds a program's own words (a class, a title).

    Those words reach the model as process data, never as Jarvis's own text; the step is Jarvis's
    own and follows them.

    Raises:
        OperationRefusedError: `refused`, the boundaries do not allow it.
        OperationError: otherwise.
    """
    if refused:
        raise OperationRefusedError(reason, origin=Origin.PROCESS, note=step)
    raise OperationError(reason, origin=Origin.PROCESS, note=step)


def place(workspace: str) -> str:
    """Return how the owner names a workspace: its number, or the background."""
    return BACKGROUND if workspace == SPECIAL else workspace


def where(workspace: str) -> str:
    """Return `workspace` in words: "on workspace 2" or "in the background"."""
    if workspace == SPECIAL:
        return _PLACE["background"]
    return _PLACE["workspace"].format(workspace=workspace)


def shown(window: Win, monitors: list[Monitor]) -> bool:
    """Whether `window` is on screen now: its workspace is one a monitor shows."""
    return any(
        window.workspace in {m.workspace, m.special} for m in monitors if m.id == window.monitor
    )


def fullscreen_on(workspace: str, windows: list[Win], *, but: str = "") -> Win | None:
    """Return the fullscreen game on `workspace` other than the one at `but`, if any."""
    return next(
        (w for w in windows if w.workspace == workspace and w.address != but and _spared_game(w)),
        None,
    )


def _spared_game(window: Win) -> bool:
    """Whether `window` is fullscreen and may be a game's, which a change around it can crash."""
    return window.fullscreen and may_be_game(window)


def printable(text: str, limit: int) -> str:
    """Return `text` with control characters blanked, cut to `limit` characters."""
    clean = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def _order(window: Win) -> tuple[int, int, int, int]:
    named = place(window.workspace)
    number = int(named) if named.isdigit() else 99
    return number, window.monitor, window.y, window.x


def _row(number: int, w: Win, monitors: list[Monitor]) -> str:
    """Return the line of the list for a window: its number, program, title, place and state."""
    marks = [where(w.workspace), _SAID["shown" if shown(w, monitors) else "hidden"]]
    flags = (("focused", w.focused), ("fullscreen", w.fullscreen), ("floating", w.floating))
    marks += [_SAID[word] for word, on in flags if on]
    title = printable(w.title, MAX_TITLE)
    return _SAID["row"].format(number=number, app=w.app, title=title, marks=", ".join(marks))


@dataclass(frozen=True, slots=True)
class Seen:
    """What `pc_windows` found: the answer, and the window and row of each number in it."""

    text: str
    note: str
    rows: list[str]
    windows: list[Win]


@dataclass(slots=True)
class _Listed:
    """The latest windows `pc_windows` listed in one request, by number, and in which message."""

    request: Request | None = None
    message: int = 0
    windows: dict[int, Win] = field(default_factory=dict[int, Win])


class WindowOps:
    """Builds `pc_windows`, `pc_window` and `pc_window_close` over the compositor."""

    def __init__(
        self,
        desktop: Desktop | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        spawns: CallerSpawns = SPAWNS,
    ) -> None:
        """Act through `desktop` (Hyprland by default); `spawns` is what PC audio opened."""
        super().__init__()
        self._spawns = spawns
        self.desktop: Desktop = desktop or HyprlandDesktop()
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._listed = _Listed()

    # --- pc_windows -------------------------------------------------------------------------

    def list_windows(self, args: dict[str, Any]) -> Result:
        """List the open windows by number, for the other window tools and `pc_screenshot`.

        Each listing replaces the one before it in the request: its numbers are the ones that
        count.
        """
        seen = self.look(args)
        listed = dict(enumerate(seen.windows, start=1))
        rows = dict(zip(listed, seen.rows, strict=True))
        request = current_request()
        with self._lock:
            message = request.message if request is not None else 0
            self._listed = record = _Listed(request, message, listed)
        reached = self._reached(record, rows) if rows else None
        return Result(seen.text, Origin.PROCESS, delivered=reached, note=seen.note)

    def keep_open(self, windows: Iterable[WindowId]) -> None:
        """Forget which windows PC audio opened that are not among `windows`, all that are open."""
        self._spawns.keep_only(windows)

    def look(self, args: dict[str, Any]) -> Seen:
        """Read the windows, those of `workspace` if the call names one, and write their list.

        What PC audio opened and is closed now is forgotten as soon as the windows are known, also
        when the screens cannot be read.
        """
        wanted = args.get("workspace")
        windows = sorted(self.desktop.windows(), key=_order)
        self.keep_open(w.identity for w in windows)
        target = SPECIAL if wanted == BACKGROUND else str(wanted)
        if wanted is not None:
            windows = [w for w in windows if w.workspace == target]
        monitors = self.desktop.monitors()
        listed = windows[:MAX_LISTED]
        if not listed:
            scope = f" {where(target)}" if wanted else ""
            return Seen(_SAID["none"].format(scope=scope), "", [], [])
        rows = [_row(number, w, monitors) for number, w in enumerate(listed, start=1)]
        lines = [_SAID["heading"], *rows]
        if len(windows) > len(listed):
            lines.append(_SAID["more"].format(count=len(windows) - len(listed)))
        return Seen("\n".join(lines), _SAID["note"], rows, listed)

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
            msg = (
                f"window {number} was not listed in this request. Name it by its program, or call "
                "pc_windows and use a number from its list."
            )
            raise OperationError(msg)
        if unread:
            msg = (
                "the window list was not read yet. Call pc_windows alone, read it, then use "
                "a number from it."
            )
            raise OperationError(msg)
        return found

    def now(self, window: Win) -> tuple[Win, list[Win]]:
        """Return `window` as it is now, with every window.

        A window that is closed, or whose address now holds another window (another class,
        stable id or PID: Hyprland reuses addresses), ends in a plain `OperationError` (`_deny`),
        not a refusal; the desktop's own error passes through when it cannot list its windows.
        """
        windows = self.desktop.windows()
        self.keep_open(w.identity for w in windows)
        current = next((w for w in windows if w.address == window.address), None)
        if current is None or current.identity != window.identity:
            _deny(_SAID["gone"].format(app=window.app), _SAID["gone_step"])
        return current, windows

    # --- pc_window --------------------------------------------------------------------------

    @staticmethod
    def _owner_request(action: str = "change a window") -> Request:
        request = current_request()
        if request is None or not request.may_act_for_owner:
            raise OperationRefusedError(wording.owner_only(action, not_owner_because(request)))
        return request

    def _callers_own(self, request: Request, window: Win, verb: str) -> None:
        """Refuse a request heard in PC audio a window that none of its requests opened.

        Raises:
            OperationRefusedError: the request is from PC audio and did not open `window`.
        """
        if request.foreign and not self._spawns.opened_window(window.identity):
            msg = (
                f"a request heard in PC audio can {verb} only a window that was opened from PC "
                "audio, and this one was not."
            )
            raise OperationRefusedError(msg)

    def _spared(self, window: Win, windows: list[Win], action: str, target: str) -> None:
        """Refuse what could disturb a fullscreen window: see the module's docstring.

        The owner's own words may move the fullscreen window itself (`_carried`).
        """
        if _spared_game(window) and action not in FULLSCREEN_SAFE and not _carried(action):
            _deny(
                f"The {window.app} window is fullscreen, and a fullscreen program such as a game "
                "can crash when it is changed. Only showing it or taking it out of fullscreen "
                "is done to it.",
                wording.TELL_OWNER,
                refused=True,
            )
        beside = fullscreen_on(window.workspace, windows, but=window.address)
        if beside is not None:
            _deny(
                f"The {window.app} window shares its workspace with the fullscreen {beside.app}, "
                "which can crash when the windows around it change.",
                wording.TELL_OWNER,
                refused=True,
            )
        there = fullscreen_on(target, windows, but=window.address) if target else None
        if there is not None:
            _deny(
                f"{where(target).capitalize()} has the fullscreen {there.app}, which can crash "
                "when a window joins it.",
                wording.TELL_OWNER,
                refused=True,
            )
        if action == "focus" and window.workspace.startswith("special:"):
            showing = {m.workspace for m in self.desktop.monitors()}
            covered = next((w for w in windows if w.workspace in showing and _spared_game(w)), None)
            if covered is not None:
                _deny(
                    f"Showing the {window.app} window would cover the fullscreen {covered.app}, "
                    "which can crash.",
                    wording.TELL_OWNER,
                    refused=True,
                )

    @staticmethod
    def _target(action: str, workspace: object) -> str:
        if action != "move":
            return ""
        return SPECIAL if workspace == BACKGROUND else str(workspace)

    def named(self, args: dict[str, Any]) -> Win:
        """Return the window a call names: by `window`, a number, or by `program`.

        A program names the one window of it that is open now, with no listing needed: the
        owner says a program, never a number.

        Raises:
            OperationError: neither given, a number not listed (or not yet read) in this
                request, or a program with no window open, or several.
        """
        if "window" in args:
            return self.listed(int(args["window"]))
        if "program" not in args:
            msg = "name the window by a window number or a program."
            raise OperationError(msg)
        wanted = str(args["program"]).strip().casefold()
        found = [w for w in self.desktop.windows() if wanted in _program_names(w.app)]
        if len(found) == 1:
            return found[0]
        name = printable(str(args["program"]), MAX_TITLE)
        if not found:
            msg = f"No {name} window is open. Call pc_windows to see what is."
        else:
            msg = (
                f"{len(found)} {name} windows are open. Call pc_windows and use the number of "
                "the one the owner means."
            )
        raise OperationError(msg)

    def bind(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind the window the call names to it, checked against what it may do.

        Raises:
            OperationError: not the owner's own request, a window not named as `named` takes it,
                a window closed since, a move without a workspace, or one a fullscreen window
                forbids.
        """
        request = self._owner_request()
        action = str(args["action"])
        workspace = args.get("workspace")
        if action == "move" and workspace is None:
            msg = "a move needs a workspace. Ask the owner which workspace they want."
            raise OperationError(msg)
        target = self._target(action, workspace)
        window, windows = self.now(self.named(args))
        self._callers_own(request, window, "change")
        if _spared_game(window) and _carried(action) and not _own_words(request):
            _deny(
                f"The {window.app} window is fullscreen, and only the owner's own words just now "
                "move a fullscreen window.",
                wording.TELL_OWNER,
                refused=True,
            )
        self._spared(window, windows, action, target)
        if action == "fullscreen_off" and window.fullscreen and _spared_game(window):
            self._asked_for(request, window)
        return {
            **_naming(args),
            "action": action,
            **({"workspace": workspace} if action == "move" else {}),
            "address": window.address,
            "app": window.app,
            "title": printable(window.title, MAX_TITLE),
        }

    @staticmethod
    def _asked_for(request: Request, window: Win) -> None:
        """Have the model read once that a game leaves fullscreen only when the owner asked.

        Another tool refused for a fullscreen game is no reason to change that window: a step of
        Jarvis's own choosing, and one that can crash the game.

        Raises:
            OperationNudgeError: the first time in a request once an action was tried in it.
        """
        if request.acted and request.refuse_once(f"fullscreen_off:{window.address}"):
            msg = (
                f"The {window.app} window was left fullscreen. Take it out only if the owner asked "
                "for that window to leave fullscreen, never to make room for something else."
            )
            raise OperationNudgeError(
                msg, origin=Origin.PROCESS, note="If they did ask, make the same call again."
            )

    @staticmethod
    def _lua(action: str, address: str, target: str) -> str:
        window = hyprland.lua_string(f"address:{address}")
        if action == "focus":
            return f"hl.dispatch(hl.dsp.focus({{ window = {window} }}))"
        if action == "move":
            place_lua = hyprland.lua_string(target) if target == SPECIAL else target
            return (
                f"hl.dispatch(hl.dsp.window.move({{ workspace = {place_lua}, follow = false, "
                f"window = {window} }}))"
            )
        if action in {"fullscreen_on", "fullscreen_off"}:
            how = "set" if action == "fullscreen_on" else "unset"
            return (
                f'hl.dispatch(hl.dsp.window.fullscreen({{ mode = "fullscreen", action = "{how}", '
                f"window = {window} }}))"
            )
        how = "on" if action == "float_on" else "off"
        return f'hl.dispatch(hl.dsp.window.float({{ action = "{how}", window = {window} }}))'

    @staticmethod
    def _done(window: Win, action: str, target: str) -> bool:
        return {
            "focus": window.focused,
            "move": window.workspace == target,
            "fullscreen_on": window.fullscreen,
            "fullscreen_off": not window.fullscreen,
            "float_on": window.floating,
            "float_off": not window.floating,
        }[action]

    def _shows(self, address: str, check: Callable[[Win | None], bool], wait_s: float) -> bool:
        """Read the window back until `check` holds for it, for at most `wait_s`."""
        deadline = self._clock() + wait_s
        while True:
            try:
                windows: list[Win] | None = self.desktop.windows()
            except OperationError:
                windows = None  # an unreadable list proves nothing either way
            if windows is not None and check(
                next((w for w in windows if w.address == address), None)
            ):
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(POLL_S)

    def act(self, args: dict[str, Any]) -> Result:
        """Do the bound action, if the window is still the one listed, and read it back.

        Raises:
            OperationError: what `bind` refuses, checked again now, or Hyprland did not take it.
        """
        bound = args if "address" in args else self.bind(args)
        action = str(bound["action"])
        target = self._target(action, bound.get("workspace"))
        window, windows = self.now(self.named(bound))
        if window.address != bound["address"]:
            msg = "that window now names another window. List the windows again."
            raise OperationError(msg)
        request = self._owner_request()
        self._callers_own(request, window, "change")
        if _spared_game(window) and _carried(action) and not _own_words(request):
            _deny(
                f"The {window.app} window became fullscreen, and only the owner's own words just "
                "now move a fullscreen window.",
                wording.TELL_OWNER,
                refused=True,
            )
        self._spared(window, windows, action, target)
        said = _said(action, window.app, target)
        if self._done(window, action, target):
            return Result(f"The {window.app} window is already {said[1]}.", Origin.PROCESS)
        if window.fullscreen and _carried(action):
            return self._carry(window, target)
        if not self.desktop.run(self._lua(action, window.address, target)):
            _deny(
                f"The desktop did not take the command, so the {window.app} window was not changed."
            )
        if self._shows(
            window.address, lambda w: w is not None and self._done(w, action, target), VERIFY_S
        ):
            return Result(f"{said[0]}.", Origin.PROCESS)
        return Result(
            wording.line(
                wording.UNCERTAIN, f"it was asked to {said[2]}, but the window does not show it yet"
            ),
            Origin.PROCESS,
            ok=False,
            acted=True,
            note=wording.TELL_OWNER,
        )

    def _carry(self, window: Win, target: str) -> Result:
        """Move a fullscreen window: out of fullscreen, to `target`, and fullscreen again there.

        Each step is read back before the next, so a step that did not show stops the rest.
        """
        steps = (
            ("fullscreen_off", lambda w: not w.fullscreen),
            ("move", lambda w: w.workspace == target),
            ("fullscreen_on", lambda w: w.fullscreen),
        )
        for done, (action, check) in enumerate(steps):
            if not self.desktop.run(self._lua(action, window.address, target)) or not (
                self._shows(window.address, lambda w, c=check: w is not None and c(w), VERIFY_S)
            ):
                return self._carry_stopped(window, target, done)
        return Result(
            f"Moved the {window.app} window {where(target)}, still fullscreen.", Origin.PROCESS
        )

    @staticmethod
    def _carry_stopped(window: Win, target: str, done: int) -> Result:
        """Say how far a fullscreen window's move went before a step did not show."""
        reached = (
            f"the {window.app} window is still fullscreen where it was",
            f"the {window.app} window was taken out of fullscreen, but is not {where(target)} yet",
            f"the {window.app} window was moved {where(target)}, but is not fullscreen again yet",
        )[done]
        return Result(
            wording.line(wording.UNCERTAIN if done else wording.FAILED, reached),
            Origin.PROCESS,
            ok=False,
            acted=bool(done),
            note=wording.TELL_OWNER,
        )

    # --- pc_window_close --------------------------------------------------------------------

    def bind_close(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind the number to the window it named; only on the owner's own words.

        Raises:
            OperationRefusedError: not the owner's own request, outside text in it, a call from
                PC audio on a window it did not open, a fullscreen window, or one beside a
                fullscreen window.
        """
        request = self._owner_request("close a window")
        if outside := request.outside - LISTING_OR_REMEMBERED:
            raise OperationRefusedError(
                wording.owner_only("close a window", wording.read_outside(outside))
            )
        window, windows = self.now(self.named(args))
        self._callers_own(request, window, "close")
        if _spared_game(window):
            _deny(
                f"The {window.app} window is fullscreen, and a fullscreen program such as a game "
                "must not be interrupted.",
                wording.TELL_OWNER,
                refused=True,
            )
        beside = fullscreen_on(window.workspace, windows, but=window.address)
        if beside is not None:
            _deny(
                f"The {window.app} window shares its workspace with the fullscreen {beside.app}, "
                "which can crash when the windows around it change.",
                wording.TELL_OWNER,
                refused=True,
            )
        return {
            **_naming(args),
            "address": window.address,
            "stable": window.stable,
            "app": window.app,
            "title": printable(window.title, MAX_TITLE),
        }

    def close(self, args: dict[str, Any]) -> Result:
        """Ask the bound window to close, as its close button does, and say whether it went.

        Raises:
            OperationError: what `bind_close` refuses, checked again now, a window that shows
                another title than the one asked about, or Hyprland did not take it.
        """
        bound = args if "address" in args else self.bind_close(args)
        fresh = self.bind_close(_naming(bound))
        if fresh["address"] != bound["address"] or fresh["stable"] != bound.get("stable", ""):
            msg = "that window now names another window. Nothing was closed."
            raise OperationError(msg)
        # The stable id proves it is the same window, whose title may change (a browser tab);
        # without one, a changed title is the only sign that another window took the address.
        if not fresh["stable"] and fresh["title"] != bound["title"]:
            msg = (
                "that window's title changed since the owner was asked, so nothing was closed. "
                "Ask the owner again."
            )
            raise OperationError(msg)
        address, app = str(bound["address"]), str(bound["app"])
        window = hyprland.lua_string(f"address:{address}")
        if not self.desktop.run(f"hl.dispatch(hl.dsp.window.close({{ window = {window} }}))"):
            _deny(f"The desktop did not take the command, so the {app} window was not closed.")
        if self._shows(address, lambda w: w is None, CLOSE_WAIT_S):
            return Result(f"Closed the {app} window.", Origin.PROCESS)
        return Result(
            wording.line(
                wording.UNCERTAIN,
                f"the {app} window was asked to close but is still open after "
                f"{CLOSE_WAIT_S:g} seconds, and may be asking to save",
            ),
            Origin.PROCESS,
            ok=False,
            acted=True,
            note=wording.TELL_OWNER,
        )

    def operations(self) -> list[Operation]:
        """Return `pc_windows`, `pc_window` and `pc_window_close`."""
        number = {"type": "integer", "minimum": 1, "maximum": MAX_LISTED}
        program = {
            "type": "string",
            "maxLength": 80,
            "description": "Instead of window: a program with one window open",
        }
        places = {"type": "string", "enum": [*WORKSPACES, BACKGROUND]}
        return [
            Operation(
                "pc_windows",
                "List the open windows by number: program, title, workspace, whether it shows. "
                "Other windows tools take these numbers.",
                {
                    "type": "object",
                    "properties": {"workspace": places},
                    "additionalProperties": False,
                },
                self.list_windows,
                side_effect=False,
                spoken_summary=lambda _a: "list the open windows",
            ),
            Operation(
                "pc_window",
                "Change a window, by `program` or a `window` pc_windows listed in this request, as "
                "the owner asks. `action`: "
                "focus shows it and gives it the keyboard; move sends it to `workspace` (a "
                "number, or background); fullscreen_on makes it fill the screen and "
                "fullscreen_off puts it back; float_on lets it be moved freely and float_off "
                "tiles it again. A fullscreen window can only be focused, taken out of "
                "fullscreen, or moved.",
                {
                    "type": "object",
                    "properties": {
                        "window": number,
                        "program": program,
                        "action": {
                            "type": "string",
                            "enum": list(ACTIONS),
                            "description": "What to do to the window.",
                        },
                        "workspace": {
                            **places,
                            "description": "Where to move it; only for action move.",
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
                self.act,
                spoken_summary=_summary,
                prepare=self.bind,
            ),
            Operation(
                "pc_window_close",
                "Close a window, by `program` or a `window` pc_windows listed in this request, as "
                "its close button does.",
                {
                    "type": "object",
                    "properties": {"window": number, "program": program},
                    "additionalProperties": False,
                },
                self.close,
                spoken_summary=lambda a: (
                    f"close the {a.get('app', 'listed')} window"
                    + (f" called {a['title']}" if a.get("title") else "")
                ),
                prepare=self.bind_close,
            ),
        ]


def _naming(args: dict[str, Any]) -> dict[str, Any]:
    """Return how a call named its window, `window` or `program`, to bind and check it again."""
    if "window" in args:
        return {"window": int(args["window"])}
    return {"program": str(args["program"])}


def _program_names(klass: str) -> set[str]:
    """Return the names a window's class answers to: itself, and its last dotted part."""
    name = klass.casefold()
    return {name, name.rsplit(".", 1)[-1]}


def _carried(action: str) -> bool:
    """Whether `action` on a fullscreen window is done by carrying it (`WindowOps._carry`)."""
    return action == "move"


def _own_words(request: Request) -> bool:
    """Whether the request is the owner's own words just now: no PC audio, schedule or overlap.

    Only these move a fullscreen window: a program such as a game can crash when it is taken
    out of fullscreen, and the owner asked for that themselves.
    """
    return request.owner_asked and not request.scheduled and not request.pc_overlap


def _said(action: str, app: str, target: str) -> tuple[str, str, str]:
    """Return what was done, the state it leaves, and what was asked, in words."""
    return {
        "focus": (f"Showed the {app} window", "focused", f"show the {app} window"),
        "move": (
            f"Moved the {app} window {where(target)}",
            where(target),
            f"move the {app} window {where(target)}",
        ),
        "fullscreen_on": (
            f"Made the {app} window fullscreen",
            "fullscreen",
            f"make the {app} window fullscreen",
        ),
        "fullscreen_off": (
            f"Took the {app} window out of fullscreen",
            "out of fullscreen",
            f"take the {app} window out of fullscreen",
        ),
        "float_on": (f"Made the {app} window float", "floating", f"make the {app} window float"),
        "float_off": (f"Tiled the {app} window", "tiled", f"tile the {app} window"),
    }[action]


def _summary(args: dict[str, Any]) -> str:
    action, app = str(args.get("action", "")), str(args.get("app", "listed"))
    target = (
        ""
        if action != "move"
        else SPECIAL
        if args.get("workspace") == BACKGROUND
        else str(args.get("workspace"))
    )
    said = _said(action, app, target)[2] if action in ACTIONS else "change a window"
    title = args.get("title")
    return f"{said} called {title}" if title else said
