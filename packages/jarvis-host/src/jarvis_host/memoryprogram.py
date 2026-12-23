"""Long-term memory kept by the Rust program `jarvis-tools` (ADR 0084), for the web page's list.

`ProgramStore` answers as the store of `jarvis.longterm.store` does, on the same file, with the same
exceptions. The program keeps nothing between two calls. Nothing is done when it does not take the
call, and a change that was sent is never repeated.
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from jarvis.longterm.store import (
    SEARCH_HITS,
    ChangedError,
    FullError,
    Memory,
    MemoryStore,
    SecretError,
    StoreError,
    UnknownError,
)

if TYPE_CHECKING:
    from collections.abc import Callable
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


class ProgramStore:
    """The memories in one private file, which the program reads and changes."""

    def __init__(
        self, path: Path, program: ToolProgram, *, language: Callable[[], str] = lambda: ""
    ) -> None:
        """Keep the memories in `path`; `language` is the code replies are in ("": English)."""
        super().__init__()
        self._path = path
        self._language = language
        self._program = program
        self._copy = threading.local()  # what the program last said of the copy to this thread

    def drop_copy(self) -> str:
        """Say why a copy with words that are gone stays, "" when it does not.

        The program tried to delete it in the folder where it made the change just before. Looked
        up again here, a link on the way could lead somewhere else by now.
        """
        left: str | None = getattr(self._copy, "left", None)
        self._copy.left = None
        return MemoryStore(self._path).drop_copy() if left is None else left

    def _ask(
        self,
        what: str,
        *,
        changes: bool = False,
        **args: object,
    ) -> _Answer:
        """Return the program's answer.

        Raises:
            StoreError: it did not take the call, or one that only reads got no answer. A
                change that was sent and got no answer raises its kind ``UnknownError``.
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
            )
            if said is None:
                raise StoreError(why)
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
            raise _ERRORS[answer.error](answer.says)  # as the store in Python raises it
        return answer

    def forget(
        self, number: int, *, revision: int | None = None, stamp: str | None = None
    ) -> Memory:
        """Forget memory `number`, unless it is another one by now (`revision`, `stamp`)."""
        answer = self._ask("forget", changes=True, id=number, revision=revision, stamp=stamp)
        return answer.one()

    def count(self) -> int:
        """Return how many memories are kept."""
        answer = self._ask("count")
        return answer.count

    def newest(self, limit: int = SEARCH_HITS, offset: int = 0) -> list[Memory]:
        """Return the newest memories, `offset` of them left out."""
        answer = self._ask("newest", limit=limit, offset=offset)
        return answer.found()

    def search(self, query: str, limit: int = SEARCH_HITS, offset: int = 0) -> list[Memory]:
        """Return the memories that share words with `query`, the best match first."""
        answer = self._ask("search", words=query, limit=limit, offset=offset)
        return answer.found()


def store(
    path: Path, tools: ToolsConfig, *, language: Callable[[], str] = lambda: ""
) -> ProgramStore:
    """Return the store in `path`."""
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return ProgramStore(path, toolprogram.shared(toolprogram.chosen(tools)), language=language)
