"""The artifact tools through the Rust program `jarvis-tools` (ADR 0085).

The program builds, changes, shows, saves and deletes. It keeps nothing between two calls: what the
model was shown of a file is kept here and sent along. Python keeps what each operation is (its
schema, its spoken form), and all of it for when there is no program.
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final, override

from jarvis import contract
from jarvis.artifacts import MAX_SHOWN, ArtifactOps, LocalArtifactBackend, NotBuiltError
from jarvis.jsonutil import answered
from jarvis.operations import OperationError, OperationNudgeError, Result, UncertainOutcomeError
from jarvis.policy import Origin
from jarvis_host.reports import BuiltReports

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.artifacts import Reports
    from jarvis.config_tools import ToolsConfig
    from jarvis.operations import Operation
    from jarvis_host.toolprogram import ToolProgram

SESSION: Final = "artifacts"  # the program keeps nothing between two calls
WITHIN_S: Final = 30.0  # for a program that hangs: a call takes milliseconds


class RustArtifacts(ArtifactOps):
    """The artifact operations, done by the program and by Python where there is none."""

    def __init__(
        self, workspace: Path, reports: Reports, program: ToolProgram, room: int = MAX_SHOWN
    ) -> None:
        """Use `program`; the rest is as for `ArtifactOps`."""
        super().__init__(LocalArtifactBackend(workspace), reports, room)
        self._program = program
        self._setting = {"workspace": str(workspace), "room": room}

    @override
    def made(self, args: dict[str, Any]) -> dict[str, Any]:
        done = self._ask("artifact_made", args, _page)
        if done is None:
            return super().made(args)
        if "content" not in done:
            return args
        self.wrote(done["path"], done["version"], done["known"])
        given = {"status", "facts", "sections", "sources"}
        kept = {name: value for name, value in args.items() if name not in given}
        return {**kept, "content": done["content"]}

    @override
    def changed(self, args: dict[str, Any]) -> dict[str, Any]:
        done = self._ask("artifact_changed", args, _page)
        if done is None:
            return super().changed(args)
        if "content" not in done:
            return args
        rel = str(args["path"])
        self.wrote(rel, done["version"], done["known"])
        return {"path": rel, "content": done["content"], "built": done["built"]}

    @override
    def create(self, args: dict[str, Any]) -> Result:
        done = self._ask("artifact_create", args, _written, writes=True)
        return super().create(args) if done is None else done

    @override
    def update(self, args: dict[str, Any]) -> Result:
        done = self._ask("artifact_update", args, _written, writes=True)
        return super().update(args) if done is None else done

    @override
    def listed(self, args: dict[str, Any]) -> Result:
        if "path" not in args:
            listed = self._ask("artifact_list", args, _listed)
            return super().listed(args) if listed is None else listed
        done = self._ask("artifact_list", args, _shown)
        return super().listed(args) if done is None else self.told(str(args["path"]), *done)

    @override
    def delete(self, args: dict[str, Any]) -> Result:
        done = self._ask("artifact_delete", args, _written, writes=True)
        return super().delete(args) if done is None else done

    def _ask[T](
        self,
        name: str,
        args: dict[str, Any],
        made: Callable[[dict[str, Any]], T],
        *,
        writes: bool = False,
    ) -> T | None:
        """Return what `made` makes of what the program did, or None when Python must do it.

        Raises:
            UncertainOutcomeError: it ended or hung with a write, or said nothing that can be read:
                the write may be done.
        """
        # The program changes nothing after this, long before nobody waits for its answer any more.
        # The clock is the one that runs on while the program is stopped.
        until = time.clock_gettime(time.CLOCK_BOOTTIME) + WITHIN_S / 2
        setting = {**self._setting, "until": until}
        if known := self.seen.get(str(args.get("path"))):
            setting["known"] = {"version": known.version, "parts": sorted(known.parts)}
        try:
            said = self._program.call(name, args, session=SESSION, within=WITHIN_S, setting=setting)
        except TimeoutError:
            said = {}
        if said is None:
            return None
        done = answered(said, made, _refusal)
        if done is None and writes:
            raise UncertainOutcomeError(contract.FILES["written"]["uncertain"])
        return done  # without a write nothing was changed, so it is done again


def _refusal(failed: dict[str, Any]) -> NotBuiltError | OperationError:
    """Return what the program refused, as Python raises it."""
    if failed["kind"] == "not_built":  # the page is somebody else's
        return NotBuiltError()
    if failed["kind"] == "incomplete":  # the model has to see something first
        return OperationNudgeError(failed["text"], category="incomplete")
    return OperationError(failed["text"])


def _page(done: dict[str, Any]) -> dict[str, Any]:
    """Return the page the program built, nothing when there is none to build."""
    return {**done, "known": set(done["known"])} if "content" in done else {}


def _written(done: dict[str, Any]) -> Result:
    return Result(done["text"])


def _listed(done: dict[str, Any]) -> Result:
    listed = Result(done["text"])
    return replace(listed, origin=Origin.FILE) if done["of_files"] else listed


def _shown(
    done: dict[str, Any],
) -> tuple[str, Result, set[tuple[str, int]], dict[str, int]]:
    """Return a file's version, what is shown of it, and which parts of how many that is."""
    got = {(name, part) for name, part in done["got"]}
    shown = Result(done["text"], Origin.FILE, note=done["note"])
    return done["version"], shown, got, dict(done["counts"])


def artifact_operations(tools: ToolsConfig, workspace: Path | None, room: int) -> list[Operation]:
    """Return the artifact operations of a workspace as `[tools] artifacts` says."""
    reports = BuiltReports.of(tools)
    if workspace is None or tools.artifacts != "rust":
        return ArtifactOps.operations_for(workspace, reports, room)
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(tools))
    return RustArtifacts(workspace, reports, program, room).operations()
