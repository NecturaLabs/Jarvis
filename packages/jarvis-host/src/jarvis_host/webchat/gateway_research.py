"""Account-checked CLI research over the host's public web clients."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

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
from jarvis_host.webchat.gateway_filter import LookupFilter

if TYPE_CHECKING:
    from jarvis_host.webchat.gateway import Exchange
    from jarvis_host.webchat.gateway_filter import Asker

_MAX_BODY: Final = 16_384


@dataclass(frozen=True)
class ResearchGateway:
    """Share only server research settings, never a user's results, memories or profile."""

    research: ResearchConfig = field(default_factory=ResearchConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    denied: frozenset[str] = frozenset()
    filter: LookupFilter = field(default_factory=lambda: LookupFilter.of(ToolsConfig()))
    _slots: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(8)
    )

    @classmethod
    def of(cls, config: Config) -> ResearchGateway:
        """Research as the owner has set it up, and without the tools the owner switched off."""
        denied = frozenset(switched_off(config))
        return cls(config.research, config.tools, denied, LookupFilter.of(config.tools))

    def serve(self, exchange: Exchange, asker: Asker) -> None:
        """Serve one request after the gateway checks the device, standing and tier."""
        name = ROUTES[exchange.path]
        if name in self.denied:
            exchange.answer(
                HTTPStatus.FORBIDDEN, {"error": {"message": "Web tool disabled by host."}}
            )
            return
        if not self._slots.acquire(blocking=False):
            exchange.answer(
                HTTPStatus.SERVICE_UNAVAILABLE, {"error": {"message": "Web tools busy."}}
            )
            return
        try:
            self._lookup(name, exchange, asker)
        finally:
            self._slots.release()

    def _lookup(self, name: str, exchange: Exchange, asker: Asker) -> None:
        # Every request has its own result list. The client follows links by full URL or post ID.
        settings = self.research.model_copy(update={"read_ahead": 0, "read_first": 0})
        found = Found()
        web = web_ops(Config(research=settings, tools=self.tools), found=found)
        web.check_sources = True
        web.knows_given = False  # the client has the conversation, and with it what was given
        op = next(item for item in web.operations() if item.name == name)
        try:
            raw = exchange.read_json(max_bytes=_MAX_BODY)
            # Anything but a plain false is a request of people in a call (ADR 0078).
            callers = raw.pop("callers", False) is not False
            validate_args(replace(op, parameters=lookup_schema(name), clamped=frozenset()), raw)
            args = validate_args(replace(op, clamped=frozenset()), raw)
        except ValueError, TimeoutError, RecursionError, ArgumentError:
            exchange.answer(HTTPStatus.BAD_REQUEST, {"error": {"message": "Invalid web request."}})
            return
        if name == "web_read" and "reddit_read" in self.denied and reddit_thread(args["url"]):
            exchange.answer(
                HTTPStatus.FORBIDDEN, {"error": {"message": "Reddit read disabled by host."}}
            )
            return
        judge = self.filter.judge(asker, callers=callers)
        if judge is not None:
            found.leaves = judge.links
        if judge is not None and (why := self.filter.refusal(asker, judge, name, args)):
            exchange.answer(HTTPStatus.OK, {"ok": False, "text": why})
            return
        try:
            result = op.run(args)
        except (OperationError, ValueError) as exc:
            exchange.answer(
                HTTPStatus.OK,
                {
                    "ok": False,
                    "text": _reason(exc),
                    **(
                        {"reason": "challenge"} if isinstance(exc.__cause__, ChallengeError) else {}
                    ),
                },
            )
            return
        self.filter.lists(asker, found)
        exchange.answer(HTTPStatus.OK, {"ok": result.ok, "text": result.text[:32_000]})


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
