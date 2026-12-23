"""Whether each service behind Jarvis Web works now, for the Diagnostics page.

Testers read this too, so a service is only a fixed id and one word: never an address, a model's
name, a version, a timing or what an error said.
"""

import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, Literal

import httpx

from jarvis import __version__
from jarvis_host.webchat.pagefiles import UI_BUILD

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.webchat.chat import ChatService

type State = Literal["available", "degraded", "unavailable"]
CHECK_EVERY_S: Final = 15.0
SEARCH_WITHIN_S: Final = 1.0


def public_status(chat: ChatService, *, closed: bool = False) -> dict[str, object]:
    """Report, to anyone, whether Jarvis can answer now: no names, paths or profiles.

    `closed` says that only the owner is served for now (`maintenance`).
    """
    status = chat.model_status()
    line = chat.line("")
    return {
        "online": True,
        "maintenance": closed,
        "model": {"reachable": status.reachable, "state": status.state},
        "line": {key: line[key] for key in ("slots", "running", "waiting")},
        "speech": chat.speech is not None,
        "version": __version__,
        "ui_build": UI_BUILD,
    }


def _searches(url: str) -> bool:
    """Whether SearXNG is up now, searching nothing."""
    try:
        with httpx.Client(timeout=SEARCH_WITHIN_S, trust_env=False) as http:
            return http.get(f"{url.rstrip('/')}/healthz").status_code == HTTPStatus.OK
    except httpx.HTTPError:
        return False


@dataclass(slots=True)
class ServiceMonitor:
    """Asks the services that run apart from this one at most every `CHECK_EVERY_S` seconds."""

    search_url: str = ""  # "" when web search is switched off: it is then not listed
    clock: Callable[[], float] = time.monotonic
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _asked: dict[str, State] = field(default_factory=dict)
    _asked_at: float = float("-inf")

    def report(self, chat: ChatService) -> list[dict[str, str]]:
        """Return each service this site has with its state, in the order the page lists them."""
        model = chat.model_status()
        states: dict[str, State] = {"web": "available", "model": "unavailable"}
        if model.reachable and model.state not in {"failed", "unloaded"}:
            # Everyone shares the model: a line for it means slower replies, as does its loading.
            slow = model.state == "loading" or chat.line("")["waiting"]
            states["model"] = "degraded" if slow else "available"
        states |= self._elsewhere(chat)
        if speech := chat.speech:
            states["voice"] = "available" if speech.can_speak() else "unavailable"
            states["wake"] = "available" if speech.wake_available() else "unavailable"
        return [{"id": name, "state": state} for name, state in states.items()]

    def _elsewhere(self, chat: ChatService) -> dict[str, State]:
        with self._lock:
            if self.clock() - self._asked_at >= CHECK_EVERY_S:
                asked: dict[str, State] = {}
                if self.search_url:
                    up = _searches(self.search_url)
                    asked["search"] = "available" if up else "unavailable"
                if chat.speech:
                    asked["hearing"] = chat.speech.hearing()
                self._asked, self._asked_at = asked, self.clock()
            return dict(self._asked)
