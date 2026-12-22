"""A small Spotify Web API client: playback, search, library and devices.

A request whose result is unknown (a failure after it may have been sent) raises
`UncertainOutcomeError` and is never replayed. Reads are retried once on a transient failure;
a rate limit is waited out only when it is short. Quota errors are reported, never looped on.
"""

import email.utils
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from itertools import starmap
from typing import TYPE_CHECKING, Any, Final, cast

import httpx

from jarvis import contract, wording
from jarvis.jsonutil import obj, objs
from jarvis.operations import UncertainOutcomeError
from jarvis.policy import Origin
from jarvis_host.spotify.errors import (
    LIMITS,
    LOGIN_AGAIN,
    NoDeviceError,
    SpotifyAuthError,
    SpotifyError,
    SpotifyLoginExpired,
    say,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.spotify.auth import TokenStore

log = logging.getLogger(__name__)

API: Final = contract.SPOTIFY["api"]
SEARCH_LIMIT: Final[int] = LIMITS["search_page"]
PLAYLIST_PAGE: Final[int] = LIMITS["playlist_page"]
MAX_PLAYLISTS: Final[int] = LIMITS["playlists"]
SAVED_PAGE: Final[int] = LIMITS["saved_page"]  # saved tracks Spotify returns in a page at most
RETRY_DELAY_S: Final[float] = LIMITS["retry_delay_s"]
MAX_RETRY_AFTER_S: Final[float] = LIMITS["max_retry_after_s"]
DEFAULT_RETRY_AFTER_S: Final[float] = LIMITS["default_retry_after_s"]
# Calls pause this long after a 429 that gave no usable wait, or one for a used-up quota.
UNKNOWN_BLOCK_S: Final[float] = LIMITS["unknown_block_s"]
QUOTA_BLOCK_S: Final[float] = LIMITS["quota_block_s"]
# However long a 429 asks for, nothing is held back longer than this; the next request after it
# goes out as a probe (a 429 again blocks for another hour at most).
MAX_BLOCK_S: Final[float] = LIMITS["max_block_s"]
_MINUTE_S = 60
_HOUR_S = 3600
LIBRARY_TTL_S = 6 * 3600.0
_LIBRARY_RETRY_S = LIMITS["library_retry_s"]
_TIMEOUT = httpx.Timeout(LIMITS["silence_s"], connect=LIMITS["connect_s"])
# (part, path, parameters, keys to descend before `items`)
_LIBRARY_PARTS: Final[tuple[tuple[str, str, dict[str, Any], tuple[str, ...]], ...]] = tuple(
    (part["part"], part["path"], part["query"], (part["inside"],) if part["inside"] else ())
    for part in contract.SPOTIFY["library"]
)
_DETAIL_CHARS = LIMITS["detail"]
_REASON = re.compile(r"[A-Z_]{1,40}")
_NO_DEVICE = "NO_ACTIVE_DEVICE"
# Spotify's 403 "Player command failed: Restriction violated": what plays now does not allow the
# command (shuffle or previous in some contexts, a track the device cannot seek). Its reason is a
# bare "UNKNOWN", so the message is the only sign.
_RESTRICTED = "restriction violated"
_QUOTA = "QUOTA_EXCEEDED"
_GATEWAY_ERRORS = frozenset(
    {HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.GATEWAY_TIMEOUT}
)
# A gateway gives up on the server behind it with these; that server may still have run the command.
_UPSTREAM_TIMEOUTS = frozenset({HTTPStatus.BAD_GATEWAY, HTTPStatus.GATEWAY_TIMEOUT})
# Failures after which a request may already have reached Spotify.
_MAY_HAVE_BEEN_SENT = (
    httpx.ReadTimeout,
    httpx.ReadError,
    httpx.RemoteProtocolError,
    httpx.WriteError,
    httpx.WriteTimeout,
    httpx.DecodingError,
)


@dataclass(frozen=True, slots=True)
class Device:
    """A Spotify Connect device."""

    id: str
    name: str
    type: str
    is_active: bool


@dataclass(frozen=True, slots=True)
class SearchPage:
    """One page of search hits: the real items, and how many entries Spotify returned.

    Spotify may return null entries; `returned` counts them, so the next page starts at
    `offset + returned`.
    """

    items: list[dict[str, Any]]
    returned: int


@dataclass(slots=True)
class _LibraryCache:
    parts: dict[str, list[dict[str, Any]]] = field(default_factory=dict[str, list[dict[str, Any]]])
    result: dict[str, list[dict[str, Any]]] | None = None
    loaded_at: float | None = None
    retry_after: float = (
        0.0  # after a load in which every part failed: nothing is asked before this
    )


def isrc_of(track: dict[str, Any]) -> str:
    """Return the code of the recording a track holds (its ISRC), "" when Spotify gives none."""
    code = track.get("external_ids")
    code = code.get("isrc") if isinstance(code, dict) else None
    return code.strip().upper() if isinstance(code, str) else ""


class SpotifyApi:
    """Calls the Web API with the owner's token."""

    def __init__(
        self,
        tokens: TokenStore,
        http: httpx.Client | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        library_ttl_s: float = LIBRARY_TTL_S,
    ) -> None:
        """Use `tokens` for auth; `http`, `sleep` and `clock` are injectable for tests.

        `library_ttl_s` is how long `library()` keeps its answer.
        """
        super().__init__()
        self._tokens = tokens
        self._my_id = ""
        self._http = http or httpx.Client(
            base_url=API, http2=True, timeout=_TIMEOUT, trust_env=False
        )
        self._sleep = sleep
        self._clock = clock
        self._library_ttl_s = library_ttl_s
        self._library = _LibraryCache()
        # After a 429 nothing is sent until this time (on `clock`); `_blocked_quota` says why.
        self._blocked_until = 0.0
        self._blocked_quota = False

    def ensure_login(self) -> None:
        """Make sure there is a valid access token, refreshing it if it is about to expire.

        It fails with `SpotifyAuthError` when there is no usable login or the refresh fails
        (`SpotifyLoginExpired` when Spotify no longer accepts the stored one).
        """
        self._tokens.access_token()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> object:
        """Send one request, refreshing the token once on 401.

        A GET is retried once on a transport error or a 502, 503 or 504. A 429 is retried once
        when Spotify says to wait two seconds or less (it was not executed); a longer or unknown
        wait or an exhausted quota is reported, and nothing is sent until that wait is over. A
        mutating request that failed after it may have been sent (a transport failure, an
        unreadable answer, a 502 or a 504) raises `UncertainOutcomeError` and is never replayed.

        Raises:
            SpotifyError: Spotify answered with an error (`NoDeviceError` when no device is
                active), a quota limit or could not be reached.
            UncertainOutcomeError: a mutating request failed after it may have been sent.
            SpotifyLoginExpired: Spotify rejected the login even after a token refresh.
        """
        self._refuse_while_blocked()
        read = method == "GET"
        force = refreshed = retried = waited = False
        while True:
            token = self._tokens.access_token(force_refresh=force)
            force = False
            try:
                response = self._http.request(
                    method,
                    path,
                    params=params,
                    json=json,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.HTTPError as exc:
                if read and not retried:
                    retried = True
                    self._sleep(RETRY_DELAY_S)
                    continue
                raise self._transport_failure(method, path, exc, read=read) from exc
            status = response.status_code
            if status == HTTPStatus.UNAUTHORIZED:
                if refreshed:
                    log.warning(
                        "Spotify %s %s: 401 again after a token refresh", method, _place(path)
                    )
                    msg = say("login", "rejected", step=LOGIN_AGAIN)
                    raise SpotifyLoginExpired(msg, status=status)
                refreshed = force = True
                continue
            if read and not retried and status in _GATEWAY_ERRORS:
                retried = True
                self._sleep(RETRY_DELAY_S)
                continue
            if status == HTTPStatus.TOO_MANY_REQUESTS:
                wait = self._rate_limit_wait(method, path, response)
                if wait is None or waited or wait > MAX_RETRY_AFTER_S:
                    self._block(UNKNOWN_BLOCK_S if wait is None else wait)
                    raise SpotifyError(self._limit_message(wait), status=status)
                waited = True
                self._sleep(wait)
                continue
            if not read and status in _UPSTREAM_TIMEOUTS:
                log.warning(
                    "Spotify %s %s: %s after the command was sent", method, _place(path), status
                )
                raise UncertainOutcomeError(say("request", "uncertain"))
            return self._parse(method, path, response)

    @staticmethod
    def _transport_failure(
        method: str, path: str, exc: httpx.HTTPError, *, read: bool
    ) -> SpotifyError | UncertainOutcomeError:
        log.warning("Spotify %s %s failed: %s", method, _place(path), type(exc).__name__)
        if not read and isinstance(exc, _MAY_HAVE_BEEN_SENT):
            return UncertainOutcomeError(say("request", "uncertain"))
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            return SpotifyError(say("request", "unreachable"))
        if isinstance(exc, httpx.TimeoutException):
            return SpotifyError(say("request", "slow"))
        return SpotifyError(say("request", "failed"))

    @staticmethod
    def _error_info(response: httpx.Response) -> tuple[str, str]:
        """Return Spotify's error `reason` (a bare code) and `message` (untrusted text)."""
        try:
            error = obj(obj(response.json()).get("error"))
        except ValueError:
            return "", ""
        reason, message = error.get("reason"), error.get("message")
        code = reason if isinstance(reason, str) and _REASON.fullmatch(reason) else ""
        return code, message[:_DETAIL_CHARS] if isinstance(message, str) else ""

    @staticmethod
    def _limit_message(wait: float | None) -> str:
        """Say how long to wait after a 429 that is not retried, or that it is unknown."""
        if wait is None:
            return say("request", "limit_unknown", step=wording.NO_RETRY)
        return say("request", "limit", wait=wait_words(wait), step=wording.NO_RETRY)

    def _block(self, seconds: float, *, quota: bool = False) -> None:
        """Send nothing to Spotify for `seconds` (after a 429)."""
        self._blocked_until = self._clock() + seconds
        self._blocked_quota = quota

    def held(self) -> tuple[float, bool] | None:
        """For how long nothing may be sent, and whether the quota is why; None when free."""
        left = self._blocked_until - self._clock()
        return (left, self._blocked_quota) if left > 0 else None

    def hold(self, seconds: float, *, quota: bool) -> None:
        """Send nothing for `seconds`: Spotify said so to someone who asked with this login."""
        if self._clock() + seconds > self._blocked_until:
            self._block(seconds, quota=quota)

    def _refuse_while_blocked(self) -> None:
        """Refuse a call before the wait Spotify asked for is over, without sending anything.

        Raises:
            SpotifyError: the same limit error the 429 itself raised.
        """
        remaining = self._blocked_until - self._clock()
        if remaining <= 0:
            return
        if self._blocked_quota:
            msg = say("request", "quota", step=wording.NO_RETRY)
            raise SpotifyError(msg, status=HTTPStatus.TOO_MANY_REQUESTS, reason=_QUOTA)
        raise SpotifyError(self._limit_message(remaining), status=HTTPStatus.TOO_MANY_REQUESTS)

    def _rate_limit_wait(self, method: str, path: str, response: httpx.Response) -> float | None:
        """Return how long Spotify wants us to wait after a 429, or None when it said something odd.

        A missing or unreadable header means a short default wait; a number that is negative or
        not finite (`inf`, `nan`) is an unknown wait; a date is the time from now until then. No
        wait is longer than `MAX_BLOCK_S`.

        Raises:
            SpotifyError: the 429 says the developer quota is used up; waiting will not help.
        """
        reason, _message = self._error_info(response)
        log.warning("Spotify %s %s: 429 %s", method, _place(path), reason)
        if reason == _QUOTA:
            self._block(QUOTA_BLOCK_S, quota=True)
            msg = say("request", "quota", step=wording.NO_RETRY)
            raise SpotifyError(msg, status=response.status_code, reason=reason)
        wait = _retry_after(response.headers.get("Retry-After"))
        return None if wait is None else min(wait, MAX_BLOCK_S)

    def _parse(self, method: str, path: str, response: httpx.Response) -> object:
        status = response.status_code
        if status >= HTTPStatus.BAD_REQUEST:
            reason, message = self._error_info(response)
            log.warning("Spotify %s %s: %s %s", method, _place(path), status, reason)
            no_device = reason == _NO_DEVICE or (
                status == HTTPStatus.NOT_FOUND
                and (_NO_DEVICE in response.text or "no active device" in message.casefold())
            )
            if no_device:
                msg = say("request", "no_device")
                raise NoDeviceError(msg, status=status, reason=reason)
            if status == HTTPStatus.FORBIDDEN and _RESTRICTED in message.casefold():
                raise SpotifyError(say("request", "restricted"), status=status, reason=reason)
            if message:
                msg = say("request", "refused", message=message)
                raise SpotifyError(msg, origin=Origin.SPOTIFY, status=status, reason=reason)
            msg = say("request", "undone")
            raise SpotifyError(msg, status=status, reason=reason)
        if status == HTTPStatus.NO_CONTENT or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def granted(self, *scopes: str) -> bool | None:
        """Whether the stored login was granted every one of `scopes`; None when not known."""
        have = self._tokens.granted()
        return None if have is None else set(scopes) <= have

    def has_login(self) -> bool:
        """Whether a login file is stored (a file read; nothing is sent to Spotify)."""
        return self._tokens.has_login()

    def my_id(self) -> str:
        """Return the owner's Spotify user id (asked once, then kept)."""
        if not self._my_id:
            self._my_id = str(obj(self.request("GET", "/me")).get("id") or "")
        return self._my_id

    def devices(self) -> list[Device]:
        """Return the owner's Spotify Connect devices."""
        data = obj(self.request("GET", "/me/player/devices"))
        return [
            Device(
                str(d.get("id") or ""),
                str(d.get("name", "")),
                str(d.get("type", "")),
                bool(d.get("is_active")),
            )
            for d in objs(data.get("devices"))
            if d.get("id") and not d.get("is_restricted")
        ]

    def transfer(self, device_id: str, *, play: bool) -> None:
        """Move playback to `device_id`, starting it or not."""
        self.request("PUT", "/me/player", json={"device_ids": [device_id], "play": play})

    def player(self) -> dict[str, Any] | None:
        """Return the playback state, or None when nothing is playing anywhere.

        Podcast episodes are included: without `additional_types` Spotify sends a null `item`.
        """
        state = obj(self.request("GET", "/me/player", params={"additional_types": "episode"}))
        return state or None

    def queue(self) -> list[dict[str, Any]]:
        """Return what is playing and queued, the playing item first (Spotify caps the list)."""
        data = obj(self.request("GET", "/me/player/queue"))
        current = obj(data.get("currently_playing"))
        return ([current] if current else []) + objs(data.get("queue"))

    def queued(self) -> list[dict[str, Any]]:
        """Return what is queued after what is playing (Spotify caps the list)."""
        return objs(obj(self.request("GET", "/me/player/queue")).get("queue"))

    def search_page(self, query: str, kind: str, *, offset: int = 0) -> SearchPage:
        """Return one page of items of one kind (track, album, artist, playlist).

        Spotify allows at most ten per page; callers that need more continue at
        `offset + returned`.
        """
        params = {"q": query, "type": kind, "limit": SEARCH_LIMIT, "offset": offset}
        raw = obj(self.request("GET", "/search", params=params))
        entries = obj(raw.get(f"{kind}s")).get("items")
        return SearchPage(objs(entries), _count(entries))

    def search(self, query: str, kind: str, *, offset: int = 0) -> list[dict[str, Any]]:
        """Return the items of one search page, without null entries."""
        return self.search_page(query, kind, offset=offset).items

    def my_playlists(self) -> list[dict[str, Any]]:
        """Return the owner's playlists, paging until there is no next page (up to 500)."""
        playlists: list[dict[str, Any]] = []
        offset = 0
        while len(playlists) < MAX_PLAYLISTS:
            params = {"limit": PLAYLIST_PAGE, "offset": offset}
            data = obj(self.request("GET", "/me/playlists", params=params))
            entries = data.get("items")
            playlists += objs(entries)
            if not data.get("next") or not entries:
                break
            offset += _count(entries)
        return playlists[:MAX_PLAYLISTS]

    def saved_tracks(self, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        """Return one page of the owner's saved ("liked") tracks, newest first, and how many.

        A page holds up to `SAVED_PAGE`, starting `offset` songs in.
        """
        params = {"limit": SAVED_PAGE, "offset": offset}
        data = obj(self.request("GET", "/me/tracks", params=params))
        tracks = [obj(item.get("track")) for item in objs(data.get("items"))]
        total = data.get("total")
        return [t for t in tracks if t.get("uri")], total if isinstance(total, int) else 0

    def _library_part(
        self, name: str, path: str, params: dict[str, Any], inside: tuple[str, ...]
    ) -> bool:
        """Fetch one part of the library; on a failure keep the previous good list.

        Raises:
            SpotifyAuthError: the login is gone, which no old list can paper over.
        """
        try:
            data = obj(self.request("GET", path, params=params))
        except SpotifyAuthError:
            raise
        except SpotifyError:
            return False
        for key in inside:
            data = obj(data.get(key))
        self._library.parts[name] = objs(data.get("items"))
        return True

    def library(self, *, max_age_s: float | None = None) -> dict[str, list[dict[str, Any]]]:
        """Return the owner's own artists, tracks and albums (top, followed, recently played).

        The answer is kept for `max_age_s` (default: the client's time to live); when one endpoint
        fails, the previous good list for that part is kept. After a load in which every part
        failed, nothing is asked again for a minute. A lost login is raised.
        """
        ttl = self._library_ttl_s if max_age_s is None else max_age_s
        cache, now = self._library, self._clock()
        if cache.result is not None and (
            now < cache.retry_after or (cache.loaded_at is not None and now - cache.loaded_at < ttl)
        ):
            return cache.result
        return self._load_library()[0]

    def reload_library(self) -> dict[str, list[dict[str, Any]]] | None:
        """Load the library now, whatever its age; None when no part of it could be loaded.

        A part that failed keeps its previous good list, as in `library`. A lost login is raised.
        """
        result, loaded = self._load_library()
        return result if loaded else None

    def _load_library(self) -> tuple[dict[str, list[dict[str, Any]]], bool]:
        """Fetch every part of the library; return it and whether any part loaded."""
        now = self._clock()
        cache = self._library
        loaded = any(list(starmap(self._library_part, _LIBRARY_PARTS)))
        parts = cache.parts
        recent = [obj(i.get("track")) for i in parts.get("recent", [])]
        tracks = [t for t in parts.get("top_tracks", []) + recent if t.get("uri")]
        artists = parts.get("top_artists", []) + parts.get("followed", [])
        artists += [a for t in tracks for a in objs(t.get("artists"))]
        albums = [obj(t.get("album")) for t in tracks]
        cache.result = {
            "artist": [a for a in artists if a.get("uri")],
            "track": tracks,
            "album": [a for a in albums if a.get("uri")],
        }
        if loaded:
            cache.loaded_at, cache.retry_after = now, 0.0
        else:  # keep what was loaded before; ask again in a minute, whatever age a caller allows
            cache.retry_after = now + _LIBRARY_RETRY_S
        return cache.result, loaded


def _place(path: str) -> str:
    """Return `path` for the log, without the ID of a playlist."""
    return re.sub(r"(?<=/playlists/)[^/]+", "{id}", path)


def wait_words(seconds: float) -> str:
    """Say a wait in seconds, minutes or hours, rounded up ("37 seconds", "5 minutes")."""
    whole = math.ceil(seconds)
    if whole < _MINUTE_S:
        count, unit = whole, "second"
    elif whole < _HOUR_S:
        count, unit = math.ceil(whole / _MINUTE_S), "minute"
    else:
        count, unit = math.ceil(whole / _HOUR_S), "hour"
    return f"{count} {unit}{'' if count == 1 else 's'}"


def _retry_after(header: str | None) -> float | None:
    """Read a `Retry-After` header (seconds or an HTTP date): None when it is an unknown wait.

    A missing or unreadable value is a short default wait; a date in the past is no wait.
    """
    if header is None:
        return DEFAULT_RETRY_AFTER_S
    try:
        wait = float(header)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(header)
        except TypeError, ValueError:
            return DEFAULT_RETRY_AFTER_S
        when = when.replace(tzinfo=UTC) if when.tzinfo is None else when
        wait = (when - datetime.now(UTC)).total_seconds()
        return max(wait, 0.0)
    return wait if math.isfinite(wait) and wait >= 0 else None


def _count(value: object) -> int:
    """Return how many entries a JSON list holds, null ones included."""
    return len(cast("list[object]", value)) if isinstance(value, list) else 0


def pick_device(devices: list[Device], preferred: str) -> Device | None:
    """Pick the preferred device by name, else the active one, else a computer, else any."""
    if not devices:
        return None
    if preferred:
        for device in devices:
            if device.name.casefold() == preferred.casefold():
                return device
    for device in devices:
        if device.is_active:
            return device
    for device in devices:
        if device.type.casefold() == "computer":
            return device
    return devices[0]
