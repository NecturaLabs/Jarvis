"""The desktop through the Rust program `jarvis-tools` (ADR 0072).

The program asks Hyprland and reads which programs are installed. It is told with each call where to
look, and keeps nothing between two calls. Python keeps what each operation is, what a request was
shown (the numbers of `pc_windows`), and all of it for when there is no program.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import os
import re
import stat
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, Self, cast, override

from pydantic import BaseModel, TypeAdapter, ValidationError, model_validator

from jarvis import contract
from jarvis.config import AppConfig
from jarvis.operations import (
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.pc import hyprland, soundcontrol
from jarvis_host.pc.apps import STEAM_ONCE, AppOps, PageOps
from jarvis_host.pc.desktopapps import application_dirs, installed_apps
from jarvis_host.pc.media import MediaOps
from jarvis_host.pc.ownerrequest import LISTING_OR_REMEMBERED
from jarvis_host.pc.power import SYSTEMCTL, PowerOps
from jarvis_host.pc.screenshot import MAX_PICTURE_BYTES, ScreenshotOps, Taken
from jarvis_host.pc.spawned import SPAWNS, CallerSpawns, WindowId
from jarvis_host.pc.steamgames import steam_games, steam_roots
from jarvis_host.pc.volume import VolumeOps
from jarvis_host.pc.windows import UNNAMED, Seen, Win, WindowOps, naming

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.config_tools import ToolsConfig
    from jarvis.operations import Request
    from jarvis.pictures import PictureCache
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "desktop"  # the program keeps nothing between two calls
# How long a program that hangs is waited for. What leaves something behind has less than that to
# begin it, so that the program says by itself that it is too late.
WITHIN_S: Final[dict[str, float]] = contract.DESKTOP["calls"]["within_s"]
PICTURE_S: Final = 30.0
BEGIN_S: Final[float] = contract.DESKTOP["calls"]["begin_s"]
LOST: Final[str] = contract.DESKTOP["calls"]["lost"]
# What the programs that take and copy a picture need to find the screen.
SCREEN: Final = ("PATH", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "TMPDIR")

# What those that talk to the sound server, the media players and systemd need to find them.
SOUND: Final = (
    "PATH",
    "XDG_RUNTIME_DIR",
    "PIPEWIRE_RUNTIME_DIR",
    "PIPEWIRE_REMOTE",
    "DBUS_SESSION_BUS_ADDRESS",
)
SESSION_BUS: Final = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")


type _Identity = tuple[str, str, str, int]  # the fields of a `WindowId`


class _Failed(BaseModel):
    """Why the program did not do it, and what it knew by then."""

    kind: Literal["operation", "refused", "stopped", "uncertain"]
    text: str
    note: str
    outside: bool  # `text` holds a program's own words
    open: list[_Identity] | None  # every window, when they were read before it failed

    def error(
        self, whose: Origin = Origin.TOOL_STATUS
    ) -> OperationError | OperationStoppedError | UncertainOutcomeError:
        """Return the error that Python itself would have raised.

        `whose` words the summary of the call has.
        """
        if self.kind == "stopped":
            return OperationStoppedError(self.text)
        if self.kind == "uncertain":
            return UncertainOutcomeError(self.text, origin=whose)
        kind = OperationRefusedError if self.kind == "refused" else OperationError
        origin = Origin.PROCESS if self.outside else Origin.TOOL_STATUS
        return kind(self.text, origin=origin, note=self.note)


class _Windows(BaseModel):
    """The list of windows, with the window and row of each number in it."""

    text: str
    note: str
    rows: list[str]
    windows: list[Win]
    open: list[_Identity]  # every window, on any workspace

    @model_validator(mode="after")
    def _each_has_a_row(self) -> Self:
        if len(self.rows) != len(self.windows):
            msg = "as many rows as windows"
            raise ValueError(msg)
        return self


class _Taken(BaseModel):
    """A screenshot that the program saved."""

    path: str
    what: str
    copied: bool
    open: list[_Identity] | None  # every window, when a listed one was taken


class _Nudge(BaseModel):
    text: str
    note: str


class _Checked(BaseModel):
    """The program may be opened, once the model has read the nudge, if there is one."""

    nudge: _Nudge | None


class _Opened(BaseModel):
    """What came of opening a program."""

    text: str
    note: str
    spoken: str
    ok: bool
    outside: bool
    opened: list[_Identity]  # its windows, seen where they belong
    since: int  # when it was started, as `CallerSpawns.moment` tells it


class _Handed(BaseModel):
    text: str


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
    open: list[_Identity]


class _Changed(BaseModel):
    """What came of changing or closing a window."""

    text: str
    note: str
    ok: bool
    acted: bool
    open: list[_Identity]


class _Step(BaseModel):
    """What a change of the volume starts from and leads to."""

    current: int
    target: int


class _Volume(BaseModel):
    text: str
    spoken: str
    acted: bool


class _Players(BaseModel):
    """The media players that a command is for."""

    players: list[str]


class _Media(BaseModel):
    text: str
    outside: bool  # it names a player, by the player's own word
    acted: bool
    ok: bool


class _MayPower(BaseModel):
    """The power may be changed so."""


class _Power(BaseModel):
    text: str
    ok: bool
    acted: bool


_WINDOWS: Final = TypeAdapter(_Windows)
_TAKEN: Final = TypeAdapter(_Taken)
_CHECKED: Final = TypeAdapter(_Checked)
_OPENED: Final = TypeAdapter(_Opened)
_HANDED: Final = TypeAdapter(_Handed)
_MAY_CHANGE: Final = TypeAdapter(_MayChange)
_CHANGED: Final = TypeAdapter(_Changed)
_STEP: Final = TypeAdapter(_Step)
_VOLUME: Final = TypeAdapter(_Volume)
_PLAYERS: Final = TypeAdapter(_Players)
_MEDIA: Final = TypeAdapter(_Media)
_MAY_POWER: Final = TypeAdapter(_MayPower)
_POWER: Final = TypeAdapter(_Power)
_PROGRAMS: Final = TypeAdapter(dict[str, AppConfig])


def _ask[T](
    program: ToolProgram,
    name: str,
    args: dict[str, Any],
    setting: dict[str, Any],
    form: TypeAdapter[T],
) -> T | _Failed | None:
    """Return what the program found in the `form` it has, or None when Python must look.

    These calls only read, so what the program had when it ended is read again.
    """
    try:
        said = program.call(name, args, session=SESSION, within=WITHIN_S[name], setting=setting)
    except TimeoutError:
        return None
    if said is None or said == {}:
        return None
    if (answer := _read(said, form)) is None:
        LOG.warning("an answer of jarvis-tools to %s has another form; Python answers", name)
    return answer


def _act[T](  # ruff: ignore[too-many-parameters] - as `_ask`, and what stops it
    program: ToolProgram,
    name: str,
    args: dict[str, Any],
    setting: dict[str, Any],
    form: TypeAdapter[T],
    *,
    stopped: Callable[[], bool] | None = None,
    whose: Origin = Origin.TOOL_STATUS,
) -> T | _Failed | None:
    """Return what came of a call that leaves something behind, or None when it was not begun.

    `whose` words the summary of the call has, for when nobody knows what came of it.

    Raises:
        UncertainOutcomeError: the program had the call, and gave no answer that can be read. It may
            have done it, so nobody does it again.
    """
    try:
        said = program.call(
            name, args, session=SESSION, within=WITHIN_S[name], setting=setting, stopped=stopped
        )
    except TimeoutError as exc:
        raise UncertainOutcomeError(LOST, origin=whose) from exc
    if said is None:
        return None
    if (answer := _read(said, form)) is None:
        raise UncertainOutcomeError(LOST, origin=whose)
    return answer


def _read[T](said: object, form: TypeAdapter[T]) -> T | _Failed | None:
    """Return the program's answer, or None for one in another form.

    What is wrong with it is not said: that may hold a window's title.
    """
    if not isinstance(said, dict):
        return None
    answer = cast("dict[str, object]", said)
    with contextlib.suppress(ValidationError):
        if "failed" in answer:
            return _Failed.model_validate(answer["failed"])
        return form.validate_python(answer.get("done"))
    return None


def _socket() -> str | None:
    path = hyprland.socket_path()
    return None if path is None else str(path)


def _until(seconds: float) -> float:
    """Return when that is, by the clock that also runs while the PC sleeps."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) + seconds


