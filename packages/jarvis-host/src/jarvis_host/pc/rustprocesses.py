"""The list of running programs through the Rust program `jarvis-tools` (ADR 0080).

The program reads the processes and Hyprland's windows, and says which of them are never stopped.
Python keeps whose request it is, which PIDs a request was shown, and all of it for when there is no
program.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final, override

from pydantic import TypeAdapter, ValidationError

from jarvis_host.pc import hyprland
from jarvis_host.pc.processes import Listing, NoNameError, ProcessOps

if TYPE_CHECKING:
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "processes"  # the program keeps nothing between two calls
WITHIN_S: Final = 10.0  # for a program that hangs: a listing of all measures for half a second
_LISTING: Final = TypeAdapter(Listing)


class RustProcesses(ProcessOps):
    """The process tools, whose list is the program's."""

    def __init__(self, program: ToolProgram, **given: Any) -> None:  # ruff: ignore[any-type] - as `ProcessOps` takes them
        """Use `program`; the rest is as for `ProcessOps`."""
        super().__init__(**given)
        self._tools = program

    @override
    def look(self, args: dict[str, Any]) -> Listing:
        # It only reads, so what the program had when it ended is read again here.
        try:
            said = self._tools.call(
                "find_processes", args, session=SESSION, within=WITHIN_S, setting=self._place()
            )
        except TimeoutError:
            said = None
        if not said:
            return super().look(args)
        try:
            if "failed" in said:
                raise NoNameError(str(said["failed"]["text"]))
            return _LISTING.validate_python(said.get("done"))
        except ValidationError:  # its message may hold a window's title
            LOG.warning("a list of processes from jarvis-tools has another form; Python lists them")
            return super().look(args)

    def _place(self) -> dict[str, Any]:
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
        }


def process_ops(tools: ToolsConfig) -> ProcessOps:
    """Return the process tools as `[tools] processes` says."""
    if tools.processes != "rust":
        return ProcessOps()
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return RustProcesses(toolprogram.shared(toolprogram.chosen(tools)))
