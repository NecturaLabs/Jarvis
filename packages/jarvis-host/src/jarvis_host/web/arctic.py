"""Reads Reddit posts and comments from the Arctic Shift archive (Reddit refuses automated clients).

The archive is a third-party copy of public Reddit, free and without login (docs/adr/0007); it can
lag behind Reddit by a little. Every title, body and comment is someone else's text.
"""

import email.utils
import json
import math
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast

import httpx

from jarvis import contract
from jarvis.jsonutil import obj, objs
from jarvis.web.guard import read_capped

if TYPE_CHECKING:
    from collections.abc import Callable

_LIMITS = contract.WEB["limits"]
_SAID = contract.WEB["said"]["reddit"]
API: str = contract.WEB["services"]["reddit"]
POST_ID = re.compile(r"[a-z0-9]{1,12}")
SUBREDDIT = re.compile(r"[A-Za-z0-9_]{2,21}")
MAX_IDS: int = _LIMITS["reddit_posts"]
COMMENT_FETCH: int = _LIMITS["reddit_comments"]
# The archive answers 429 when it is read too often (by anyone: it is shared), with the seconds
# until it frees up in `x-ratelimit-reset`. One that frees up this soon is waited for, once.
SHORT_BUSY_S: float = _LIMITS["reddit_short_busy_s"]
BUSY_UNSAID_S: float = _LIMITS[
    "reddit_busy_s"
]  # how long one that does not say, or one that failed, is left alone
MAX_BUSY_S: float = _LIMITS["reddit_busy_max_s"]
# The archive is shared and sets its limits by its own load; its README says a couple of requests
# a second is nothing to worry about. Requests, whichever threads they come from, start at least
# this far apart, and wait at most `SHORT_BUSY_S` for the reset of a limit that is used up.
REQUEST_GAP_S: float = _LIMITS["reddit_gap_s"]
# A thread read once is read again (a follow-up question, a second search that lists it) without
# a request for this long; at most this many posts and this many comment lists are kept.
CACHE_S: float = _LIMITS["reddit_kept_s"]
MAX_CACHED: int = _LIMITS["reddit_kept"]


class RedditUnavailableError(Exception):
    """The archive did not answer, or answered something unusable."""


class RedditBusyError(RedditUnavailableError):
    """The archive asked to be left alone for `seconds`; that look-up is not asked again before."""

    def __init__(self, seconds: float) -> None:
        """Say how long the archive is busy for, in whole seconds."""
        self.seconds = max(1, math.ceil(seconds))
        super().__init__(_SAID["busy"].format(seconds=self.seconds))


def _busy_for(headers: httpx.Headers, now: float) -> float:
    """Return how long a 429 answer asks to wait: its reset or Retry-After, else a default.

    Retry-After may also be an HTTP date, counted from `now` (epoch seconds); one that is past
    asks for no wait.
    """
    waits = []
    for name in ("x-ratelimit-reset", "retry-after"):
        value = headers.get(name, "")
        try:
            seconds = float(value)
        except ValueError:
            until = _date(value) if name == "retry-after" else None
            if until is None:
                continue
            seconds = max(0.0, until - now)
        if math.isfinite(seconds) and seconds >= 0:
            waits.append(min(seconds, MAX_BUSY_S))
    return max(waits, default=BUSY_UNSAID_S)


def _seconds(headers: httpx.Headers, name: str) -> float | None:
    """Return a header's value as seconds (a number that is not negative), or None."""
    try:
        seconds = float(headers.get(name, ""))
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _date(value: str) -> float | None:
    """Return an HTTP date as epoch seconds, or None when `value` is not a date."""
    try:
        when = email.utils.parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    return (when.replace(tzinfo=UTC) if when.tzinfo is None else when).timestamp()


def _data(body: bytes) -> list[dict[str, Any]]:
    """Return the `data` list of an answer's body.

    Raises:
        RedditUnavailableError: the body is not JSON, or holds no such list.
    """
    try:
        data = obj(json.loads(body)).get("data")
    except (ValueError, RecursionError) as exc:
        msg = _SAID["unreadable"]
        raise RedditUnavailableError(msg) from exc
    if not isinstance(data, list):
        msg = _SAID["unreadable"]
        raise RedditUnavailableError(msg)
    return objs(cast("list[object]", data))


@dataclass(frozen=True, slots=True)
class Post:
    """A Reddit post as the archive holds it."""

    id: str
    subreddit: str
    title: str
    score: int
    comments: int
    body: str


@dataclass(frozen=True, slots=True)
class Comment:
    """A top-level comment and its score."""

    score: int
    body: str


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


