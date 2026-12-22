"""`pc_shell` through the Rust program `jarvis-tools` (ADR 0080).

The program starts the command in its scope, ends it and says how it went. Python keeps whose
request it is, the folder a command is bound to, the name of its scope, and all of it for when
there is no program.
"""

from __future__ import annotations

import secrets
import time
from typing import TYPE_CHECKING, Any, Final, override

from jarvis import contract
from jarvis.operations import (
    OperationError,
    OperationStoppedError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.pc import shell
from jarvis_host.pc.shell import ShellOps

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.config import ShellConfig
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.pc.shell import Runner
    from jarvis_host.toolprogram import ToolProgram

SESSION: Final = "commands"  # the program keeps nothing between two calls
# To end a scope, see it gone and read what was left takes the program three times `STOP_WAIT_S`.
ENDING_S: Final = 4 * shell.STOP_WAIT_S


class RustShell(ShellOps):
    """`pc_shell`, run by the program and by Python where there is none."""

    def __init__(  # ruff: ignore[too-many-parameters] - those of `ShellOps`, and the program
        self,
        config: ShellConfig,
        home: Path,
        program: ToolProgram,
        *,
        max_chars: int,
        runner: Runner = shell.run_in_scope,
        workspace: Path | None = None,
    ) -> None:
        """Use `program`; the rest is as for `ShellOps`."""
        super().__init__(config, home, max_chars=max_chars, runner=runner, workspace=workspace)
        self._program = program
        self._setting = {
            "home": str(home),
            "workspace": None if workspace is None else str(workspace),
            "room": max_chars,
            **config.model_dump(
                include={"timeout_s", "memory_max_mib", "cpu_percent", "tasks_max"}
            ),
        }

    @override
    def run(self, args: dict[str, Any]) -> Result:
        self._owner_request(args)
        unit = f"jarvis-shell-{secrets.token_hex(6)}"
        request = current_request()
        # Later the program does not start it: nobody would wait for it, or could end it. The clock
        # is the one that runs on while the program is stopped.
        until = time.clock_gettime(time.CLOCK_BOOTTIME) + ENDING_S / 4
        try:
            said = self._program.call(
                "pc_shell",
                {
                    "command": args["command"],
                    "start": args.get("start"),
                    "unit": unit,
                    "until": until,
                },
                session=SESSION,
                within=self._config.timeout_s + ENDING_S,
                setting=self._setting,
                stopped=request.cancelled if request is not None else None,
            )
        except TimeoutError:
            said = {}
        if said is None:
            return super().run(args)
        if not said:  # it had the command and ended, so the command may still run
            shell.end_scope(unit)
            raise UncertainOutcomeError(contract.SHELL["said"]["lost"])
        if said.get("stopped"):
            raise OperationStoppedError(shell.STOPPED)
        if (failed := said.get("failed")) is not None:
            raise OperationError(failed["text"])
        done = said["done"]
        return Result(
            done["text"],
            Origin.SHELL,
            ok=done["ok"],
            spoken=done["spoken"],
            acted=not done["ok"],
        )


def shell_ops(
    tools: ToolsConfig,
    config: ShellConfig,
    home: Path,
    *,
    max_chars: int,
    workspace: Path | None = None,
) -> ShellOps:
    """Return `pc_shell` as `[tools] commands` says."""
    if tools.commands != "rust":
        return ShellOps(config, home, max_chars=max_chars, workspace=workspace)
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(tools))
    return RustShell(config, home, program, max_chars=max_chars, workspace=workspace)
