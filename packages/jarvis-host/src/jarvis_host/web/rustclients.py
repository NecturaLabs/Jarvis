"""The web tools' clients with the Rust program at the network (ADR 0072).

Each is the Python client whose requests the program makes. It keeps the Python client's own code
for what is done with an answer, and for the whole call when the program has none. A refusal is an
answer: an address the program's guard refused is not tried again here. What limits a call (its
time, its redirects, the archive's pauses) goes on where the program stopped.
"""

from __future__ import annotations

import base64
import itertools
import threading
import time
import weakref
from typing import TYPE_CHECKING, Any, override

from jarvis import contract, logfiles, wording
from jarvis.operations import OperationError, OperationRefusedError, Result
from jarvis.web.guard import public_client
from jarvis.web.page import (
    MAX_BYTES,
    MAX_PICTURE_BYTES,
    MAX_REDIRECTS,
    READ_LIMIT_S,
    PageError,
    PageReader,
    fetched,
)
from jarvis_host.web.arctic import (
    BUSY_UNSAID_S,
    REQUEST_GAP_S,
    SHORT_BUSY_S,
    ArcticShift,
    Comment,
    Post,
    RedditBusyError,
    RedditUnavailableError,
)
from jarvis_host.web.ops import Clients
from jarvis_host.web.outgoing import after_outside
from jarvis_host.web.searxng import Hit, ImageHit, Searched, SearchUnavailableError, Searxng

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from jarvis.config import Config
    from jarvis.web.page import Body
    from jarvis_host.toolprogram import ToolProgram

_LIMITS = contract.WEB["limits"]
_SAID = contract.WEB["said"]
# How long to wait for the program: longer than it takes itself, so it says what went wrong.
_MARGIN_S = 5.0
# How long a program that crashed may have had a call that Python then makes again from its start,
# with all of its own time. After longer the call has failed.
AGAIN_S = 5.0
READ_COMMENTS = 1000  # all of a thread's: how many are shown is decided here
_SEARCH_S = _LIMITS["search_connect_s"] + _LIMITS["search_s"] + _LIMITS["answer_s"] + _MARGIN_S
_SERVICE_S = (
    2 * (_LIMITS["name_s"] + 2 * _LIMITS["connect_s"] + 2 * _LIMITS["answer_s"]) + _MARGIN_S
)
_SESSIONS = itertools.count(1)


def _raise_refused(said: dict[str, Any]) -> None:
    """Pass on that the program did not send a query or a place: Python would not either.

    Raises:
        OperationRefusedError: it may not leave this PC.
    """
    if said.get("refused"):
        raise OperationRefusedError(said["text"])