class ArcticShift:
    """The archive's read-only API."""

    def __init__(  # ruff: ignore[too-many-parameters] - the clock, sleep and wall are test seams
        self,
        http: httpx.Client | None = None,
        *,
        factory: Callable[[], httpx.Client] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
        wall: Callable[[], float] = time.time,
        gap: float = REQUEST_GAP_S,
    ) -> None:
        """Use `http` (tests) or a client `factory` makes on first use (no socket while idle).

        `clock` and `sleep` time a busy or failing archive and the pause between requests (`gap`
        seconds), and `wall` reads the dates it names (tests).
        """
        super().__init__()
        self._http = http
        self._lock = threading.Lock()
        self._factory = factory or httpx.Client
        self._clock = clock
        self._sleep = sleep
        self._wall = wall
        # By path, each look-up on its own: until when it is left alone, and the failure that
        # is why ("" for one the archive said it is busy for).
        self._left_alone: dict[str, tuple[float, str]] = {}
        self._gap = gap
        # When the next request may start, whichever thread asks (its own lock: a wait for it
        # never holds up the other state).
        self._pace_lock = threading.Lock()
        self._next_at = float("-inf")
        # By post id: until when the entry stands, and what the archive said.
        self._posts_seen: OrderedDict[str, tuple[float, Post]] = OrderedDict()
        self._comments_seen: OrderedDict[str, tuple[float, list[Comment]]] = OrderedDict()

    def _get(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the `data` of the archive's answer, waiting once for one busy only for a moment.

        A look-up that was refused or failed is left alone for a while, without a request.

        Raises:
            RedditBusyError: the archive asked to be left alone for longer, now or earlier.
            RedditUnavailableError: it did not answer, or answered something unusable, now or
                a moment ago.
        """
        with self._lock:  # one client, however many look-ups start at once
            if self._http is None:
                self._http = self._factory()
            http = self._http
        left, why = self._alone_for(path)
        if left > 0:
            if not why:
                raise RedditBusyError(left)
            msg = _SAID["left_alone"].format(why=why, seconds=math.ceil(left))
            raise RedditUnavailableError(msg)
        try:
            return self._ask(http, path, params)
        except RedditBusyError as exc:
            self._leave(path, exc.seconds)
            raise
        except RedditUnavailableError as exc:
            self._leave(path, BUSY_UNSAID_S, str(exc))
            raise

    def _alone_for(self, path: str) -> tuple[float, str]:
        """Return the seconds `path` is still left alone for (0 for none), and the failure why."""
        with self._lock:
            until, why = self._left_alone.get(path, (float("-inf"), ""))
        return max(until - self._clock(), 0.0), why

    def _pause(self) -> float:
        """Return the seconds until the next request may start."""
        with self._pace_lock:
            return max(self._next_at - self._clock(), 0.0)

    def _asked_elsewhere(self) -> None:
        """Count a request that was not paced here toward the next one's pause."""
        with self._pace_lock:
            self._next_at = max(self._next_at, self._clock() + self._gap)

    def _ask(self, http: httpx.Client, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Send the look-up, once more after a short wait it asks for, and read the answer.

        Raises:
            RedditBusyError: it is busy, and for long or still after the wait.
            RedditUnavailableError: it did not answer, or answered something unusable.
        """
        status, body, wait = self._fetch(http, path, params)
        busy = status == HTTPStatus.TOO_MANY_REQUESTS
        if busy and wait <= SHORT_BUSY_S:
            # A reset of zero can mean many callers are about to retry together.
            wait = max(wait, REQUEST_GAP_S + secrets.randbelow(500) / 1000)
            if self._claim(path, wait):
                self._sleep(wait)
                status, body, wait = self._fetch(http, path, params, paced=False)
                if status == HTTPStatus.TOO_MANY_REQUESTS:
                    wait = max(wait, BUSY_UNSAID_S)
        if status == HTTPStatus.TOO_MANY_REQUESTS:
            raise RedditBusyError(wait)
        if status != HTTPStatus.OK:
            msg = _SAID["error"].format(status=status)
            raise RedditUnavailableError(msg)
        return _data(body)

    def _claim(self, path: str, wait: float) -> bool:
        """Take on the short wait a busy `path` asks for, unless it is being left alone already.

        One caller waits and asks again; any other is told it is busy meanwhile.
        """
        with self._lock:
            now = self._clock()
            if self._left_alone.get(path, (now, ""))[0] > now:
                return False
            self._left_alone[path] = now + wait, ""
            return True

    def _leave(self, path: str, seconds: float, why: str = "") -> None:
        """Leave `path` alone for `seconds` from now; a longer wait already set stands."""
        with self._lock:
            until = self._clock() + seconds
            if until > self._left_alone.get(path, (float("-inf"), ""))[0]:
                self._left_alone[path] = until, why

    def _pace(self) -> None:
        """Wait until this request may start: `gap` seconds after the one before it."""
        with self._pace_lock:
            now = self._clock()
            at = max(now, self._next_at)
            self._next_at = at + self._gap
        if at > now:
            self._sleep(at - now)

    def _spent(self, headers: httpx.Headers) -> None:
        """Hold the next request back until the limit resets when an answer says none is left.

        Never for longer than `SHORT_BUSY_S`: a limit that resets later is met as a 429 would be.
        """
        remaining = _seconds(headers, "x-ratelimit-remaining")
        reset = _seconds(headers, "x-ratelimit-reset")
        if remaining is None or remaining >= 1 or reset is None:
            return
        with self._pace_lock:
            self._next_at = max(self._next_at, self._clock() + min(reset, SHORT_BUSY_S))

    def _fetch(
        self, http: httpx.Client, path: str, params: dict[str, Any], *, paced: bool = True
    ) -> tuple[int, bytes, float]:
        """Return the status, the body of an OK answer, and how long a 429 asks to wait.

        Requests are paced (`_pace`), except the one that follows the wait an answer asked for,
        which only counts toward the next one's pause.

        Raises:
            RedditUnavailableError: the archive did not answer, or its answer was too large.
        """
        if paced:
            self._pace()
        else:
            self._asked_elsewhere()
        try:
            with http.stream("GET", f"{API}{path}", params=params) as response:
                status = response.status_code
                self._spent(response.headers)
                body = read_capped(response) if status == HTTPStatus.OK else b""
                wait = (
                    _busy_for(response.headers, self._wall())
                    if status == HTTPStatus.TOO_MANY_REQUESTS
                    else 0.0
                )
        except httpx.HTTPError as exc:
            msg = _SAID["down"]
            raise RedditUnavailableError(msg) from exc
        except ValueError as exc:
            msg = _SAID["large"]
            raise RedditUnavailableError(msg) from exc
        return status, body, wait

    def _remembered[T](self, seen: OrderedDict[str, tuple[float, T]], key: str) -> T | None:
        """Return what `seen` holds for `key` when it is not older than `CACHE_S`."""
        with self._lock:
            entry = seen.get(key)
            if entry is None:
                return None
            if self._clock() >= entry[0]:
                del seen[key]
                return None
            return entry[1]

    def _remember[T](self, seen: OrderedDict[str, tuple[float, T]], key: str, value: T) -> None:
        """Keep `value` for `key` for `CACHE_S`, the oldest entries out first past `MAX_CACHED`."""
        with self._lock:
            seen[key] = self._clock() + CACHE_S, value
            seen.move_to_end(key)
            while len(seen) > MAX_CACHED:
                seen.popitem(last=False)

    def posts(self, ids: list[str]) -> dict[str, Post]:
        """Return the archived posts among `ids` (base-36 post ids), keyed by id.

        A post read in the last `CACHE_S` is not asked for again. A failing archive raises
        `RedditUnavailableError`.
        """
        wanted = [i for i in dict.fromkeys(ids) if POST_ID.fullmatch(i)][:MAX_IDS]
        if not wanted:
            return {}
        found: dict[str, Post] = {}
        for post_id in wanted:
            if (known := self._remembered(self._posts_seen, post_id)) is not None:
                found[post_id] = known
        missing = [i for i in wanted if i not in found]
        if not missing:
            return found
        for post in self._read_posts(missing):
            found[post.id] = post
            self._remember(self._posts_seen, post.id, post)
        return found

    def _read_posts(self, ids: list[str]) -> list[Post]:
        """Ask the archive for the posts `ids`."""
        return [
            Post(
                str(item["id"]),
                str(item["subreddit"]),
                _text(item.get("title")),
                _int(item.get("score")),
                _int(item.get("num_comments")),
                _text(item.get("selftext")),
            )
            for item in self._get("/posts/ids", {"ids": ",".join(ids)})
            if str(item.get("id") or "") in ids
            and SUBREDDIT.fullmatch(str(item.get("subreddit") or ""))
        ]

    def top_comments(self, post_id: str, limit: int) -> list[Comment]:
        """Return the post's `limit` highest-scored top-level comments, best first.

        One `/comments/tree` request reads the whole thread (it is the archive's own call for it),
        and its comments are not asked for again for `CACHE_S`. A failing archive raises
        `RedditUnavailableError`.
        """
        if not POST_ID.fullmatch(post_id):
            return []
        if (known := self._remembered(self._comments_seen, post_id)) is not None:
            return known[:limit]
        comments = self._read_comments(post_id)
        self._remember(self._comments_seen, post_id, comments)
        return comments[:limit]

    def _read_comments(self, post_id: str) -> list[Comment]:
        """Ask the archive for a post's top-level comments, best first."""
        tree = self._get("/comments/tree", {"link_id": post_id, "limit": COMMENT_FETCH})
        comments = [
            Comment(_int(data.get("score")), _text(data.get("body")))
            for data in (obj(node.get("data")) for node in tree if node.get("kind") == "t1")
            if _text(data.get("body")) not in {"", "[deleted]", "[removed]"}
        ]
        comments.sort(key=lambda c: c.score, reverse=True)
        return comments
