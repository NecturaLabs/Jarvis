"""The owner's files through the Rust program `jarvis-tools` (ADR 0080).

The program judges each path, opens it and does the work. It is sent the whole `Boundary`, and keeps
nothing between two calls. Python keeps what each operation is (its schema, its spoken form), the
pictures it shows the model, and all of it for when there is no program.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Final, override

from jarvis import contract
from jarvis.jsonutil import answered
from jarvis.operations import FileReference, Result, UncertainOutcomeError
from jarvis.policy import Origin
from jarvis_host.pc.boundary import FileBoundaryError, FileRefusalError
from jarvis_host.pc.files import HEADROOM, FileOps, PassageError

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.pc.boundary import Boundary
    from jarvis_host.toolprogram import ToolProgram

SESSION: Final = "files"  # the program keeps nothing between two calls
WITHIN_S: Final = 60.0  # for a program that hangs: a search ends by itself long before
_FAILURES: Final[dict[str, type[FileRefusalError]]] = {
    "failed": FileRefusalError,
    "refused": FileBoundaryError,
    "passage": PassageError,
}


class RustFiles(FileOps):
    """The file operations, done by the program and by Python where there is none."""

    def __init__(
        self, boundary: Boundary, program: ToolProgram, *, max_chars: int, part_chars: int
    ) -> None:
        """Use `program`; the rest is as for `FileOps`."""
        super().__init__(boundary, max_chars=max_chars, part_chars=part_chars)
        self._program = program
        self._setting = {"boundary": boundary_setting(boundary), "room": max_chars - HEADROOM}

    @override
    def list_dir(self, args: dict[str, Any]) -> Result:
        done = self._ask("list_dir", args, _found)
        return super().list_dir(args) if done is None else done

    @override
    def read_file(self, args: dict[str, Any]) -> Result:
        done = self._ask("read_file", args, _found)
        return super().read_file(args) if done is None else done

    @override
    def search_files(self, args: dict[str, Any]) -> Result:
        done = self._ask("search_files", args, _found)
        return super().search_files(args) if done is None else done

    @override
    def bind_write(self, args: dict[str, Any]) -> dict[str, Any]:
        bound = self._ask("bind_file", args, dict)
        return super().bind_write(args) if bound is None else {**args, **bound}

    @override
    def write_file(self, args: dict[str, Any]) -> Result:
        # The program makes no write after this, long before nobody waits for its answer any more.
        # The clock is the one that runs on while the program is stopped.
        until = time.clock_gettime(time.CLOCK_BOOTTIME) + WITHIN_S / 2
        done = self._ask("write_file", {**args, "until": until}, _written, writes=True)
        return super().write_file(args) if done is None else done

    def _ask[T](
        self,
        name: str,
        args: dict[str, Any],
        made: Callable[[dict[str, Any]], T],
        *,
        writes: bool = False,
    ) -> T | None:
        """Return what `made` makes of what the program did, or None when Python must do it.

        What the program refused, or could not do, is raised as Python raises it.

        Raises:
            UncertainOutcomeError: it ended or hung with a write, or said nothing that can be read.
                The write may be done, or the system may have been at it when the program hung;
                else it is not made any more.
        """
        try:
            said = self._program.call(
                name, args, session=SESSION, within=WITHIN_S, setting=self._setting
            )
        except TimeoutError:
            said = {}
        if said is None:
            return None
        done = answered(said, made, _refusal)
        if done is None and writes:
            raise UncertainOutcomeError(contract.FILES["written"]["uncertain"])
        return done  # without a write nothing was changed, so it is done again


def boundary_setting(boundary: Boundary) -> dict[str, Any]:
    """Return a boundary as the program reads it."""
    home, workspace, given = boundary.home, boundary.workspace, boundary.workspace_given
    return {
        "home": str(home),
        "read_roots": [str(root) for root in boundary.read_roots],
        "write_roots": [str(root) for root in boundary.write_roots],
        "deny": list(boundary.deny),
        "deny_paths": list(boundary.deny_paths),
        "protected": [str(path) for path in boundary.protected],
        "hidden_allow": list(boundary.hidden_allow),
        "workspace": None if workspace is None else str(workspace),
        "workspace_given": None if given is None else str(given),
        "opens_every_name": boundary.opens_every_name,
    }


def _refusal(failed: dict[str, Any]) -> FileRefusalError:
    return _FAILURES[failed["kind"]](failed["text"], note=failed["note"])


def _written(done: dict[str, Any]) -> Result:
    return Result(done["text"], spoken=done["spoken"], note=done["note"])


def _found(done: dict[str, Any]) -> Result:
    """Return what was read as a `Result`: text that others wrote."""
    return Result(
        done["text"],
        Origin.FILE,
        note=done["note"],
        prose=done["prose"],
        truncated=done["truncated"],
        file_report=done["report"],
        entries=tuple(
            FileReference(entry["path"], "", entry["source"], entry["namespace"], entry["spelling"])
            for entry in done["entries"]
        ),
    )


def file_ops(tools: ToolsConfig, boundary: Boundary, *, max_chars: int, part_chars: int) -> FileOps:
    """Return the file operations as `[tools] pc` says."""
    if tools.pc != "rust":
        return FileOps(boundary, max_chars=max_chars, part_chars=part_chars)
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(tools))
    return RustFiles(boundary, program, max_chars=max_chars, part_chars=part_chars)
