"""Account-checked CLI research over the host's public web clients."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.client.research import ROUTES, lookup_schema
from jarvis.config import Config, ResearchConfig, ToolsConfig
from jarvis.operations import ArgumentError, OperationError, validate_args
from jarvis.web.page import NoTextError, PageError
from jarvis.web.reddit import reddit_thread
from jarvis_host.app import switched_off, web_ops
from jarvis_host.web.arctic import RedditBusyError, RedditUnavailableError
from jarvis_host.web.found import Found, NotSentError
from jarvis_host.web.ops import ChallengeError
from jarvis_host.web.searxng import SearchUnavailableError
from jarvis_host.webchat.gateway_filter import LookupFilter, listed

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from jarvis.operations import Operation
    from jarvis_host.webchat.gateway import Exchange
    from jarvis_host.webchat.gateway_filter import Asker

_LIMITS: Final[dict[str, int]] = contract.LIMITS["look_up"]
_SAID: Final[dict[str, str]] = contract.TEXTS["look_up"]


@dataclass(frozen=True)
class ResearchGateway:
    """Share only server research settings, never a user's results, memories or profile."""

    research: ResearchConfig = field(default_factory=ResearchConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    denied: frozenset[str] = frozenset()
    filter: LookupFilter = field(default_factory=lambda: LookupFilter.of(ToolsConfig()))
    _slots: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(_LIMITS["at_once"])
    )

    @classmethod
    def of(cls, config: Config) -> ResearchGateway:
        """Research as the owner has set it up, and without the tools the owner switched off."""
        denied = frozenset(switched_off(config))
        return cls(config.research, config.tools, denied, LookupFilter.of(config.tools))

    def enter(self) -> bool:
        """Take one of the places of all look-ups, and return whether there was one."""
        return self._slots.acquire(blocking=False)

    def leave(self) -> None:
        """Give a place back."""
        self._slots.release()

    def serve(self, exchange: Exchange, asker: Asker) -> None:
        """Serve one request after the gateway checks the device, standing and tier."""
        name = ROUTES[exchange.path]
        if name in self.denied:
            _refuse(exchange, HTTPStatus.FORBIDDEN, "disabled")
            return
        if not self.enter():
            _refuse(exchange, HTTPStatus.SERVICE_UNAVAILABLE, "busy")
            return
        try:
            self._lookup(name, exchange, asker)
        finally:
            self.leave()

    def look_up(
        self,
        name: str,
        given: Mapping[str, object],
        leaves: Callable[[Sequence[str]], Sequence[str]] | None,
        stopped: Callable[[], bool],
    ) -> dict[str, object]:
        """Return what a look-up gives that the Rust program let in, or a status and why not.

        The program has judged what it sends. `leaves` asks it where a page may send this on, and
        `stopped` says that nobody waits for it any more.
        """
        if not self.enter():  # what is asked of `serve` counts, too
            return _refusal(HTTPStatus.SERVICE_UNAVAILABLE, "busy")
        try:
            found = Found(leaves=leaves)
            op = self._operation(name, found, stopped)
            try:
                args = validate_args(replace(op, clamped=frozenset()), dict(given))
            except ArgumentError:
                return _refusal(HTTPStatus.BAD_REQUEST, "invalid")
            if self._is_denied_thread(name, args):
                return _refusal(HTTPStatus.FORBIDDEN, "reddit_disabled")
            said, is_done = _run(op, args)
            return {**said, "listed": sorted(listed(found)) if is_done else []}
        finally:
            self.leave()

    def _operation(
        self, name: str, found: Found, stopped: Callable[[], bool] | None = None
    ) -> Operation:
        # Every request has its own result list. The client follows links by full URL or post ID.
        settings = self.research.model_copy(update={"read_ahead": 0, "read_first": 0})
        web = web_ops(Config(research=settings, tools=self.tools), found=found, stopped=stopped)
        web.check_sources = True
        web.knows_given = False  # the client has the conversation, and with it what was given
        return next(item for item in web.operations() if item.name == name)

    def _is_denied_thread(self, name: str, args: Mapping[str, Any]) -> bool:
        is_read = name == "web_read" and "reddit_read" in self.denied
        return is_read and reddit_thread(args["url"]) is not None

    def _lookup(self, name: str, exchange: Exchange, asker: Asker) -> None:
        found = Found()
        op = self._operation(name, found)
        try:
            raw = exchange.read_json(max_bytes=_LIMITS["bytes"])
            # Anything but a plain false is a request of people in a call (ADR 0078).
            callers = raw.pop("callers", False) is not False
            validate_args(replace(op, parameters=lookup_schema(name), clamped=frozenset()), raw)
            args = validate_args(replace(op, clamped=frozenset()), raw)
        except ValueError, TimeoutError, RecursionError, ArgumentError:
            _refuse(exchange, HTTPStatus.BAD_REQUEST, "invalid")
            return
        if self._is_denied_thread(name, args):
            _refuse(exchange, HTTPStatus.FORBIDDEN, "reddit_disabled")
            return
        judge = self.filter.judge(asker, callers=callers)
        if judge is not None:
            found.leaves = judge.links
        if judge is not None and (why := self.filter.refusal(asker, judge, name, args)):
            exchange.answer(HTTPStatus.OK, {"ok": False, "text": why})
            return
        said, is_done = _run(op, args)
        if is_done and judge is not None:
            self.filter.lists(asker, found)
        exchange.answer(HTTPStatus.OK, said)


def _refuse(exchange: Exchange, status: HTTPStatus, why: str) -> None:
    exchange.answer(status, {"error": {"message": _SAID[why]}})


def _refusal(status: HTTPStatus, why: str) -> dict[str, object]:
    return {"status": int(status), "why": _SAID[why]}


def _run(op: Operation, args: dict[str, Any]) -> tuple[dict[str, object], bool]:
    """Return what the computer is told of a look-up, and whether it was done."""
    try:
        result = op.run(args)
    except (OperationError, ValueError) as exc:
        said: dict[str, object] = {"ok": False, "text": _reason(exc)}
        if isinstance(exc.__cause__, ChallengeError):
            said["reason"] = "challenge"
        return said, False
    return {"ok": result.ok, "text": result.text[: _LIMITS["characters"]]}, True


_FAILURE: Final = contract.TEXTS["web_failure"]  # the client decides by these what to try next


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
