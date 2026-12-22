"""The client of the local SearXNG instance (`deploy/searxng/`); it never reaches another host."""

import logging
import re
import threading
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

import httpx

from jarvis import contract
from jarvis.jsonutil import obj, objs

if TYPE_CHECKING:
    from collections.abc import Callable

_LIMITS = contract.WEB["limits"]
_SAID = contract.WEB["said"]["search"]
MAX_TITLE: int = _LIMITS["search_title"]
MAX_SNIPPET: int = _LIMITS["search_snippet"]
MAX_REFUSALS: int = _LIMITS["search_refusals"]
MAX_REASON: int = _LIMITS["search_reason"]
MAX_ANSWERS: int = _LIMITS[
    "search_answers"
]  # SearXNG's direct answers (a conversion, a definition) passed on with the results
MAX_ANSWER: int = _LIMITS["search_answer"]
MAX_ENGINE_NAME: int = _LIMITS["search_engine"]
TIMEOUT = httpx.Timeout(_LIMITS["search_s"], connect=_LIMITS["search_connect_s"])
HEALTH_TIMEOUT = httpx.Timeout(1.0)
log = logging.getLogger(__name__)


class SearchUnavailableError(Exception):
    """The local search service did not answer, or answered with something unusable.

    `outside` says the message holds words SearXNG took from the engines (their names and the
    reasons they gave), which are outside text and not Jarvis's own.
    """

    def __init__(self, message: str, *, outside: bool = False) -> None:
        """Keep the message and whether it holds the engines' words."""
        super().__init__(message)
        self.outside = outside


@dataclass(frozen=True, slots=True)
class Hit:
    """One search result: someone else's title and snippet, and the page's address."""

    title: str
    url: str
    snippet: str


@dataclass(frozen=True, slots=True)
class Searched:
    """What one search found: its results, and the direct answers SearXNG gave beside them.

    `answers` are an answer box's or an infobox's words (someone else's, like a snippet), each
    one line of at most `MAX_ANSWER` characters.
    """

    hits: list[Hit]
    answers: list[str]


@dataclass(frozen=True, slots=True)
class ImageHit:
    """One picture an image search found: someone else's title, the picture and its page.

    `width` and `height` are what the search engine reported, 0 when it did not say.
    """

    title: str
    image_url: str
    page_url: str
    width: int
    height: int
    thumbnail_url: str = ""


# "1920x1080", "2464 x 1643", and with a multiplication sign.
_RESOLUTION = re.compile(r"^\s*(\d{1,6})\s*[xX\u00d7]\s*(\d{1,6})\s*$")


def _size(text: object) -> tuple[int, int]:
    match = _RESOLUTION.match(str(text or ""))
    return (int(match[1]), int(match[2])) if match else (0, 0)


