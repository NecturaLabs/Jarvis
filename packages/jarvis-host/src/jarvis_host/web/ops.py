"""What Jarvis looks up: the time, the weather, web search, web pages and Reddit.

None of these changes anything; every one sends only what it is asked about (a place, a search)
to the service named in docs/adr/0007. Text written by someone else (search results, pages,
Reddit) keeps the `web` origin, so it reaches the model as data. Weather and time answers carry
no `web` origin: they are built from numbers, codes, checked identifiers and the place the model
asked about.

The Rust program answers each of them whole (ADR 0072). It searches, reads, chooses what of a page
is given and words the answer. It asks back for what only this side has: a page's words, the
browser, the filters, the memories and pictures, and a site whose encryption it does not speak.
Without the program nothing is looked up.

Any public web address may be read, and any Reddit post by its id (ADR 0053); which hosts and
ports a fetch reaches is checked where it is fetched. When the conversation is forgotten (`reset`),
so is what its searches returned.
"""

import base64
import logging
import re
import threading
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from jarvis import contract, wording
from jarvis.clock import boot_clock
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Request,
    Result,
    current_request,
)
from jarvis.pictures import MANY_PICTURES_SIDE, MAX_SIDE, SHOWN_SIDE, Picture, PictureError, prepare
from jarvis.policy import Origin
from jarvis.shortcuts import Shortcut
from jarvis.web.guard import public_client
from jarvis.web.page import (
    NoTextError,
    Page,
    PageError,
    PageReader,
    canonical,
    fetched,
    page_of,
    site_of,
)
from jarvis_host.web.found import (
    LIMITS,
    ChallengeError,
    Found,
    NotSentError,
    RedditBusyError,
    RedditUnavailableError,
    SearchUnavailableError,
)
from jarvis_host.web.links import SERVICE_S, Links, Talk, whole
from jarvis_host.web.outgoing import Addresses, after_outside, own_words

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import Config, OwnerConfig
    from jarvis.pictures import PictureCache
    from jarvis.web.page import Body
    from jarvis_host.toolprogram import ToolProgram

log = logging.getLogger(__name__)

_SAID: Final = contract.WEB["said"]
_DOES: Final[dict[str, str]] = _SAID["does"]
MAX_SAID: Final[int] = LIMITS["repeated"]  # characters of a search that a question repeats
# A web address as the owner writes one; what a sentence puts after it is cut separately.
_ADDRESS = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}"
# Characters of a page's text to one line: each may be six bytes there, and a line has an end.
PART: Final = 250_000
# The calls that may name an address, for which the user's words are read for those they gave.
_ADDRESSED: Final = frozenset({"web_read", "see_pictures", "web_address"})
# What a call that got no answer in time, or none at all, is told as.
_LATE: Final[dict[str, str]] = {
    "time_now": _SAID["time"]["down"],
    "weather": _SAID["weather"]["down"],
    "web_read": _SAID["answers"]["unread"].format(why=_SAID["page"]["slow"]),
    "reddit_read": _SAID["reddit"]["down"],
    "web_address": _SAID["page"]["unread"],
    "see_pictures": _SAID["answers"]["none_seen"].format(why=_SAID["page"]["slow"]),
    "show_image": _SAID["answers"]["not_fetched"].format(why=_SAID["page"]["slow"]),
}
_LOST: Final[dict[str, str]] = {
    **_LATE,
    "web_read": _SAID["page"]["unread"],
    "see_pictures": _SAID["answers"]["none_seen"].format(why=_SAID["page"]["unread"]),
    "show_image": _SAID["answers"]["not_fetched"].format(why=_SAID["page"]["unread"]),
}

_TIME = Shortcut(
    r"(?:what time is it|whats the time|what is the time|tell me the time|(?:the )?time)",
    lambda _g: {"what": "time"},
)
_DATE = Shortcut(
    r"(?:(?:whats|what is) (?:the date|todays date)(?: today)?|what day is (?:it|today)"
    r"(?: today)?)",
    lambda _g: {"what": "date"},
)
_WEATHER_NOW = Shortcut(
    r"(?:(?:whats|what is) the weather(?: like)?|(?:how is|hows) the weather|weather)",
    lambda _g: {"when": "now"},
)
_WEATHER_TODAY = Shortcut(
    r"(?:(?:whats|what is) the (?:weather(?: like)?|forecast)(?: for)? today|weather today)",
    lambda _g: {"when": "today"},
)
_WEATHER_TOMORROW = Shortcut(
    r"(?:(?:whats|what is) the (?:weather(?: like)?|forecast)(?: for)? tomorrow"
    r"|weather tomorrow)",
    lambda _g: {"when": "tomorrow"},
)


