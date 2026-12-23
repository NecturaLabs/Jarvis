"""`run_command` through the Rust program `jarvis-tools` (ADR 0080).

The program judges the project folder, opens it, builds the sandbox around it and runs the command
there, also one that goes on in the background. That ends with the program, as it ends with Jarvis.
Python keeps whose request it is, what is serious, and all of it for when there is no program.
"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

from jarvis import contract, wording
from jarvis.operations import (
    OperationStoppedError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.pc import shell
from jarvis_host.pc.background import START_WAIT_S
from jarvis_host.pc.coding_shell import CodingShell
from jarvis_host.pc.rustfiles import boundary_setting
from jarvis_host.pc.rustshell import (
    DONE,
    ENDING_S,
    FAILED,
    SESSION,
    command_program,
    ended_by_program,
    has,
    not_run,
)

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
                include={
                    "timeout_s",
                    "memory_max_mib",
                    "cpu_percent",
                    "tasks_max",
                    "background_max_s",
                    "max_background",
                }
            ),
        }
        self._whose = secrets.token_hex(6)  # what tells this conversation's commands apart
        # What the program was asked to keep running, by id: the scope and the command.
        self._kept: dict[str, tuple[str, str]] = {}

    def _ask(self, name: str, args: dict[str, Any], *, only_reads: bool = False) -> dict[str, Any]:
        """Return what the program says, nothing when it is not there, ended or hung.

        A call that `only_reads` is left when the request is stopped (`ToolProgram.call`).
        """
        request = current_request()
        try:
            said = self._program.call(
                name,
                args,
                session=SESSION,
                within=ENDING_S,
                setting=self._setting,
                stopped=request.cancelled if only_reads and request is not None else None,
                only_reads=only_reads,
            )
        except TimeoutError:
            return {}
        return said if isinstance(said, dict) else {}

    @override
    def folder(self, raw: str) -> Path:
        said = self._ask("bind_project", {"folder": raw}, only_reads=True)
        match said:
            case {"failed": failed} if has(failed, FAILED):
                raise not_run(failed)
            case {"done": str(done)}:
                return Path(done)
            case _:  # nothing was changed, so it is done again
                return super().folder(raw)

    @override
    def run(self, args: dict[str, Any]) -> Result:
        self._owner_request(args)
        asked = {"command": args["command"], "folder": args["folder"]}
        unit = f"jarvis-coding-{secrets.token_hex(6)}"
        limit_s, name, job = self._config.timeout_s, "run_command", ""
        if args.get("background"):
            limit_s, name, job = START_WAIT_S, "start_command", secrets.token_hex(3)
            asked |= {"id": job, "whose": self._whose}
        done = ended_by_program(
            self._program, name, asked, unit=unit, limit_s=limit_s, setting=self._setting
        )
        if done is None:
            return super().run(args)
        if job and done["ok"]:
            self._kept[job] = (unit, str(args["command"]))
            request = current_request()
            if request is not None and request.cancelled():
                self._end_unheard(job)
        return Result(
            done["text"],
            Origin.SHELL,
            ok=done["ok"],
            spoken=done["spoken"],
            acted=done["acted"],
        )

    def _end_unheard(self, job: str) -> None:
        """End a command that the program let run just before it was told of the stop.

        Raises:
            OperationStoppedError: it ended.
            UncertainOutcomeError: it was not seen to end.
        """
        said = self._ask("stop_command", {"id": job, "whose": self._whose})
        unit, _ = self._kept.pop(job)
        if has(done := said.get("done"), DONE):
            ended = done["ok"] or not done["acted"]  # neither: it had ended by itself
        else:  # the program ended, and the command with it, or hung
            ended = shell.end_scope(unit)
        if not ended:
            raise UncertainOutcomeError(contract.SHELL["said"]["left"])
        raise OperationStoppedError(shell.STOPPED)

    @override
    def stop(self, args: dict[str, Any]) -> Result:
        job = str(args["id"])
        if any(own.id == job for own in self.background.running()):
            return super().stop(args)
        said = self._ask("stop_command", {"id": job, "whose": self._whose})
        unit, command = self._kept.pop(job, ("", ""))
        if has(done := said.get("done"), DONE):
            return Result(done["text"], ok=done["ok"], acted=done["acted"])
        if not unit:
            return super().stop(args)
        # The program that kept it has ended, and the command with it. If that hung instead, its
        # scope is ended here.
        shell.end_scope(unit)
        lost = contract.CODING["background"]["lost"].format(id=job, command=command[:60])
        return Result(wording.line(wording.NOT_RUN, lost), ok=False)

    @override
    def reset(self) -> None:
        super().reset()
        if self._kept and not self._ask("stop_commands", {"whose": self._whose}):
            for unit, _ in self._kept.values():
                shell.end_scope(unit)
        self._kept.clear()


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
