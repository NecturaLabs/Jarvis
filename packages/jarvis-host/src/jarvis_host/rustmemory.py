"""`memory_save`, `memory_search`, `memory_forget`, and what a request recalls (ADR 0040).

Long-term memory holds facts the owner asked Jarvis to keep: about them, their people, things,
plans and decisions. It is apart from the notes (`remember`), which are standing instructions
read with every request. A fact is found when it is needed: the agent looks the owner's words up
before the model reads them (`MemoryOps.recall`) and adds the few memories that bear on them
after the request, and the model can search for more.

Only the owner's own request reaches it, to read as to write: not one heard in PC audio, even
under the owner's authority (the caller would hear the answer), nor a scheduled one or one Jarvis
began by itself. With outside text in the request or the conversation it remembers, a change is
serious (ADR 0033: refused for a request PC audio played over) and the memory is marked as saved
beside outside text. A correction or a deletion is bound to the text it takes away. Nothing asks
first (ADR 0041). What comes back is data, never instructions: each memory one printable line
inside a data wrapper, and a memory marked as saved beside outside text comes back as outside
text wherever its words are shown (a search, a recall, a close memory a save was refused over).

The Rust program `jarvis-tools` does each call whole: it judges the request, does the work and
words the answer (ADR 0084). It is told what is known of the request with every call and keeps
nothing between two. Python keeps what each operation is: its schema and its spoken form. Without
an answer a call fails, and a change that was sent is never made again.
"""

from __future__ import annotations

import logging
import math
import queue
import threading
import time
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract, logfiles
from jarvis.jsonutil import answered
from jarvis.longterm.ops import (
    EMPTY,
    FORGET_NAME,
    SAVE_NAME,
    SEARCH_NAME,
    Recalled,
    uncertain,
)
from jarvis.longterm.store import (
    SEARCH_DEPTH,
    SEARCH_HITS,
    MemoryStore,
    StoreError,
    has_words,
)
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.memoryprogram import RECALL_S, SESSION, WITHIN_S, ProgramStore, answer_by

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config import ToolsConfig
    from jarvis.operations import Request
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
ENDED: Final[dict[str, str]] = contract.MEMORY_TOOLS["ended"]
MAX_PAGE = SEARCH_DEPTH // SEARCH_HITS  # of `SEARCH_HITS` each: as far as a search reaches
SERIOUS: Final[str] = contract.MEMORY_TOOLS["serious"]
_SAID: Final[dict[str, str]] = contract.MEMORY_TOOLS["said"]
BOUND = "was"  # the argument `prepare` adds: the text a correction or a deletion takes away
HAD = "had"  # ... the topics it is found by, which a correction that gives none keeps
_TOLD: Final = ("text", "outside", "ok", "note")  # of an answer for the model


def _serious(_args: dict[str, Any]) -> str:
    """Return why a change to memory is serious: outside text could have written it."""
    request = current_request()
    return SERIOUS if request is None or request.outside else ""


def _quoted(text: str) -> str:
    """Return a memory's exact text for a question, named as signs when no voice could say it."""
    return f'"{text}"' if has_words(text) else f'"{text}" (signs, no words)'


