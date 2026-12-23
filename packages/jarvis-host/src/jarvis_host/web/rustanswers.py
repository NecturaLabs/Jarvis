"""The web tools answered whole by the Rust program (`[tools] web_answers`, ADR 0072).

The program searches, reads, chooses what of a page is given and words the answer, and it holds the
links of the conversation while it runs. Each answer brings the whole record of them back into
`Found`, which the browser's tools and the chat's own record go on using, so nothing is lost when
the program ends. It asks back for what only this side has: a page's words, the browser, the
filters, the memories and pictures. A call it has no answer for is done here (`WebOps`), on the same
links.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import queue
import re
import threading
import time
from typing import TYPE_CHECKING, Any, Final, override

from jarvis import contract, logfiles
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis.pictures import MAX_SIDE, SHOWN_SIDE, Picture, PictureError, prepare
from jarvis.policy import Origin
from jarvis.web.guard import public_client
from jarvis.web.page import NoTextError, Page, PageError, PageReader, fetched
from jarvis_host.web.arctic import RedditBusyError, RedditUnavailableError
from jarvis_host.web.found import ChallengeError, Found, NotSentError
from jarvis_host.web.ops import Clients, WebOps
from jarvis_host.web.outgoing import after_outside, own_words
from jarvis_host.web.rustclients import AGAIN_S, RustTools
from jarvis_host.web.searxng import SearchUnavailableError, Searxng
from jarvis_host.web.seeing import MANY_PICTURES_SIDE

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis.config import Config
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

log = logging.getLogger(__name__)

_SAID: Final = contract.WEB["said"]
# For a program that hangs: each step of a call has a limit of its own there, and what it waits for
# here does not count.
WITHIN_S: Final = 90.0
# Characters of a page's text to one line: each may be six bytes there, and a line has an end.
PART: Final = 250_000
SEARCHES: Final = "jarvis-web-search"  # a search's thread, which goes on for what it reads ahead
_HALF = re.compile(r"[\ud800-\udfff]")  # half a character, which no line can hold
# The calls that may name an address, for which the user's words are read for those they gave.
_ADDRESSED: Final = frozenset({"web_read", "see_pictures", "web_address"})
_DOWN: Final = {
    "web_read": _SAID["answers"]["unread"].format(why=_SAID["page"]["slow"]),
    "reddit_read": _SAID["reddit"]["down"],
    "web_address": _SAID["page"]["unread"],
}


class Links:
    """One conversation's links as the program has them, shared by every mode like its `Found`."""

    def __init__(self, found: Found, program: ToolProgram) -> None:
        """Keep `found` as `program` does."""
        super().__init__()
        self._found = found
        self._tools = RustTools(program)
        self._state = threading.Condition()
        self._under_way = 0  # calls the program has
        self._done_here = 0  # and calls that are done here
        self._conversation = 0
        self._seen = 0  # the newest change of the record that is here
        self._challenges: frozenset[str] = frozenset()  # those the program knows
        found.given.new = {}

    @classmethod
    def of(cls, found: Found, program: ToolProgram) -> Links:
        """Return the links of `found`, made at the first call."""
        if not isinstance(found.links, cls):
            found.links = cls(found, program)
        return found.links

    def renew(self) -> None:
        """Have the program ask for the record again: it is another one now."""
        with self._state:
            self._conversation += 1
            self._seen = 0

    @contextlib.contextmanager
    def forgetting(self) -> Generator[None]:
        """Empty the links here, with no answer of the conversation before coming in between."""
        with self._state:
            self.renew()
            self._tools.forget()
            yield

    @contextlib.contextmanager
    def here(self) -> Generator[None]:
        """Do a call on the links here, while no call of the program changes them.

        Several may do so at once. What the program still says of the time before is not taken.
        """
        with self._state:
            _ = self._state.wait_for(lambda: self._under_way == 0)
            self._done_here += 1
            self.renew()
        try:
            yield
        finally:
            with self._state:
                self._done_here -= 1

    def record(self) -> dict[str, Any]:
        """Return the record for a program that does not have it."""
        with self._state:
            self._seen = 0
        return _whole(self._found.record())

    def ask(
        self,
        name: str,
        args: dict[str, Any],
        web: dict[str, Any],
        back: Callable[[dict[str, Any]], dict[str, Any] | None],
        stopped: Callable[[], bool] | None,
    ) -> dict[str, Any] | None:
        """Return the program's first answer to a call, as `ToolProgram.call` returns one.

        What it still reads ahead then goes on, and changes the links once more. While a call is
        done here, the program is not asked: that one changes the links.

        It raises what `ToolProgram.call` raises.
        """
        first: queue.SimpleQueue[dict[str, Any] | Exception | None] = queue.SimpleQueue()
        with self._state:
            if self._done_here:
                return None
            self._under_way += 1
            conversation, links = self._conversation, self._news()

        def asked(said: dict[str, Any]) -> dict[str, Any] | None:
            if said["about"] == "answered":
                self._take(conversation, said["said"])
                first.put(said["said"])
                return None
            return {"ask": said["ask"], "said": back(said)}

        def run() -> None:
            try:
                said = self._tools.answered(
                    name, args, {"links": links, "web": web}, asked, stopped, within=WITHIN_S
                )
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - raised below
                self._unsaid(conversation, links)
                first.put(exc)
            else:
                self._take(conversation, said)
                if not said:
                    self._unsaid(conversation, links)
                first.put(said)

        try:
            if name == "web_search":  # the only one that may go on after its answer
                threading.Thread(target=logfiles.carrying(run), name=SEARCHES, daemon=True).start()
            else:
                run()
            said = first.get()
        finally:
            with self._state:
                self._under_way -= 1
                self._state.notify_all()
        if isinstance(said, Exception):
            raise said
        return said

    def _news(self) -> dict[str, Any]:
        """Return what was learned here since the last call; the state is held."""
        found = self._found
        with found.lock:
            challenges = [one for one in found.challenges if one not in self._challenges]
            self._challenges = frozenset(found.challenges)
        return {
            "conversation": str(self._conversation),
            "seen": self._seen,
            "given": found.given.news(),
            "web": found.given.web,
            "challenges": challenges,
        }

    def _unsaid(self, conversation: int, links: dict[str, Any]) -> None:
        """Have the next call say again what this one may not have got to say."""
        with self._state:
            if conversation == self._conversation:
                self._found.given.unsaid(links["given"])
                self._challenges -= frozenset(links["challenges"])

    def _take(self, conversation: int, said: dict[str, Any] | None) -> None:
        """Take over the links of an answer, unless a newer answer came or they are of the past."""
        links = (said or {}).pop("links", None)
        if links is None:
            return
        with self._state, self._found.lock:
            if conversation == self._conversation and links["revision"] > self._seen:
                # The browser may have met more meanwhile.
                unsaid = [one for one in self._found.challenges if one not in self._challenges]
                self._found.load(links["record"])
                self._seen = links["revision"]
                self._challenges = frozenset(self._found.challenges)
                self._found.challenge(*unsaid)