class RustTools:
    """One conversation's calls to the program: its cookies and what it read are kept apart."""

    def __init__(self, program: ToolProgram, stopped: Callable[[], bool] | None = None) -> None:
        """Call `program` under a new session, forgotten when this object is gone.

        A call ends with an `OperationStoppedError` once `stopped` says that nobody wants it.
        """
        super().__init__()
        self._program = program
        self._stopped = stopped
        self._session = str(next(_SESSIONS))
        weakref.finalize(self, program.forget, self._session).atexit = False

    @property
    def program(self) -> ToolProgram:
        """The program itself."""
        return self._program

    @property
    def stopped(self) -> Callable[[], bool] | None:
        """What says that nobody wants a call any more."""
        return self._stopped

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

    def ask(
        self,
        name: str,
        args: dict[str, Any],
        *,
        within: float,
        setting: dict[str, Any] | None = None,
        redirect: Callable[[str], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Return the program's result, or what `ToolProgram.call` returns without one.

        A `TimeoutError` says it did not answer in time (`ToolProgram.call`): that is a failure, not
        a call to make again here.
        """
        return self._program.call(
            name,
            args,
            session=self._session,
            within=within,
            setting=setting,
            redirect=redirect,
            stopped=self._stopped,
            only_reads=self._stopped is not None,
        )

    def ask_service(
        self,
        name: str,
        args: dict[str, Any],
        *,
        within: float,
        setting: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Return what `ask` does, for a call that Python can only make again from its start.

        Raises:
            TimeoutError: as `ask`, and when the program crashed after more than `AGAIN_S`.
        """
        started = time.monotonic()
        said = self.ask(name, args, within=within, setting=setting)
        if said == {} and time.monotonic() - started > AGAIN_S:
            raise TimeoutError
        return said

    def answer(
        self, name: str, args: dict[str, Any], config: Config, now: datetime
    ) -> Result | None:
        """Return what `time_now` or `weather` answers at `now`, None when the program has none.

        `now` is on this PC's clock.

        Raises:
            OperationError: the tool failed or the place may not leave this PC; the words are
                Jarvis's own.
        """
        weather, ahead = config.weather, now.utcoffset()
        setting = {
            "now": round(now.timestamp() * 1_000_000),
            "ahead": 0 if ahead is None else round(ahead.total_seconds()),
            "twelve_hour": config.clock.twelve_hour,
            "home": {"place": weather.place, "point": weather.coordinates or None},
            "temperature_unit": weather.temperature_unit,
            "wind_unit": weather.wind_unit,
            "outside": after_outside(),  # what a place may carry then is checked there too
        }
        try:
            said = self.ask_service(name, args, within=_SERVICE_S, setting=setting)
        except TimeoutError as exc:
            msg = f"{_SAID['weather']['down']}. {wording.NO_RETRY}"
            raise OperationError(msg) from exc
        if not said:
            return None
        _raise_refused(said)
        if not said["ok"]:
            raise OperationError(said["text"])
        return Result(said["text"], spoken=said["spoken"] or "", note=said["note"] or "")


class RustSearch(Searxng):
    """SearXNG, asked by the program."""

    def __init__(self, base_url: str, tools: RustTools) -> None:
        """Search at `base_url` through `tools`."""
        super().__init__(base_url)
        self._tools = tools

    def _found(self, name: str, query: str, limit: int, site: str = "") -> dict[str, Any] | None:
        args = {"service": self._base, "query": query, "site": site, "limit": limit}
        try:
            said = self._tools.ask_service(name, args, within=_SEARCH_S)
        except TimeoutError as exc:
            raise SearchUnavailableError(_SAID["search"]["down"]) from exc
        if not said:
            return None
        _raise_refused(said)
        found: dict[str, Any] = said["found"] if said["ok"] else said
        if (engines := found["engines"]) is not None:
            self.note_engines(engines["answered"], engines["silent"])
        if not said["ok"]:
            raise SearchUnavailableError(said["text"], outside=said["origin"] == "web")
        return found

    @override
    def find(self, query: str, *, limit: int, site: str = "") -> Searched:
        """Return what `Searxng.find` does."""
        found = self._found("find_pages", query, limit, site)
        if found is None:
            return super().find(query, limit=limit, site=site)
        return Searched([Hit(**hit) for hit in found["hits"]], found["answers"])

    @override
    def images(self, query: str, *, limit: int) -> list[ImageHit]:
        """Return what `Searxng.images` does."""
        found = self._found("find_pictures", query, limit)
        if found is None:
            return super().images(query, limit=limit)
        return [ImageHit(**hit) for hit in found["pictures"]]


class RustArchive(ArcticShift):
    """The Reddit archive, asked by the program.

    Both sides hold when the archive may be asked again: this one tells the program with each call,
    and learns it from each answer, so neither asks sooner when the other has asked.
    """

    def __init__(
        self,
        tools: RustTools,
        factory: Callable[[], Any],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
        gap: float = REQUEST_GAP_S,
    ) -> None:
        """Ask through `tools`, and through a client of `factory` when it has no answer."""
        super().__init__(factory=factory, clock=clock, sleep=sleep, gap=gap)
        self._tools = tools

    def _archived(self, name: str, path: str, args: dict[str, Any]) -> list[dict[str, Any]] | None:
        seconds, why = self._alone_for(path)
        args |= {"left_alone": {"seconds": seconds, "why": why}, "pause": self._pause()}
        try:
            said = self._tools.ask_service(name, args, within=_SERVICE_S)
        except TimeoutError as exc:
            down = _SAID["reddit"]["down"]
            self._leave(path, BUSY_UNSAID_S, down)
            self._hold_back(SHORT_BUSY_S)
            raise RedditUnavailableError(down) from exc
        if said is None:
            return None
        # One that crashed may just have been told to wait, for at most as long as is waited here.
        self._hold_back(said["pause"] if said else SHORT_BUSY_S)
        if not said:
            return None
        if said["ok"]:
            found: list[dict[str, Any]] = said["found"]
            return found
        self._leave(path, said["left"], said["why"])
        if said["busy"] is not None:
            raise RedditBusyError(said["busy"])
        raise RedditUnavailableError(said["text"])

    @override
    def _read_posts(self, ids: list[str]) -> list[Post]:
        found = self._archived("reddit_posts", "/posts/ids", {"ids": ids})
        if found is None:
            return super()._read_posts(ids)
        return [Post(**post) for post in found]

    @override
    def _read_comments(self, post_id: str) -> list[Comment]:
        args = {"id": post_id, "limit": READ_COMMENTS}
        found = self._archived("reddit_comments", "/comments/tree", args)
        if found is None:
            return super()._read_comments(post_id)
        return [Comment(**comment) for comment in found]


class RustPages(PageReader):
    """The page reader, with the program fetching the bytes."""

    def __init__(
        self,
        tools: RustTools,
        factory: Callable[[], Any],
        *,
        max_bytes: int = MAX_BYTES,
        max_picture_bytes: int = MAX_PICTURE_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Fetch through `tools`, and through a client of `factory` when it has no answer."""
        super().__init__(
            factory=factory, max_bytes=max_bytes, max_picture_bytes=max_picture_bytes, clock=clock
        )
        self._tools = tools

    @override
    def forget(self) -> None:
        super().forget()
        self._tools.forget()

    @override
    def _fetched(
        self, url: str, *, picture: bool, limit: int, refuse: Callable[[str], bool] | None
    ) -> Body:
        deadline = self._clock() + READ_LIMIT_S
        reached = [url]  # and each address a redirect led to
        refusal: list[Exception] = []

        def go(address: str) -> bool:
            try:
                self._admit(address, refuse)
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - raised below, on the caller's thread
                refusal.append(exc)
                return False
            reached.append(address)
            return True

        args = {"url": url, "picture": picture, "limit": limit}
        try:
            said = self._tools.ask("fetch", args, within=READ_LIMIT_S + _MARGIN_S, redirect=go)
        except TimeoutError as exc:
            raise PageError(_SAID["page"]["slow"]) from exc
        if refusal:
            raise refusal[0]
        if not said or said.get("no_shared_tls"):
            # From where the program stopped: an address it was sent on from is not asked again.
            left = MAX_REDIRECTS + 1 - (len(reached) - 1)
            return self._follow(
                reached[-1],
                picture=picture,
                limit=limit,
                refuse=refuse,
                deadline=deadline,
                hops=left,
            )
        if not said["ok"]:
            raise PageError(said["text"], status=said["status"], url=said["url"])
        data = base64.b64decode(said["data"])
        return fetched(said["url"], data, said["kind"], said["content_type"])


def chosen_clients(
    config: Config, python: Clients, stopped: Callable[[], bool] | None = None
) -> Clients:
    """Return the web tools' clients: Python's, or the program's when the settings choose it.

    The program's stop once `stopped` says so. Python's end by their own limits.
    """
    if config.tools.web != "rust":
        return python
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(config.tools))
    tools = RustTools(program, stopped)
    return Clients(
        search=RustSearch(config.research.searxng_url, tools),
        weather=python.weather,
        reddit=RustArchive(tools, public_client),
        pages=RustPages(RustTools(program, stopped), public_client),  # a session that `forget` ends
        tools=tools,
    )
