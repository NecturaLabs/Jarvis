"""The artifact tools through the Rust program `jarvis-tools` (ADR 0085).

The program builds, changes, shows, saves and deletes. It keeps nothing between two calls: what the
model was shown of a file is kept here and sent along. Python keeps what each operation is: its
schema and its spoken form.
"""

from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.artifacts import (
    ARTIFACTS_DIR,
    CATEGORIES,
    MAX_ARTIFACT_BYTES,
    MAX_SHOWN,
    PATH_PATTERN,
    SAID,
    NotBuiltError,
)
from jarvis.jsonutil import answered
from jarvis.operations import (
    Operation,
    OperationError,
    OperationNudgeError,
    Result,
    UncertainOutcomeError,
    reached,
)
from jarvis.policy import Origin
from jarvis_host.reports import check_readable

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

SESSION: Final = "artifacts"  # the program keeps nothing between two calls
WITHIN_S: Final = 30.0  # for a program that hangs: a call takes milliseconds


@dataclass(slots=True)
class Known:
    """What the model got whole of one version: each a section ("": the rest) and its part.

    Part 0 is all of them.
    """

    version: str
    parts: set[tuple[str, int]] = field(default_factory=set[tuple[str, int]])

    def has(self, name: str, count: int) -> bool:
        """Whether the model got a section whole, which has `count` parts."""
        numbers = range(1, count + 1)
        return (name, 0) in self.parts or all((name, part) in self.parts for part in numbers)


class ArtifactOps:
    """The operations that create, change, list and delete workspace artifacts."""

    def __init__(self, workspace: Path, program: ToolProgram, room: int = MAX_SHOWN) -> None:
        """Have `program` do them in `workspace`; `room` is how many characters the model gets."""
        super().__init__()
        self._program = program
        self._setting = {"workspace": str(workspace), "room": room}
        self.seen: dict[str, Known] = {}

    def operations(self) -> list[Operation]:
        """Return the four artifact operations."""
        path = {"path": PATH_PATTERN}
        categories = {"categories": [name for name in CATEGORIES if name != "html"]}
        return [
            Operation.of("artifact_create", self.create, categories, prepare=self.made),
            Operation.of("artifact_update", self.update, path, prepare=self.changed),
            Operation.of("artifact_list", self.listed, path),
            Operation.of("artifact_delete", self.delete, path),
        ]

    def made(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the arguments with the page of a report or plan as their content."""
        done = self._ask("artifact_made", args, _page)
        if "content" not in done:
            return args
        self.wrote(done["path"], done["version"], done["known"])
        given = {"status", "facts", "sections", "sources"}
        kept = {name: value for name, value in args.items() if name not in given}
        return {**kept, "content": done["content"]}

    def changed(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the arguments with the whole new page of a report or plan as their content."""
        done = self._ask("artifact_changed", args, _page)
        if "content" not in done:
            return args
        rel = str(args["path"])
        self.wrote(rel, done["version"], done["known"])
        return {"path": rel, "content": done["content"], "built": done["built"]}

    def wrote(self, rel: str, version: str, known: set[str]) -> None:
        """Note what the model knows of a page it wrote: what is new there, and what it had seen."""
        self.seen[rel] = Known(version, {(name, 0) for name in known})

    def create(self, args: dict[str, Any]) -> Result:
        """Save a new artifact."""
        return self._ask("artifact_create", args, _written, writes=True)

    def update(self, args: dict[str, Any]) -> Result:
        """Put new text in the place of an artifact's."""
        return self._ask("artifact_update", args, _written, writes=True)

    def listed(self, args: dict[str, Any]) -> Result:
        """List the artifacts, or show one."""
        if "path" not in args:
            return self._ask("artifact_list", args, _listed)
        return self.told(str(args["path"]), *self._ask("artifact_list", args, _shown))

    def delete(self, args: dict[str, Any]) -> Result:
        """Delete one artifact."""
        return self._ask("artifact_delete", args, _written, writes=True)

    def told(
        self,
        rel: str,
        version: str,
        result: Result,
        got: set[tuple[str, int]],
        counts: dict[str, int],
    ) -> Result:
        """Return `result` so that the model knows what it `got`, once that has reached it.

        `counts` is how many parts each section of this version has.
        """

        def delivered(body: str) -> bool:
            if not reached(result, body):
                return False
            known = self.known(rel, version)
            known.parts |= got
            return all(itertools.starmap(known.has, counts.items()))

        return replace(result, delivered=delivered)

    def known(self, rel: str, version: str) -> Known:
        """Return what the model got of this version, nothing when it saw only another."""
        known = self.seen.get(rel)
        if known is None or known.version != version:
            known = self.seen[rel] = Known(version)
        return known

    def _ask[T](
        self,
        name: str,
        args: dict[str, Any],
        made: Callable[[dict[str, Any]], T],
        *,
        writes: bool = False,
    ) -> T:
        """Return what `made` makes of what the program did.

        Raises:
            OperationError: the program refused it, or did not get to it.
            UncertainOutcomeError: it ended or hung with a write, which may be done.
        """
        if isinstance(content := args.get("content"), str):
            _check_size(content)
        check_readable(args)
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
        done = answered(said, made, _refusal) if said is not None else None
        if done is not None:
            return done
        path = args.get("path", ARTIFACTS_DIR)
        if not writes:
            raise OperationError(SAID["unopened"].format(path=path))
        written = contract.FILES["written"]
        if said is None:  # it never had the call
            raise OperationError(written["failed"].format(path=path))
        raise UncertainOutcomeError(written["uncertain"])


def _check_size(content: str) -> None:
    """Refuse what is longer than an artifact may be, however much longer it is.

    Raises:
        OperationError: it is.
    """
    if len(content.encode()) > MAX_ARTIFACT_BYTES:
        raise OperationError(SAID["size"].format(limit=MAX_ARTIFACT_BYTES // 1024))


def _refusal(failed: dict[str, Any]) -> NotBuiltError | OperationError:
    """Return what the program refused."""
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
    """Return the artifact operations of a workspace, none without one."""
    if workspace is None:
        return []
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(tools))
    return ArtifactOps(workspace, program, room).operations()