def _stays(_args: dict[str, Any]) -> bool:
    """A page, a search or a thread stays as read for a conversation (`Operation.kept`)."""
    return True


def _brief(text: str, limit: int = MAX_SAID) -> str:
    """Return `text` as one line of at most `limit` characters, cut between words."""
    words = " ".join(text.split())
    if len(words) <= limit:
        return words
    return words[:limit].rsplit(" ", 1)[0]


def _searches(name: str) -> Callable[[dict[str, Any]], str]:
    """Return what says in a few words which search a call of the tool `name` makes."""
    return lambda args: _DOES[name].format(query=_brief(str(args.get("query", ""))))


def _host(url: str) -> str:
    """Return the site of an address as a question names it: its host, or "that page"."""
    try:
        return urlsplit(url).hostname or _DOES["unknown_site"]
    except ValueError:
        return _DOES["unknown_site"]


def _unavailable(why: str) -> str:
    """Return what a service that did not answer is told as: what it said, and not to retry."""
    return f"{why}. {wording.NO_RETRY}"


def _note_engines(answered: list[str], silent: list[str]) -> None:
    """Log which engines gave results and which did not answer, by name only."""
    log.info(
        "search engines: answered %s; did not answer %s",
        ", ".join(answered) or "none",
        ", ".join(silent) or "none",
    )


def written_addresses(request: Request | None) -> set[str]:
    """Return the web addresses in the owner's own words of `request`, as they wrote them.

    Each is taken whole, and also without the punctuation a sentence put after it.
    """
    if request is None:
        return set()
    found = _ADDRESS.findall(request.words)
    return {*found, *(address.rstrip(_TRAILING) for address in found)}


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


