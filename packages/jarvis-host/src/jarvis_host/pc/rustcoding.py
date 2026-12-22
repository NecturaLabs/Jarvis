"""`run_command` through the Rust program `jarvis-tools` (ADR 0080).

The program judges the project folder, opens it, builds the sandbox around it and runs the command
there. Python keeps whose request it is, what is serious, the commands that go on in the background,
and all of it for when there is no program.
"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

from jarvis.operations import Result
from jarvis.policy import Origin
from jarvis_host.pc.coding_shell import CodingShell
from jarvis_host.pc.rustfiles import boundary_setting
from jarvis_host.pc.rustshell import ENDING_S, SESSION, command_program, ended_by_program, not_run

if TYPE_CHECKING:
    from jarvis.config import CodingShellConfig
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.pc.boundary import Boundary
    from jarvis_host.toolprogram import ToolProgram


class RustCodingShell(CodingShell):
    """`run_command`, run by the program and by Python where there is none."""

    def __init__(
        self,
        config: CodingShellConfig,
        boundary: Boundary,
        program: ToolProgram,
        *,
        max_chars: int,
        **given: Any,  # ruff: ignore[any-type] - those of `CodingShell`
    ) -> None:
        """Use `program`; the rest is as for `CodingShell`."""
        super().__init__(config, boundary, max_chars=max_chars, **given)
        self._program = program
        self._setting = {
            "boundary": boundary_setting(boundary),
            "tools": [str(Path(path).expanduser()) for path in config.tool_paths],
            "author": self._author,
            "bwrap": self._bwrap,
            "room": max_chars,
            **config.model_dump(
                include={"timeout_s", "memory_max_mib", "cpu_percent", "tasks_max"}
            ),
        }

    @override
    def folder(self, raw: str) -> Path:
        try:
            said = self._program.call(
                "bind_project",
                {"folder": raw},
                session=SESSION,
                within=ENDING_S,
                setting=self._setting,
            )
        except TimeoutError:
            said = {}
        if not said:  # nothing was changed, so it is done again
            return super().folder(raw)
        if (failed := said.get("failed")) is not None:
            raise not_run(failed)
        return Path(said["done"])

    @override
    def run(self, args: dict[str, Any]) -> Result:
        self._owner_request(args)
        if args.get("background"):
            return super().run(args)
        done = ended_by_program(
            self._program,
            "run_command",
            {"command": args["command"], "folder": args["folder"]},
            unit=f"jarvis-coding-{secrets.token_hex(6)}",
            limit_s=self._config.timeout_s,
            setting=self._setting,
        )
        if done is None:
            return super().run(args)
        return Result(
            done["text"],
            Origin.SHELL,
            ok=done["ok"],
            spoken=done["spoken"],
            acted=done["acted"],
        )


def coding_shell(
    tools: ToolsConfig,
    config: CodingShellConfig,
    boundary: Boundary,
    *,
    max_chars: int,
    author: str,
) -> CodingShell:
    """Return `run_command` as `[tools] commands` says."""
    if tools.commands != "rust":
        return CodingShell(config, boundary, max_chars=max_chars, author=author)
    program = command_program(tools)
    return RustCodingShell(config, boundary, program, max_chars=max_chars, author=author)
