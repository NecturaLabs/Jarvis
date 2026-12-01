"""Reads Reddit posts and comments from the Arctic Shift archive (Reddit refuses automated clients).

The archive is a third-party copy of public Reddit, free and without login (docs/adr/0007); it can
lag behind Reddit by a little. Every title, body and comment is someone else's text.
"""

import json
import math
import re
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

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
SHORT_BUSY_S = 2.0
BUSY_UNSAID_S = 30.0  # how long one that does not say is left alone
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


def _busy_for(headers: httpx.Headers) -> float:
    """Return how long a 429 answer asks to wait: its reset or Retry-After, else a default."""
    for name in ("x-ratelimit-reset", "retry-after"):
        try:
            seconds = float(headers.get(name, ""))
        except ValueError:
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return min(seconds, MAX_BUSY_S)
    return BUSY_UNSAID_S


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
    ) -> None:
        """Use `http` (tests) or a client `factory` makes on first use (no socket while idle).

        `clock` and `sleep` time a busy archive (tests).
        """
        super().__init__()
        self._http = http
        self._lock = threading.Lock()
        self._factory = factory or httpx.Client
        self._clock = clock
        self._sleep = sleep
        self._busy_until: dict[str, float] = {}  # by path: each is limited on its own

    def _get(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the `data` of the archive's answer, waiting once for one busy only for a moment.

        Raises:
            RedditBusyError: the archive asked to be left alone for longer, now or earlier.
            RedditUnavailableError: it did not answer, or answered something unusable.
        """
        with self._lock:  # one client, however many look-ups start at once
            if self._http is None:
                self._http = self._factory()
            http = self._http
            left = self._busy_until.get(path, float("-inf")) - self._clock()
        if left > 0:
            raise RedditBusyError(left)
        status, body, wait = self._fetch(http, path, params)
        if status == HTTPStatus.TOO_MANY_REQUESTS and wait <= SHORT_BUSY_S:
            self._sleep(wait)
            status, body, wait = self._fetch(http, path, params)
        if status == HTTPStatus.TOO_MANY_REQUESTS:
            with self._lock:
                until = self._clock() + wait
                self._busy_until[path] = max(self._busy_until.get(path, until), until)
            raise RedditBusyError(wait)
        if status != HTTPStatus.OK:
            msg = f"the Reddit archive gave an error (HTTP {status})"
            raise RedditUnavailableError(msg)
        try:
            return objs(obj(json.loads(body)).get("data"))
        except ValueError as exc:
            msg = "the Reddit archive's answer could not be read"
            raise RedditUnavailableError(msg) from exc

    @staticmethod
    def _fetch(http: httpx.Client, path: str, params: dict[str, Any]) -> tuple[int, bytes, float]:
        """Return the status, the body of an OK answer, and how long a 429 asks to wait.

        Raises:
            RedditUnavailableError: the archive did not answer, or its answer was too large.
        """
        try:
            with http.stream("GET", f"{API}{path}", params=params) as response:
                status = response.status_code
                body = read_capped(response) if status == HTTPStatus.OK else b""
                wait = (
                    _busy_for(response.headers) if status == HTTPStatus.TOO_MANY_REQUESTS else 0.0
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
