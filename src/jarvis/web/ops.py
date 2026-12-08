"""Answers from outside this PC: the time, the weather, web search, web pages and Reddit.

None of these changes anything; every one sends only what it is asked about (a place, a search)
to the service named in docs/adr/0007. Text written by someone else (search results, pages,
Reddit) keeps the `web` origin, so it reaches the model as data. Weather and time answers carry
no `web` origin: they are built here from numbers, codes, checked identifiers and the place the
model asked about.

A page or a Reddit thread can be opened only when a search in this conversation returned it: the
model cannot be talked into sending conversation text to an address a page made up. The same holds
for a picture the chat shows (`show_image`): it must come from an image search or a read page.
When the conversation is forgotten (`reset`), so is what its searches returned.
"""

import hashlib
import logging
import re
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, tzinfo
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from jarvis import wording
from jarvis.clock import boot_clock
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Request,
    Result,
    current_request,
    cut_inert,
)
from jarvis.pictures import SHOWN_SIDE, PictureError, prepare
from jarvis.policy import Origin
from jarvis.shortcuts import Shortcut
from jarvis.web.arctic import SUBREDDIT, ArcticShift, Post, RedditUnavailableError
from jarvis.web.forecast import (
    hour_result,
    place_named,
    spoken_date,
    spoken_list,
    spoken_time,
    weather_result,
)
from jarvis.web.openmeteo import OpenMeteo, Place, WeatherUnavailableError
from jarvis.web.outgoing import refusal
from jarvis.web.page import (
    REFUSED_EARLIER,
    NoTextError,
    Page,
    PageError,
    PageReader,
    canonical,
    check_url,
    site_of,
)
from jarvis.web.passages import best
from jarvis.web.regions import also_meant, find_region, kind_of
from jarvis.web.searxng import Hit, ImageHit, Searched, SearchUnavailableError, Searxng
from jarvis.web.zones import Zone, clocks, find_country

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from jarvis.config import Config, OwnerConfig
    from jarvis.pictures import PictureCache

log = logging.getLogger(__name__)

REMEMBERED = 60
PAGES_KEPT = 8  # pages read in a conversation kept for a follow-up
PAGE_KEPT_S = 1800.0  # and for at most this long, so a changing page is read again
MAX_PLACE = 80
MAX_QUERY = 200
MAX_SUBREDDIT_WORDS = 100  # a guessed subreddit may be a phrase: its words widen the search
MAX_URL = 2000
MAX_POST_BODY = 600
MAX_COMMENT = 300
NO_HOME = "no home place is set. Ask the owner which place they mean."
MAX_SAID = 60  # characters of a search or an address a question repeats
# A web address as the owner writes one; what a sentence puts after it is cut separately.
_ADDRESS = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}"
_REDDIT_POST = re.compile(r"^/r/(?P<sub>[A-Za-z0-9_]{2,21})/comments/(?P<id>[a-z0-9]{1,12})(?:/|$)")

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
_PLACE = {
    "type": "string",
    "maxLength": MAX_PLACE,
    "description": "A city, state or place the owner named; leave out for the owner's home",
}
_PLACE_ARG = frozenset({"place"})  # the time and weather send the model's words only in it
MAX_RESULTS = 8
_COUNT = {
    "type": "integer",
    "minimum": 1,
    "maximum": MAX_RESULTS,
    "description": "How many results",
}


# What each search says of itself the first time it works in a conversation (`first_note`).
SEARCH_NOTE = (
    "When the snippets answer, stop there; otherwise web_read the page most likely to. Answer from "
    "what you read and say where it came from."
)
REDDIT_NOTE = "Answer from the thread you read, and say it is what people on Reddit think."
# What a long page's read says when only its parts that best match the search are given.
PASSAGES_NOTE = (
    "Only the parts of the page that best match the search are given; […] marks what was left out."
)
AHEAD_WAIT_S = 20.0  # a read waits this long at most for the same page being read ahead
READ_WAIT_S = 2.5  # a search that reads its first results waits this long at most for them
MAX_READ = 3  # the most results a search reads with it
MIN_READ_ROOM = 400  # the fewest characters of each page a search that reads gives
_RESULT = {"type": "integer", "minimum": 1}


