"""The memory tools through the Rust program `jarvis-tools`, when `[tools] memory` says so.

The program does each call whole: it judges the request, does the work and words the answer (ADR
0084). It is told what is known of the request with every call and keeps nothing between two. Python
keeps what each operation is (its schema, its spoken form), and all of it for when there is no
program. A change that was sent is never made again here.
"""

from __future__ import annotations

import logging
import math
import queue
import threading
import time
from typing import TYPE_CHECKING, Any, Final, override

from jarvis import logfiles
from jarvis.jsonutil import answered
from jarvis.longterm.ops import (
    EMPTY,
    FORGET_NAME,
    SAVE_NAME,
    SEARCH_NAME,
    MemoryOps,
    Recalled,
    uncertain,
)
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.memoryprogram import RECALL_S, SESSION, WITHIN_S, answer_by, store

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config import ToolsConfig
    from jarvis.longterm.store import MemoryStore
    from jarvis.operations import Request
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
_TOLD: Final = ("text", "outside", "ok", "note")  # of an answer for the model


def asker(request: Request | None) -> dict[str, bool]:
    """Return what the program is told of who asked: nothing when there is no request."""
    if request is None:
        return {}
    return {
        "owner_asked": request.owner_asked,
        "heard": request.foreign,
        "scheduled": request.scheduled,
    }


def known(request: Request | None) -> dict[str, bool]:
    """Return what the program is told of a request: nothing when there is none."""
    if request is None:
        return {}
    return {
        **asker(request),
        "outside": bool(request.outside),
        "overlap": request.pc_overlap,
        "told_empty": EMPTY in request.told,
    }


def ask(  # ruff: ignore[too-many-parameters] - what one call says
    program: ToolProgram,
    name: str,
    args: dict[str, Any],
    file: Path,
    *,
    person: str,
    stopped: str,
    fields: tuple[str, ...] = ("text", "ok"),
    **more: str,
) -> dict[str, Any] | None:
    """Return what the program did with a private `file` of `person` for the running request.

    None when Python must do it, and empty when nobody knows: it was sent and got no answer, or one
    without its `fields`. What the program refused, or could not do, is raised as Python raises it.
    `stopped` is what is said of a request that ended first, and `more` goes with the call.
    """
    request = current_request()
    asked = {
        "args": args,
        "request": known(request),
        "whose": "account" if person == "user" else "owner",
        **more,
    }
    try:
        said = program.call(
            name,
            asked,
            session=SESSION,
            within=WITHIN_S,
            setting={"file": str(file.absolute())},
            stopped=None if request is None else request.cancelled,
        )
    except TimeoutError:
        return {}
    return None if said is None else done_with(said, stopped, fields)


def done_with(said: dict[str, Any], stopped: str, fields: tuple[str, ...]) -> dict[str, Any]:
    """Return what was done, with these `fields`; nothing when the answer does not say.

    What the program refused, or could not do, is raised as Python raises it; that the request
    ended first, which `stopped` says, too.
    """

    def whole(done: dict[str, Any]) -> dict[str, Any]:
        return {**done, **{name: done[name] for name in fields}}

    def refusal(failed: dict[str, Any]) -> OperationError | OperationStoppedError:
        if failed["kind"] == "stopped":
            return OperationStoppedError(stopped)
        kind = OperationRefusedError if failed["kind"] == "refused" else OperationError
        return kind(failed["text"])

    return answered(said, whole, refusal) or {}