class WebOps:
    """The operations of one channel, and what recent searches returned."""

    def __init__(  # ruff: ignore[too-many-parameters] - what the channel has, and clocks for tests
        self,
        config: Config,
        program: ToolProgram,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        local_zone: tzinfo | None = None,
        shown: PictureCache | None = None,
        uptime: Callable[[], float] = boot_clock,
        found: Found | None = None,
        browser_offered: bool = False,
        spoken: bool = False,
        deepens: bool = False,
        owner: Callable[[], OwnerConfig] | None = None,
        memories: Callable[[str], list[str]] | None = None,
        stopped: Callable[[], bool] | None = None,
        turn: Callable[[Body], Page] = page_of,
    ) -> None:
        """Ask `program`; `clock` and `local_zone` are for tests (default: this PC's).

        `shown` enables pictures. Modes of one channel share `found`. Offer browser
        fallback when `browser_offered` is set. Spoken lookups can be narrated and
        deepened. Written searches also accept a depth when `deepens` is set.
        After outside text arrives, a search may not carry the current owner details
        or memories matching it. A look-up ends once `stopped` says that nobody wants
        it, and `turn` makes the text of a page.
        """
        super().__init__()
        self._config = config
        self._research = config.research
        self._clock = clock
        self._uptime = uptime
        self._local_zone = local_zone
        self._shown = shown
        self._found = found or Found()
        self._links = Links.of(self._found, program)
        self._talk = Talk(program, stopped)
        self._stopped = stopped
        self._turn = turn
        self.check_sources = False
        self.check_page = self._found.check_page
        self.why_not = self._found.why_not
        self.browser_offered = browser_offered
        self._spoken = spoken
        self._deepens = spoken or deepens
        self._owner = owner or (lambda: config.owner)
        self._memories = memories or (lambda _query: [])
        self.addresses = Addresses(self._found)
        self.knows_given = True  # whether this conversation is the one the user is in
        # Where the channel offers the browser, what reads a page a plain read could not (#164).
        self.browse: Callable[[str], Page] | None = None
        # What is left of long texts that the program reads in parts, by number.
        self._rest: dict[int, str] = {}
        self._rest_number = 0
        self._rest_lock = threading.Lock()

    def reset(self) -> None:
        """Forget every address, post and picture earlier searches returned, and sites' cookies."""
        with self._links.forgetting():
            self._found.forget()

    def _here(self) -> datetime:
        """Return the time now on this PC's clock."""
        now = self._clock()
        return now.astimezone(self._local_zone) if self._local_zone else now.astimezone()

    # --- time and weather ---------------------------------------------------------------------

    def time(self, args: dict[str, Any]) -> Result:
        """Say the time (or the date) here, or in a named place."""
        return self._clocked("time_now", args)

    def weather(self, args: dict[str, Any]) -> Result:
        """Report the weather now, today, tomorrow or for the week, at home or in a named place."""
        return self._clocked("weather", args)

    def _clocked(self, name: str, args: dict[str, Any]) -> Result:
        """Return what `time_now` or `weather` answers now.

        Raises:
            OperationError: the tool failed or the place may not leave this PC.
        """
        weather, now = self._config.weather, self._here()
        setting = {
            **self._moment(now),
            "home": {"place": weather.place, "point": weather.coordinates or None},
            "temperature_unit": weather.temperature_unit,
            "wind_unit": weather.wind_unit,
            "outside": after_outside(),  # what a place may carry then is checked there
        }
        try:
            said = self._talk.ask(name, args, setting, within=SERVICE_S)
        except TimeoutError as exc:
            raise OperationError(_unavailable(_LATE[name])) from exc
        if not said:
            raise OperationError(_unavailable(_LOST[name]))
        if not said["ok"]:
            raise (OperationRefusedError if said.get("refused") else OperationError)(said["text"])
        return Result(said["text"], spoken=said["spoken"] or "", note=said["note"] or "")

    def _moment(self, now: datetime) -> dict[str, Any]:
        ahead = now.utcoffset()
        return {
            "now": round(now.timestamp() * 1_000_000),
            "ahead": 0 if ahead is None else round(ahead.total_seconds()),
            "twelve_hour": self._config.clock.twelve_hour,
        }

    # --- web, Reddit and pictures ---------------------------------------------------------------

    def admit(self, url: str) -> str:
        """Return the address to open for `url`, and remember it for follow-ups.

        It is refused when the model put it together and it holds a secret, and when it is one
        where a verification screen came in the place of the page.
        """
        text: str = self._said("web_address", {"admit": url})["text"]
        return text

    def address(self, args: dict[str, Any]) -> str:
        """Return the address a call names by `result` or `url`, as `admit` gives it.

        For a tool that opens a page elsewhere (the owner's own browser): a call that gives both
        or neither, or a result no search listed, is refused.
        """
        named = {name: args[name] for name in ("result", "url") if name in args}
        text: str = self._said("web_address", named)["text"]
        return text

    def web_search(self, args: dict[str, Any]) -> Result:
        """Search the web and list the results; their addresses may then be read."""
        return self._answer("web_search", args)

    def web_read(self, args: dict[str, Any]) -> Result:
        """Read a web page, by its address or a search result's number, and give its main text."""
        return self._answer("web_read", args)

    def reddit_search(self, args: dict[str, Any]) -> Result:
        """Find Reddit threads about something, optionally in one subreddit."""
        return self._answer("reddit_search", args)

    def reddit_read(self, args: dict[str, Any]) -> Result:
        """Read a Reddit thread, by its post id or a search result's number."""
        return self._answer("reddit_read", args)

    def image_search(self, args: dict[str, Any]) -> Result:
        """Search for pictures and list them by id, for `show_image`."""
        return self._answer("image_search", args)

    def see_pictures(self, args: dict[str, Any]) -> Result:
        """Fetch pictures from the web for the model to see itself.

        What they show was made by anyone, so they are handed over as outside pictures
        (`Result.looks`).
        """
        return self._answer("see_pictures", args)

    def show_image(self, args: dict[str, Any]) -> Result:
        """Show a picture of an image search or a read page in the chat.

        Raises:
            OperationError: the chat cannot show pictures, or this one could not be shown.
        """
        if self._shown is None:
            raise OperationError(_SAID["answers"]["only_chat"])
        return self._answer("show_image", args)

    def _answer(self, name: str, args: dict[str, Any]) -> Result:
        """Return the program's answer to a call."""
        seen: dict[int, Picture] = {}
        said = self._said(name, args, seen)
        return Result(
            said["text"],
            Origin.WEB if said["origin"] == "web" else Origin.TOOL_STATUS,
            note=said["note"],
            picture=said.get("picture", ""),
            caption=said.get("caption", ""),
            looks=tuple(seen[number] for number in sorted(seen)),
        )

    def _said(
        self, name: str, args: dict[str, Any], seen: dict[int, Picture] | None = None
    ) -> dict[str, Any]:
        """Return what the program says of a call that went well.

        Raises:
            OperationError: the call failed or was refused, for the reason the program gives, or
                it gave none.
        """
        if hears := self.knows_given and name in _ADDRESSED:
            self._found.given.keep(own_words())
        said = None
        try:
            said = self._links.ask(
                name,
                args,
                self._setting(),
                lambda asked: self.answer_program(asked, seen),
                self._stopped,
            )
        except TimeoutError as exc:
            raise OperationError(_LATE.get(name, _SAID["search"]["down"])) from exc
        finally:
            if hears and not said:  # the program may not have read them
                self.addresses.listen()
        if not said:
            raise OperationError(_unavailable(_LOST.get(name, _SAID["search"]["down"])))
        for engines in said["engines"]:
            _note_engines(engines["answered"], engines["silent"])
        if not said["ok"]:
            failed = _failure(said)
            raise failed from _cause(said["cause"], said["text"])
        return said

    def _setting(self) -> dict[str, Any]:
        """Return what the owner set, what this channel offers, and what is known of the request."""
        research, request, owner = self._research, current_request(), self._owner()
        return whole(
            {
                **self._moment(self._here()),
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
            "memories": lambda: {"kept": whole(self._memories(said["query"]))},
            "see": lambda: self._see_here(said, seen if seen is not None else {}),
            "show": lambda: self._show_here(said),
        }
        if (answer := answers.get(said["about"])) is None:
            log.error("the tool program asked for something unknown (%s)", said["about"])
            return {}
        return answer()

    def _reached(self, addresses: list[str]) -> dict[str, Any]:
        leaves = self._found.leaves
        return {"why": whole(list(leaves(addresses))) if leaves is not None else []}

    def _page_refused(self, url: str) -> bool:
        """Check each address of a page that is fetched here, as the program does its own."""
        with self._found.lock:
            if self.check_sources:
                self._found.check_address(url)
            return site_of(url) in self._found.blocked

    def _refused(self, url: str) -> bool:
        """Return whether the site of `url` answered 403 earlier in this conversation."""
        with self._found.lock:
            return site_of(url) in self._found.blocked

    def _read_here(self, said: dict[str, Any]) -> Page:
        if said["data"] is None:
            reader = PageReader(factory=public_client)
            reader.turn = self._turn
            url: str = said["url"]
            return reader.read(url, refuse=self._found.followed(url, self._page_refused))
        body = fetched(
            said["url"], base64.b64decode(said["data"]), said["kind"], said["content_type"]
        )
        return self._turn(body)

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
            return {"unread": whole(unread)}
        text: str = whole(page.text)
        told = {
            "url": page.url,
            "title": page.title,
            "text": text[:PART],
            "image": page.image,
            "images": list(page.images),
        }
        return {"page": whole(told), "more": self._keep_rest(text[PART:])}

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
            return {"why": whole(str(exc))}
        seen[said["number"]] = picture
        return {"size": [picture.width, picture.height]}

    def _show_here(self, said: dict[str, Any]) -> dict[str, Any]:
        try:
            picture = prepare(self._bytes_of(said), said["title"], max_side=SHOWN_SIDE)
        except PageError as exc:
            return {"unfetched": whole(str(exc))}
        except PictureError as exc:
            return {"unfit": whole(str(exc))}
        if self._shown is None:
            return {}
        try:
            path = self._shown.keep(picture)
        except OSError as exc:
            return {"unkept": exc.strerror or type(exc).__name__}
        shown = {"path": str(path), "width": picture.width, "height": picture.height}
        return {"shown": shown}

    # --- the operations ---------------------------------------------------------------------

    def _read_summary(self, args: dict[str, Any]) -> str:
        """Return the words for a page read, naming its site."""
        number, url = args.get("result"), str(args.get("url") or "").strip()
        if number is not None:
            with self._found.lock:
                listed = self._found.listed.items.get(number, "")
            url = "" if url and canonical(url) != canonical(listed) else listed
        return _DOES["web_read"].format(site=_host(url)) if url else _DOES["unnamed"]

    def operations(self) -> list[Operation]:
        """Return the time, weather, web and Reddit operations."""
        return [
            Operation.of(
                "time_now",
                self.time,
                shortcuts=(_TIME, _DATE),
            ),
            Operation.of(
                "weather",
                self.weather,
                shortcuts=(_WEATHER_NOW, _WEATHER_TODAY, _WEATHER_TOMORROW),
            ),
            Operation.of(
                "web_search",
                self.web_search,
                {
                    "spoken": self._spoken,
                    "deepens": self._deepens,
                    "check_sources": self.check_sources,
                },
                kept=_stays,
                spoken_summary=_searches("web_search"),
            ),
            Operation.of(
                "web_read",
                self.web_read,
                {"spoken": self._spoken},
                kept=_stays,
                spoken_summary=self._read_summary,
            ),
            Operation.of(
                "reddit_search",
                self.reddit_search,
                {"spoken": self._spoken, "deepens": self._deepens},
                kept=_stays,
                spoken_summary=_searches("reddit_search"),
            ),
            Operation.of(
                "reddit_read",
                self.reddit_read,
                {"spoken": self._spoken},
                kept=_stays,
            ),
            Operation.of(
                "see_pictures",
                self.see_pictures,
            ),
            *(self._picture_operations() if self._shown is not None else []),
        ]

    def _picture_operations(self) -> list[Operation]:
        """Return `image_search` and `show_image`, for a channel that can show pictures."""
        return [
            Operation.of(
                "image_search",
                self.image_search,
                spoken_summary=_searches("image_search"),
            ),
            Operation.of(
                "show_image",
                self.show_image,
            ),
        ]
