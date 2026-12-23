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
"""

import logging
import math
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.longterm.store import (
    MAX_ITEMS,
    MAX_TEXT,
    MAX_TOPIC,
    MAX_TOPICS,
    SEARCH_DEPTH,
    SEARCH_HITS,
    ChangedError,
    FullError,
    Memory,
    MemoryStore,
    SecretError,
    StoreError,
    UnknownError,
    has_words,
)
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Request,
    Result,
    current_request,
    inert,
)
from jarvis.policy import Origin
from jarvis.wording import (
    HEARD,
    NO_RETRY,
    SCHEDULED,
    UNCERTAIN,
    line,
    owner_only,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

log = logging.getLogger(__name__)

SAVE_NAME = "memory_save"
SEARCH_NAME = "memory_search"
FORGET_NAME = "memory_forget"
MAX_QUERY = 200
MAX_PAGE = SEARCH_DEPTH // SEARCH_HITS  # of `SEARCH_HITS` each: as far as a search reaches
_SAID: Final[dict[str, str]] = contract.MEMORY_TOOLS["said"]
WRAPPER: Final[str] = contract.MEMORY_TOOLS[
    "wrapper"
]  # the data wrapper's origin for the owner's own memories
SERIOUS = "outside text came into this request or the conversation it remembers"
BOUND = "was"  # the argument `prepare` adds: the text a correction or a deletion takes away
HAD = "had"  # ... the topics it is found by, which a correction that gives none keeps
REVISION = "revision"  # ... its revision when the call was weighed
STAMP = "stamp"  # ... and what tells it from any other memory (`Memory.stamp`)
EMPTY = "empty-memory"  # `Request.told`: a search found the store empty, in this request
RECALL_NOTE = _SAID["recalled"].format(person="owner")
NOTHING = _SAID["nothing"]
SAY_SO = _SAID["say"]


@dataclass(frozen=True, slots=True)
class Recalled:
    """What long-term memory adds to one request: `text` after its words ("" for nothing).

    `ids` are the memories given, for the audit log. `outside` says one of them was saved while
    outside text was in the conversation: the request then holds outside text.
    """

    text: str = ""
    ids: tuple[int, ...] = ()
    outside: bool = False


def _serious(_args: dict[str, Any]) -> str:
    """Return why a change to memory is serious: outside text could have written it."""
    request = current_request()
    return SERIOUS if request is None or request.outside else ""


def _owner(action: str) -> Request:
    """Return the request when it is the owner's own; refuse any other.

    Raises:
        OperationRefusedError: the request was heard, scheduled or begun by Jarvis itself.
    """
    request = current_request()
    if request is None or not request.owner_asked or request.scheduled:
        because = ""
        if request is not None:
            because = HEARD if request.foreign else SCHEDULED if request.scheduled else ""
        raise OperationRefusedError(owner_only(action, because))
    return request


def _say(left: str) -> str:
    """Return what the owner is to be told of a change, with the copy it is still in, if any."""
    return _SAID["copy"].format(left=left) if left else SAY_SO


def uncertain(reason: str) -> Result:
    """Return the answer for a change that was sent and got no answer. It is never sent again."""
    step = f"{NO_RETRY} Tell the owner you don't know."
    return Result(line(UNCERTAIN, reason, step), ok=False, uncertain=True)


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


class MemoryOps:
    """The tools over one `MemoryStore`, and the lookup the agent makes for each request."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        zone: tzinfo | None = None,
        web: bool = False,
        person: str = "",
    ) -> None:
        """Work on `store`; dates are written in `zone` (the PC's own when none is given).

        `person` is who the memories are of: the web chat's "user" with `web`, else the "owner".
        """
        super().__init__()
        self._store = store
        self._zone = zone
        self._web = web
        self._person = person or ("user" if web else "owner")

    def _line(self, memory: Memory) -> str:
        day = datetime.fromtimestamp(memory.changed, self._zone)
        return f"- [{memory.id}] {day:%Y-%m-%d}: {memory.text}"

    def _lines(self, memories: Sequence[Memory]) -> str:
        return "\n".join(self._line(memory) for memory in memories)

    def _shown(self, memories: Sequence[Memory]) -> tuple[str, Origin]:
        """Return `memories` as the model is to read them, and the origin of that text.

        The owner's own are data lines in a wrapper, Jarvis's own text. With one saved beside
        outside text among them the lines are outside text (`transcript`: outside and private at
        once), which the agent wraps and counts: a page's or a caller's words may be in them.
        """
        if any(memory.outside for memory in memories):
            return self._lines(memories), Origin.TRANSCRIPT
        data = f'<data origin="{WRAPPER}">{inert(self._lines(memories))}</data>'
        return data, Origin.TOOL_STATUS

    # --- recall -----------------------------------------------------------------------------

    def recall(
        self, words: str, *, include_outside: bool = True, until: float = math.inf
    ) -> Recalled:
        """Return what bears on the owner's `words`, as a note to follow them in the request.

        Exclude outside-derived rows before rendering when the caller disables them. A store
        that cannot be read gives nothing and is logged. `until` is as for `MemoryStore.recall`.
        """
        try:
            found = self._store.recall(words, include_outside=include_outside, until=until)
        except StoreError:
            log.warning("long-term memory could not be read for a request", exc_info=True)
            return Recalled()
        if not found:
            return Recalled()
        data, origin = self._shown(found)
        ids = tuple(memory.id for memory in found)
        if origin is Origin.TOOL_STATUS:
            note = _SAID["recalled"].format(person=self._person)
            return Recalled(f"\n\n{note}\n{data}", ids)
        # Nothing wraps this for the agent: the wrapper names the outside origin here.
        data = f'<data origin="{origin.value}">{inert(data)}</data>'
        outside_note = _SAID["recalled_outside"].format(person=self._person)
        return Recalled(f"\n\n{outside_note}\n{data}", ids, outside=True)

    def like(self, words: str) -> list[str]:
        """Return the text of the few memories that share the most words with `words`.

        For the check that no search quotes one (`jarvis_host.web.outgoing`). A store that cannot be
        read gives none and is logged: a search never fails over it.
        """
        try:
            return [memory.text for memory in self._store.search(words)]
        except StoreError:
            log.warning("long-term memory could not be read for a search's check", exc_info=True)
            return []

    # --- the tools --------------------------------------------------------------------------

    def _bind(self, args: dict[str, Any], number: int) -> dict[str, Any]:
        """Bind a call to the text of memory `number` as it is now.

        The other front end may change it in between: bound, the call refuses to run once it is
        another.

        Raises:
            OperationError: there is no such memory, or the store cannot be read.
        """
        try:
            kept = self._store.get(number)
        except StoreError as exc:
            raise OperationError(_SAID["not_read"]) from exc
        if kept is None:
            raise OperationError(_SAID["no_number"].format(id=number))
        return {
            **args,
            BOUND: kept.text,
            HAD: list(kept.topics),
            REVISION: kept.revision,
            STAMP: kept.stamp,
        }

    def _prepare_save(self, args: dict[str, Any]) -> dict[str, Any]:
        _owner("change long-term memory")
        if not has_words(str(args.get("text", ""))):
            raise OperationError(_SAID["no_words"])
        replaces = int(args.get("replaces", 0))
        return self._bind(args, replaces) if replaces else args

    def _prepare_forget(self, args: dict[str, Any]) -> dict[str, Any]:
        _owner("change long-term memory")
        return self._bind(args, int(args["id"]))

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

    def _save(self, args: dict[str, Any]) -> Result:
        request = _owner("change long-term memory")
        text, replaces = str(args.get("text", "")), int(args.get("replaces", 0))
        try:
            saved = self._store.save(
                text,
                # None: a correction keeps the topics it has. A list, even empty, replaces them.
                topics=[str(topic) for topic in args["topics"]] if "topics" in args else None,
                outside=bool(request.outside) or request.foreign,
                replaces=replaces,
                revision=args.get(REVISION) if replaces else None,
                stamp=args.get(STAMP) if replaces else None,
                separate=bool(args.get("separate")),
            )
        except SecretError as exc:
            msg = _SAID["secret"].format(why=exc)
            raise OperationRefusedError(msg) from exc
        except FullError as exc:
            said = _SAID["full_web" if self._web else "full"]
            msg = said.format(most=f"{MAX_ITEMS:,}", person=self._person)
            raise OperationError(msg) from exc
        except LookupError:
            return Result(_SAID["gone"].format(id=replaces, left=self._left()), ok=False)
        except ChangedError:
            return Result(_SAID["changed_kept"].format(id=replaces), ok=False)
        except UnknownError:
            why = "it may or may not have been kept"
            return uncertain(f"{why}{self._left()}" if replaces else why)
        except (StoreError, ValueError) as exc:
            raise OperationError(_SAID["not_kept"].format(why=exc)) from exc
        if saved.status == "similar":
            return self._close(saved.similar)
        request.told.discard(EMPTY)  # the store may hold something now: a search looks again
        kept = saved.memory
        assert kept is not None  # ruff: ignore[assert] - every other status names the memory
        if saved.status == "known":
            # By number only: the kept words are the ones just given, in other case or signs.
            return Result(_SAID["known"].format(id=kept.id, say=SAY_SO))
        done = _SAID["corrected" if saved.status == "replaced" else "kept"]
        left = self._store.drop_copy() if saved.status == "replaced" else ""
        return Result(done.format(id=kept.id, text=kept.text, say=_say(left)))

    def _close(self, close: Sequence[Memory]) -> Result:
        """Return the refusal over kept memories a new fact is close to, with what to do next."""
        step = _SAID["close_step"].format(id=close[0].id)
        shown, origin = self._shown(close)
        if origin is Origin.TOOL_STATUS:
            return Result(f"{_SAID['close'].format(step=step)}\n{shown}", ok=False)
        # Kept words that may be a page's: outside text, with Jarvis's own word after its wrapper.
        return Result(shown, origin, ok=False, note=_SAID["close_above"].format(step=step))

    def _search(self, args: dict[str, Any]) -> Result:
        request = _owner("read long-term memory")
        if EMPTY in request.told:
            # Other words find nothing in a store that holds nothing: the same answer, unread.
            return Result(NOTHING)
        query = " ".join(str(args.get("query", "")).split())
        page = int(args.get("page", 1))
        try:
            count = self._store.count()
            if not count:
                request.told.add(EMPTY)
                return Result(NOTHING)
            found = self._store.search(query, SEARCH_HITS + 1, (page - 1) * SEARCH_HITS)
        except StoreError as exc:
            raise OperationError(_SAID["not_read"]) from exc
        if not found:
            if query:
                return Result(_SAID["no_match"].format(query=repr(query), count=count))
            return Result(_SAID["no_page"].format(page=page, count=count))
        more = len(found) > SEARCH_HITS
        shown = found[:SEARCH_HITS]
        order = _SAID["best"].format(query=repr(query)) if query else _SAID["newest"]
        head = _SAID["head"].format(count=count, order=order)
        note = _SAID["more"].format(page=page + 1) if more else ""
        data, origin = self._shown(shown)
        return Result(f"{head}\n{data}", origin, note=note)

    def _left(self) -> str:
        """Return what follows on a memory that may be gone: the copy it is still in, if any."""
        left = self._store.drop_copy()
        return _SAID["left"].format(left=left) if left else ""

    def _forget(self, args: dict[str, Any]) -> Result:
        _owner("change long-term memory")
        number = int(args["id"])
        try:
            self._store.forget(number, revision=args.get(REVISION), stamp=args.get(STAMP))
        except LookupError:
            return Result(_SAID["gone"].format(id=number, left=self._left()), ok=False)
        except ChangedError:
            return Result(_SAID["changed_forgotten"].format(id=number), ok=False)
        except UnknownError:
            return uncertain(f"memory [{number}] may or may not be forgotten{self._left()}")
        except StoreError as exc:
            raise OperationError(_SAID["not_changed"]) from exc
        left = self._store.drop_copy()
        return Result(_SAID["forgotten"].format(id=number, say=_say(left)))

    def operations(self) -> list[Operation]:
        """Return `memory_save`, `memory_search` and `memory_forget`."""
        return [
            Operation(
                "memory_save",  # SAVE_NAME, written out for the product-rule scan
                "Keep a lasting fact about the owner, their people, things, plans or decisions in "
                "long-term memory: when they ask, and on your own when they tell you one, even in "
                "passing while asking for something else (call it beside the other tools). What "
                "bears on a later request is shown to you with it: never save that again. Not for "
                "passing moods or how you should act (remember); never a password, key or card "
                "number.",
                {
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_TEXT,
                            "description": (
                                "One fact as a full sentence that stands alone "
                                '("The owner\'s sister Ann lives in Leeds.").'
                            ),
                        },
                        "topics": {
                            "type": "array",
                            "maxItems": MAX_TOPICS,
                            "items": {"type": "string", "minLength": 1, "maxLength": MAX_TOPIC},
                            "description": ('Other words the owner might ask by ("family").'),
                        },
                        "replaces": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "The [number] of the memory this corrects.",
                        },
                        "separate": {
                            "type": "boolean",
                            "description": "True to keep it beside a close one.",
                        },
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
                self._save,
                # Serious once outside text is in the conversation: refused then if PC audio
                # played over the request (ADR 0033).
                side_effect=True,
                serious=_serious,
                spoken_summary=self._save_summary,
                prepare=self._prepare_save,
                hashed=frozenset({"text", "topics", BOUND, HAD}),
                audit_text=False,
                contained=True,
            ),
            Operation(
                "memory_search",  # SEARCH_NAME
                "Search long-term memory when the facts shown with the request are not enough, "
                "or the owner asks what you remember. Without a query it lists the newest.",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY},
                        "page": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE},
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                self._search,
                side_effect=False,
                hashed=frozenset({"query"}),
                spoken_summary=lambda args: (
                    f"search long-term memory for {args['query']}"
                    if args.get("query")
                    else "list long-term memory"
                ),
                audit_text=False,
                contained=True,
            ),
            Operation(
                "memory_forget",  # FORGET_NAME
                "Delete one fact from long-term memory for good, by its [number], when the owner "
                "asks. To correct one, use memory_save with replaces.",
                {
                    "type": "object",
                    "properties": {"id": {"type": "integer", "minimum": 1}},
                    "required": ["id"],
                    "additionalProperties": False,
                },
                self._forget,
                side_effect=True,
                serious=_serious,
                spoken_summary=self._forget_summary,
                prepare=self._prepare_forget,
                hashed=frozenset({BOUND, HAD}),
                audit_text=False,
                contained=True,
            ),
        ]