def _url_digest(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8", errors="surrogatepass")).hexdigest()


def _brief(text: str, limit: int = MAX_SAID) -> str:
    """Return `text` as one line of at most `limit` characters, cut between words."""
    words = " ".join(text.split())
    if len(words) <= limit:
        return words
    return words[:limit].rsplit(" ", 1)[0]


def _host(url: str) -> str:
    """Return the site of an address as a question names it: its host, or "that page"."""
    try:
        return urlsplit(url).hostname or "that page"
    except ValueError:
        return "that page"


def _unavailable(exc: Exception) -> str:
    """Return what a service that did not answer is told as: what it said, and not to retry."""
    return f"{exc}. {wording.NO_RETRY}"


def _unread(what: str, *errors: Exception) -> str:
    """Return what the model is told when `what` of a Reddit thread could not be read, and why."""
    why = "; ".join(dict.fromkeys(str(error) for error in errors))
    return f"{what} could not be read: {why}. {wording.NO_RETRY}"


def _search_failure(exc: SearchUnavailableError) -> tuple[str, dict[str, Any]]:
    """Return the message and the `OperationError` fields for a search that did not answer.

    SearXNG's engine names and reasons are outside text: such an error has the web origin, with
    Jarvis's own step beside it, so it is data and not a trusted `Failed:` line.
    """
    if exc.outside:
        return str(exc), {"origin": Origin.WEB, "note": wording.NO_RETRY}
    return _unavailable(exc), {}


def written_addresses(request: Request | None) -> set[str]:
    """Return the web addresses in the owner's own words of `request`, as they wrote them.

    Each is taken whole, and also without the punctuation a sentence put after it.
    """
    if request is None:
        return set()
    found = _ADDRESS.findall(request.words)
    return {*found, *(address.rstrip(_TRAILING) for address in found)}


def _reddit_thread(url: str) -> tuple[str, str] | None:
    """Return the post id and subreddit of a Reddit thread's address, or None for anything else."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host != "reddit.com" and not host.endswith(".reddit.com"):
        return None
    match = _REDDIT_POST.match(parts.path)
    return None if match is None else (match["id"], match["sub"])


MAX_SAME_HOST = 3
MAX_OFFERED = 3  # results of the same search offered when a page can't be read
MAX_SNIPPET = 200
MAX_TITLE = 100


def _image_source(url: str, *, specific_page: bool = False) -> str:
    """Choose a display-only result URL; it grants no additional web-read admission."""
    if not url or len(url) > MAX_URL or "\\" in url:
        return ""
    if not all(c.isprintable() and not c.isspace() for c in url):
        return ""
    try:
        check_url(url)
    except PageError:
        return ""
    page = urlsplit(url)
    if specific_page and page.path in {"", "/"} and not (page.query or page.fragment):
        return ""  # a homepage isn't a link to this result
    return url


def _hostname(url: str) -> str:
    """Return the host of an address as one spelling, or "" when it has none.

    The host as the request reaches it (IDNA-decoded, so `xn--` and Unicode spellings and the
    ideographic and fullwidth dots are one), in lower case and without the trailing dot of a fully
    qualified name, so `Blocked.example.` and `blocked.example` are one site.
    """
    return site_of(url)


@dataclass(eq=False, slots=True)
class Numbered:
    """What searches listed, each under a number no other result of the conversation has.

    A search goes on from the number the last one stopped at, so a number names one result for as
    long as it is kept, whichever search listed it, and is never given twice, not even after the
    results were forgotten: a resumed conversation's remembered work still shows them. Only the
    newest `REMEMBERED` are kept. The caller holds `Found.lock`.
    """

    items: dict[int, str] = field(default_factory=dict[int, str])
    last: int = 0

    def add(self, items: Sequence[str]) -> int:
        """Keep `items` under the next numbers, and return the number the first one got."""
        first = self.last + 1
        self.items.update(enumerate(items, first))
        self.last += len(items)
        while len(self.items) > REMEMBERED:
            del self.items[next(iter(self.items))]
        return first

    def clear(self) -> None:
        """Forget every result but not the numbers: a resumed conversation still shows them."""
        self.items.clear()


@dataclass(frozen=True, slots=True)
class Listing:
    """One result of a search as it was listed: someone else's title and snippet.

    `search` is the number its search's first result got, so results of one search share it.
    """

    search: int
    number: int
    url: str
    title: str
    snippet: str
    query: str = ""  # what the search that listed it asked for


@dataclass(eq=False, slots=True)
class Ahead:
    """A page being read ahead: `done` once it is read or failed, with the failure in `error`."""

    done: threading.Event = field(default_factory=threading.Event)
    error: PageError | None = None


@dataclass(eq=False, slots=True)
class Found:
    """What a conversation's searches found and its pages read, shared by every mode of a channel.

    A mode switch keeps the conversation, so the next mode's operations must reach the same
    results: one `Found` per channel, handed to each mode's `WebOps`. Resetting any of them
    forgets it for all.
    """

    # Pages read in this conversation, so a follow-up that reads one again needs no network.
    read: OrderedDict[str, tuple[float, Page]] = field(
        default_factory=OrderedDict[str, tuple[float, Page]]
    )
    urls: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    owner_url_hashes: deque[str] | None = None  # browser turns may keep proofs without raw URLs
    posts: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    # What a search listed for each post: "r/<subreddit>: <title>", for a read the archive's
    # post look-up refuses while its comments still come.
    post_heads: dict[str, str] = field(default_factory=dict[str, str])
    # The addresses `web_search` and the post ids `reddit_search` listed, by number, so a read may
    # name a result by its number instead of writing the address.
    listed: Numbered = field(default_factory=Numbered)
    listed_posts: Numbered = field(default_factory=Numbered)
    # What each listed result's search said of it, by its number, for a page that cannot be read.
    listings: dict[int, Listing] = field(default_factory=dict[int, Listing])
    # Sites that answered 403 to a read, and the addresses that gave a 403 or no text: neither is
    # tried again in the conversation, and a page that failed is not offered in place of another.
    blocked: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    unreadable: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    images: dict[str, ImageHit] = field(default_factory=dict[str, ImageHit])
    image_number: int = 0
    # Pages being read ahead of a read (`WebOps._read_ahead`), by address, the newest `REMEMBERED`.
    ahead: dict[str, Ahead] = field(default_factory=dict[str, Ahead])
    # Look-ups of one request may run side by side; this guards what they remember.
    lock: threading.Lock = field(default_factory=threading.Lock)
    conversation: int = 0  # counts forgettings, so a page read meanwhile is not kept


@dataclass(frozen=True, slots=True)
class Clients:
    """The services the operations reach."""

    search: Searxng
    weather: OpenMeteo
    reddit: ArcticShift
    pages: PageReader


class WebOps:
    """The operations, with the clients they use and what recent searches returned."""

    def __init__(  # ruff: ignore[too-many-arguments] - the clients, and clocks for tests
        self,
        config: Config,
        clients: Clients,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        local_zone: tzinfo | None = None,
        shown: PictureCache | None = None,
        uptime: Callable[[], float] = boot_clock,
        found: Found | None = None,
        browser_offered: bool = False,
        spoken: bool = False,
        owner: Callable[[], OwnerConfig] | None = None,
        memories: Callable[[str], list[str]] | None = None,
    ) -> None:
        """Use the clients given; `clock` and `local_zone` are for tests (default: this PC's).

        With `shown`, where the chat's pictures are kept, the pictures operations are offered too.
        With `found`, the results are those of the channel's other modes (`Found`).
        `browser_offered` says the channel offers `browser_open` (the registry sets it once it has
        its tools), which a page that builds its text with scripts is pointed to. A `spoken`
        channel's web and Reddit look-ups take the model's line about its work, and its searches
        a depth (`Operation.narrated`, `Operation.deepens`, #120). `owner` gives the owner's
        details as they are set now (`OwnerDetails.details`; the config's when not given), which
        no search may carry once outside text came in (`_may_send`); `memories` the text of the
        long-term memories most like a query, which it may not quote then either.
        """
        super().__init__()
        self._clock_config = config.clock
        self._weather_config = config.weather
        self._research = config.research
        self._search = clients.search
        self._weather = clients.weather
        self._reddit = clients.reddit
        self._pages = clients.pages
        self._clock = clock
        self._uptime = uptime
        self._local_zone = local_zone
        self._home: Place | None = None
        self._finding_home = threading.Lock()  # weather look-ups run side by side: geocode once
        self._shown = shown
        self._found = found or Found()
        self.browser_offered = browser_offered
        self._spoken = spoken
        self._owner = owner or (lambda: config.owner)
        self._memories = memories or (lambda _query: [])

    def reset(self) -> None:
        """Forget every address, post and picture earlier searches returned."""
        with self._found.lock:
            self._found.urls.clear()
            if self._found.owner_url_hashes is not None:
                self._found.owner_url_hashes.clear()
            self._found.posts.clear()
            self._found.listed.clear()
            self._found.listed_posts.clear()
            self._found.listings.clear()
            self._found.blocked.clear()
            self._found.unreadable.clear()
            self._found.post_heads.clear()
            self._found.images.clear()
            self._found.read.clear()
            self._found.ahead.clear()
            self._found.conversation += 1

    def _page(self, url: str) -> Page:
        """Return the page at `url`, read again only if this conversation has not read it lately.

        Raises:
            PageError: the page could not be read, or its site refused to be read earlier.
        """
        if (ahead := self._read_already(url)) is not None:
            return ahead
        host = _hostname(url)
        with self._found.lock:
            if host in self._found.blocked:
                # Not the site's name: that is outside text, and this message is Jarvis's own.
                raise PageError(REFUSED_EARLIER, status=HTTPStatus.FORBIDDEN)
            conversation = self._found.conversation
        try:
            page = self._pages.read(url, refuse=self._refused)
        except PageError as exc:
            self._note_unreadable(url, host, exc, conversation)
            raise
        self._keep(url, page, conversation)
        return page

    def _kept(self, url: str) -> Page | None:
        """Return the page this conversation read at `url` lately, or None; the lock is held."""
        kept = self._found.read.get(url)
        if kept is None or self._uptime() - kept[0] > PAGE_KEPT_S:
            return None
        self._found.read.move_to_end(url)
        return kept[1]

    def _read_already(self, url: str, wait: float = AHEAD_WAIT_S) -> Page | None:
        """Return the page at `url` when this conversation read it lately or is reading it ahead.

        A read of a page being read ahead waits for that read (at most `wait`) instead of
        asking the site twice, and fails as it failed when the site refused or the page had no
        text (that `PageError` is raised again); after any other failure (a timeout, say) the read
        tries itself.
        """
        with self._found.lock:
            if (page := self._kept(url)) is not None:
                return page
            ahead = self._found.ahead.get(url)
        if ahead is None or not ahead.done.wait(wait):
            return None
        if ahead.error is not None:
            raise ahead.error
        with self._found.lock:
            return self._kept(url)

    def _read_ahead(self, hits: Sequence[Hit]) -> None:
        """Start reading results a search listed, in the background.

        Only addresses the search returned, as a read would; not a Reddit thread (read from the
        archive), a page read lately or being read, nor one on a site that refused or a page that
        failed. A read of one of them then waits for this one (`_read_already`).
        """
        for hit in hits:
            url, host = hit.url, _hostname(hit.url)
            if _reddit_thread(url) is not None:
                continue
            with self._found.lock:
                found = self._found
                if (
                    self._kept(url) is not None
                    or url in found.ahead
                    or url in found.unreadable
                    or host in found.blocked
                ):
                    continue
                ahead = found.ahead[url] = Ahead()
                while len(found.ahead) > REMEMBERED:
                    del found.ahead[next(iter(found.ahead))]
                conversation = found.conversation
            threading.Thread(
                target=self._fetch_ahead,
                args=(url, ahead, conversation),
                name="jarvis-read-ahead",
                daemon=True,
            ).start()

    def _fetch_ahead(self, url: str, ahead: Ahead, conversation: int) -> None:
        """Read `url` ahead and keep it as a read would (`_page`), then mark `ahead` done."""
        try:
            page = self._pages.read(url, refuse=self._refused)
        except PageError as exc:
            self._note_unreadable(url, _hostname(url), exc, conversation)
            if exc.status == HTTPStatus.FORBIDDEN or isinstance(exc, NoTextError):
                ahead.error = exc  # what a read would not try again; any other, it does
        except Exception:
            log.exception("reading a search result ahead failed")  # the read itself tries again
        else:
            self._keep(url, page, conversation)
        finally:
            ahead.done.set()

    def _keep(self, url: str, page: Page, conversation: int) -> None:
        """Keep a page read in `conversation`, unless it was forgotten meanwhile."""
        with self._found.lock:
            if conversation != self._found.conversation:
                return
            self._found.read[url] = (self._uptime(), page)
            while len(self._found.read) > PAGES_KEPT:
                self._found.read.popitem(last=False)

    def _refused(self, url: str) -> bool:
        """Return whether the site of `url` answered 403 earlier in this conversation."""
        with self._found.lock:
            return _hostname(url) in self._found.blocked

    def _note_unreadable(self, url: str, host: str, exc: PageError, conversation: int) -> None:
        """Remember a site that refused to be read (403), and a page that had no text or a 403.

        The site is the one that answered 403, which after a redirect is not the one asked.
        """
        if exc.status != HTTPStatus.FORBIDDEN and not isinstance(exc, NoTextError):
            return
        host = _hostname(exc.url) or host
        with self._found.lock:
            if conversation != self._found.conversation:
                return  # the conversation was forgotten while the page was read
            if url not in self._found.unreadable:
                self._found.unreadable.append(url)
            if exc.status == HTTPStatus.FORBIDDEN and host and host not in self._found.blocked:
                self._found.blocked.append(host)

    # --- time -------------------------------------------------------------------------------

    def time(self, args: dict[str, Any]) -> Result:
        """Say the time (or the date) here, or in a named place.

        A country is looked up in this PC's time zone database, and one with several clocks
        gets each of them. Any other place goes to the weather service: an unknown one, or a
        failure of that service, raises `OperationError`.
        """
        what = str(args.get("what", "time"))
        place = str(args.get("place", "")).strip()
        now = self._clock()
        country = find_country(place) if place else None
        if country is not None and len(found := clocks(country, now)) > 1:
            return self._country_time(what, place, found, now)
        if country is not None:
            moment = now.astimezone(ZoneInfo(country.zones[0].name))
            where = f" in {place_named(place, country.code)}"
            said = f" in {place}"
        elif place:
            found = self._find(place)
            moment = now.astimezone(ZoneInfo(found.zone))
            where = f" in {place_named(place, found.country, found.city)}"
            said = f" in {place}"
        else:
            moment = now.astimezone(self._local_zone) if self._local_zone else now.astimezone()
            where = said = ""
        clock = spoken_time(moment, twelve_hour=self._clock_config.twelve_hour)
        day = spoken_date(moment.date())
        other = self._other_reading(place, what, now, clock if what == "time" else day)
        # Only what was asked: the model reads every word it is given aloud.
        if what == "date":
            return Result(f"Date{where}: {day} {moment.year}.{other}", spoken=f"It's {day}{said}.")
        return Result(f"Time{where}: {clock}.{other}", spoken=f"It's {clock}{said}.")

    def _other_reading(self, place: str, what: str, now: datetime, said: str) -> str:
        """Return the time or date in the region a plain name may also mean, if it differs.

        "Georgia" is answered as the country, and the US state follows for the model to choose
        by what the owner said; Quebec City and the province share a clock, so nothing follows.
        """
        region = also_meant(place) if place else None
        if region is None:
            return ""
        moment = now.astimezone(ZoneInfo(region.zone))
        if what == "date":
            other = spoken_date(moment.date())
        else:
            other = spoken_time(moment, twelve_hour=self._clock_config.twelve_hour)
        if other == said:
            return ""
        return f" If the {kind_of(region)} was meant: {other} (at {region.city})."

    def _country_time(self, what: str, place: str, zones: list[Zone], now: datetime) -> Result:
        """Say the time on each of a country's clocks, east to west, or the dates they show.

        A clock on another day than here says which day.
        """
        if what == "date":
            return self._country_date(place, zones, now)
        here = (now.astimezone(self._local_zone) if self._local_zone else now.astimezone()).date()
        parts: list[str] = []
        for zone in zones:
            moment = now.astimezone(ZoneInfo(zone.name))
            clock = spoken_time(moment, twelve_hour=self._clock_config.twelve_hour)
            day = "" if moment.date() == here else f" {moment:%A}"
            parts.append(f"{clock}{day} in {zone.city}")
        listed = spoken_list(parts)
        return Result(
            f"Time in {place}, on its {len(zones)} clocks now: {listed}.",
            spoken=f"In {place}, it's {listed}.",
        )

    @staticmethod
    def _country_date(place: str, zones: list[Zone], now: datetime) -> Result:
        """Say the date in a country, and where its clocks show another one."""
        cities: dict[date, list[str]] = {}
        for zone in zones:
            cities.setdefault(now.astimezone(ZoneInfo(zone.name)).date(), []).append(zone.city)
        if len(cities) == 1:
            (day,) = cities
            return Result(
                f"Date in {place}: {spoken_date(day)} {day.year}.",
                spoken=f"It's {spoken_date(day)} in {place}.",
            )
        parts = [f"{spoken_date(day)} in {spoken_list(names)}" for day, names in cities.items()]
        written = [
            f"{spoken_date(day)} {day.year} in {spoken_list(names)}"
            for day, names in cities.items()
        ]
        return Result(
            f"Dates in {place}: {'; '.join(written)}.",
            spoken=f"It's {spoken_list(parts, ', and ')}.",
        )

    # --- weather ----------------------------------------------------------------------------

    def _find(self, place: str, *, regions: bool = True) -> Place:
        """Return the place called `place`: a state or province (`regions.py`), else the geocoder's.

        Without `regions` (the configured home, a place the owner lives in) only the geocoder is
        asked, so a home called "Victoria" stays the city.

        Raises:
            OperationError: the geocoder failed or knows no such place.
        """
        region = find_region(place) if regions else None
        if region is not None:
            return Place(
                region.latitude, region.longitude, region.zone, region.country, region.city
            )
        try:
            found = self._weather.find(place)
        except WeatherUnavailableError as exc:
            raise OperationError(_unavailable(exc)) from exc
        if found is None:
            msg = f'no place called "{place}" was found. {wording.ASK_WHICH}'
            raise OperationError(msg)
        return found

    def _home_point(self) -> tuple[float, float, str]:
        """Return the home's coordinates and the name to say for it.

        Raises:
            OperationError: no home is set.
        """
        cfg = self._weather_config
        name = cfg.place or "home"
        if cfg.coordinates:
            return cfg.coordinates[0], cfg.coordinates[1], name
        if not cfg.place:
            raise OperationError(NO_HOME)
        with self._finding_home:
            if self._home is None:
                self._home = self._find(cfg.place, regions=False)
            home = self._home
        return home.latitude, home.longitude, name

    def weather(self, args: dict[str, Any]) -> Result:
        """Report the weather now, today, tomorrow or for the week, at home or in a named place.

        Raises:
            OperationError: no place is known, or the weather service failed.
        """
        place = str(args.get("place", "")).strip()
        when = str(args.get("when", "now"))
        hour = args.get("hour")
        if hour is not None and when == "week":
            msg = "an hour goes with today or tomorrow, not the whole week"
            raise OperationError(msg)
        if place:
            found = self._find(place)
            latitude, longitude = found.latitude, found.longitude
            where = place_named(place, found.country, found.city)
        else:
            latitude, longitude, where = self._home_point()
        try:
            forecast = self._weather.forecast(
                latitude,
                longitude,
                temperature_unit=self._weather_config.temperature_unit,
                wind_unit=self._weather_config.wind_unit,
                hours=hour is not None,
            )
        except WeatherUnavailableError as exc:
            raise OperationError(_unavailable(exc)) from exc
        details = bool(args.get("details"))
        if hour is not None:
            twelve = self._clock_config.twelve_hour
            return hour_result(
                forecast, (when, int(hour)), where, twelve_hour=twelve, details=details
            )
        return weather_result(forecast, when, where, details=details)

    # --- web --------------------------------------------------------------------------------

    def _may_send(self, query: str) -> None:
        """Refuse a query the search engines may not be sent (`jarvis.web.outgoing`).

        Outside text counts when it came into the request or the conversation it remembers; a
        look-up made outside any request counts as one after outside text.

        Raises:
            OperationRefusedError: the query holds a secret, or private details or a quote of a
                kept memory after outside text.
        """
        request = current_request()
        owner = self._owner()
        outside = request is None or bool(request.outside)
        why = refusal(
            query,
            mine=(owner.name, owner.birthday, owner.about),
            outside=outside,
            kept=self._memories(query) if outside else (),
            said=request.words if request is not None else "",
        )
        if why:
            msg = (
                f"the search was not sent, because {why} and it would go to the public search "
                "engines. Search again without it"
            )
            raise OperationRefusedError(msg)

    def _hits(self, query: str, count: int, site: str = "") -> list[Hit]:
        try:
            return self._search.search(query, limit=count, site=site)
        except SearchUnavailableError as exc:
            message, fields = _search_failure(exc)
            raise OperationError(message, **fields) from exc

    def _searched(self, query: str, count: int) -> Searched:
        try:
            return self._search.find(query, limit=count)
        except SearchUnavailableError as exc:
            message, fields = _search_failure(exc)
            raise OperationError(message, **fields) from exc

    def web_search(self, args: dict[str, Any]) -> Result:
        """Search the web and list the results; their addresses may then be read.

        SearXNG's direct answers (an answer box, an infobox) come first when it gave any.
        A failing local search service raises `OperationError`.
        """
        query = str(args["query"])
        reading = min(max(int(args.get("read", 0)), 0), MAX_READ)
        self._may_send(query)
        searched = self._searched(query, int(args.get("count", self._research.results)))
        hits = searched.hits
        answers = "".join(f"\nDirect answer: {answer}" for answer in searched.answers)
        if not hits:
            if answers:
                return Result(f"Results for {query!r}:{answers}", Origin.WEB)
            return Result("The search found nothing.")
        with self._found.lock:
            first = self._found.listed.add([hit.url for hit in hits])
            self._list(first, hits, query)
        lines: list[str] = []
        for number, hit in enumerate(hits, first):
            self._remember(self._found.urls, hit.url)
            lines.append(
                f"{number}. {hit.title} ({urlsplit(hit.url).hostname})\n   {hit.url}\n"
                f"   {hit.snippet}"
            )
        self._read_ahead(hits[: self._research.read_ahead])
        listing = f"Results for {query!r}:{answers}\n" + "\n".join(lines)
        if not reading:
            return Result(listing, Origin.WEB)
        read, cut = self._read_first(hits, first, query, reading, len(listing))
        return Result(f"{listing}\n{read}", Origin.WEB, note=PASSAGES_NOTE if cut else "")

    def _read_first(
        self, hits: list[Hit], first: int, query: str, count: int, listed: int
    ) -> tuple[str, bool]:
        """Return what the first `count` results a search listed say, and whether one was cut.

        They are read ahead (`_read_ahead`), side by side; this waits `READ_WAIT_S` at most for all
        of them. A page longer than its share of the read's room gives the parts that best match the
        search (`best`). One not read yet is said so, and a later web_read of it waits for it.
        Not a Reddit thread: web_read reads it from the archive.
        """
        chosen = [
            (number, hit)
            for number, hit in enumerate(hits, first)
            if _reddit_thread(hit.url) is None
        ][:count]
        self._read_ahead([hit for _number, hit in chosen])
        room = max(MIN_READ_ROOM, (self._research.page_chars - listed) // max(len(chosen), 1))
        until = self._uptime() + READ_WAIT_S
        parts: list[str] = []
        cut = False
        for number, hit in chosen:
            with self._found.lock:
                found = self._found
                failed = hit.url in found.unreadable or _hostname(hit.url) in found.blocked
            if failed:
                parts.append(f"Result {number} could not be read earlier in this conversation.")
                continue
            try:
                page = self._read_already(hit.url, max(until - self._uptime(), 0.0))
            except PageError as exc:
                parts.append(f"Result {number} could not be read: {exc}.")
                continue
            if page is None:
                parts.append(f"Result {number} is not read yet: web_read it if you need it.")
                continue
            text = best(page.text, query, room)
            cut = cut or text is not page.text
            host = urlsplit(page.url).hostname or ""
            title = f"{page.title} " if page.title else ""
            parts.append(f"Result {number}, {title}({host}):\n{cut_inert(text, room)}")
        return "\n\n".join(parts), cut

    def _list(self, first: int, hits: list[Hit], query: str) -> None:
        """Keep what a search said of each result, the newest `REMEMBERED`; the lock is held."""
        listings = self._found.listings
        for number, hit in enumerate(hits, first):
            listings[number] = Listing(first, number, hit.url, hit.title, hit.snippet, query)
        while len(listings) > REMEMBERED:
            del listings[next(iter(listings))]

    def admit(self, url: str) -> str:
        """Allow `url` to be opened when a recent search returned it or the owner wrote it.

        Return the address to open: the one the search returned, when `url` is another spelling
        of it (`canonical`), so what is requested is always an address a search listed. An
        address the owner wrote counts only as written, in their own words of a request
        (`Request.words`, a paste included since ADR 0041): never one in a page, a file or PC
        audio, where anyone could have put an address that carries data off in its query. Once
        written it is remembered like a search result, until the conversation is forgotten.
        `web_read` and the browser both open only what this allows.

        Raises:
            OperationRefusedError: the address came from no search and not from the owner.
        """
        hashes = self._found.owner_url_hashes
        digest = _url_digest(url) if hashes is not None else ""
        with self._found.lock:
            exact = url in self._found.urls or (hashes is not None and digest in hashes)
        if exact:
            return url
        if url in written_addresses(current_request()):
            # Known from now on, like a search result, so a follow-up may read it again. As
            # written: another spelling of a search result may be another page to its site.
            self._remember(self._found.urls, url)
            if hashes is not None:
                self._remember(hashes, digest)
            return url
        known = self._remembered(url)
        if known is None:
            message, fields = self._refusal(url)
            raise OperationRefusedError(message, **fields)
        return known

    def _thread_known(self, post_id: str) -> bool:
        """Return whether a search returned the Reddit thread `post_id`, as a thread or an address.

        A Reddit address is read from the archive by its post id alone, never fetched, so the
        id decides and the rest of the address, which the model may have built, does not.
        """
        with self._found.lock:
            if post_id in self._found.posts:
                return True
            return any(
                (thread := _reddit_thread(seen)) is not None and thread[0] == post_id
                for seen in self._found.urls
            )

    def _remembered(self, url: str) -> str | None:
        """Return the remembered address that is `url`, written as it was remembered, or None."""
        with self._found.lock:
            if url in self._found.urls:
                return url
            wanted = canonical(url)
            return next(
                (seen for seen in reversed(self._found.urls) if canonical(seen) == wanted), None
            )

    def _refusal(self, url: str) -> tuple[str, dict[str, Any]]:
        """Return the message and `OperationError` fields refusing an address no search returned.

        Up to `MAX_SAME_HOST` of the newest addresses searches listed on the same site are
        given: the model built the address from what it knew of the site. Never one the owner
        wrote (it may hold a key, and a later request may be one heard in PC audio). They came
        from outside, so the list is outside text and Jarvis's own words come beside it.
        """
        msg = (
            "that address came from neither a search in this conversation nor the owner, so "
            "it can't be opened. Search for the page first."
        )
        host = _hostname(url)
        with self._found.lock:
            returned = [item.url for item in self._found.listings.values()]
        # Newest first, an address two searches returned once.
        same = list(dict.fromkeys(a for a in reversed(returned) if host and _hostname(a) == host))
        same.reverse()
        if not same:
            return msg, {}
        listed = "\n".join(f"- {address}" for address in same[-MAX_SAME_HOST:])
        note = "Read one of the addresses listed, exactly as written, or by its result number."
        text = f"{msg}\nAddresses a search returned on {host}:\n{listed}"
        return text, {"origin": Origin.WEB, "note": note}

    def address(self, args: dict[str, Any]) -> str:
        """Return the address a call names by `result` or `url`, once `admit` allows it.

        For a tool that opens a page elsewhere (the owner's own browser) under the same rule
        as a read: a call that gives both or neither, a result no search listed and an address
        that came from no search and not from the owner are refused (`_named`, `admit`).
        """
        return self.admit(self._named(args, "url", self._found.listed, "web_search"))

    def web_read(self, args: dict[str, Any]) -> Result:
        """Read a page a recent search returned, or one the owner wrote, and give its main text.

        Which addresses may be read is `admit`'s rule, except that a Reddit thread whose post id a
        search returned is read from the archive whatever the rest of its address says.

        Raises:
            OperationError: the address came from no search and not from the owner, or the
                page could not be read.
        """
        url = self._named(args, "url", self._found.listed, "web_search")
        thread = _reddit_thread(url)
        if thread is None or not self._thread_known(thread[0]):
            url = self.admit(url)
            thread = _reddit_thread(url)
        if thread is not None:
            # Reddit refuses to serve pages to Jarvis; the archive has the thread.
            self._remember(self._found.posts, thread[0])
            return self.reddit_read({"post_id": thread[0]})
        try:
            page = self._page(url)
        except PageError as exc:
            message, fields = self._unreadable(url, exc, args.get("result"))
            raise OperationError(message, **fields) from exc
        host = urlsplit(page.url).hostname or ""
        title = f"{page.title} " if page.title else ""
        head = f"Page {title}({host}):"
        if page.image and self._shown is not None and not self._refused(page.image):
            # Before the text, so cutting a long page never takes it. A picture on a site that
            # answered 403 is not offered, as a page of it is not read.
            found = ImageHit(page.title or host, page.image, page.url, 0, 0)
            head += f"\nPicture: [image_id {self._remember_image(found)}]"
        with self._found.lock:
            own = self._listing_of(url, args.get("result"))
        room = self._research.page_chars
        text = best(page.text, own.query, room) if own is not None else page.text
        note = PASSAGES_NOTE if text is not page.text else ""
        return Result(f"{head}\n{cut_inert(text, room)}", Origin.WEB, note=note)

    def _unreadable(
        self, url: str, exc: PageError, number: object = None
    ) -> tuple[str, dict[str, Any]]:
        """Return the message and `OperationError` fields of a page that could not be read.

        A site that refused (403) or a page with no text is not tried again, and the model is
        given what the search said of that page and of up to `MAX_OFFERED` results of the same
        search not read yet, by number: a snippet answers a question more often than another try
        of the same page. Those are outside text, so the failure has the web origin. The search is
        the one that listed result `number` when the read named one, else the newest that listed
        `url`: two searches may return one address.
        """
        msg = f"the page could not be read: {exc}"
        if self.browser_offered and isinstance(exc, NoTextError):
            msg += "; it may build its text with scripts, and browser_open can show it"
        if exc.status != HTTPStatus.FORBIDDEN and not isinstance(exc, NoTextError):
            return msg, {}
        with self._found.lock:
            own = self._listing_of(url, number)
            offered = [] if own is None else self._unread_of(own.search, url)
        lines: list[str] = []
        if own is not None and own.snippet.strip():
            lines.append(f"Its snippet from the search: {_brief(own.snippet, MAX_SNIPPET)}")
        if offered:
            lines.append("Not read yet from the same search:")
            lines.extend(
                f"{item.number}. {_brief(item.title, MAX_TITLE)} ({_host(address)})"
                + (f": {_brief(item.snippet, MAX_SNIPPET)}" if item.snippet.strip() else "")
                for address, item in offered
            )
        if not lines:
            return f"{msg}. {wording.NO_RETRY}", {}
        note = f"{wording.NO_RETRY} Answer from the snippets"
        note += ", or read one of the others by its result number." if offered else "."
        return "\n".join([f"{msg}.", *lines]), {"origin": Origin.WEB, "note": note}

    def _listing_of(self, url: str, number: object) -> Listing | None:
        """Return what the search that listed result `number` said of `url`, else the newest.

        The caller holds the lock.
        """
        listings = self._found.listings
        named = listings.get(number) if isinstance(number, int) else None
        if named is not None and named.url == url:
            return named
        return next((item for item in reversed(listings.values()) if item.url == url), None)

    def _unread_of(self, search: int, url: str) -> list[tuple[str, Listing]]:
        """Return the first `MAX_OFFERED` results of `search` not read or failed, by number.

        The caller holds the lock.
        """
        found = self._found
        unread = [
            (item.url, item)
            for item in found.listings.values()
            if item.search == search
            and item.url != url
            and item.url not in found.read
            and item.url not in found.unreadable
            and _hostname(item.url) not in found.blocked
            and found.listed.items.get(item.number) == item.url
        ]
        return sorted(unread, key=lambda pair: pair[1].number)[:MAX_OFFERED]

    # --- pictures ---------------------------------------------------------------------------

    def _remember_image(self, found: ImageHit) -> str:
        """Return the id a picture is shown by; the oldest are forgotten past `REMEMBERED`."""
        with self._found.lock:
            self._found.image_number += 1
            image_id = f"i{self._found.image_number}"
            self._found.images[image_id] = found
            while len(self._found.images) > REMEMBERED:
                del self._found.images[next(iter(self._found.images))]
        return image_id

    def image_search(self, args: dict[str, Any]) -> Result:
        """Search for pictures and list them by id, for `show_image`.

        Raises:
            OperationError: the local search service failed.
        """
        query = str(args["query"])
        self._may_send(query)
        try:
            found = self._search.images(query, limit=int(args.get("count", self._research.results)))
        except SearchUnavailableError as exc:
            message, fields = _search_failure(exc)
            raise OperationError(message, **fields) from exc
        # A picture on a site that answered 403 would be refused when shown, so it is not listed.
        found = [hit for hit in found if not self._refused(hit.image_url)]
        if not found:
            return Result("The search found no pictures.")
        lines: list[str] = []
        for number, hit in enumerate(found, 1):
            host = urlsplit(hit.page_url or hit.image_url).hostname
            size = f", {hit.width}x{hit.height}" if hit.width and hit.height else ""
            lines.append(
                f"{number}. {hit.title} ({host}){size} [image_id {self._remember_image(hit)}]"
            )
            source = _image_source(hit.page_url, specific_page=True) or _image_source(hit.image_url)
            if source:
                lines[-1] += f"\n   Result URL: {source}"
        return Result(f"Pictures for {query!r}:\n" + "\n".join(lines), Origin.WEB)

    def show_image(self, args: dict[str, Any]) -> Result:
        """Fetch a picture a recent image search or read page returned and show it in the chat.

        Raises:
            OperationRefusedError: the id came from no search or read page.
            OperationError: the chat cannot show pictures, or the picture could not be fetched,
                read or kept.
        """
        image_id = str(args["image_id"]).strip().lower()
        with self._found.lock:
            found = self._found.images.get(image_id)
        if self._shown is None:
            msg = "pictures can only be shown in the chat window"
            raise OperationError(msg)
        if found is None:
            msg = (
                "that picture came from neither a picture search nor a page read in this "
                "conversation, so it can't be shown. Search for it first."
            )
            raise OperationRefusedError(msg)
        candidates = [found.image_url]
        if found.thumbnail_url and found.thumbnail_url != found.image_url:
            candidates.append(found.thumbnail_url)
        picture = None
        last_error = ""
        last_exc: Exception | None = None
        for candidate in candidates:
            try:
                data = self._pages.picture(candidate, refuse=self._refused)
            except PageError as exc:
                last_error = f"the picture could not be fetched: {exc}"
                last_exc = exc
                continue
            try:
                picture = prepare(data, found.title, max_side=SHOWN_SIDE)
                break
            except PictureError as exc:
                last_error = f"the picture could not be shown: {exc}"
                last_exc = exc
        if picture is None:
            msg = f"{last_error}; try another image_id from the search results"
            raise OperationError(msg) from last_exc
        try:
            path = self._shown.keep(picture)
        except OSError as exc:
            msg = f"the picture could not be kept to show: {exc.strerror or type(exc).__name__}"
            raise OperationError(msg) from exc
        host = urlsplit(found.page_url or found.image_url).hostname or ""
        return Result(
            f"{found.title} ({host}), {picture.width} by {picture.height} pixels",
            Origin.WEB,
            picture=str(path),
            caption=f"{found.title} · {host}",
            note=(
                "That picture is displayed in the chat. You can't see it, so say no "
                "more about it than its title does."
            ),
        )

    # --- reddit -----------------------------------------------------------------------------

    def reddit_search(self, args: dict[str, Any]) -> Result:
        """Find Reddit threads about something, optionally in one subreddit.

        A subreddit that is not a subreddit's name (one the model guessed from the topic) is not
        refused, which had the model guess again and again: all of Reddit is searched with its
        plain words added to the query, and the result says so. Only a valid name ever goes into
        the search's `site:`, so no other site can be named through it.
        """
        query = str(args["query"])
        subreddit = str(args.get("subreddit", "")).strip().removeprefix("r/")
        self._may_send(f"{query} {subreddit}")
        widened = ""
        if subreddit and not SUBREDDIT.fullmatch(subreddit):
            words = " ".join(re.findall(r"[A-Za-z0-9]+", subreddit))
            widened = f"{subreddit!r} is not a subreddit name, so all of Reddit was searched. "
            query, subreddit = f"{query} {words}".strip(), ""
        count = int(args.get("count", self._research.results))
        site = f"reddit.com/r/{subreddit}" if subreddit else "reddit.com"
        found: list[tuple[str, str, Hit]] = []
        for hit in self._hits(query, count * 2, site):
            thread = _reddit_thread(hit.url)
            if thread is None:
                continue
            if all(post_id != thread[0] for post_id, _sub, _hit in found):
                found.append((thread[0], thread[1], hit))
            if len(found) >= count:
                break
        if not found:
            return Result(f"{widened}No Reddit threads were found.")
        with self._found.lock:
            first = self._found.listed_posts.add([post_id for post_id, _sub, _hit in found])
        try:
            archived = self._reddit.posts([post_id for post_id, _sub, _hit in found])
        except RedditUnavailableError:
            archived = {}
        lines: list[str] = []
        for number, (post_id, sub, hit) in enumerate(found, first):
            self._remember(self._found.posts, post_id)
            post = archived.get(post_id)
            head = (
                f"r/{post.subreddit}: {post.title}" if post is not None else f"r/{sub}: {hit.title}"
            )
            self._remember_head(post_id, head)
            if post is not None:
                line = (
                    f"{number}. {head} (score {post.score}, "
                    f"{post.comments} comments) [post_id {post_id}]"
                )
            else:
                line = f"{number}. {head} [post_id {post_id}]"
            lines.append(f"{line}\n   {hit.snippet}" if hit.snippet else line)
        return Result(f"{widened}Reddit threads for {query!r}:\n" + "\n".join(lines), Origin.WEB)

    def reddit_read(self, args: dict[str, Any]) -> Result:
        """Read a thread a recent reddit_search returned: the post and its top comments.

        Raises:
            OperationRefusedError: the thread came from no search.
            OperationError: the archive failed or lacks it.
        """
        post_id = self._named(args, "post_id", self._found.listed_posts, "reddit_search").lower()
        if not self._knows(self._found.posts, post_id):
            msg = (
                "that thread did not come from a Reddit search in this conversation, so it can't "
                "be read. Search for it first."
            )
            raise OperationRefusedError(msg)
        refused: RedditUnavailableError | None = None
        try:
            post: Post | None = self._reddit.posts([post_id]).get(post_id)
        except RedditUnavailableError as exc:  # its comments may still come: another look-up
            post, refused = None, exc
        try:
            comments = self._reddit.top_comments(post_id, self._research.reddit_comments)
        except RedditUnavailableError as exc:
            if refused is None:
                raise OperationError(_unread("the thread's comments", exc)) from exc
            raise OperationError(_unread("the thread", refused, exc)) from exc
        with self._found.lock:
            head = self._found.post_heads.get(post_id, "")
        if post is None and not (comments and head):
            if refused is not None:
                raise OperationError(_unread("the thread's post", refused)) from refused
            msg = "the Reddit archive does not have that thread yet"
            raise OperationError(msg)
        if post is not None:
            parts = [
                f"r/{post.subreddit}: {post.title} (score {post.score}, {post.comments} comments)"
            ]
        else:
            parts = [head]
        if post is not None and post.body:
            parts.append(f"Post: {post.body[:MAX_POST_BODY]}")
        if comments:
            parts.append("Top comments:")
            parts.extend(f"- (score {c.score}) {c.body[:MAX_COMMENT]}" for c in comments)
        else:
            parts.append("No comments archived.")
        return Result(cut_inert("\n".join(parts), self._research.page_chars), Origin.WEB)

    def _named(self, args: dict[str, Any], key: str, listed: Numbered, search: str) -> str:
        """Return what a read call names: its `key` as written, or a result a search listed.

        `result` is the number a search gave the result, which stands for that result's address
        or post id; the address checks still run on what it stands for.

        Raises:
            OperationError: both or neither were given, or no search listed such a result.
        """
        given, written = args.get("result"), str(args.get(key) or "").strip()
        if (given is None) == (not written):
            msg = f"give either result (a number from {search}) or {key}, not both."
            raise OperationError(msg)
        if given is None:
            return written
        number = int(given)
        with self._found.lock:
            found = listed.items.get(number)
            kept = (min(listed.items), max(listed.items)) if listed.items else None
        if found is not None:
            return found
        if kept is None:
            msg = f"there is no result {number}: run {search} first."
        else:
            msg = f"there is no result {number}: the results kept are {kept[0]} to {kept[1]}."
        raise OperationError(msg)

    def _read_summary(self, args: dict[str, Any]) -> str:
        """Return the words for a page read, naming its site."""
        try:
            return f"read {_host(self._named(args, 'url', self._found.listed, 'web_search'))}"
        except OperationError:
            return "read a page"

    def _remember(self, seen: deque[str], item: str) -> None:
        with self._found.lock:
            if item in seen:
                seen.remove(item)
            seen.append(item)

    def _remember_head(self, post_id: str, head: str) -> None:
        with self._found.lock:
            heads = self._found.post_heads
            heads.pop(post_id, None)
            heads[post_id] = head
            while len(heads) > REMEMBERED:
                del heads[next(iter(heads))]

    def _knows(self, seen: deque[str], item: str) -> bool:
        with self._found.lock:
            return item in seen

    # --- the operations ---------------------------------------------------------------------

    def operations(self) -> list[Operation]:
        """Return the time, weather, web and Reddit operations."""
        return [
            Operation(
                "time_now",
                "The current time or date, here or in a city, state or country (each of its time"
                " zones); never search the web for it."
                " Ask for the time or the date; call it twice only when the owner wants both.",
                {
                    "type": "object",
                    "properties": {
                        "what": {"type": "string", "enum": ["time", "date"], "default": "time"},
                        "place": {
                            **_PLACE,
                            "description": "A city, state or country; leave out for here",
                        },
                    },
                    "additionalProperties": False,
                },
                self.time,
                side_effect=False,
                concurrent=True,
                spoken_summary=lambda _a: "tell you the time",
                shortcuts=(_TIME, _DATE),
            ),
            Operation(
                "weather",
                "The weather now, today, tomorrow or this week, or at an hour of today or "
                "tomorrow, at home or in a named place.",
                {
                    "type": "object",
                    "properties": {
                        "when": {
                            "type": "string",
                            "enum": ["now", "today", "tomorrow", "week"],
                            "default": "now",
                        },
                        "hour": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 23,
                            "description": "An hour of the day, 0 to 23 on the place's clock, for "
                            "the weather then; leave `when` out for the next such hour",
                        },
                        "place": _PLACE,
                        "details": {
                            "type": "boolean",
                            "description": "Also the wind, the amount of rain and every chance of "
                            "rain; only when the owner asked about them",
                        },
                    },
                    "additionalProperties": False,
                },
                self.weather,
                side_effect=False,
                concurrent=True,
                spoken_summary=lambda _a: "check the weather",
                shortcuts=(_WEATHER_NOW, _WEATHER_TODAY, _WEATHER_TOMORROW),
            ),
            Operation(
                "web_search",
                "Search the web for current facts, news or anything you don't know, with key "
                "words, not a sentence (add the year for what changes). Returns titles, "
                "addresses and snippets; web_read one when they aren't enough.",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY},
                        "count": _COUNT,
                        "read": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": MAX_READ,
                            "description": "Also read this many of the first results now and give "
                            "their best parts, when the snippets alone may not answer",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                self.web_search,
                side_effect=False,
                first_note=SEARCH_NOTE,
                concurrent=True,
                slow=True,
                narrated=self._spoken,
                deepens=self._spoken,
                clamped=frozenset({"count", "read"}),
                spoken_summary=lambda a: f"search the web for {_brief(str(a.get('query', '')))}",
                contained=True,
                sends_out=True,
            ),
            Operation(
                "web_read",
                "Read the main text of a page: a web_search result by its number, or an address "
                "exactly as web_search printed it or the owner wrote it, never retyped or built.",
                {
                    "type": "object",
                    "properties": {
                        "result": _RESULT,
                        "url": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_URL,
                        },
                    },
                    "additionalProperties": False,
                },
                self.web_read,
                side_effect=False,
                concurrent=True,
                slow=True,
                narrated=self._spoken,
                spoken_summary=self._read_summary,
                contained=True,
            ),
            Operation(
                "reddit_search",
                "Find Reddit threads about something (what people say, recommendations, "
                "experiences), optionally in one subreddit. Read the best with reddit_read (on a "
                "tie, the one with more comments).",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY},
                        "subreddit": {
                            "type": "string",
                            "maxLength": MAX_SUBREDDIT_WORDS,
                            "description": "Only this subreddit, when the owner named one",
                        },
                        "count": _COUNT,
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                self.reddit_search,
                side_effect=False,
                first_note=REDDIT_NOTE,
                concurrent=True,
                slow=True,
                narrated=self._spoken,
                deepens=self._spoken,
                clamped=frozenset({"count"}),
                spoken_summary=lambda a: f"search Reddit for {_brief(str(a.get('query', '')))}",
                contained=True,
                sends_out=True,
            ),
            Operation(
                "reddit_read",
                "Read a thread from a reddit_search, by its result number: the post and its top "
                "comments.",
                {
                    "type": "object",
                    "properties": {
                        "result": _RESULT,
                        "post_id": {"type": "string", "minLength": 1, "maxLength": 12},
                    },
                    "additionalProperties": False,
                },
                self.reddit_read,
                side_effect=False,
                concurrent=True,
                slow=True,
                narrated=self._spoken,
                spoken_summary=lambda _a: "read that Reddit thread",
                contained=True,
            ),
            *(self._picture_operations() if self._shown is not None else []),
        ]

    def _picture_operations(self) -> list[Operation]:
        """Return `image_search` and `show_image`, for a channel that can show pictures."""
        return [
            Operation(
                "image_search",
                "Search for pictures of something to show the owner. Returns titles and an "
                "image_id for each; show one with show_image.",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY},
                        "count": _COUNT,
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                self.image_search,
                side_effect=False,
                concurrent=True,
                slow=True,
                clamped=frozenset({"count"}),
                spoken_summary=lambda a: (
                    f"search for pictures of {_brief(str(a.get('query', '')))}"
                ),
                contained=True,
                sends_out=True,
            ),
            Operation(
                "show_image",
                "Show the owner a picture that image_search or web_read returned, by its image_id. "
                "You can't see it yourself.",
                {
                    "type": "object",
                    "properties": {"image_id": {"type": "string", "minLength": 1, "maxLength": 12}},
                    "required": ["image_id"],
                    "additionalProperties": False,
                },
                self.show_image,
                side_effect=False,
                spoken_summary=lambda _a: "show you a picture",
                contained=True,
            ),
        ]
