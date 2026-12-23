"""Words typed into a browser request while it runs, on their way to its worker and back.

The browser sends them (`/api/steer`); the server keeps them on the request's ticket
(`Steering.add`), the sandbox writes each new one to the worker's input (`Steering.pending`),
and the worker says how many the agent took (`Steering.took`) before its next model call. Words
it never took (the request ended first) are not part of the request: the browser sends them as
the next one. The chat's thinking effort, the composer's other setting, is kept here too
(`chat_effort_reply`).
"""

import threading
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING
from uuid import uuid4

from jarvis import contract
from jarvis.config import EFFORTS
from jarvis_host.webchat.store import chat_id

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.webchat.store import Chats

MAX_STEERS: int = contract.LIMITS["run"]["steers"]  # words added to one request


@dataclass(slots=True)
class Steering:
    """One request's added words: how many went to its worker and how many the agent took."""

    words: list[str] = field(default_factory=list[str])
    ids: list[str] = field(default_factory=list[str])
    sent: int = 0
    taken: int = 0
    closed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, text: str, key: str = "") -> bool:
        """Keep `text` for the worker; False once the request ended or holds `MAX_STEERS`."""
        with self._lock:
            if self.closed or len(self.words) >= MAX_STEERS:
                return False
            self.words.append(text)
            self.ids.append(key or uuid4().hex)
            return True

    def change(
        self, key: str, *, text: str | None = None, transfer: Callable[[str], None] | None = None
    ) -> str | None:
        """Edit or claim a steer before the worker takes delivery.

        A transfer reserves space in the server queue before releasing the inbox
        entry, under the same lock used to mark words sent.
        """
        with self._lock:
            if self.closed or key not in self.ids[self.sent :]:
                return None
            index = self.ids.index(key)
            if text is not None:
                self.words[index] = text
                return text
            if transfer is not None:
                transfer(self.words[index])
            self.ids.pop(index)
            return self.words.pop(index)

    def pending(self) -> list[str]:
        """Return the words not yet sent to the worker, marking them sent."""
        with self._lock:
            fresh = self.words[self.sent :]
            self.sent = len(self.words)
            return fresh

    def took(self, count: object) -> int | None:
        """Note that the agent has taken the first `count` words; None for a count out of bounds.

        A worker can only take words it was sent, in order, so a count never falls or passes
        what was sent.
        """
        with self._lock:
            if type(count) is not int or not self.taken < count <= self.sent:
                return None
            self.taken = count
            return count

    def took_all(self, texts: list[str]) -> int:
        """Note all the words the agent took, as the Rust program tells them, and count them."""
        with self._lock:
            self.words[: self.taken] = texts
            self.ids[: self.taken] = [""] * len(texts)
            self.sent += len(texts) - self.taken
            self.taken = len(texts)
            return self.taken

    def waiting(self) -> list[dict[str, str]]:
        """Preserve identity when unread words fall back to the message queue."""
        with self._lock:
            return [
                {"id": self.ids[i], "text": self.words[i]}
                for i in range(self.taken, len(self.words))
            ]

    def left(self) -> tuple[str, ...]:
        """Return the words the agent never took: they wait first in the chat's queue."""
        with self._lock:
            return tuple(self.words[self.taken :])

    def close(self) -> tuple[str, ...]:
        """End the request's steering and return the words the agent took."""
        with self._lock:
            self.closed = True
            return tuple(self.words[: self.taken])


def steer_reply(
    body: dict[str, object], steer: Callable[[str], bool], max_input: int
) -> tuple[dict[str, object], HTTPStatus]:
    """Answer `/api/steer`; `steered` False: the browser sends the words as the next request."""
    words = body.get("message")
    if not isinstance(words, str) or not words.strip() or len(words) > max_input:
        words = contract.TEXTS["message"]["words"].format(most=f"{max_input:,}")
        return {"error": words}, HTTPStatus.BAD_REQUEST
    return {"steered": steer(words.strip())}, HTTPStatus.OK


def chat_effort_reply(history: Chats, body: dict[str, object]) -> tuple[dict[str, str], HTTPStatus]:
    """Answer `/api/chats/effort`: keep the effort a saved chat's next requests start at."""
    effort = body.get("effort")
    try:
        key = chat_id(body.get("chat"))
    except ValueError, TypeError:
        key = ""
    if not key or not isinstance(effort, str) or effort not in EFFORTS:
        return {"error": contract.TEXTS["chats"]["effort"]}, HTTPStatus.BAD_REQUEST
    if not history.set_effort(key, effort):
        return {"error": contract.TEXTS["chats"]["missing"]}, HTTPStatus.NOT_FOUND
    return {}, HTTPStatus.OK