def _caller() -> dict[str, Any] | None:
    """Return whose request this is. The program refuses by itself what is not the owner's."""
    request = current_request()
    if request is None:
        return None
    return {
        "foreign": request.foreign,
        "delegated": request.delegated,
        "sandboxed": request.sandboxed,
        "noted": request.noted,
        "scheduled": request.scheduled,
        "overlap": request.pc_overlap,
    }


class RustWindows(WindowOps):
    """The window tools, whose list is the program's, and what is done to a window.

    Python keeps which window a number names, what PC audio opened, and which refusal a request had
    already.
    """

    def __init__(self, program: ToolProgram, *, spawns: CallerSpawns = SPAWNS) -> None:
        """Use `program`; the rest is as for `WindowOps`."""
        super().__init__(spawns=spawns)
        self._program = program

    @override
    def look(self, args: dict[str, Any]) -> Seen:
        found = _ask(self._program, "pc_windows", args, {"socket": _socket()}, _WINDOWS)
        if found is None:
            return super().look(args)
        if found.open is not None:
            self.keep_open(itertools.starmap(WindowId, found.open))
        if isinstance(found, _Failed):
            raise found.error()
        return Seen(found.text, found.note, found.rows, found.windows)

    def _whose(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the window a call names, for the program: as it was listed, or by its program.

        Raises:
            OperationError: it names none, or a number that this request was not shown.
        """
        if "window" not in args:
            if "program" not in args:
                raise OperationError(UNNAMED)
            return {"program": str(args["program"])}
        listed = self.listed(int(args["window"])).identity
        return {"window": [listed.address, listed.stable, listed.klass, listed.pid]}

    def _setting(self, request: Request) -> dict[str, Any]:
        opened = self._spawns.opened() if request.foreign else []
        return {
            "caller": _caller(),
            "socket": _socket(),
            "opened": [[one.address, one.stable, one.klass, one.pid] for one in opened],
            "outside": bool(request.outside - LISTING_OR_REMEMBERED),
            **_folders(),
        }

    def _known[T: _MayChange | _Changed](self, found: T | _Failed) -> T:
        """Return what the program did, and forget what PC audio opened that is closed now.

        What the program did not do is raised, as Python itself would have.
        """
        if found.open is not None:
            self.keep_open(itertools.starmap(WindowId, found.open))
        if isinstance(found, _Failed):
            raise found.error(Origin.PROCESS)
        return found

    @override
    def bind(self, args: dict[str, Any]) -> dict[str, Any]:
        request = self.owner_request()
        action = str(args["action"])
        moves = {"workspace": self.moved_to(args)} if action == "move" else {}
        asked = {"named": self._whose(args), "action": action, **moves}
        found = _ask(self._program, "check_window", asked, self._setting(request), _MAY_CHANGE)
        if found is None:
            return super().bind(args)
        found = self._known(found)
        if found.leaves:
            self.asked_for(request, found.window.address, found.window.app)
        return {**naming(args), "action": action, **moves, **found.window.model_dump()}

    @override
    def act(self, args: dict[str, Any]) -> Result:
        bound = args if "address" in args else self.bind(args)
        request = self.owner_request()
        asked = {"named": self._whose(bound), "action": bound["action"], "bound": _bound(bound)}
        if bound["action"] == "move":
            asked["workspace"] = self.moved_to(bound)
        done = self._do("pc_window", asked, request)
        return super().act(bound) if done is None else done

    @override
    def bind_close(self, args: dict[str, Any]) -> dict[str, Any]:
        request = self.may_close()
        asked = {"named": self._whose(args)}
        found = _ask(self._program, "check_close", asked, self._setting(request), _MAY_CHANGE)
        if found is None:
            return super().bind_close(args)
        return {**naming(args), **self._known(found).window.model_dump()}

    @override
    def close(self, args: dict[str, Any]) -> Result:
        bound = args if "address" in args else self.bind_close(args)
        request = self.may_close()
        asked = {"named": self._whose(bound), "bound": _bound(bound)}
        done = self._do("pc_window_close", asked, request)
        return super().close(bound) if done is None else done

    def _do(self, name: str, asked: dict[str, Any], request: Request) -> Result | None:
        """Have the program change or close a window; None when it did not begin."""
        setting = {**self._setting(request), "until": _until(BEGIN_S)}
        # The summary of the call holds the window's title.
        whose, stopped = Origin.PROCESS, request.cancelled
        done = _act(self._program, name, asked, setting, _CHANGED, stopped=stopped, whose=whose)
        if done is None:
            return None
        done = self._known(done)
        return Result(done.text, Origin.PROCESS, ok=done.ok, acted=done.acted, note=done.note)


def _bound(args: dict[str, Any]) -> dict[str, str]:
    """Return the window that a call was looked at for, as the program gave it."""
    return {name: str(args.get(name, "")) for name in _Bound.model_fields}


class RustScreenshots(ScreenshotOps):
    """`pc_screenshot`, whose picture the program takes, saves and copies.

    Python shows it in the chat and to the model, and takes those of a screen watch.
    """

    def __init__(
        self,
        program: ToolProgram,
        windows: WindowOps,
        folder: Path,
        *,
        shown_pictures: PictureCache | None = None,
    ) -> None:
        """Use `program`; the rest is as for `ScreenshotOps`."""
        super().__init__(windows, folder, shown_pictures=shown_pictures)
        self._program = program

    @override
    def take(self, args: dict[str, Any]) -> Taken:
        stamp = self.stamp()
        asked = {**args, "stamp": stamp}
        if args["of"] != "window":
            asked.pop("window", None)
        elif args.get("window") is not None:
            listed = self._windows.listed(int(args["window"])).identity
            asked["window"] = [listed.address, listed.stable, listed.klass, listed.pid]
        setting = {
            "caller": _caller(),
            "socket": _socket(),
            "folder": str(folder := self._folder.absolute()),
            "environment": {name: os.environ[name] for name in SCREEN if name in os.environ},
            "largest": MAX_PICTURE_BYTES,
            "until": _until(PICTURE_S),
        }
        request = current_request()
        stopped = None if request is None else request.cancelled
        done = _act(self._program, "pc_screenshot", asked, setting, _TAKEN, stopped=stopped)
        if done is None:
            return super().take(args)
        if done.open is not None:
            self._windows.keep_open(itertools.starmap(WindowId, done.open))
        if isinstance(done, _Failed):
            raise done.error()
        path = Path(done.path)
        if path.parent != folder or not _is_named(path.name, stamp):
            raise UncertainOutcomeError(LOST)
        names_program = args["of"] in {"window", "active_window"}
        what = done.what if names_program else self.place(args)
        try:
            data = _picture(path)
        except OSError as exc:
            raise OperationError(contract.DESKTOP["said"]["screenshot"]["unsaved"]) from exc
        return Taken(path, what, names_program, done.copied, data)


def _is_named(name: str, stamp: str) -> bool:
    """Whether a file has the name of a picture taken at `stamp`."""
    return re.fullmatch(rf"screenshot-{re.escape(stamp)}(-[1-9][0-9]?)?\.png", name) is not None


def _picture(path: Path) -> bytes:
    """Return a saved picture. It waits for no pipe, follows no link and reads no endless file.

    Raises:
        OSError: it cannot be read, or is none of the program's.
    """
    file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(file, "rb") as picture:
        if not stat.S_ISREG(os.fstat(file).st_mode):
            msg = "no regular file"
            raise OSError(msg)
        data = picture.read(MAX_PICTURE_BYTES + 1)
    if len(data) > MAX_PICTURE_BYTES:
        msg = "too large"
        raise OSError(msg)
    return data


class RustApps(AppOps):
    """`open_app`, whose program the Rust program finds, starts and sees open.

    Python keeps what PC audio opened, and which refusal a request had already.
    """

    def __init__(
        self,
        program: ToolProgram,
        apps: Mapping[str, AppConfig],
        *,
        installed: Callable[[], Mapping[str, AppConfig]] | None = None,
        spawns: CallerSpawns = SPAWNS,
    ) -> None:
        """Use `program`, which reads the installed programs itself; the rest is as for `AppOps`."""
        super().__init__(apps, installed=installed, spawns=spawns)
        self._program = program
        self._with_installed = installed is not None

    def _setting(self, request: Request) -> dict[str, Any]:
        return {
            "caller": _caller(),
            "socket": _socket(),
            "apps": {name: app.model_dump() for name, app in self.apps.items()},
            "installed": self._with_installed,
            "words": request.words,
            **_folders(),
        }

    @override
    def bind(self, args: dict[str, Any]) -> dict[str, Any]:
        request = self.allowed()
        found = _ask(self._program, "check_app", args, self._setting(request), _CHECKED)
        if found is None:
            return super().bind(args)
        if isinstance(found, _Failed):
            raise found.error()
        if found.nudge is not None and request.refuse_once(STEAM_ONCE):
            raise OperationNudgeError(found.nudge.text, note=found.nudge.note)
        return args

    @override
    def open_app(self, args: dict[str, Any]) -> Result:
        request = self.allowed()
        setting = {**self._setting(request), "until": _until(BEGIN_S)}
        done = _act(self._program, "open_app", args, setting, _OPENED, stopped=request.cancelled)
        if done is None:
            return super().open_app(args)
        if isinstance(done, _Failed):
            raise done.error()
        if request.foreign:
            for window in itertools.starmap(WindowId, done.opened):
                self.spawns.add(window, since=done.since)
        origin = Origin.PROCESS if done.outside else Origin.TOOL_STATUS
        return Result(
            done.text, origin, ok=done.ok, spoken=done.spoken, note=done.note, acted=not done.ok
        )


class RustPages(PageOps):
    """`open_url`, whose address the Rust program gives to the browser.

    Python says which addresses may be opened; the program looks at the address once more.
    """

    def __init__(self, program: ToolProgram, address: Callable[[dict[str, Any]], str]) -> None:
        """Use `program`; the rest is as for `PageOps`."""
        super().__init__(address)
        self._program = program

    @override
    def hand_over(self, url: str) -> str:
        setting = {
            "caller": _caller(),
            "socket": _socket(),
            "until": _until(BEGIN_S),
            **_folders(),
        }
        request = current_request()
        stopped = None if request is None else request.cancelled
        done = _act(self._program, "open_url", {"url": url}, setting, _HANDED, stopped=stopped)
        if done is None:
            return super().hand_over(url)
        if isinstance(done, _Failed):
            raise done.error()
        return done.text


class RustVolume(VolumeOps):
    """`pc_volume`, whose `wpctl` the Rust program runs."""

    def __init__(self, program: ToolProgram) -> None:
        """Use `program`."""
        super().__init__(soundcontrol.wpctl)
        self._program = program

    @override
    def prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        if self._way(args) != "delta":
            return args
        step = {"delta": int(args["delta"])}
        found = _ask(self._program, "check_volume", step, _environment(SOUND), _STEP)
        if found is None:
            return super().prepare(args)
        return {**args, **_found(found).model_dump()}

    @override
    def run(self, args: dict[str, Any]) -> Result:
        way = self._way(args)
        if not way:
            done = _ask(self._program, "pc_volume", {}, _environment(SOUND), _VOLUME)
        else:
            args = self.prepare(args) if way == "delta" and "target" not in args else args
            name = "target" if way == "delta" else way
            done = _begin(
                self._program, "pc_volume", {name: args[name]}, _environment(SOUND), _VOLUME
            )
        if done is None:
            return super().run(args)
        done = _found(done)
        return Result(done.text, spoken=done.spoken, acted=done.acted)


class RustMedia(MediaOps):
    """`pc_media`, whose `playerctl` the Rust program runs."""

    def __init__(self, program: ToolProgram) -> None:
        """Use `program`."""
        super().__init__(soundcontrol.playerctl)
        self._program = program

    @override
    def prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        if args["action"] == "status":
            return args
        found = _ask(self._program, "check_media", args, _environment(SOUND), _PLAYERS)
        if found is None:
            return super().prepare(args)
        return {**args, **_found(found).model_dump()}

    @override
    def run(self, args: dict[str, Any]) -> Result:
        if args["action"] == "status":
            done = _ask(self._program, "pc_media", args, _environment(SOUND), _MEDIA)
        else:
            args = args if "players" in args else self.prepare(args)
            # The summary of the call has the players' names.
            whose = Origin.PROCESS
            done = _begin(self._program, "pc_media", args, _environment(SOUND), _MEDIA, whose=whose)
        if done is None:
            return super().run(args)
        done = _found(done, Origin.PROCESS)
        origin = Origin.PROCESS if done.outside else Origin.TOOL_STATUS
        spoken = done.text if done.ok else ""
        return Result(done.text, origin, ok=done.ok, spoken=spoken, acted=done.acted)


class RustPower(PowerOps):
    """`pc_power`, whose timer the Rust program sets and stops."""

    def __init__(self, program: ToolProgram) -> None:
        """Use `program`."""
        super().__init__()
        self._program = program

    @override
    def allowed(self, args: dict[str, Any]) -> dict[str, Any]:
        self.asked_by_owner()
        found = _ask(self._program, "check_power", args, _power(), _MAY_POWER)
        if found is None:
            return super().allowed(args)
        _found(found)
        return args

    @override
    def set_change(self, args: dict[str, Any]) -> Result:
        self.asked_by_owner()
        done = _begin(self._program, "pc_power", args, _power(), _POWER)
        if done is None:
            return super().set_change(args)
        done = _found(done)
        return Result(done.text, ok=done.ok, acted=done.acted)


def _environment(names: tuple[str, ...]) -> dict[str, Any]:
    """Return what a program that is run needs of the environment, for a call's setting."""
    return {"environment": {name: os.environ[name] for name in names if name in os.environ}}


def _power() -> dict[str, Any]:
    programs = str(Path(SYSTEMCTL).parent)
    return {"caller": _caller(), "programs": programs, **_environment(SESSION_BUS)}


def _found[T: BaseModel](found: T | _Failed, whose: Origin = Origin.TOOL_STATUS) -> T:
    """Return what the program did. What it did not do is raised, as Python itself would have.

    `whose` words the summary of the call has.
    """
    if isinstance(found, _Failed):
        raise found.error(whose)
    return found


def _begin[T](  # ruff: ignore[too-many-parameters] - as `_act`
    program: ToolProgram,
    name: str,
    args: dict[str, Any],
    setting: dict[str, Any],
    form: TypeAdapter[T],
    *,
    whose: Origin = Origin.TOOL_STATUS,
) -> T | _Failed | None:
    """Have the program change something with one short command, unless the request ended."""
    setting = {**setting, "until": _until(BEGIN_S)}
    request = current_request()
    stopped = None if request is None else request.cancelled
    return _act(program, name, args, setting, form, stopped=stopped, whose=whose)


def _folders() -> dict[str, list[str]]:
    """Return where installed programs and Steam's games are listed, for a call's setting."""
    return {
        "entries": [str(folder.absolute()) for folder in application_dirs()],
        "steam": [str(root.absolute()) for root in steam_roots()],
    }


def _program(tools: ToolsConfig) -> ToolProgram | None:
    """Return the program when `[tools] desktop` chooses it."""
    if tools.desktop != "rust":
        return None
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools))


