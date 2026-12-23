"""Long-term memory kept by the Rust program `jarvis-tools`, when `[tools] memory` says so.

`ProgramStore` is the store of `jarvis.longterm.store` with the program doing the work (ADR 0084):
the same calls, answers and exceptions, on the same file. The program keeps nothing between two
calls. Python does the work itself when the program does not take the call. It never repeats a
change that was sent.
"""

from __future__ import annotations

import itertools
import logging
import math
import queue
import threading
import time
from typing import TYPE_CHECKING, Any, Final, Literal, override

from pydantic import BaseModel, ConfigDict, ValidationError

from jarvis import logfiles
from jarvis.longterm.store import (
    RECALL_CHARS,
    RECALL_ITEMS,
    SEARCH_HITS,
    ChangedError,
    FullError,
    Memory,
    MemoryStore,
    Saved,
    SecretError,
    StoreError,
    UnknownError,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from jarvis.config import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "memory"  # the program keeps nothing between two calls
WITHIN_S: Final = 15.0  # for a program that hangs: it waits for a busy file by itself
# A request does not wait longer for its memories. When it is over, it goes on without them.
RECALL_S: Final = 0.25
_ANSWER_S: Final = 0.03  # of it, for the answer to come back

type _Row = tuple[int, str, tuple[str, ...], float, float, bool, tuple[str, ...], int]


class _Answer(BaseModel):
    """What the program says of a call: the fields of its answer, or why there is none."""

    model_config = ConfigDict(hide_input_in_errors=True)  # an error is logged, a memory never

    memories: list[_Row] = []
    memory: _Row | None = None
    count: int = 0
    status: Literal["saved", "replaced", "known", "similar"] | None = None
    error: Literal["", "file", "text", "secret", "full", "missing", "changed"] = ""
    says: str = ""
    left: str | None = None  # of a memory that is gone: why a copy with its words stays

    def found(self) -> list[Memory]:
        return list(itertools.starmap(Memory, self.memories))

    def one(self) -> Memory:
        """Return the memory that a change was of.

        Raises:
            UnknownError: the answer names none, so whether it was made is not known.
        """
        if self.memory is None:
            msg = "the memory program named no memory"
            raise UnknownError(msg)
        return Memory(*self.memory)


_ERRORS: Final[dict[str, type[Exception]]] = {  # what the store in Python raises for the same
    "file": StoreError,
    "text": ValueError,
    "secret": SecretError,
    "full": FullError,
    "missing": LookupError,
    "changed": ChangedError,
}


def answer_by(ends: float) -> float:
    """Return until when the program works on what must be answered by `ends`, on its own clock."""
    left = ends - _ANSWER_S - time.monotonic()
    return time.clock_gettime(time.CLOCK_BOOTTIME) + left


class ProgramStore(MemoryStore):
    """The memories in one private file, which the program reads and changes."""

    def __init__(
        self, path: Path, program: ToolProgram, *, language: Callable[[], str] = lambda: ""
    ) -> None:
        """Keep the memories in `path`; `language` is the code replies are in ("": English)."""
        super().__init__(path, language=language)
        self._program = program
        self._copy = threading.local()  # what the program last said of the copy to this thread

    @override
    def drop_copy(self) -> str:
        """Say why a copy with words that are gone stays, "" when it does not.

        The program tried to delete it in the folder where it made the change just before. Looked
        up again here, a link on the way could lead somewhere else by now.
        """
        left: str | None = getattr(self._copy, "left", None)
        self._copy.left = None
        return super().drop_copy() if left is None else left

    def _ask(
        self,
        what: str,
        *,
        changes: bool = False,
        given_up: Callable[[], bool] | None = None,
        **args: object,
    ) -> _Answer | None:
        """Return the program's answer, None when it does not take the call.

        It raises what the store in Python does, `StoreError` too when a call that only reads got no
        answer, and `UnknownError` when a change was sent and got none: it may have been made.
        `given_up` says of a call that only reads that nobody waits for it any more.
        """
        asked: dict[str, Any] = {
            "do": what,
            "path": str(self._path.absolute()),
            "language": self._language(),
            **args,
        }
        self._copy.left = None  # what it said before is of another call
        why = "the memory program gave no answer"
        try:
            said = self._program.call(
                "memory",
                asked,
                session=SESSION,
                within=WITHIN_S,
                stopped=given_up,
                only_reads=given_up is not None,
            )
            if said is None:
                return None
            answer = _Answer.model_validate(said, strict=False) if said else None
        except TimeoutError:
            answer = None
        except ValidationError:
            LOG.exception("The memory program gave an answer that cannot be read.")
            answer = None
        if answer is None:
            raise UnknownError(why) if changes else StoreError(why)
        self._copy.left = answer.left
        if answer.error:
            raise _ERRORS[answer.error](answer.says)
        return answer

    @override
    def save(
        self,
        text: str,
        *,
        topics: Sequence[str] | None = None,
        outside: bool = False,
        replaces: int = 0,
        revision: int | None = None,
        stamp: str | None = None,
        separate: bool = False,
    ) -> Saved:
        answer = self._ask(
            "save",
            changes=True,
            text=text,
            topics=None if topics is None else list(topics),
            outside=outside,
            separate=separate,
            replaces=replaces or None,
            revision=revision,
            stamp=stamp,
        )
        if answer is None:
            return super().save(
                text,
                topics=topics,
                outside=outside,
                replaces=replaces,
                revision=revision,
                stamp=stamp,
                separate=separate,
            )
        if answer.status == "similar":
            return Saved("similar", similar=tuple(answer.found()))
        if answer.status is None:
            msg = "the memory program did not say what it did"
            raise UnknownError(msg)
        return Saved(answer.status, answer.one())

    @override
    def forget(
        self, number: int, *, revision: int | None = None, stamp: str | None = None
    ) -> Memory:
        answer = self._ask("forget", changes=True, id=number, revision=revision, stamp=stamp)
        if answer is None:
            return super().forget(number, revision=revision, stamp=stamp)
        return answer.one()

    @override
    def clear(self) -> int:
        answer = self._ask("clear", changes=True)
        return super().clear() if answer is None else answer.count

    @override
    def count(self) -> int:
        answer = self._ask("count")
        return super().count() if answer is None else answer.count

    @override
    def get(self, number: int) -> Memory | None:
        answer = self._ask("get", id=number)
        if answer is None:
            return super().get(number)
        return None if answer.memory is None else answer.one()

    @override
    def newest(self, limit: int = SEARCH_HITS, offset: int = 0) -> list[Memory]:
        answer = self._ask("newest", limit=limit, offset=offset)
        return super().newest(limit, offset) if answer is None else answer.found()

    @override
    def search(self, query: str, limit: int = SEARCH_HITS, offset: int = 0) -> list[Memory]:
        answer = self._ask("search", words=query, limit=limit, offset=offset)
        return super().search(query, limit, offset) if answer is None else answer.found()

    @override
    def unused(self, days: int) -> list[Memory]:
        answer = self._ask("unused", days=days)
        return super().unused(days) if answer is None else answer.found()

    @override
    def recall(
        self,
        words: str,
        limit: int = RECALL_ITEMS,
        chars: int = RECALL_CHARS,
        *,
        include_outside: bool = True,
        until: float = math.inf,
    ) -> list[Memory]:
        """Return what bears on `words`, or nothing when that takes over `RECALL_S`.

        The limit covers all of it: a program that has to start first, or that another call keeps
        busy, and Python's own reading when there is no program. Nothing is noted once it is over.
        Raises `StoreError` when the file cannot be used.
        """
        if (limit, chars) != (RECALL_ITEMS, RECALL_CHARS):
            return super().recall(words, limit, chars, include_outside=include_outside, until=until)
        if not words.strip():
            return []
        done: queue.SimpleQueue[list[Memory] | Exception] = queue.SimpleQueue()
        ends = min(until, time.monotonic() + RECALL_S)
        over = threading.Event()

        def work() -> None:
            try:
                answer = self._ask(
                    "recall",
                    given_up=over.is_set,
                    words=words,
                    outside=include_outside,
                    until=answer_by(ends),
                )
                done.put(
                    super(ProgramStore, self).recall(
                        words, include_outside=include_outside, until=ends - _ANSWER_S
                    )
                    if answer is None
                    else answer.found()
                )
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the thread that waits raises it
                done.put(exc)

        run = logfiles.carrying(work)  # the program's log line carries this request's number
        threading.Thread(target=run, name="memory-recall", daemon=True).start()
        try:
            found = done.get(timeout=max(0.0, ends - time.monotonic()))
        except queue.Empty:
            over.set()
            LOG.warning("Long-term memory took too long, so the request goes on without it.")
            return []
        if isinstance(found, Exception):
            raise found
        return found


def store(
    path: Path, tools: ToolsConfig, *, language: Callable[[], str] = lambda: ""
) -> MemoryStore:
    """Return the store in `path` as `[tools] memory` says."""
    if tools.memory != "rust":
        return MemoryStore(path, language=language)
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(tools))
    return ProgramStore(path, program, language=language)
