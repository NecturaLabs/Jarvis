"""The desktop through the Rust program `jarvis-tools` (ADR 0072).

The program asks Hyprland and reads which programs are installed. It is told with each call where to
look, and keeps nothing between two calls. Python keeps what each operation is, what a request was
shown (the numbers of `pc_windows`), and all of it for when there is no program.
"""

from __future__ import annotations

import itertools
import logging
from typing import TYPE_CHECKING, Any, Final, Literal, Self, override

from pydantic import BaseModel, TypeAdapter, ValidationError, model_validator

from jarvis.config import AppConfig
from jarvis.operations import OperationError
from jarvis_host.pc import hyprland
from jarvis_host.pc.desktopapps import application_dirs, installed_apps
from jarvis_host.pc.spawned import SPAWNS, CallerSpawns, WindowId
from jarvis_host.pc.steamgames import steam_games, steam_roots
from jarvis_host.pc.windows import Seen, Win, WindowOps

if TYPE_CHECKING:
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "desktop"  # the program keeps nothing between two calls
WITHIN_S: Final = 10.0  # for a program that hangs: Hyprland has half a second for each step


type _Identity = tuple[str, str, str, int]  # the fields of a `WindowId`


class _Failed(BaseModel):
    """The desktop did not answer the program, and what it knew by then."""

    kind: Literal["operation"]
    text: str
    open: list[_Identity] | None = None  # every window, when only the screens could not be read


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


_WINDOWS: Final = TypeAdapter(_Windows)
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
        said = program.call(name, args, session=SESSION, within=WITHIN_S, setting=setting)
    except TimeoutError:
        return None
    if not said:
        return None
    try:
        if "failed" in said:
            return _Failed.model_validate(said["failed"])
        return form.validate_python(said.get("done"))
    except ValidationError:  # its message may hold a window's title
        LOG.warning("an answer of jarvis-tools to %s has another form; Python answers", name)
        return None


class RustWindows(WindowOps):
    """The window tools, whose list is the program's."""

    def __init__(self, program: ToolProgram, *, spawns: CallerSpawns = SPAWNS) -> None:
        """Use `program`; the rest is as for `WindowOps`."""
        super().__init__(spawns=spawns)
        self._program = program

    @override
    def look(self, args: dict[str, Any]) -> Seen:
        path = hyprland.socket_path()
        setting = {"socket": None if path is None else str(path)}
        found = _ask(self._program, "pc_windows", args, setting, _WINDOWS)
        if found is None:
            return super().look(args)
        if found.open is not None:
            self._spawns.keep_only(itertools.starmap(WindowId, found.open))
        if isinstance(found, _Failed):
            raise OperationError(found.text)
        return Seen(found.text, found.note, found.rows, found.windows)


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
