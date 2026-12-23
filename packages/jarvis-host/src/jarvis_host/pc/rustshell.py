"""`pc_shell` through the Rust program `jarvis-tools` (ADR 0080).

The program starts the command in its scope, ends it and says how it went. Python keeps whose
request it is, the folder a command is bound to, the name of its scope, and all of it for when
there is no program.
"""

from __future__ import annotations

import secrets
import time
from typing import TYPE_CHECKING, Any, Final, TypeGuard, override

from jarvis import contract
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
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
# What the program says of a command that ran, and of one that did not.
DONE: Final[dict[str, type]] = {"text": str, "spoken": str, "ok": bool, "acted": bool}
FAILED: Final[dict[str, type]] = {"kind": str, "text": str, "note": str}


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
        done = ended_by_program(
            self._program,
            "pc_shell",
            {"command": args["command"], "start": args.get("start")},
            unit=f"jarvis-shell-{secrets.token_hex(6)}",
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
            acted=not done["ok"],
        )


def ended_by_program(  # ruff: ignore[too-many-parameters] - one command's own
    program: ToolProgram,
    name: str,
    args: dict[str, Any],
    *,
    unit: str,
    limit_s: float,
    setting: dict[str, Any],
) -> dict[str, Any] | None:
    """Return how a command ended that the program ran in the scope `unit`, None without a program.

    What was not run is raised as Python raises it.

    Raises:
        OperationStoppedError: the request was stopped, and the command with it.
        UncertainOutcomeError: the program ended or hung with it, or said nothing that can be read:
            its scope is ended here. Or it was stopped, and its scope was not seen to be gone.
    """
    request = current_request()
    # Later the program does not start it: nobody would wait for it, or could end it. The clock
    # is the one that runs on while the program is stopped.
    until = time.clock_gettime(time.CLOCK_BOOTTIME) + ENDING_S / 4
    try:
        said = program.call(
            name,
            {**args, "unit": unit, "until": until},
            session=SESSION,
            within=limit_s + ENDING_S,
            setting=setting,
            stopped=request.cancelled if request is not None else None,
        )
    except TimeoutError:
        said = {}
    if said is None:
        return None
    match said:
        case {"stopped": True, "ended": True}:
            raise OperationStoppedError(shell.STOPPED)
        case {"stopped": True}:
            raise UncertainOutcomeError(contract.SHELL["said"]["left"])
        case {"failed": failed} if has(failed, FAILED):
            failure = not_run(failed)
            raise failure
        case {"done": done} if has(done, DONE):
            return done
        case _:  # it had the command and ended, so the command may still run
            shell.end_scope(unit)
            raise UncertainOutcomeError(contract.SHELL["said"]["lost"])


def has(said: object, fields: dict[str, type]) -> TypeGuard[dict[str, Any]]:
    """Whether `said` is an object with these `fields`, each of its type."""
    return isinstance(said, dict) and all(
        isinstance(said.get(name), kind) for name, kind in fields.items()
    )


def not_run(failed: dict[str, Any]) -> OperationError:
    """Return what the program refused, or could not do, as Python raises it."""
    kind = OperationRefusedError if failed["kind"] == "refused" else OperationError
    if failed.get("names_paths"):  # which anyone may have chosen
        return kind(failed["text"], origin=Origin.FILE, note=failed["note"])
    return kind(failed["text"], note=failed["note"])


def command_program(tools: ToolsConfig) -> ToolProgram:
    """Return the program that runs commands: one of its own.

    A file or a web call that hangs ends the program it was given to, and so what else that runs.
    """
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools), SESSION)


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
    program = command_program(tools)
    return RustShell(config, home, program, max_chars=max_chars, workspace=workspace)
