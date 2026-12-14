"""Account-checked CLI research over the host's public web clients."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

from jarvis.client.research import ROUTES
from jarvis.config import Config, ResearchConfig
from jarvis.operations import ArgumentError, OperationError, validate_args
from jarvis_host.app import web_ops

if TYPE_CHECKING:
    from jarvis_host.webchat.gateway import Exchange

_MAX_BODY: Final = 16_384
_ALLOWED: Final = {"web_search": {"query", "count"}, "web_read": {"url", "find"}}


@dataclass(frozen=True)
class ResearchGateway:
    """Share only server research settings, never a user's results, memories or profile."""

    research: ResearchConfig = field(default_factory=ResearchConfig)
    denied: frozenset[str] = frozenset()
    _slots: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(8)
    )

    def serve(self, exchange: Exchange) -> None:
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
            self._lookup(name, exchange)
        finally:
            self._slots.release()

    def _lookup(self, name: str, exchange: Exchange) -> None:
        # Every request has its own result list. The client follows links by full URL.
        settings = self.research.model_copy(update={"read_ahead": 0, "read_first": 0})
        web = web_ops(Config(research=settings))
        op = next(item for item in web.operations() if item.name == name)
        try:
            raw = exchange.read_json(max_bytes=_MAX_BODY)
            _check_fields(name, raw)
            args = validate_args(replace(op, clamped=frozenset()), raw)
        except ValueError, TimeoutError, RecursionError, ArgumentError:
            exchange.answer(HTTPStatus.BAD_REQUEST, {"error": {"message": "Invalid web request."}})
            return
        try:
            result = op.run(args)
        except OperationError:
            exchange.answer(
                HTTPStatus.OK,
                {
                    "ok": False,
                    "text": "Could not complete the web lookup. Check the query or public URL.",
                },
            )
            return
        exchange.answer(HTTPStatus.OK, {"ok": result.ok, "text": result.text[:32_000]})


def _check_fields(name: str, raw: dict[str, Any]) -> None:
    """Reject implicit page reads or request-local result numbers.

    Raises:
        ValueError: the client asked for a field outside its web contract.
    """
    if raw.keys() - _ALLOWED[name] or (name == "web_read" and "url" not in raw):
        raise ValueError