def _clean(text: object, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _refusals(engines: object) -> str:
    """Return SearXNG's `unresponsive_engines` ([name, reason] pairs) as "name: reason, ..."."""
    if not isinstance(engines, list):
        return ""
    named: list[str] = []
    for entry in cast("list[object]", engines)[:MAX_REFUSALS]:
        parts = cast("list[object]", entry) if isinstance(entry, list) else [entry]
        named.append(": ".join(_clean(part, MAX_REASON) for part in parts[:2] if part))
    return ", ".join(name for name in named if name)


def _engine_names(engines: object) -> list[str]:
    """Return the engine names alone of SearXNG's `unresponsive_engines` ([name, reason] pairs)."""
    if not isinstance(engines, list):
        return []
    names = (
        cast("list[object]", entry)[0] if isinstance(entry, list) and entry else entry
        for entry in cast("list[object]", engines)
    )
    return sorted({_clean(name, MAX_ENGINE_NAME) for name in names if name})


def _answered_by(results: list[dict[str, object]]) -> list[str]:
    """Return the names of the engines that gave at least one of `results`."""
    named: set[str] = set()
    for result in results:
        engines = result.get("engines")
        if isinstance(engines, list):
            named.update(_clean(e, MAX_ENGINE_NAME) for e in cast("list[object]", engines) if e)
    return sorted(named)


def _answers(answer: dict[str, object]) -> list[str]:
    """Return up to `MAX_ANSWERS` of SearXNG's direct answers and infoboxes, as one line each.

    An answer is a plain string or an object with its words in `answer`; an infobox is an object
    with a title (`infobox`) and its words (`content`). Neither ever carries an address to open.
    """
    given = answer.get("answers")
    items = cast("list[object]", given) if isinstance(given, list) else []
    found = [
        _clean(obj(item).get("answer") if isinstance(item, dict) else item, MAX_ANSWER)
        for item in items
        if isinstance(item, str | dict)
    ]
    for box in objs(answer.get("infoboxes")):
        title, content = _clean(box.get("infobox"), MAX_TITLE), box.get("content")
        found.append(_clean(f"{title}: {content}" if title and content else content, MAX_ANSWER))
    return list(dict.fromkeys(text for text in found if text))[:MAX_ANSWERS]


def _openable(url: str) -> bool:
    """Return whether a result's URL is a plain web address (some engines return broken ones)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.hostname) and not parts.username


def _fetchable(url: str) -> bool:
    """Return whether a picture's URL is one the page reader may fetch: a standard port too."""
    try:
        port = urlsplit(url).port
    except ValueError:
        return False
    return _openable(url) and port in {None, 80, 443}


class Searxng:
    """Searches through SearXNG's JSON API at `base_url` (loopback, checked by the config)."""

    def __init__(
        self,
        base_url: str,
        http: httpx.Client | None = None,
        *,
        factory: Callable[[], httpx.Client] | None = None,
    ) -> None:
        """Use `http` (tests) or a client made on first use, so an idle Jarvis holds no socket."""
        super().__init__()
        self._base = base_url.rstrip("/")
        self._http = http
        self._lock = threading.Lock()
        self._factory = factory or (lambda: httpx.Client(timeout=TIMEOUT, trust_env=False))

    def answers(self) -> bool:
        """Whether SearXNG is up now, searching nothing."""
        try:
            with httpx.Client(timeout=HEALTH_TIMEOUT, trust_env=False) as http:
                return http.get(f"{self._base}/healthz").status_code == HTTPStatus.OK
        except httpx.HTTPError:
            return False

    @staticmethod
    def _note_engines(answered: list[str], silent: list[str]) -> None:
        """Log which engines gave results and which did not answer, by name only."""
        log.info(
            "search engines: answered %s; did not answer %s",
            ", ".join(answered) or "none",
            ", ".join(silent) or "none",
        )

    def _answer(self, params: dict[str, str | int]) -> dict[str, object]:
        """Return SearXNG's whole answer for `params`; one without results only if all answered.

        Which engines gave results and which did not answer is logged, by name only, so engines
        that start refusing this PC show in the logs before every search comes back empty.

        Raises:
            SearchUnavailableError: SearXNG is not running, timed out or answered an error.
        """
        with self._lock:  # one client, however many look-ups start at once
            if self._http is None:
                self._http = self._factory()
            http = self._http
        try:
            response = http.get(
                f"{self._base}/search", params={**params, "format": "json", "safesearch": 1}
            )
        except httpx.HTTPError as exc:
            msg = _SAID["down"]
            raise SearchUnavailableError(msg) from exc
        if response.status_code != HTTPStatus.OK:
            msg = _SAID["error"]
            raise SearchUnavailableError(msg)
        try:
            answer = obj(response.json())
            results = objs(answer.get("results"))
        except ValueError as exc:
            msg = _SAID["unreadable"]
            raise SearchUnavailableError(msg) from exc
        self._note_engines(_answered_by(results), _engine_names(answer.get("unresponsive_engines")))
        refused = _refusals(answer.get("unresponsive_engines"))
        if not results and refused:
            # Engines that refuse this PC (a CAPTCHA, a rate limit) leave an empty answer that is
            # not "nothing found"; SearXNG keeps them suspended for a while.
            msg = _SAID["engines"].format(refused=refused)
            raise SearchUnavailableError(msg, outside=True)
        return answer

    def search(self, query: str, *, limit: int, site: str = "") -> list[Hit]:
        """Return up to `limit` results for `query`, optionally only from `site` (a host and path).

        SearXNG not running, timing out or answering an error raises `SearchUnavailableError`.
        """
        return self.find(query, limit=limit, site=site).hits

    def find(self, query: str, *, limit: int, site: str = "") -> Searched:
        """Return what `search` does, with SearXNG's direct answers for `query` beside it.

        SearXNG not running, timing out or answering an error raises `SearchUnavailableError`.
        """
        answer = self._answer({"q": f"site:{site} {query}" if site else query})
        results = objs(answer.get("results"))
        hits: list[Hit] = []
        for result in results:
            url = str(result.get("url") or "")
            if not _openable(url) or any(hit.url == url for hit in hits):
                continue
            hits.append(
                Hit(
                    _clean(result.get("title"), MAX_TITLE) or urlsplit(url).hostname or url,
                    url,
                    _clean(result.get("content"), MAX_SNIPPET),
                )
            )
            if len(hits) >= limit:
                break
        return Searched(hits, _answers(answer))

    def images(self, query: str, *, limit: int) -> list[ImageHit]:
        """Return up to `limit` pictures for `query` that Jarvis may fetch, each picture once.

        SearXNG not running, timing out or answering an error raises `SearchUnavailableError`.
        """
        results = objs(self._answer({"q": query, "categories": "images"}).get("results"))
        found: list[ImageHit] = []
        for result in results:
            image = str(result.get("img_src") or "")
            if not _fetchable(image) or any(hit.image_url == image for hit in found):
                continue
            page = str(result.get("url") or "")
            page = page if _openable(page) else ""
            title = _clean(result.get("title"), MAX_TITLE)
            width, height = _size(result.get("resolution"))
            host = urlsplit(page or image).hostname or ""
            thumb = str(result.get("thumbnail_src") or "")
            thumbnail = thumb if thumb != image and _fetchable(thumb) else ""
            found.append(ImageHit(title or host, image, page, width, height, thumbnail))
            if len(found) >= limit:
                break
        return found
