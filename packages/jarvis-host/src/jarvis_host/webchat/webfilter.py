"""Asks before anything leaves for the web whether one of the owner's filters refuses it (ADR 0079).

`jarvis-tools` holds the filters, writes the question and reads the answer; the model that is loaded
anyway judges. Here is which tool sends what, and the one judge that each road to the web asks
from this server, before the request leaves. Without a clear yes nothing does.

What was asked is in no log and no list: a refusal is all that happens.
"""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import threading
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, Protocol

from jarvis import contract
from jarvis.jsonutil import obj, objs
from jarvis.logfiles import carrying
from jarvis.model import ModelCancelledError, ModelError
from jarvis.operations import Result
from jarvis_host.web.found import one_site

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from contextlib import AbstractContextManager

    from jarvis.model import StrataModel
    from jarvis.operations import Registry

log = logging.getLogger(__name__)

PROGRAM_S: Final = 10.0  # for the program, which asks nobody
CHECK_S: Final = 20.0  # for the model, once it is this request's turn
MOST_SITES: Final = 20  # new sites judged for one request: nobody's command holds the model
# What the model is asked about addresses on these sites and commands that contact them, each look
# counted: a refusal among eight pictures takes more than one.
MOST_QUESTIONS: Final = 60
TEXTS: Final = contract.TEXTS["filter"]
NO_WEB: Final[str] = TEXTS["no_web"]


class Asks(Protocol):
    """The part of `ToolProgram` that is used here."""

    def call(
        self, name: str, args: dict[str, Any], *, session: str, within: float
    ) -> dict[str, Any] | None:
        """Return the result of one call, or nothing."""
        ...


@dataclass(frozen=True, slots=True)
class Leaving:
    """Something about to leave: what it does in a few words, and what is sent."""

    about_to: str
    sends: str
    met: bool = False  # on the way: no call named it, so only so many are asked about


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why something does not leave: what the tool answers instead, and the reason in one word."""

    text: str
    reason: str
    judged: bool = False  # by the model; else nobody could judge it


UNCHECKED: Final = Refusal(TEXTS["unchecked"], "incomplete")
TOO_LONG: Final = Refusal(TEXTS["too_long"], "blocked")
TOO_MANY: Final = Refusal(TEXTS["too_many"], "blocked")
STOPPED: Final = Refusal("Stopped.", "cancelled")


@dataclass(frozen=True, slots=True)
class Road:
    """A tool that reaches the web. What it is given leaves, but for the arguments in `stays`."""

    about_to: str
    stays: frozenset[str] = frozenset()


def _road(about_to: str, *stays: str) -> Road:
    return Road(about_to, frozenset(stays))


# `result` names what an allowed search listed. The tools ask themselves where a `link` goes, a
# redirect leads and a picture lies that only a page listed, once they know it (`Found.leaves`).
ROADS: Final[Mapping[str, Road]] = {
    "web_search": _road("search the web", "count", "read", "depth"),
    "image_search": _road("search the web for pictures", "count"),
    "reddit_search": _road("search Reddit", "count", "depth"),
    "web_read": _road("open a web page", "result", "find"),
    "reddit_read": _road("read a Reddit post", "result"),
    "see_pictures": _road("look at a picture on the web", "image_ids", "result"),
    "show_image": _road("show a picture from the web", "image_id"),
    "browser_open": _road("open a web page", "part", "link"),
    "workspace_download": _road("download a file", "result", "path"),
    "watch_video": _road("watch a video", "start", "end", "frames"),
}
LISTED: Final = frozenset({"url", "post_id"})  # the arguments that may name what was listed
# Tools that reach no site somebody could name: they work in the profile, or ask a fixed service
# for the time, the weather or music. A preview reaches only the site it shows.
STAY: Final = frozenset({
    "about_jarvis", "artifact_create", "artifact_delete", "artifact_list", "artifact_update",
    "browser_act", "browser_preview", "browser_screenshot", "create_document", "edit_document",
    "keep_instruction", "memory_forget", "memory_save", "memory_search", "read_skill",
    "redact_docx", "redact_pdf", "redact_xlsx", "remember", "search_transcripts",
    "set_owner_details", "set_persona", "site_manage", "spotify_change_volume", "spotify_library",
    "spotify_like", "spotify_next", "spotify_now_playing", "spotify_pause", "spotify_play",
    "spotify_playlists", "spotify_previous", "spotify_queue", "spotify_repeat", "spotify_resume",
    "spotify_seek", "spotify_set_volume", "spotify_shuffle", "think_harder", "time_now", "weather",
})  # fmt: skip


def without_web(registry: Registry) -> Registry:
    """Return `registry` with every road to the web shut.

    The Python worker works for anybody but the owner only while the engine cannot, and nothing
    judges there what it is about to send.
    """

    def shut(_args: dict[str, Any]) -> Result:
        return Result(NO_WEB, ok=False, category="blocked")

    found = (op for name in ROADS if (op := registry.get(name)) is not None)
    return registry.with_replaced(replace(op, run=shut) for op in found)


def known(web_state: str | None) -> frozenset[str]:
    """Return the addresses and posts that allowed searches listed, by the chat's link record."""
    with contextlib.suppress(ValueError, TypeError):
        state = obj(json.loads(web_state or "{}"))
        return frozenset(
            str(value) for name in ("results", "posts") for _, value in state.get(name) or ()
        )
    return frozenset()


