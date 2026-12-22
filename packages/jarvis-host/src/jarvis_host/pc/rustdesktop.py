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
    OperationRefusedError,
    OperationStoppedError,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.pc import hyprland
from jarvis_host.pc.desktopapps import application_dirs, installed_apps
from jarvis_host.pc.screenshot import MAX_PICTURE_BYTES, ScreenshotOps, Taken
from jarvis_host.pc.spawned import SPAWNS, CallerSpawns, WindowId
from jarvis_host.pc.steamgames import steam_games, steam_roots
from jarvis_host.pc.windows import Seen, Win, WindowOps

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config_tools import ToolsConfig
    from jarvis.pictures import PictureCache
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "desktop"  # the program keeps nothing between two calls
# How long a program that hangs is waited for. It has less than that for a picture, so that it says
# by itself that one took too long.
WITHIN_S: Final = {"pc_windows": 10.0, "installed_programs": 10.0, "pc_screenshot": 60.0}
PICTURE_S: Final = 30.0
LOST: Final = "the tool program ended or hung after it was told to do it"
# What the programs that take and copy a picture need to find the screen.
SCREEN: Final = ("PATH", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "TMPDIR")


type _Identity = tuple[str, str, str, int]  # the fields of a `WindowId`


class _Failed(BaseModel):
    """Why the program did not do it, and what it knew by then."""

    kind: Literal["operation", "refused", "stopped"]
    text: str
    note: str
    outside: bool  # `text` holds a program's own words
    open: list[_Identity] | None  # every window, when they were read before it failed

    def error(self) -> OperationError | OperationStoppedError:
        """Return the error that Python itself would have raised."""
        if self.kind == "stopped":
            return OperationStoppedError(self.text)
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


_WINDOWS: Final = TypeAdapter(_Windows)
_TAKEN: Final = TypeAdapter(_Taken)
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
) -> T | _Failed | None:
    """Return what came of a call that leaves something behind, or None when it was not begun.

    Raises:
        UncertainOutcomeError: the program had the call, and gave no answer that can be read. It may
            have done it, so nobody does it again.
    """
    try:
        said = program.call(
            name, args, session=SESSION, within=WITHIN_S[name], setting=setting, stopped=stopped
        )
    except TimeoutError as exc:
        raise UncertainOutcomeError(LOST) from exc
    if said is None:
        return None
    if (answer := _read(said, form)) is None:
        raise UncertainOutcomeError(LOST)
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
    }


class RustWindows(WindowOps):
    """The window tools, whose list is the program's."""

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
            # By the clock that also runs while the program is stopped or the PC sleeps.
            "until": time.clock_gettime(time.CLOCK_BOOTTIME) + PICTURE_S,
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
    entries, steam = application_dirs(), steam_roots()
    if (program := _program(tools)) is not None:
        setting = {
            "entries": [str(folder.absolute()) for folder in entries],
            "steam": [str(root.absolute()) for root in steam],
        }
        found = _ask(program, "installed_programs", {}, setting, _PROGRAMS)
        if isinstance(found, dict):
            return found
    return {**steam_games(steam), **installed_apps(entries)}