def _found_by(args: dict[str, Any]) -> str:
    """Return what a question says of a call's topics: they decide when the memory comes back."""
    given = "topics" in args
    # A correction that gives none keeps the ones the memory has: the owner is told those.
    named = args["topics"] if given else args.get(HAD, ())
    topics = [_quoted(" ".join(str(topic).split())) for topic in named]
    if not topics:
        return ", with no topics" if given and args.get("replaces") else ""
    return f", {'found' if given else 'still found'} by {' and '.join(topics)}"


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

    None when it did not take the call, and empty when nobody knows: it was sent and got no answer,
    or one without its `fields`. What the program refused, or could not do, is raised.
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

    What the program refused, or could not do, is raised; that the request ended first, which
    `stopped` says, too.
    """

    def whole(done: dict[str, Any]) -> dict[str, Any]:
        return {**done, **{name: done[name] for name in fields}}

    def refusal(failed: dict[str, Any]) -> OperationError | OperationStoppedError:
        if failed["kind"] == "stopped":
            return OperationStoppedError(stopped)
        kind = OperationRefusedError if failed["kind"] == "refused" else OperationError
        return kind(failed["text"])

    return answered(said, whole, refusal) or {}


class MemoryOps:
    """The memory tools, and the lookup the agent makes for each request."""

    def __init__(
        self,
        program: ToolProgram,
        path: Path,
        *,
        language: Callable[[], str] = lambda: "",
        web: bool = False,
        person: str = "",
    ) -> None:
        """Use `program` on the memories in `path`.

        `person` is who they are of: the web chat's "user" with `web`, else the "owner". `language`
        is the code replies are in ("": English).
        """
        super().__init__()
        self._program = program
        self._path = path
        self._language = language
        self._web = web
        self._person = person or ("user" if web else "owner")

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
        """Return what the program did, None when it did not take the call, empty when nobody knows.

        What it refused, or could not do, is raised.
        """
        request = current_request()
        stopped = None if request is None else request.cancelled
        said = self._call(
            name, {"step": step, "args": args, "request": known(request)}, stopped=stopped
        )
        if said is None:
            return None
        return done_with(said, ENDED["memory"], () if step == "prepare" else _TOLD)

    def like(self, words: str) -> list[str]:
        """Return the text of the few memories that share the most words with `words`.

        For the check that no search quotes one (`jarvis_host.web.outgoing`). A store that cannot be
        read gives none and is logged: a search never fails over it.
        """
        try:
            return [memory.text for memory in ProgramStore(self._path, self._program).search(words)]
        except StoreError:
            LOG.warning("long-term memory could not be read for a search's check", exc_info=True)
            return []

    def _prepare(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Bind a call to the text it takes away, which the other front end may change before it.

        Raises:
            OperationError: the program did not say.
        """
        if done := self._ask(name, "prepare", args):
            return done
        raise OperationError(_SAID["not_read"])

    def _left(self) -> str:
        """Return what follows on a memory that may be gone: the copy it is still in, if any."""
        left = MemoryStore(self._path).drop_copy()
        return _SAID["left"].format(left=left) if left else ""

    def _save(self, args: dict[str, Any]) -> Result:
        done = self._ask(SAVE_NAME, "run", args)
        if done is None:
            raise OperationError(_SAID["not_changed"])
        if not done:
            return uncertain("kept", left=self._left() if args.get("replaces") else "")
        return _told(done)

    def _forget(self, args: dict[str, Any]) -> Result:
        done = self._ask(FORGET_NAME, "run", args)
        if done is None:
            raise OperationError(_SAID["not_changed"])
        if not done:
            return uncertain("forgotten", id=args["id"], left=self._left())
        return _told(done)

    def _search(self, args: dict[str, Any]) -> Result:
        if done := self._ask(SEARCH_NAME, "run", args):
            return _told(done)
        raise OperationError(_SAID["not_read"])

    def recall(
        self, words: str, *, include_outside: bool = True, until: float = math.inf
    ) -> Recalled:
        """Return what bears on the owner's `words`, or nothing when that takes over `RECALL_S`.

        The limit covers all of it, also a program that has to start first. The program knows it and
        ends its work by then. Memories that cannot be read give nothing, and are logged.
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
        if (found := (said or {}).get("done")) is None:
            LOG.warning("Long-term memory could not be read for a request.")
            return Recalled()
        return Recalled(found["text"], tuple(found["ids"]), outside=found["outside"])

    @staticmethod
    def _save_summary(args: dict[str, Any]) -> str:
        new = f"{_quoted(str(args.get('text', '')))}{_found_by(args)}"
        if args.get("replaces"):
            old = _quoted(str(args[BOUND])) if BOUND in args else f"[{args['replaces']}]"
            return f"replace the memory {old} with {new}"
        return f"keep in long-term memory {new}"

    @staticmethod
    def _forget_summary(args: dict[str, Any]) -> str:
        return f"forget the memory {_quoted(str(args[BOUND])) if BOUND in args else args.get('id')}"

    def operations(self) -> list[Operation]:
        """Return `memory_save`, `memory_search` and `memory_forget`."""
        return [
            Operation.of(
                "memory_save",
                self._save,
                # Serious once outside text is in the conversation: refused then if PC audio
                # played over the request (ADR 0033).
                serious=_serious,
                spoken_summary=self._save_summary,
                prepare=lambda args: self._prepare(SAVE_NAME, args),
            ),
            Operation.of(
                "memory_search",
                self._search,
                {"pages": MAX_PAGE},
                spoken_summary=lambda args: (
                    f"search long-term memory for {args['query']}"
                    if args.get("query")
                    else "list long-term memory"
                ),
            ),
            Operation.of(
                "memory_forget",
                self._forget,
                serious=_serious,
                spoken_summary=self._forget_summary,
                prepare=lambda args: self._prepare(FORGET_NAME, args),
            ),
        ]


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
    """Return the memory operations on `path`."""
    return MemoryOps(program_of(tools), path, language=language, web=web, person=person)


def program_of(tools: ToolsConfig) -> ToolProgram:
    """Return the program that keeps what Jarvis knows of the user."""
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools))