def leaving(name: str, args: Mapping[str, object], listed: frozenset[str]) -> Leaving | None:
    """Return what a call of `name` would send, or None when that is nothing new.

    A tool nobody told of here is judged with all it was given.
    """
    if name in STAY:
        return None
    road = ROADS.get(name)
    if road is None:
        return Leaving(f"use the tool {name}", json.dumps(dict(args), ensure_ascii=False))
    sent = {k: v for k, v in args.items() if k not in road.stays and v}
    if all(k in LISTED and isinstance(v, str) and v in listed for k, v in sent.items()):
        return None
    return Leaving(road.about_to, " ".join(str(value) for value in sent.values()))


@dataclass(slots=True)
class Judge:
    """Judges what one asker is about to send. `turn` is held for each question to the model."""

    program: Asks
    model: StrataModel
    turn: Callable[[], AbstractContextManager[object]]
    user: Callable[[], str]  # the user's own newest words
    off: Callable[[], Sequence[str]] = lambda: ()  # the filters switched off
    cancelled: Callable[[], bool] = lambda: False
    _sites: set[str] = field(default_factory=set[str])  # judged so far, by links and commands
    looks: int = 0  # the model was asked for about them
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def links(self, addresses: Sequence[str]) -> list[str]:
        """Return for each address that no call named why it may not be reached, or ""."""
        if not self._reaches([one_site(address) or address for address in addresses]):
            return [TOO_MANY.text] * len(addresses)
        about = [Leaving("open a web page", address, met=True) for address in addresses]
        return [why.text if why is not None else "" for why in self.several(about)]

    def contact(self, host: str, command: str) -> Refusal | None:
        """Return why `command` may not reach `host`. What it sends there is not known."""
        if not self._reaches([host.removeprefix("www.")]):
            return TOO_MANY
        about = Leaving(f"run a command that contacts {host}", command, met=True)
        return self.several([about])[0]

    def _reaches(self, sites: Sequence[str]) -> bool:
        """Whether the request may still reach these sites. They then count."""
        with self._lock:
            known = self._sites | set(sites)
            if len(known) > MOST_SITES:
                return False
            self._sites = known
            return True

    def _looks(self) -> bool:
        """Whether the model may be asked once more about such a site. It then counts."""
        with self._lock:
            if self.looks >= MOST_QUESTIONS:
                return False
            self.looks += 1
            return True

    def several(self, asked: Sequence[Leaving]) -> list[Refusal | None]:
        """Return what `refusal` does. Whatever goes wrong is no yes, and is not raised."""
        try:
            return self.refusal(asked) if asked else []
        except Exception:  # nothing leaves
            log.exception("What a web request would send could not be checked.")
            return [UNCHECKED] * len(asked)

    def refusal(self, asked: Sequence[Leaving]) -> list[Refusal | None]:
        """Return for each why it may not leave, or None when it may.

        All go into one question. If that refuses, each is asked about alone. What is refused alone
        is looked at a second time, with a sentence on what the user is doing before the verdict:
        one word with two meanings must not decide.
        """
        together = self._judged(asked)
        if together is None or together is STOPPED:
            return [together] * len(asked)
        if len(asked) == 1:
            return [self._again(asked[0], together)]
        return [self._again(one, self._judged([one])) for one in asked]

    def _again(self, one: Leaving, first: Refusal | None) -> Refusal | None:
        """Return what holds after a second look at what the first refused."""
        if first is None or not first.judged:
            return first
        second = self._judged([one], again=True)
        # Without a second verdict the first one holds.
        return second if second is None or second is STOPPED else first

    def _judged(self, asked: Sequence[Leaving], *, again: bool = False) -> Refusal | None:
        off = list(self.off())
        requests = [{"about_to": one.about_to, "sends": one.sends} for one in asked]
        beside = {"again": True} if again else {}
        question = self._told(
            "filter_question", requests=requests, user=self.user(), off=off, **beside
        )
        if question.get("too_long") is True:
            return TOO_LONG
        messages, tool = objs(question.get("messages")), obj(question.get("tool"))
        name, most = obj(tool.get("function")).get("name"), question.get("max_tokens")
        if not messages or not isinstance(name, str) or type(most) is not int:
            return UNCHECKED
        if any(one.met for one in asked) and not self._looks():
            return TOO_MANY
        exact = self.model.config.model_copy(update={"temperature": 0.0})
        try:
            with self.turn():
                message = self.model.with_mode_settings(exact).chat(
                    messages,
                    [tool],
                    require_tool=name,
                    max_tokens=most,
                    timeout_s=CHECK_S,
                    cancelled=self.cancelled,
                )
        except ModelCancelledError:
            return STOPPED
        except ModelError:
            return UNCHECKED
        return self._read(message, off)

    def _read(self, message: dict[str, Any], off: list[str]) -> Refusal | None:
        """Return what the model's answer comes to."""
        verdict = self._told("filter_verdict", message=message, off=off)
        if verdict.get("allowed") is True:
            return None
        says = verdict.get("says")
        refused = verdict.get("allowed") is False and isinstance(says, str)
        return Refusal(str(says), "blocked", judged=True) if refused else UNCHECKED

    def _told(self, name: str, **args: object) -> dict[str, Any]:
        try:
            return obj(self.program.call(name, args, session="", within=PROGRAM_S))
        except TimeoutError, OSError:
            return {}


@dataclass(slots=True)
class Checks:
    """Judges beside the reader's thread. What waits meanwhile goes into the next question."""

    judge: Judge
    wake: Callable[[], None]
    done: queue.SimpleQueue[tuple[str, Refusal | None]] = field(default_factory=queue.SimpleQueue)
    _waiting: list[tuple[str, Leaving]] = field(default_factory=list[tuple[str, Leaving]])
    _busy: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def ask(self, key: str, about: Leaving) -> None:
        """Have it judged. The answer comes in `done` under `key`."""
        with self._lock:
            self._waiting.append((key, about))
            if self._busy:
                return
            self._busy = True
        threading.Thread(target=carrying(self._work), name="jarvis-web-filter", daemon=True).start()

    def _work(self) -> None:
        while True:
            with self._lock:
                asked, self._waiting = self._waiting, []
                if not asked:
                    self._busy = False
                    return
            answers = self.judge.several([about for _, about in asked])
            for (key, _), answer in zip(asked, answers, strict=True):
                self.done.put((key, answer))
            self.wake()