class RustMemoryOps(MemoryOps):
    """The memory operations and the recall, done by the program and by Python without it."""

    def __init__(  # ruff: ignore[too-many-parameters] - what `MemoryOps` takes, and the program
        self,
        kept: MemoryStore,
        program: ToolProgram,
        path: Path,
        *,
        language: Callable[[], str] = lambda: "",
        web: bool = False,
        person: str = "",
    ) -> None:
        """Use `program` on the memories in `path`; the rest is as for `MemoryOps`."""
        super().__init__(kept, web=web, person=person)
        self._program = program
        self._path = path
        self._language = language

    def _call(
        self,
        name: str,
        args: dict[str, Any],
        *,
        stopped: Callable[[], bool] | None = None,
        only_reads: bool = False,
    ) -> dict[str, Any] | None:
        """Return the program's answer, None when it does not take the call, empty without one."""
        theirs = self._web or self._person == "user"
        try:
            return self._program.call(
                name,
                {**args, "whose": "account" if theirs else "owner"},
                session=SESSION,
                within=WITHIN_S,
                setting={"file": str(self._path.absolute()), "language": self._language()},
                stopped=stopped,
                only_reads=only_reads,
            )
        except TimeoutError:
            return {}

    def _ask(self, name: str, step: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Return what the program did, None when Python must do it and empty when nobody knows.

        What it refused, or could not do, is raised as Python raises it.
        """
        request = current_request()
        stopped = None if request is None else request.cancelled
        said = self._call(
            name, {"step": step, "args": args, "request": known(request)}, stopped=stopped
        )
        if said is None:
            return None
        ended = "the request ended first, so long-term memory was not changed"
        return done_with(said, ended, () if step == "prepare" else _TOLD)

    @override
    def _prepare_save(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._ask(SAVE_NAME, "prepare", args) or super()._prepare_save(args)

    @override
    def _prepare_forget(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._ask(FORGET_NAME, "prepare", args) or super()._prepare_forget(args)

    @override
    def _save(self, args: dict[str, Any]) -> Result:
        done = self._ask(SAVE_NAME, "run", args)
        if done is None:
            return super()._save(args)
        if not done:
            left = self._left() if args.get("replaces") else ""
            return uncertain(f"it may or may not have been kept{left}")
        return _told(done)

    @override
    def _forget(self, args: dict[str, Any]) -> Result:
        done = self._ask(FORGET_NAME, "run", args)
        if done is None:
            return super()._forget(args)
        if not done:
            return uncertain(f"memory [{args['id']}] may or may not be forgotten{self._left()}")
        return _told(done)

    @override
    def _search(self, args: dict[str, Any]) -> Result:
        done = self._ask(SEARCH_NAME, "run", args)
        return _told(done) if done else super()._search(args)

    @override
    def recall(
        self, words: str, *, include_outside: bool = True, until: float = math.inf
    ) -> Recalled:
        """Return what bears on the owner's `words`, or nothing when that takes over `RECALL_S`.

        The limit covers all of it, also a program that has to start first, and Python's own
        reading when there is none. The program knows it and ends its work by then.
        """
        if not words.strip():
            return Recalled()
        done: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()
        ends = min(until, time.monotonic() + RECALL_S)
        over = threading.Event()

        def work() -> None:
            asked = {"words": words, "outside": include_outside, "until": answer_by(ends)}
            try:
                said = self._call(
                    "memory_recall", {"args": asked}, stopped=over.is_set, only_reads=True
                )
                done.put(said)
            except OperationStoppedError:
                pass  # nobody waits for it by now
            except Exception:
                LOG.exception("Long-term memory could not be asked for a request.")
                done.put({})

        run = logfiles.carrying(work)  # the program's log line carries this request's number
        threading.Thread(target=run, name="memory-recall", daemon=True).start()
        late: dict[str, Any] = {"failed": {"kind": "stopped"}}
        try:
            said = done.get(timeout=max(0.0, ends - time.monotonic()))
        except queue.Empty:
            over.set()
            said = late
        if said and said.get("failed", {}).get("kind") == "stopped":  # the program saw it first
            LOG.warning("Long-term memory took too long, so the request goes on without it.")
            return Recalled()
        if said is None:
            return super().recall(words, include_outside=include_outside, until=ends)
        if (found := said.get("done")) is None:
            LOG.warning("Long-term memory could not be read for a request.")
            return Recalled()
        return Recalled(found["text"], tuple(found["ids"]), outside=found["outside"])


def _told(done: dict[str, Any]) -> Result:
    """Return an answer of the program as a result, and note what the request now knows."""
    request = current_request()
    if request is not None and (empty := done.get("empty")) is not None:
        (request.told.add if empty else request.told.discard)(EMPTY)
    origin = Origin.TRANSCRIPT if done["outside"] else Origin.TOOL_STATUS
    return Result(done["text"], origin, ok=done["ok"], note=done["note"])


def memory_ops(
    path: Path,
    tools: ToolsConfig,
    *,
    language: Callable[[], str] = lambda: "",
    web: bool = False,
    person: str = "",
) -> MemoryOps:
    """Return the memory operations on `path` as `[tools] memory` says."""
    kept = store(path, tools, language=language)
    if tools.memory != "rust":
        return MemoryOps(kept, web=web, person=person)
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(tools))
    return RustMemoryOps(kept, program, path, language=language, web=web, person=person)
