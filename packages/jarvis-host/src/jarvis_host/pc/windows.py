"""`pc_windows`, `pc_window` and `pc_window_close`: the owner's windows, through Hyprland.

`pc_windows` lists the open windows by number; `pc_window` and `pc_window_close` act on a
program the owner named that has one window open, or on a number from the latest listing of the
same request, and only once the model has read it (a call written beside the listing, in the same
model message, is refused: the number would be a guess).
The number is bound to that window's Hyprland address, stable id, class and PID before any
question (its title too, for a window with no stable id), and checked again when
the call runs. Everything goes through Hyprland's socket (`pc/hyprland.py`):
no program is started. A window list Hyprland does not give is an error, never "no windows".

Hyprland answers `ok` to some dispatches aimed at a window that is gone, so every action is
read back, and said as done only once the window shows the change.

A fullscreen window that may be a game's (`crashrisk`) is left alone: a game can crash when it is
moved, resized, closed or covered, or when a window is moved onto, laid out beside or focused over
it. So nothing but focusing the fullscreen window itself, taking it out of fullscreen, or moving it
on the owner's own words just now (out of fullscreen, moved, fullscreen again) is done to it;
nothing is done to another window on its workspace, no window is moved there, no special workspace
is opened over a monitor that shows one, and on one that is no window is laid over it. Fullscreen
is Hyprland's live state (`fullscreen` or `fullscreenClient` above 0), read when acting, on any
workspace.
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
    OperationStoppedError,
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
_CHANGE: Final[dict[str, str]] = contract.DESKTOP["said"]["window"]
_CLOSE: Final[dict[str, str]] = contract.DESKTOP["said"]["close"]
MAX_LISTED: Final[int] = _LIMITS["listed"]
MAX_TITLE: Final[int] = _LIMITS["title"]
MAX_APP: Final[int] = _LIMITS["app"]
# How long an action is read back before it is said not to have shown.
VERIFY_S: Final[float] = _LIMITS["verify_s"]
CLOSE_WAIT_S: Final[float] = _LIMITS["close_s"]
POLL_S: Final[float] = _LIMITS["look_s"]
_ADDRESS: Final = re.compile(contract.DESKTOP["address"])
STABLE_ID = hyprland.STABLE_ID
ACTIONS = ("focus", "move", "fullscreen_on", "fullscreen_off", "float_on", "float_off")
UNREADABLE: Final = _SAID["unreadable"]
UNNAMED: Final = "name the window by a window number or a program."
FULLSCREEN_SAFE = frozenset({"focus", "fullscreen_off"})  # all that may be done to a fullscreen one
LAID_OVER = frozenset({"focus", "move", "fullscreen_on", "float_on"})  # may cover what is below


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


# The monitors as they were read, or raises why they are not known.
type Screens = Callable[[], list[Monitor]]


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
    def moved_to(args: dict[str, Any]) -> str:
        """Return the workspace that a move names.

        Raises:
            OperationError: it names none.
        """
        if args.get("workspace") is None:
            raise OperationError(_CHANGE["which_workspace"])
        return str(args["workspace"])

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

    def _callers_own(self, request: Request, window: Win, verb: str) -> None:
        """Refuse a request heard in PC audio a window that none of its requests opened.

        Raises:
            OperationRefusedError: the request is from PC audio and did not open `window`.
        """
        if request.foreign and not self._spawns.opened_window(window.identity):
            raise OperationRefusedError(_CHANGE["callers"].format(verb=verb))

    def _screens(self) -> Screens:
        """Read the monitors, before the windows: the windows are then the last thing looked at.

        That they cannot be read is an error only for what needs them.
        """
        try:
            monitors = self.desktop.monitors()
        except OperationError as exc:
            failed = exc

            def unknown() -> list[Monitor]:
                raise failed

            return unknown
        return lambda: monitors

    def _spared(
        self, window: Win, windows: list[Win], screens: Screens, action: str, target: str
    ) -> None:
        """Refuse what could disturb a fullscreen window: see the module's docstring.

        The owner's own words may move the fullscreen window itself (`_carried`).
        """
        if _spared_game(window) and action not in FULLSCREEN_SAFE and not _carried(action):
            _deny(
                _CHANGE["spared"].format(app=window.app),
                wording.TELL_OWNER,
                refused=True,
            )
        beside = fullscreen_on(window.workspace, windows, but=window.address)
        if beside is not None:
            _deny(
                _CHANGE["beside"].format(app=window.app, beside=beside.app),
                wording.TELL_OWNER,
                refused=True,
            )
        there = fullscreen_on(target, windows, but=window.address) if target else None
        if there is not None:
            _deny(
                _CHANGE["joins"].format(place=where(target).capitalize(), app=there.app),
                wording.TELL_OWNER,
                refused=True,
            )
        covered = self._covered(window, windows, screens, action, target)
        if covered is not None:
            _deny(
                _CHANGE["covers"].format(app=window.app, covered=covered.app),
                wording.TELL_OWNER,
                refused=True,
            )

    def _covered(
        self, window: Win, windows: list[Win], screens: Screens, action: str, target: str
    ) -> Win | None:
        """Return the game that the window would be laid over, as special workspaces are.

        Showing a window opens its special workspace over a monitor. The others lay it over a game
        only where that workspace is on screen already.
        """
        laid = target or window.workspace
        if not laid.startswith("special:") or action not in LAID_OVER:
            return None
        if action != "focus" and self._done(window, action, target):
            return None
        below = {m.workspace for m in screens() if action == "focus" or m.special == laid}
        return next((w for w in windows if w.workspace in below and _spared_game(w)), None)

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
            raise OperationError(UNNAMED)
        wanted = str(args["program"]).strip().casefold()
        found = [w for w in self.desktop.windows() if wanted in _program_names(w.app)]
        if len(found) == 1:
            return found[0]
        name = printable(str(args["program"]), MAX_TITLE)
        what = "several" if found else "none"
        raise OperationError(_CHANGE[what].format(name=name, count=len(found)))

    def bind(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind the window the call names to it, checked against what it may do.

        Refused are what is not the owner's own request, a window not named as `named` takes it, a
        window closed since, a move without a workspace, and one a fullscreen window forbids.
        """
        request = self.owner_request()
        action = str(args["action"])
        workspace = args.get("workspace")
        if action == "move":
            self.moved_to(args)
        target = self._target(action, workspace)
        screens = self._screens()
        window, windows = self.now(self.named(args))
        self._callers_own(request, window, "change")
        if _spared_game(window) and _carried(action) and not _own_words(request):
            _deny(
                _CHANGE["own_words"].format(app=window.app),
                wording.TELL_OWNER,
                refused=True,
            )
        self._spared(window, windows, screens, action, target)
        if action == "fullscreen_off" and window.fullscreen and _spared_game(window):
            self.asked_for(request, window.address, window.app)
        return {
            **naming(args),
            "action": action,
            **({"workspace": workspace} if action == "move" else {}),
            "address": window.address,
            "stable": window.stable,
            "app": window.app,
            "title": printable(window.title, MAX_TITLE),
        }

    @staticmethod
    def asked_for(request: Request, address: str, app: str) -> None:
        """Have the model read once that a game leaves fullscreen only when the owner asked.

        Another tool refused for a fullscreen game is no reason to change that window: a step of
        Jarvis's own choosing, and one that can crash the game.

        Raises:
            OperationNudgeError: the first time in a request once an action was tried in it.
        """
        if request.acted and request.refuse_once(f"fullscreen_off:{address}"):
            msg = _CHANGE["leaves"].format(app=app)
            raise OperationNudgeError(msg, origin=Origin.PROCESS, note=_CHANGE["leaves_step"])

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

    def _until(
        self, check: Callable[[list[Win]], bool], wait_s: float
    ) -> tuple[list[Win], Screens] | None:
        """Read the windows until `check` holds and return them, or None after `wait_s`.

        With them the monitors as they were just before.
        """
        deadline = self._clock() + wait_s
        while True:
            screens = self._screens()
            try:
                windows: list[Win] | None = self.desktop.windows()
            except OperationError:
                windows = None  # an unreadable list proves nothing either way
            if windows is not None and check(windows):
                return windows, screens
            if self._clock() >= deadline:
                return None
            self._sleep(POLL_S)

    def _seen(
        self, window: Win, action: str, target: str
    ) -> tuple[Win | None, list[Win], Screens] | None:
        """Read `window` back until it shows `action`: it, every window and the monitors, or None.

        In its place None when another window has its address by now: it closed.
        """

        def over(windows: list[Win]) -> bool:
            now = _at(windows, window.address)
            return now is not None and (
                now.identity != window.identity or self._done(now, action, target)
            )

        read = self._until(over, VERIFY_S)
        if read is None:
            return None
        windows, screens = read
        now = _at(windows, window.address)
        is_it = now is not None and now.identity == window.identity
        return now if is_it else None, windows, screens

    def act(self, args: dict[str, Any]) -> Result:
        """Do the bound action, if the window is still the one listed, and read it back.

        Raises:
            OperationError: what `bind` refuses, checked again now, or Hyprland did not take it.
            OperationStoppedError: the request ended before anything was done.
        """
        bound = args if "address" in args else self.bind(args)
        action = str(bound["action"])
        target = self._target(action, bound.get("workspace"))
        screens = self._screens()
        window, windows = self.now(self.named(bound))
        if not _is_bound(window, bound):
            raise OperationError(_CHANGE["other"])
        request = self.owner_request()
        self._callers_own(request, window, "change")
        if _spared_game(window) and _carried(action) and not _own_words(request):
            _deny(
                _CHANGE["became_fullscreen"].format(app=window.app),
                wording.TELL_OWNER,
                refused=True,
            )
        self._spared(window, windows, screens, action, target)
        if self._done(window, action, target):
            state = _said(f"{action}_state", window.app, target)
            return Result(_CHANGE["already"].format(app=window.app, state=state), Origin.PROCESS)
        if request.cancelled():
            raise OperationStoppedError(_CHANGE["stopped"])
        if window.fullscreen and _carried(action):
            return self._carry(window, target, screens)
        if not self.desktop.run(self._lua(action, window.address, target)):
            _deny(_CHANGE["not_taken"].format(app=window.app))
        seen = self._seen(window, action, target)
        if seen is not None and seen[0] is not None:
            return Result(_said(f"{action}_done", window.app, target), Origin.PROCESS)
        return Result(
            _CHANGE["unseen"].format(what=_said(f"{action}_asked", window.app, target)),
            Origin.PROCESS,
            ok=False,
            acted=True,
            note=wording.TELL_OWNER,
        )

    def _carry(self, window: Win, target: str, screens: Screens) -> Result:
        """Move a fullscreen window: out of fullscreen, to `target`, and fullscreen again there.

        Each step is read back before the next, so a step that did not show stops the rest. So does
        a window that closed, whose address another may have by then (and what the step was told may
        have changed that one), and a game that became fullscreen meanwhile where the window is or
        goes. A request that ended does not: a window
        left half-way is worse (ADR 0080).
        """
        now, windows = window, list[Win]()
        for done, action in enumerate(("fullscreen_off", "move", "fullscreen_on")):
            place_to = target if action == "move" else ""
            if done:  # `act` looked at all this before the first step
                if self._done(now, action, place_to):
                    continue
                try:
                    self._spared(now, windows, screens, action, place_to)
                except OperationError as exc:
                    stopped = ("stopped_small", "stopped_small_there")[done - 1]
                    return self._half_way(stopped, window, target, why=str(exc))
            told = self.desktop.run(self._lua(action, window.address, target))
            seen = self._seen(window, action, target) if told else None
            if seen is None:
                return self._carry_stopped(window, target, done, told=told)
            if seen[0] is None:
                return self._half_way("closed_moving", window, target)
            now, windows, screens = seen[0], seen[1], seen[2]
        return Result(_said("carried", window.app, target), Origin.PROCESS)

    @staticmethod
    def _half_way(what: str, window: Win, target: str, *, why: str = "") -> Result:
        """Say how far a fullscreen window's move went before something was in its way."""
        text = _CHANGE[what].format(app=window.app, place=where(target), why=why)
        return Result(text, Origin.PROCESS, ok=False, acted=True, note=wording.TELL_OWNER)

    @staticmethod
    def _carry_stopped(window: Win, target: str, done: int, *, told: bool) -> Result:
        """Say how far a fullscreen window's move went before a step did not show.

        Hyprland may still do what it was `told`.
        """
        first = "stays_unseen" if told else "stays"
        reached = (first, "stays_small", "stays_small_there")[done]
        return Result(
            _said(reached, window.app, target),
            Origin.PROCESS,
            ok=False,
            acted=told or bool(done),
            note=wording.TELL_OWNER,
        )

    # --- pc_window_close --------------------------------------------------------------------

    def may_close(self) -> Request:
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
        request = self.may_close()
        window, windows = self.now(self.named(args))
        self._callers_own(request, window, "close")
        if _spared_game(window):
            _deny(
                _CLOSE["spared"].format(app=window.app),
                wording.TELL_OWNER,
                refused=True,
            )
        beside = fullscreen_on(window.workspace, windows, but=window.address)
        if beside is not None:
            _deny(
                _CHANGE["beside"].format(app=window.app, beside=beside.app),
                wording.TELL_OWNER,
                refused=True,
            )
        return {
            **naming(args),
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
            OperationStoppedError: the request ended before the window was asked to close.
        """
        bound = args if "address" in args else self.bind_close(args)
        fresh = self.bind_close(naming(bound))
        if fresh["address"] != bound["address"] or fresh["stable"] != bound.get("stable", ""):
            raise OperationError(_CLOSE["other"])
        # The stable id proves it is the same window, whose title may change (a browser tab);
        # without one, a changed title is the only sign that another window took the address.
        if not fresh["stable"] and fresh["title"] != bound["title"]:
            raise OperationError(_CLOSE["title_changed"])
        if self.owner_request(_CLOSE["action"]).cancelled():
            raise OperationStoppedError(_CLOSE["stopped"])
        address, app = str(bound["address"]), str(bound["app"])
        window = hyprland.lua_string(f"address:{address}")
        if not self.desktop.run(f"hl.dispatch(hl.dsp.window.close({{ window = {window} }}))"):
            _deny(_CLOSE["not_taken"].format(app=app))
        if self._until(lambda windows: _at(windows, address) is None, CLOSE_WAIT_S) is not None:
            return Result(_CLOSE["closed"].format(app=app), Origin.PROCESS)
        return Result(
            _CLOSE["still_open"].format(app=app, seconds=f"{CLOSE_WAIT_S:g}"),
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


def naming(args: dict[str, Any]) -> dict[str, Any]:
    """Return how a call named its window, `window` or `program`, to bind and check it again."""
    if "window" in args:
        return {"window": int(args["window"])}
    return {"program": str(args["program"])}


def _program_names(klass: str) -> set[str]:
    """Return the names a window's class answers to: itself, and its last dotted part."""
    name = klass.casefold()
    return {name, name.rsplit(".", 1)[-1]}


def _at(windows: list[Win], address: str) -> Win | None:
    return next((w for w in windows if w.address == address), None)


def _is_bound(window: Win, bound: dict[str, Any]) -> bool:
    """Whether `window` is the one that a call was bound to, and none that took its address.

    Its stable id proves it, though its title may change. Without one the title has to be the same.
    """
    if (window.address, window.stable) != (bound["address"], bound.get("stable", "")):
        return False
    return bool(window.stable) or printable(window.title, MAX_TITLE) == bound.get("title")


def _carried(action: str) -> bool:
    """Whether `action` on a fullscreen window is done by carrying it (`WindowOps._carry`)."""
    return action == "move"


def _own_words(request: Request) -> bool:
    """Whether the request is the owner's own words just now: no PC audio, schedule or overlap.

    Only these move a fullscreen window: a program such as a game can crash when it is taken
    out of fullscreen, and the owner asked for that themselves.
    """
    return request.owner_asked and not request.scheduled and not request.pc_overlap


def _said(what: str, app: str, target: str) -> str:
    """Return a text about changing the window of `app`; `target` is where a move sends it."""
    return _CHANGE[what].format(app=app, place=where(target) if target else "")


def _summary(args: dict[str, Any]) -> str:
    action, app = str(args.get("action", "")), str(args.get("app", "listed"))
    target = (
        ""
        if action != "move"
        else SPECIAL
        if args.get("workspace") == BACKGROUND
        else str(args.get("workspace"))
    )
    said = _said(f"{action}_asked", app, target) if action in ACTIONS else _CHANGE["action"]
    title = args.get("title")
    return f"{said} called {title}" if title else said
