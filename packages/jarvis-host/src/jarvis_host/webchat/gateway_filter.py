"""Judges a signed-in computer's look-ups before they leave, for all but the owner (ADR 0079).

A look-up comes without the user's words, and whoever sends it may leave out what it is for. The
model call before it had them, so they are kept for a few minutes: in memory only, for that one
computer, and in no log.
"""

from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

from jarvis.jsonutil import objs
from jarvis.model import ModelCancelledError, ModelError
from jarvis_host import toolprogram
from jarvis_host.webchat import filterswitch
from jarvis_host.webchat.chaterrors import ChatBusyError, ChatDrainingError, ChatStoppedError
from jarvis_host.webchat.web_state import snapshot_web_state
from jarvis_host.webchat.webfilter import Judge, known, leaving

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Mapping, Sequence

    from jarvis.config import ToolsConfig
    from jarvis_host.web.found import Found
    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.webfilter import Asks

KEPT_S: Final = 300.0
MOST_LETTERS: Final = 4000  # as much as the question has room for
MOST_LISTED: Final = 200


def request_words(messages: object) -> str:
    """Return what the user said in the request that a model call is part of.

    That is all since the last finished answer. The beginning and the end of long words are kept.
    """
    said: list[str] = []
    for message in reversed(objs(messages)):
        role = message.get("role")
        if role == "user":
            said.append(_text(message.get("content")))
        elif role == "assistant" and said and not message.get("tool_calls"):
            break
    words = "\n".join(text for text in reversed(said) if text)
    half = MOST_LETTERS // 2
    return words if len(words) <= MOST_LETTERS else f"{words[:half]}\n{words[-half:]}"


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    parts = (part.get("text") for part in objs(content))
    return "\n".join(text for text in parts if isinstance(text, str))


@dataclass(slots=True)
class _Kept:
    until: float
    words: str = ""
    listed: tuple[str, ...] = ()  # the addresses and posts that allowed searches gave


@dataclass(slots=True)
class Recent:
    """What each computer's user said last, and what its searches listed. Forgotten in minutes."""

    clock: Callable[[], float] = time.monotonic
    _kept: dict[str, _Kept] = field(default_factory=dict[str, _Kept], repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _timer: threading.Timer | None = None

    def __len__(self) -> int:
        """Return of how many computers something is still in memory."""
        return len(self._kept)

    def said(self, computer: str, words: str) -> None:
        """Keep the words of the request that this computer's newest model call is part of."""
        with self._lock:
            self._fresh(computer).words = words

    def lists(self, computer: str, addresses: Iterable[str]) -> None:
        """Keep what an allowed search listed: to open it is not judged again."""
        with self._lock:
            kept = self._fresh(computer)
            kept.listed = tuple(dict.fromkeys((*kept.listed, *addresses)))[-MOST_LISTED:]

    def of(self, computer: str) -> tuple[str, frozenset[str]]:
        """Return the words and what was listed, both empty when nothing is kept."""
        with self._lock:
            self._forget()
            kept = self._kept.get(computer)
            return (kept.words, frozenset(kept.listed)) if kept else ("", frozenset())

    def _fresh(self, computer: str) -> _Kept:
        self._forget()
        kept = self._kept.setdefault(computer, _Kept(0))
        kept.until = self.clock() + KEPT_S
        if self._timer is None:
            self._wake_later()
        return kept

    def _forget(self) -> None:
        now = self.clock()
        for computer in [name for name, kept in self._kept.items() if kept.until <= now]:
            del self._kept[computer]

    def _wake_later(self) -> None:
        """Have the words go also when nobody asks any more."""
        self._timer = threading.Timer(KEPT_S / 5, self._tidy)
        self._timer.name = "jarvis-gateway-words"
        self._timer.daemon = True
        self._timer.start()

    def _tidy(self) -> None:
        with self._lock:
            self._forget()
            self._timer = None
            if self._kept:
                self._wake_later()


@dataclass(frozen=True, slots=True)
class Asker:
    """Who asks for a look-up: the computer, whether its account is the owner's, and how to wait."""

    computer: str
    account: str
    owner: bool
    chat: ChatService
    gone: Callable[[], bool]

    @contextlib.contextmanager
    def turn(self) -> Generator[None]:
        """Hold a turn of the model in the one line for all.

        Raises:
            ModelCancelledError: the computer left while it waited.
            ModelError: there is no room in the line.
        """
        line_key = f"{self.account}:filter:{uuid4().hex}"  # look-ups come side by side
        try:
            with self.chat.claim(
                line_key, uuid4().hex, threading.Event(), lambda _place: self.gone()
            ):
                yield
        except ChatStoppedError as exc:
            raise ModelCancelledError from exc
        except (ChatBusyError, ChatDrainingError) as exc:
            msg = "no turn"
            raise ModelError(msg) from exc


@dataclass(frozen=True, slots=True)
class LookupFilter:
    """The filters in front of every look-up of the gateway."""

    program: Asks
    recent: Recent = field(default_factory=Recent)
    off: Callable[[], Sequence[str]] = filterswitch.off

    @classmethod
    def of(cls, tools: ToolsConfig) -> LookupFilter:
        """Judge with the program that the owner's settings name."""
        return cls(toolprogram.shared(toolprogram.chosen(tools)))

    def judge(self, asker: Asker, *, callers: bool) -> Judge | None:
        """Return what judges one look-up, none for the owner. `callers`: people in a call ask."""
        if asker.owner and not callers:
            return None
        words, _ = self.recent.of(asker.computer)
        chat = asker.chat
        return Judge(self.program, chat.model, asker.turn, lambda: words, self.off, asker.gone)

    def refusal(self, asker: Asker, judge: Judge, name: str, args: Mapping[str, Any]) -> str:
        """Return why a look-up may not leave, or ""."""
        about = leaving(name, args, self.recent.of(asker.computer)[1])
        refused = judge.several([about])[0] if about is not None else None
        return refused.text if refused is not None else ""

    def lists(self, asker: Asker, found: Found) -> None:
        """Remember what an allowed search listed."""
        if addresses := listed(found):
            self.recent.lists(asker.computer, addresses)


def listed(found: Found) -> frozenset[str]:
    """Return the addresses and posts that searches listed."""
    return known(snapshot_web_state(found))
