"""How the web tools ask `jarvis-tools`, and the links of a conversation on both sides (ADR 0072).

The program holds the links while it runs. Each answer brings the whole record of them back into
`Found`, which the browser's tools and the chat's own record go on using, so nothing is lost when
the program ends.
"""

from __future__ import annotations

import contextlib
import itertools
import queue
import re
import threading
import weakref
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract, logfiles

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis_host.toolprogram import ToolProgram
    from jarvis_host.web.found import Found

_LIMITS: Final = contract.WEB["limits"]
# How long to wait for `time_now` and `weather`: longer than the program takes itself, so that it
# says what went wrong. A place is looked up, and then its weather.
SERVICE_S: Final[float] = (
    2 * (_LIMITS["name_s"] + 2 * _LIMITS["connect_s"] + 2 * _LIMITS["answer_s"]) + 5.0
)
# For a program that hangs: each step of a call has a limit of its own there, and what it waits for
# here does not count.
WITHIN_S: Final = 90.0
SEARCHES: Final = "jarvis-web-search"  # a search's thread, which goes on for what it reads ahead
_HALF = re.compile(r"[\ud800-\udfff]")  # half a character, which no line can hold
_SESSIONS = itertools.count(1)


class Talk:
    """One conversation's calls: what the program keeps for it (cookies, the home) is kept apart."""

    def __init__(self, program: ToolProgram, stopped: Callable[[], bool] | None = None) -> None:
        """Call `program` under a new session, forgotten when this object is gone.

        A call ends with an `OperationStoppedError` once `stopped` says that nobody wants it.
        """
        super().__init__()
        self._program = program
        self._stopped = stopped
        self._session = str(next(_SESSIONS))
        weakref.finalize(self, program.forget, self._session).atexit = False

    def ask(
        self, name: str, args: dict[str, Any], setting: dict[str, Any], *, within: float
    ) -> dict[str, Any] | None:
        """Return what `ToolProgram.call` does, for a call that asks nothing back."""
        return self._program.call(
            name,
            args,
            session=self._session,
            within=within,
            setting=setting,
            stopped=self._stopped,
            only_reads=self._stopped is not None,
        )

    def answered(  # ruff: ignore[too-many-parameters] - one call's fields
        self,
        name: str,
        args: dict[str, Any],
        setting: dict[str, Any],
        back: Callable[[dict[str, Any]], dict[str, Any] | None],
        stopped: Callable[[], bool] | None,
        *,
        within: float,
    ) -> dict[str, Any] | None:
        """Return what `ToolProgram.call` does. `back` answers on threads of its own."""
        return self._program.call(
            name,
            args,
            session=self._session,
            within=within,
            setting=setting,
            back=back,
            beside=lambda work: threading.Thread(
                target=logfiles.carrying(work), name="jarvis-look-up", daemon=True
            ).start(),
            stopped=stopped,
            only_reads=stopped is not None,
        )

    def forget(self) -> None:
        """Begin a new conversation."""
        self._program.forget(self._session)


class Links:
    """One conversation's links as the program has them, shared by every mode like its `Found`."""

    def __init__(self, found: Found, program: ToolProgram) -> None:
        """Keep `found` as `program` does."""
        super().__init__()
        self._found = found
        self._talk = Talk(program)
        self._state = threading.RLock()
        self._conversation = 0
        self._seen = 0  # the newest change of the record that is here
        self._challenges: frozenset[str] = frozenset()  # those the program knows
        found.given.new = {}

    @classmethod
    def of(cls, found: Found, program: ToolProgram) -> Links:
        """Return the links of `found`, made at the first call."""
        if not isinstance(found.links, cls):
            found.links = cls(found, program)
        return found.links

    def renew(self) -> None:
        """Have the program ask for the record again: it is another one now."""
        with self._state:
            self._conversation += 1
            self._seen = 0

    @contextlib.contextmanager
    def forgetting(self) -> Generator[None]:
        """Empty the links here, with no answer of the conversation before coming in between."""
        with self._state:
            self.renew()
            self._talk.forget()
            yield

    def record(self) -> dict[str, Any]:
        """Return the record for a program that does not have it."""
        with self._state:
            self._seen = 0
        return whole(self._found.record())

    def ask(
        self,
        name: str,
        args: dict[str, Any],
        web: dict[str, Any],
        back: Callable[[dict[str, Any]], dict[str, Any] | None],
        stopped: Callable[[], bool] | None,
    ) -> dict[str, Any] | None:
        """Return the program's first answer to a call, as `ToolProgram.call` returns one.

        What it still reads ahead then goes on, and changes the links once more.

        It raises what `ToolProgram.call` raises.
        """
        first: queue.SimpleQueue[dict[str, Any] | Exception | None] = queue.SimpleQueue()
        with self._state:
            conversation, links = self._conversation, self._news()

        def asked(said: dict[str, Any]) -> dict[str, Any] | None:
            if said["about"] == "answered":
                self._take(conversation, said["said"])
                first.put(said["said"])
                return None
            return {"ask": said["ask"], "said": back(said)}

        def run() -> None:
            try:
                said = self._talk.answered(
                    name, args, {"links": links, "web": web}, asked, stopped, within=WITHIN_S
                )
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - raised below
                self._unsaid(conversation, links)
                first.put(exc)
            else:
                self._take(conversation, said)
                if not said:
                    self._unsaid(conversation, links)
                first.put(said)

        if name == "web_search":  # the only one that may go on after its answer
            threading.Thread(target=logfiles.carrying(run), name=SEARCHES, daemon=True).start()
        else:
            run()
        said = first.get()
        if isinstance(said, Exception):
            raise said
        return said

    def _news(self) -> dict[str, Any]:
        """Return what was learned here since the last call; the state is held."""
        found = self._found
        with found.lock:
            challenges = [one for one in found.challenges if one not in self._challenges]
            self._challenges = frozenset(found.challenges)
        return {
            "conversation": str(self._conversation),
            "seen": self._seen,
            "given": found.given.news(),
            "web": found.given.web,
            "challenges": challenges,
        }

    def _unsaid(self, conversation: int, links: dict[str, Any]) -> None:
        """Have the next call say again what this one may not have got to say."""
        with self._state:
            if conversation == self._conversation:
                self._found.given.unsaid(links["given"])
                self._challenges -= frozenset(links["challenges"])

    def _take(self, conversation: int, said: dict[str, Any] | None) -> None:
        """Take over the links of an answer, unless a newer answer came or they are of the past."""
        links = (said or {}).pop("links", None)
        if links is None:
            return
        with self._state, self._found.lock:
            if conversation == self._conversation and links["revision"] > self._seen:
                # The browser may have met more meanwhile.
                unsaid = [one for one in self._found.challenges if one not in self._challenges]
                self._found.load(links["record"])
                self._seen = links["revision"]
                self._challenges = frozenset(self._found.challenges)
                self._found.challenge(*unsaid)


def whole(value: Any) -> Any:  # ruff: ignore[any-type] - any JSON
    """Return a value with no half of a character in its words: no line can hold one."""
    match value:
        case str():
            return _HALF.sub("\ufffd", value)
        case dict():
            return {name: whole(one) for name, one in value.items()}
        case list() | tuple():
            return [whole(one) for one in value]
        case _:
            return value
