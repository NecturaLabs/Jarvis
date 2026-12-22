"""The desktop through the Rust program `jarvis-tools` (ADR 0080).

The program asks Hyprland and reads which programs are installed. It is told with each call where to
look, and keeps nothing between two calls. Python keeps what each operation is, what a request was
shown (the numbers of `pc_windows`), and all of it for when there is no program.
"""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any, Final, override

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

SESSION: Final = "desktop"  # the program keeps nothing between two calls
WITHIN_S: Final = 10.0  # for a program that hangs: Hyprland has half a second for each step


def _ask(program: ToolProgram, name: str, args: dict[str, Any], setting: dict[str, Any]) -> Any:  # ruff: ignore[any-type] - JSON
    """Return what the program found, or None when Python must look.

    These calls only read, so what the program had when it ended is read again.

    Raises:
        OperationError: the desktop did not answer the program.
    """
    try:
        said = program.call(name, args, session=SESSION, within=WITHIN_S, setting=setting)
    except TimeoutError:
        return None
    if not said:
        return None
    if (failed := said.get("failed")) is not None:
        raise OperationError(failed["text"])
    return said["done"]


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
        found = _ask(self._program, "pc_windows", args, setting)
        if found is None:
            return super().look(args)
        return Seen(
            found["text"],
            found["note"],
            found["rows"],
            [Win(**window) for window in found["windows"]],
            list(itertools.starmap(WindowId, found["open"])),
        )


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
        found = _ask(program, "installed_programs", {}, setting)
        if found is not None:
            return {name: AppConfig(**app) for name, app in found.items()}
    return {**steam_games(steam), **installed_apps(entries)}