class RustWebOps(WebOps):
    """`WebOps` whose web, Reddit and picture tools the program answers."""

    def __init__(self, config: Config, clients: Clients, **more: Any) -> None:  # ruff: ignore[any-type] - `WebOps`' own
        """Use the program of `clients`; the rest is as for `WebOps`.

        Raises:
            ValueError: these clients have no program.
        """
        super().__init__(config, clients, **more)
        if clients.tools is None:
            msg = "the Rust program does not answer for these clients"
            raise ValueError(msg)
        self._links = Links.of(self._found, clients.tools.program)
        self._stopped = clients.tools.stopped
        # What is left of long texts that the program reads in parts, by number.
        self._rest: dict[int, str] = {}
        self._rest_number = 0
        self._rest_lock = threading.Lock()
        # Does what the program has no answer for, on the same links.
        more["found"] = self._found
        self._python = WebOps(config, clients, **more)

    @override
    def reset(self) -> None:
        with self._links.forgetting():
            super().reset()

    @override
    def admit(self, url: str) -> str:
        said = self._said("web_address", {"admit": url})
        if said is not None:
            text: str = said["text"]
            return text
        with self._links.here():
            return self._here_too().admit(url)

    @override
    def web_search(self, args: dict[str, Any]) -> Result:
        return self._answer("web_search", args)

    @override
    def web_read(self, args: dict[str, Any]) -> Result:
        return self._answer("web_read", args)

    @override
    def reddit_search(self, args: dict[str, Any]) -> Result:
        return self._answer("reddit_search", args)

    @override
    def reddit_read(self, args: dict[str, Any]) -> Result:
        return self._answer("reddit_read", args)

    @override
    def image_search(self, args: dict[str, Any]) -> Result:
        return self._answer("image_search", args)

    @override
    def see_pictures(self, args: dict[str, Any]) -> Result:
        return self._answer("see_pictures", args)

    @override
    def show_image(self, args: dict[str, Any]) -> Result:
        if self._shown is None:
            raise OperationError(_SAID["answers"]["only_chat"])
        return self._answer("show_image", args)

    def _answer(self, name: str, args: dict[str, Any]) -> Result:
        """Return the program's answer to a call, or do it here when it has none."""
        seen: dict[int, Picture] = {}
        said = self._said(name, args, seen)
        if said is None:
            with self._links.here():
                result: Result = getattr(self._here_too(), name)(args)
            return result
        return Result(
            said["text"],
            Origin.WEB if said["origin"] == "web" else Origin.TOOL_STATUS,
            note=said["note"],
            picture=said.get("picture", ""),
            caption=said.get("caption", ""),
            looks=tuple(seen[number] for number in sorted(seen)),
        )

    def _here_too(self) -> WebOps:
        """Return what does a call here, set up as this is by now."""
        for name in ("browse", "browser_offered", "check_sources", "knows_given"):
            setattr(self._python, name, getattr(self, name))
        return self._python

    def _said(
        self, name: str, args: dict[str, Any], seen: dict[int, Picture] | None = None
    ) -> dict[str, Any] | None:
        """Return what the program says of a call that went well, None when this side must do it.

        Raises:
            OperationError: the call failed or was refused, for the reason the program gives.
        """
        if hears := self.knows_given and name in _ADDRESSED:
            self._found.given.keep(own_words())
        began, said = time.monotonic(), None
        try:
            said = self._links.ask(
                name,
                args,
                self._setting(),
                lambda asked: self.answer_program(asked, seen),
                self._stopped,
            )
        except TimeoutError as exc:
            raise OperationError(_DOWN.get(name, _SAID["search"]["down"])) from exc
        finally:
            if hears and not said:  # the program may not have read them
                self.addresses.listen()
        if not said:
            # One that had the call and ended: done again only when it had not had it for long.
            if said is not None and time.monotonic() - began > AGAIN_S:
                raise OperationError(_DOWN.get(name, _SAID["search"]["down"]))
            return None
        for engines in said["engines"]:
            Searxng.note_engines(engines["answered"], engines["silent"])
        if not said["ok"]:
            failed = _failure(said)
            raise failed from _cause(said["cause"], said["text"])
        return said

    def _setting(self) -> dict[str, Any]:
        """Return what the owner set, what this channel offers, and what is known of the request."""
        research, request, owner = self._research, current_request(), self._owner()
        now = self._here()
        ahead = now.utcoffset()
        return _whole(
            {
                "now": round(now.timestamp() * 1_000_000),
                "ahead": 0 if ahead is None else round(ahead.total_seconds()),
                "twelve_hour": self._clock_config.twelve_hour,
                "uptime": self._uptime(),
                "service": research.searxng_url,
                "results": research.results,
                "page_chars": research.page_chars,
                "read_ahead": research.read_ahead,
                "read_first": research.read_first,
                "comments": research.reddit_comments,
                "checks_sources": self.check_sources,
                "knows_given": self.knows_given,
                "offers_browser": self.browser_offered,
                "browses": self.browse is not None,
                "asks": self._found.leaves is not None,
                "outside": after_outside(),
                "words": request.words if request is not None else "",
                "hears": bool(own_words()),
                "mine": [owner.name, owner.birthday, owner.about],
            }
        )

    # --- what the program asks ----------------------------------------------------------------

    def answer_program(
        self, said: dict[str, Any], seen: dict[int, Picture] | None
    ) -> dict[str, Any]:
        """Return what the program asked for."""
        answers: dict[str, Callable[[], dict[str, Any]]] = {
            "links": lambda: {"record": self._links.record()},
            "page": lambda: self._page_for(lambda: self._read_here(said)),
            "browse": lambda: self._page_for(lambda: self._browse_here(said["url"])),
            "more": lambda: self._rest_of(said["of"]),
            "reaches": lambda: self._reached(said["addresses"]),
            "memories": lambda: {"kept": _whole(self._memories(said["query"]))},
            "see": lambda: self._see_here(said, seen if seen is not None else {}),
            "show": lambda: self._show_here(said),
        }
        if (answer := answers.get(said["about"])) is None:
            log.error("the tool program asked for something unknown (%s)", said["about"])
            return {}
        return answer()

    def _reached(self, addresses: list[str]) -> dict[str, Any]:
        leaves = self._found.leaves
        return {"why": _whole(list(leaves(addresses))) if leaves is not None else []}

    def _read_here(self, said: dict[str, Any]) -> Page:
        if said["data"] is None:
            reader = PageReader(factory=public_client)
            reader.turn = self._pages.turn
            url: str = said["url"]
            return reader.read(url, refuse=self._found.followed(url, self._page_refused))
        body = fetched(
            said["url"], base64.b64decode(said["data"]), said["kind"], said["content_type"]
        )
        return self._pages.turn(body)

    def _browse_here(self, url: str) -> Page:
        if self.browse is None:
            raise PageError(_SAID["page"]["unread"])
        try:
            return self.browse(url)
        except PageError as exc:
            log.info("the browser could not read a page either (%s)", exc.status or "no text")
            raise

    def _page_for(self, read: Callable[[], Page]) -> dict[str, Any]:
        try:
            page = read()
        except PageError as exc:
            kinds = (
                (ChallengeError, "challenge"),
                (NoTextError, "no_text"),
                (NotSentError, "not_sent"),
            )
            kind = next((name for kind, name in kinds if isinstance(exc, kind)), "")
            unread = {"words": str(exc), "status": exc.status, "url": exc.url, "kind": kind}
            return {"unread": _whole(unread)}
        text: str = _whole(page.text)
        told = {
            "url": page.url,
            "title": page.title,
            "text": text[:PART],
            "image": page.image,
            "images": list(page.images),
        }
        return {"page": _whole(told), "more": self._keep_rest(text[PART:])}

    def _keep_rest(self, rest: str) -> int | None:
        """Keep the rest of a page's text for the next question. The number it is asked by."""
        if not rest:
            return None
        with self._rest_lock:
            self._rest_number += 1
            self._rest[self._rest_number] = rest
            return self._rest_number

    def _rest_of(self, number: int) -> dict[str, Any]:
        with self._rest_lock:
            rest = self._rest.pop(number, "")
        return {"text": rest[:PART], "more": self._keep_rest(rest[PART:])}

    def _bytes_of(self, said: dict[str, Any]) -> bytes:
        if said["data"] is not None:
            return base64.b64decode(said["data"])
        reader = PageReader(factory=public_client)
        url: str = said["url"]
        return reader.picture(url, refuse=self._found.followed(url, self._refused))

    def _see_here(self, said: dict[str, Any], seen: dict[int, Picture]) -> dict[str, Any]:
        side = MAX_SIDE if said["at_full_size"] else MANY_PICTURES_SIDE
        try:
            picture = prepare(self._bytes_of(said), said["name"], max_side=side, drop_metadata=True)
        except (PageError, PictureError) as exc:
            return {"why": _whole(str(exc))}
        seen[said["number"]] = picture
        return {"size": [picture.width, picture.height]}

    def _show_here(self, said: dict[str, Any]) -> dict[str, Any]:
        try:
            picture = prepare(self._bytes_of(said), said["title"], max_side=SHOWN_SIDE)
        except PageError as exc:
            return {"unfetched": _whole(str(exc))}
        except PictureError as exc:
            return {"unfit": _whole(str(exc))}
        if self._shown is None:
            return {}
        try:
            path = self._shown.keep(picture)
        except OSError as exc:
            return {"unkept": exc.strerror or type(exc).__name__}
        shown = {"path": str(path), "width": picture.width, "height": picture.height}
        return {"shown": shown}


