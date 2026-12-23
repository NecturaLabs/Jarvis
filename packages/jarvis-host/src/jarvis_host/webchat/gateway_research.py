"""Account-checked CLI research over the host's public web clients."""

from __future__ import annotations

import contextlib
import functools
import threading
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from jarvis import contract
from jarvis.client.research import ROUTES, lookup_schema
from jarvis.config import Config, ResearchConfig, ToolsConfig
from jarvis.operations import ArgumentError, validate_args
from jarvis_host.app import switched_off
from jarvis_host.reader.lookups import is_denied_thread, operation, run
from jarvis_host.reader.pages import Pages
from jarvis_host.web.found import Found
from jarvis_host.webchat.gateway_filter import LookupFilter

if TYPE_CHECKING:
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
    # Whether a page without text is read again in a browser (`jarvis_host.reader`). Not yet: a
    # terminal client never had that.
    browses: bool = False
    _slots: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(_LIMITS["at_once"])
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
            _refuse(exchange, HTTPStatus.FORBIDDEN, "disabled")
            return
        if not self._slots.acquire(blocking=False):
            _refuse(exchange, HTTPStatus.SERVICE_UNAVAILABLE, "busy")
            return
        try:
            with contextlib.closing(Pages()) as pages:  # it starts with a page
                self._lookup(name, exchange, asker, pages)
        finally:
            self._slots.release()

    def _lookup(self, name: str, exchange: Exchange, asker: Asker, pages: Pages) -> None:
        found = Found()
        turn = functools.partial(pages.page, stopped=lambda: False)
        op = operation(self.research, self.tools, name, found, turn=turn)
        try:
            raw = exchange.read_json(max_bytes=_LIMITS["bytes"])
            # Anything but a plain false is a request of people in a call (ADR 0078).
            callers = raw.pop("callers", False) is not False
            validate_args(replace(op, parameters=lookup_schema(name), clamped=frozenset()), raw)
            args = validate_args(replace(op, clamped=frozenset()), raw)
        except ValueError, TimeoutError, RecursionError, ArgumentError:
            _refuse(exchange, HTTPStatus.BAD_REQUEST, "invalid")
            return
        if is_denied_thread(self.denied, name, args):
            _refuse(exchange, HTTPStatus.FORBIDDEN, "reddit_disabled")
            return
        judge = self.filter.judge(asker, callers=callers)
        if judge is not None:
            found.leaves = judge.links
        if judge is not None and (why := self.filter.refusal(asker, judge, name, args)):
            exchange.answer(HTTPStatus.OK, {"ok": False, "text": why})
            return
        said, is_done = run(op, args)
        if is_done and judge is not None:
            self.filter.lists(asker, found)
        exchange.answer(HTTPStatus.OK, said)


def _refuse(exchange: Exchange, status: HTTPStatus, why: str) -> None:
    exchange.answer(status, {"error": {"message": _SAID[why]}})