def window_ops(tools: ToolsConfig) -> WindowOps:
    """Return the window tools as `[tools] desktop` says."""
    program = _program(tools)
    return WindowOps() if program is None else RustWindows(program)


def screenshot_ops(
    tools: ToolsConfig, windows: WindowOps, folder: Path, shown: PictureCache | None = None
) -> ScreenshotOps:
    """Return `pc_screenshot` as `[tools] desktop` says."""
    program = _program(tools)
    if program is None:
        return ScreenshotOps(windows, folder, shown_pictures=shown)
    return RustScreenshots(program, windows, folder, shown_pictures=shown)


def installed_programs(tools: ToolsConfig) -> dict[str, AppConfig]:
    """Return what `open_app` may open beyond `[apps]`: desktop entries, then Steam's games.

    A desktop entry wins over a game of the same name: it is the shortcut the owner made for it.
    """
    if (program := _program(tools)) is not None:
        found = _ask(program, "installed_programs", {}, _folders(), _PROGRAMS)
        if isinstance(found, dict):
            return found
    return {**steam_games(steam_roots()), **installed_apps(application_dirs())}


def app_ops(
    tools: ToolsConfig,
    apps: Mapping[str, AppConfig],
    installed: Callable[[], Mapping[str, AppConfig]] | None,
) -> AppOps:
    """Return `open_app` as `[tools] desktop` says."""
    program = _program(tools)
    if program is None:
        return AppOps(apps, installed=installed)
    return RustApps(program, apps, installed=installed)


def volume_ops(tools: ToolsConfig) -> VolumeOps:
    """Return `pc_volume` as `[tools] desktop` says."""
    program = _program(tools)
    return VolumeOps(soundcontrol.wpctl) if program is None else RustVolume(program)


def media_ops(tools: ToolsConfig) -> MediaOps:
    """Return `pc_media` as `[tools] desktop` says."""
    program = _program(tools)
    return MediaOps(soundcontrol.playerctl) if program is None else RustMedia(program)


def power_ops(tools: ToolsConfig) -> PowerOps:
    """Return `pc_power` as `[tools] desktop` says."""
    program = _program(tools)
    return PowerOps() if program is None else RustPower(program)


def page_ops(tools: ToolsConfig, address: Callable[[dict[str, Any]], str]) -> PageOps:
    """Return `open_url` as `[tools] desktop` says."""
    program = _program(tools)
    return PageOps(address) if program is None else RustPages(program, address)