def _whole(value: Any) -> Any:  # ruff: ignore[any-type] - any JSON
    """Return a value with no half of a character in its words: no line can hold one."""
    match value:
        case str():
            return _HALF.sub("\ufffd", value)
        case dict():
            return {name: _whole(one) for name, one in value.items()}
        case list() | tuple():
            return [_whole(one) for one in value]
        case _:
            return value


def _failure(said: dict[str, Any]) -> OperationError:
    text, more = said["text"], {}
    if said["refused"] is not None:
        if said["refused"]:
            more["category"] = said["refused"]
        return OperationRefusedError(text, **more)
    if said["origin"] == "web":
        more["origin"] = Origin.WEB
    return OperationError(text, note=said["note"], **more)


_CAUSES: Final[dict[str, type[Exception]]] = {
    "not_sent": NotSentError,
    "challenge": ChallengeError,
    "no_text": NoTextError,
    "search": SearchUnavailableError,
    "reddit": RedditUnavailableError,
}


def _cause(cause: str | dict[str, int], text: str) -> Exception | None:
    """Return the error a failure came from, by which the gateway words its answer."""
    if isinstance(cause, str):
        made = _CAUSES.get(cause)
        return made(text) if made is not None else None
    if "page" in cause:
        return PageError(text, status=cause["page"])
    return RedditBusyError(cause["busy"])


def chosen_ops(tools: ToolsConfig) -> type[WebOps]:
    """Return what answers for the web tools: Python, or the program when the settings choose it."""
    return RustWebOps if tools.web == tools.web_answers == "rust" else WebOps
