"""Whether each service behind Jarvis Web works now, for the Diagnostics page.

Testers read this too, so a service is only a fixed id and one word: never an address, a model's
name, a version, a timing or what an error said.
"""

import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal

from jarvis_host.web.searxng import Searxng

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.webchat.chat import ChatService

type State = Literal["available", "degraded", "unavailable"]
CHECK_EVERY_S: Final = 15.0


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
                    up = Searxng(self.search_url).answers()
                    asked["search"] = "available" if up else "unavailable"
                if chat.speech:
                    asked["hearing"] = chat.speech.hearing()
                self._asked, self._asked_at = asked, self.clock()
            return dict(self._asked)
