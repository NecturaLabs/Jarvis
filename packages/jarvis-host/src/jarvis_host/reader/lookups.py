"""The four look-ups of the terminal client, over the web tools' clients (ADR 0070, 0087).

`jarvis-reader` runs them for the Rust program, and the Python server while it answers by itself.
"""

from __future__ import annotations

import functools
import threading
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.config import Config, ResearchConfig, ToolsConfig
from jarvis.operations import ArgumentError, OperationError, validate_args
from jarvis.web.page import NoTextError, PageError, page_of
from jarvis.web.reddit import reddit_thread
from jarvis_host.reader.sites import Sites
from jarvis_host.web.arctic import RedditBusyError, RedditUnavailableError
from jarvis_host.web.found import ChallengeError, Found, NotSentError
from jarvis_host.web.online import web_ops
from jarvis_host.web.searxng import SearchUnavailableError
from jarvis_host.webchat.web_state import snapshot_web_state
from jarvis_host.webchat.webfilter import known

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from jarvis.operations import Operation
    from jarvis.web.page import Body, Page
    from jarvis_host.reader.browsing import Browsing
    from jarvis_host.reader.pages import Pages

_LIMITS: Final[dict[str, int]] = contract.LIMITS["look_up"]
_SAID: Final[dict[str, str]] = contract.TEXTS["look_up"]
_FAILURE: Final = contract.TEXTS["web_failure"]  # the client decides by these what to try next


def operation(  # ruff: ignore[too-many-parameters] - the settings, the look-up, and what does its parts
    research: ResearchConfig,
    tools: ToolsConfig,
    name: str,
    found: Found,
    *,
    stopped: Callable[[], bool] | None = None,
    turn: Callable[[Body], Page] = page_of,
    browse: Callable[[str], Page] | None = None,
) -> Operation:
    """Return one look-up. Each has its own results: a client follows links by their address.

    `turn` and `stopped` are as in `web_ops`. `browse` reads a page that has no text without it.
    """
    settings = research.model_copy(update={"read_ahead": 0, "read_first": 0})
    web = web_ops(Config(research=settings, tools=tools), found=found, stopped=stopped, turn=turn)
    web.check_sources = True
    web.knows_given = False  # the client has the conversation, and with it what was given
    web.browse = browse
    return next(item for item in web.operations() if item.name == name)


def is_denied_thread(denied: Collection[str], name: str, args: Mapping[str, Any]) -> bool:
    """Whether an address leads to a Reddit thread although those are switched off."""
    is_read = name == "web_read" and "reddit_read" in denied
    return is_read and reddit_thread(args["url"]) is not None


@dataclass(frozen=True)
class LookUps:
    """What the reader looks up for the Rust program, which has let each in and judged it."""

    pages: Pages
    research: ResearchConfig = field(default_factory=ResearchConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    denied: frozenset[str] = frozenset()
    browsing: Browsing | None = None
    _places: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(_LIMITS["at_once"])
    )

    def look_up(
        self,
        name: str,
        given: Mapping[str, object],
        leaves: Callable[[Sequence[str]], Sequence[str]] | None,
        stopped: Callable[[], bool],
    ) -> dict[str, object]:
        """Return what a look-up gives, or a status and why not.

        `leaves` asks the program where a page may send this on, and `stopped` says that nobody
        waits for it any more.
        """
        if not self._places.acquire(blocking=False):  # one that was left may still be ending
            return _refusal(HTTPStatus.SERVICE_UNAVAILABLE, "busy")
        try:
            sites = None if leaves is None else Sites(leaves)
            found = Found(leaves=None if sites is None else sites.why_not)
            op = operation(
                self.research,
                self.tools,
                name,
                found,
                stopped=stopped,
                turn=functools.partial(self.pages.page, stopped=stopped),
                browse=None if self.browsing is None else self.browsing.reads(sites, stopped),
            )
            try:
                args = validate_args(replace(op, clamped=frozenset()), dict(given))
            except ArgumentError:
                return _refusal(HTTPStatus.BAD_REQUEST, "invalid")
            if is_denied_thread(self.denied, name, args):
                return _refusal(HTTPStatus.FORBIDDEN, "reddit_disabled")
            if name == "web_read":
                self.pages.start()  # it gets ready while the page is fetched
            said, is_done = run(op, args)
            return {**said, "listed": sorted(listed(found)) if is_done else []}
        finally:
            self._places.release()


def listed(found: Found) -> frozenset[str]:
    """Return the addresses and posts that searches listed, which may be opened unasked."""
    return known(snapshot_web_state(found))


def _refusal(status: HTTPStatus, why: str) -> dict[str, object]:
    return {"status": int(status), "why": _SAID[why]}


def run(op: Operation, args: dict[str, Any]) -> tuple[dict[str, object], bool]:
    """Return what the computer is told of a look-up, and whether it was done."""
    try:
        result = op.run(args)
    except (OperationError, ValueError) as exc:
        said: dict[str, object] = {"ok": False, "text": _reason(exc)}
        if isinstance(exc.__cause__, ChallengeError):
            said["reason"] = "challenge"
        return said, False
    return {"ok": result.ok, "text": result.text[: _LIMITS["characters"]]}, True


def _reason(exc: Exception) -> str:
    """Only fixed explanations cross accounts. Never send upstream or network diagnostics."""
    cause = exc.__cause__
    if isinstance(cause, NotSentError):
        return str(cause)  # the filters' own words
    if isinstance(cause, RedditBusyError):
        return f"Reddit archive is busy. Try again in {cause.seconds} seconds."
    if isinstance(cause, RedditUnavailableError):
        return _FAILURE["reddit"]
    if str(exc) == "the Reddit archive does not have that thread yet":
        return _FAILURE["reddit_thread"]
    if isinstance(cause, SearchUnavailableError):
        return _FAILURE["search"]
    return _page_reason(cause)


def _page_reason(cause: BaseException | None) -> str:
    if isinstance(cause, ChallengeError):
        return "A browser challenge replaced this page. It was not read. Use another source."
    if isinstance(cause, NoTextError):
        return _FAILURE["no_text"]
    if isinstance(cause, PageError):
        if cause.status == HTTPStatus.FORBIDDEN:
            return _FAILURE["refused"]
        if cause.status:
            return f"The page returned HTTP {cause.status}."
        return "The page could not be opened. Check that it is a public web address."
    return _FAILURE["lookup"]
