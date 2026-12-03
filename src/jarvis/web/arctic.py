"""Reads Reddit posts and comments from the Arctic Shift archive (Reddit refuses automated clients).

The archive is a third-party copy of public Reddit, free and without login (docs/adr/0007); it can
lag behind Reddit by a little. Every title, body and comment is someone else's text.
"""

import email.utils
import json
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast

import httpx

from jarvis.jsonutil import obj, objs
from jarvis.web.guard import read_capped

if TYPE_CHECKING:
    from collections.abc import Callable

API = "https://arctic-shift.photon-reddit.com/api"
POST_ID = re.compile(r"[a-z0-9]{1,12}")
SUBREDDIT = re.compile(r"[A-Za-z0-9_]{2,21}")
MAX_IDS = 10
COMMENT_FETCH = 40
# The archive answers 429 when it is read too often (by anyone: it is shared), with the seconds
# until it frees up in `x-ratelimit-reset`. One that frees up this soon is waited for, once.
SHORT_BUSY_S = 3.0
BUSY_UNSAID_S = 30.0  # how long one that does not say, or one that failed, is left alone
MAX_BUSY_S = 300.0


class RedditUnavailableError(Exception):
    """The archive did not answer, or answered something unusable."""


class RedditBusyError(RedditUnavailableError):
    """The archive asked to be left alone for `seconds`; that look-up is not asked again before."""

    def __init__(self, seconds: float) -> None:
        """Say how long the archive is busy for, in whole seconds."""
        self.seconds = max(1, math.ceil(seconds))
        super().__init__(
            "the Reddit archive is busy (it limits how often it is read) for about "
            f"{self.seconds} seconds more"
        )


def _busy_for(headers: httpx.Headers, now: float) -> float:
    """Return how long a 429 answer asks to wait: its reset or Retry-After, else a default.

    Retry-After may also be an HTTP date, counted from `now` (epoch seconds); one that is past
    asks for no wait.
    """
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
            return min(seconds, MAX_BUSY_S)
    return BUSY_UNSAID_S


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
        msg = "the Reddit archive's answer could not be read"
        raise RedditUnavailableError(msg) from exc
    if not isinstance(data, list):
        msg = "the Reddit archive's answer could not be read"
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

    def __init__(
        self,
        http: httpx.Client | None = None,
        *,
        factory: Callable[[], httpx.Client] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
        wall: Callable[[], float] = time.time,
    ) -> None:
        """Use `http` (tests) or a client `factory` makes on first use (no socket while idle).

        `clock` and `sleep` time a busy or failing archive and `wall` reads the dates it names
        (tests).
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
            until, why = self._left_alone.get(path, (float("-inf"), ""))
            left = until - self._clock()
        if left > 0:
            if not why:
                raise RedditBusyError(left)
            msg = f"{why}, so it is left alone for about {math.ceil(left)} seconds more"
            raise RedditUnavailableError(msg)
        try:
            return self._ask(http, path, params)
        except RedditBusyError as exc:
            self._leave(path, exc.seconds)
            raise
        except RedditUnavailableError as exc:
            self._leave(path, BUSY_UNSAID_S, str(exc))
            raise

    def _ask(self, http: httpx.Client, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Send the look-up, once more after a short wait it asks for, and read the answer.

        Raises:
            RedditBusyError: it is busy, and for long or still after the wait.
            RedditUnavailableError: it did not answer, or answered something unusable.
        """
        status, body, wait = self._fetch(http, path, params)
        busy = status == HTTPStatus.TOO_MANY_REQUESTS
        if busy and wait <= SHORT_BUSY_S and self._claim(path, wait):
            self._sleep(wait)
            status, body, wait = self._fetch(http, path, params)
        if status == HTTPStatus.TOO_MANY_REQUESTS:
            raise RedditBusyError(wait)
        if status != HTTPStatus.OK:
            msg = f"the Reddit archive gave an error (HTTP {status})"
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

    def _fetch(
        self, http: httpx.Client, path: str, params: dict[str, Any]
    ) -> tuple[int, bytes, float]:
        """Return the status, the body of an OK answer, and how long a 429 asks to wait.

        Raises:
            RedditUnavailableError: the archive did not answer, or its answer was too large.
        """
        try:
            with http.stream("GET", f"{API}{path}", params=params) as response:
                status = response.status_code
                body = read_capped(response) if status == HTTPStatus.OK else b""
                wait = (
                    _busy_for(response.headers, self._wall())
                    if status == HTTPStatus.TOO_MANY_REQUESTS
                    else 0.0
                )
        except httpx.HTTPError as exc:
            msg = "the Reddit archive didn't answer"
            raise RedditUnavailableError(msg) from exc
        except ValueError as exc:
            msg = "the Reddit archive's answer was too large"
            raise RedditUnavailableError(msg) from exc
        return status, body, wait

    def posts(self, ids: list[str]) -> dict[str, Post]:
        """Return the archived posts among `ids` (base-36 post ids), keyed by id.

        A failing archive raises `RedditUnavailableError`.
        """
        wanted = [i for i in dict.fromkeys(ids) if POST_ID.fullmatch(i)][:MAX_IDS]
        if not wanted:
            return {}
        found: dict[str, Post] = {}
        for item in self._get("/posts/ids", {"ids": ",".join(wanted)}):
            post_id = str(item.get("id") or "")
            subreddit = str(item.get("subreddit") or "")
            if post_id not in wanted or not SUBREDDIT.fullmatch(subreddit):
                continue
            found[post_id] = Post(
                post_id,
                subreddit,
                _text(item.get("title")),
                _int(item.get("score")),
                _int(item.get("num_comments")),
                _text(item.get("selftext")),
            )
        return found

    def top_comments(self, post_id: str, limit: int) -> list[Comment]:
        """Return the post's `limit` highest-scored top-level comments, best first.

        A failing archive raises `RedditUnavailableError`.
        """
        if not POST_ID.fullmatch(post_id):
            return []
        tree = self._get("/comments/tree", {"link_id": post_id, "limit": COMMENT_FETCH})
        comments = [
            Comment(_int(data.get("score")), _text(data.get("body")))
            for data in (obj(node.get("data")) for node in tree if node.get("kind") == "t1")
            if _text(data.get("body")) not in {"", "[deleted]", "[removed]"}
        ]
        comments.sort(key=lambda c: c.score, reverse=True)
        return comments[:limit]
