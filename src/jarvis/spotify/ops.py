"""Spotify operations offered to the model. Names and metadata from Spotify are untrusted data."""

import difflib
import logging
import operator
import random
import re
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from jarvis import espeak, wording
from jarvis.jsonutil import obj, objs
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin
from jarvis.shortcuts import Shortcut
from jarvis.spotify.api import SAVED_PAGE, SEARCH_LIMIT, SpotifyApi, pick_device
from jarvis.spotify.errors import (
    LOGIN_AGAIN,
    NoDeviceError,
    SpotifyAuthError,
    SpotifyError,
    SpotifyLoginExpired,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import SpotifyConfig
    from jarvis.spotify.api import Device

log = logging.getLogger(__name__)

CLOSED = (
    "Spotify is not open on this PC. Ask the owner whether to open it, and on which workspace or "
    "in the background; never open it unasked."
)
PLAYLIST_TTL_S = 300.0
MAX_LISTED_PLAYLISTS = 100  # names a listing gives the model; the rest are counted
REFRESH_RETRY_S = 60.0
QUEUE_BUDGET_S = 30.0
LIKED_PAGES = 4  # pages of saved songs read to pick a play of liked songs from
RECENT_QUEUE_S = 30 * 60.0
# Once Spotify's own queue has been read, what Jarvis queued is remembered only for the song's
# length (this when Spotify gave none) plus a little for its queue to catch up.
SONG_S = 5 * 60.0
QUEUE_LAG_S = 60.0
ALREADY_QUEUED = "That song is already in the queue, so nothing was added."
QUEUED_LATELY = "That song was sent to the queue a few minutes ago, so nothing was added."
IN_QUEUE = "That is in the queue now. Don't queue it again in this request."
SAY_WHAT_TO_PLAY = "nothing was named to play. Ask the owner what to play."
PLAYLIST_CHANGES_OFF = (
    "changing playlists is switched off in Jarvis's settings (spotify.playlist_changes), so "
    "nothing changed"
)
NOTHING_PLAYING = "Nothing is playing."
_NOT_PLAYING = "nothing is playing"
NO_VOLUME_CONTROL = "this device does not allow volume control from here"
_VOLUME_DISALLOWED = "VOLUME_CONTROL_DISALLOW"
_NAMED_IN_REPLY = 5
_NO_ARGS: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}
MAX_SKIP = 10  # tracks one skip request may move by
_SKIP_ARGS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "count": {"type": "integer", "minimum": 1, "maximum": MAX_SKIP},
    },
    "additionalProperties": False,
}
_QUERY = {
    "type": "string",
    "minLength": 1,
    "maxLength": 120,
    "description": "What to search for, as said: only the title when an artist is named",
}
_ARTIST = {
    "type": "string",
    "maxLength": 120,
    "description": 'The artist, when the request names one ("the song X by Y": query X, artist Y)',
}
# Requests that mean one operation and need no model (matched in full, after `normalise`, which
# strips politeness, punctuation and the assistant's name; it also strips a trailing "now", so
# "what's playing right now" arrives as "whats playing right").
_PAUSE = Shortcut(r"(?:pause(?: it| the (?:music|song|playback))?|stop(?: the music| playing)?)")
_RESUME = Shortcut(
    r"(?:resume(?: the (?:music|playback))?|continue(?: playing)?|unpause|keep playing|play)"
)
_NEXT = Shortcut(
    r"(?:next(?: (?:song|track|one))?|skip(?: it| this(?: song| track| one)?)?"
    r"|play the next (?:song|track|one))"
)
_PREVIOUS = Shortcut(
    r"(?:previous(?: (?:song|track|one))?|go back (?:a|one) song"
    r"|play the previous (?:song|track|one))"
)
_SET_VOLUME = Shortcut(
    r"(?:(?:set|turn) (?:the )?)?volume (?:to )?(?P<percent>\d{1,3})(?: percent|%)?",
    lambda g: {"percent": int(g["percent"])},
)
_VOLUME_STEP = 10
_LOUDER = Shortcut(
    r"(?:volume up|turn (?:it|the volume) up|turn up the volume|(?:a bit |a little )?louder)",
    lambda _g: {"delta": _VOLUME_STEP},
)
_QUIETER = Shortcut(
    r"(?:volume down|turn (?:it|the volume) down|turn down the volume"
    r"|(?:a bit |a little )?quieter)",
    lambda _g: {"delta": -_VOLUME_STEP},
)
_SHUFFLE_ON = Shortcut(
    r"(?:shuffle on|turn on shuffle|turn shuffle on|enable shuffle)", lambda _g: {"on": True}
)
_SHUFFLE_OFF = Shortcut(
    r"(?:shuffle off|turn off shuffle|turn shuffle off|disable shuffle|stop shuffling)",
    lambda _g: {"on": False},
)
_NOW_PLAYING = Shortcut(
    r"(?:(?:whats|what is) (?:playing(?: right)?|this (?:song|track))"
    r"|what (?:song|track) is this|what am i listening to)"
)
_LIKE = Shortcut(
    r"(?:like this(?: song| track)?|save this (?:song|track)|i like this song"
    r"|add this song to my (?:library|liked songs))"
)
# A bracketed or trailing part that only says which version of a song this is.
_VERSION_PAREN = re.compile(
    r"\s*[(\[]\s*(?:live|remaster|\d{4}\b|feat\b|ft\b|featuring)[^)\]]*[)\]]", re.IGNORECASE
)
_FEATURING = re.compile(r"\s+(?:feat|ft|featuring)\b.*$", re.IGNORECASE)


def _names(item: dict[str, Any]) -> str:
    artists = ", ".join(str(a["name"]) for a in objs(item.get("artists")) if a.get("name"))
    name = str(item.get("name", "something"))
    return f"{name} by {artists}" if artists else name


MAX_SPOKEN_NAME = 100


def _spoken(name: object) -> str:
    """Return a name from Spotify or the model as one short line for a spoken question.

    Names are other people's text: a long or multi-line title must not turn the question into
    something else.
    """
    text = " ".join("".join(c if c.isprintable() else " " for c in str(name)).split())
    return text if len(text) <= MAX_SPOKEN_NAME else text[: MAX_SPOKEN_NAME - 1].rstrip() + "…"


def _play_what(kind: str, name: str) -> str:
    """Return what playing `name` of this kind is called in a question."""
    match kind:
        case "track":
            return name
        case "artist":
            return f"songs by {name}"
        case "genre":
            return f"some {name}"
        case _:
            return f"the {kind} {name}"


def _play_question(args: dict[str, Any]) -> str:
    """Return what a play request is about, naming the item `prepare_play` found."""
    if args["kind"] == "liked":
        return "play your liked songs"
    if args.get("found"):
        return f"play {_play_what(args['found'], _spoken(args['name']))}"
    return f"play {_play_what(args['kind'], _spoken(args['query']))}"


def _letters(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def similarity(heard: str, name: str) -> float:
    """Return how alike two names are by spelling (0..1), ignoring case, spaces and punctuation."""
    a, b = _letters(heard), _letters(name)
    return difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def likeness(heard: str, name: str) -> float:
    """Return how alike a heard name is to a real one (0..1), by spelling or by sound.

    Speech-to-text writes a name it does not know as words that sound like it ("flocks days"
    for "Phlox Daze", digits for a number said in words), which spelling alone misses; whichever
    of the two is closer counts.
    """
    a, b = espeak.sounds(heard), espeak.sounds(name)
    by_sound = difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0
    return max(similarity(heard, name), by_sound)


def best_match(
    heard: str, candidates: list[dict[str, Any]], threshold: float
) -> dict[str, Any] | None:
    """Return the candidate whose name is most like what was heard, if it is alike enough."""
    scored = [(similarity(heard, str(c.get("name", ""))), c) for c in candidates if c.get("uri")]
    if not scored:
        return None
    score, item = max(scored, key=operator.itemgetter(0))
    return item if score >= threshold else None


_NAME_LIKENESS = 0.7  # how alike a said device or playlist name must be to a real one
# Searches more when the first page holds nothing close: nothing is played that is unlike the
# request, so a wider look comes first (owner, 2026-12-02).
WIDER_SEARCHES = 3
WIDEN_BUDGET_S = 8.0  # the most the wider searches may add to a request
MIN_CONTAINED = 4  # letters a request needs before its being inside a name counts as alike
_NAME_TIE = 0.05  # names this near the best one are as good a match as it
_EXACT = 0.999  # a name said in full is never a tie
_LEADING_ARTICLE = re.compile(r"^(?:the|my|our)\s+", re.IGNORECASE)
MAX_SEEK_S = 6 * 3600  # the longest track or episode a position may point into
_MS = 1000
_PLAYLIST_ID = re.compile(r"[A-Za-z0-9]{1,64}")  # Spotify's base-62 ids
_UP_NEXT = 5  # queued songs named by now_playing(more=true)
SKIP_POLLS = 4  # how often the player is read for the new track after a skip
SKIP_SETTLE_S = 0.3  # the wait before each of those reads: Spotify updates a moment late
# After a play, the player is read for this long before the play is sent again: a device just
# woken can take a few seconds to start, and a play sent twice starts the song twice.
PLAY_POLLS = 10


def _named[T](heard: str, items: list[T], name: Callable[[T], str]) -> T | list[T] | None:
    """Return the item whose name is most like `heard` ("the kitchen speaker"), if alike enough.

    When the best two are about as alike as each other ("Bedroom 1" and "Bedroom 2" for "the
    bedroom") and neither is the name said in full, there is no best: the list of those close
    names comes back instead, so the owner can be asked rather than the list order deciding.
    Items with the same name are one choice.
    """
    said = _LEADING_ARTICLE.sub("", heard.strip())
    scored = [(likeness(said, name(item)), item) for item in items]
    if not scored:
        return None
    best = max(score for score, _item in scored)
    if best < _NAME_LIKENESS:
        return None
    if best >= _EXACT:
        return next(item for score, item in scored if score >= _EXACT)
    close = [item for score, item in scored if score >= best - _NAME_TIE]
    if len({name(item).casefold() for item in close}) == 1:
        return close[0]
    return sorted(close, key=lambda item: name(item).casefold())


def _which(close: list[str]) -> str:
    """Return the refusal that lists names alike enough to be what was said (Spotify's words)."""
    shown = [_spoken(n) for n in close[:_NAMED_IN_REPLY]]
    names = f"{', '.join(shown[:-1])} or {shown[-1]}"
    return f"that could be {names}"


def _clock(seconds: int) -> str:
    """Return a length of time as it is said: "1 minute 35 seconds"."""
    minutes, rest = divmod(seconds, 60)
    parts = [
        f"{count} {unit}{'' if count == 1 else 's'}"
        for count, unit in ((minutes, "minute"), (rest, "second"))
        if count
    ]
    return " ".join(parts) or "0 seconds"


def _seek_question(args: dict[str, Any]) -> str:
    if args.get("to_end"):
        return "jump to the end of this track"
    if "by_s" in args:
        by = int(args["by_s"])
        return f"skip ahead {_clock(by)}" if by >= 0 else f"go back {_clock(-by)}"
    to = int(args.get("to_s", 0))
    return "restart this track" if to == 0 else f"jump {_clock(to)} into this track"


_REPEAT_QUESTIONS = {
    "off": "turn repeat off",
    "track": "repeat this track",
    "context": "repeat the album or playlist",
}


def _volume_step(delta: int) -> str:
    """Return a volume step as a question: "turn the volume up by 10 percent"."""
    return f"turn the volume {'up' if delta >= 0 else 'down'} by {abs(delta)} percent"


def _queue_question(args: dict[str, Any]) -> str:
    """Return what a queue request is about: one song by its title, or several by an artist."""
    count = int(args.get("count", 1))
    if count == 1 and not args.get("random_order"):
        artist = _spoken(args["artist"]) if args.get("artist") else ""
        title = _spoken(args["query"])
        return f"queue {title} by {artist}" if artist else f"queue {title}"
    by = _spoken(args.get("artist") or args["query"])
    order = ", in random order" if args.get("random_order") else ""
    songs = "song" if count == 1 else "different songs"
    return f"queue {count} {songs} by {by}{order}"


def _library_question(args: dict[str, Any]) -> str:
    song = _spoken(args.get("name", "this track"))
    if args.get("change") == "unlike":
        return f"remove {song} from your Liked Songs"
    playlist = _spoken(args.get("playlist_name") or args.get("playlist", "a playlist"))
    return f"add {song} to your playlist {playlist}"


def _base_title(name: str) -> str:
    """Return a song's title without its version: no "(Live ...)", "- Remastered", "feat. ..."."""
    bare = _FEATURING.sub("", _VERSION_PAREN.sub("", name))
    return bare.split(" - ", 1)[0].strip()


def _song_key(item: dict[str, Any]) -> str:
    """Return a song's identity ignoring versions: "Breath - Remix" is the same song as "Breath".

    The identity is the base title with the primary artist (their URI, else their name), so the
    same title by another artist is another song.
    """
    artists = objs(item.get("artists"))
    primary: dict[str, Any] = artists[0] if artists else {}
    artist = str(primary.get("uri") or "") or _letters(str(primary.get("name", "")))
    return f"{_letters(_base_title(str(item.get('name', ''))))}|{artist}"


def _identities(item: dict[str, Any]) -> tuple[str, str]:
    """Return what makes a track "the same" for the queue: its URI and its song (any version)."""
    return str(item.get("uri", "")), f"song:{_song_key(item)}"


@dataclass(frozen=True, slots=True)
class _Taken:
    """The identities of what is queued or playing now, and of what Jarvis queued lately."""

    live: frozenset[str]
    recent: frozenset[str]

    def holds(self, identity: str) -> bool:
        """Return whether `identity` is in either set."""
        return identity in self.live or identity in self.recent

    def is_live(self, item: dict[str, Any]) -> bool:
        """Return whether Spotify's own queue (or the player) holds this track."""
        return any(identity in self.live for identity in _identities(item))


def _unquoted(text: str) -> str:
    """Return `text` fit for a search filter value: double quotes removed."""
    return " ".join(text.replace('"', " ").split())


@dataclass(frozen=True, slots=True)
class _Current:
    """What the player is on: nothing, an ad, a song, an episode, or something it did not say."""

    kind: str
    item: dict[str, Any]
    playing: bool
    progress_ms: int | None = None


def _current(state: dict[str, Any] | None) -> _Current:
    """Read what is playing from a player state; `item` is null for ads and some content."""
    if not state:
        return _Current("nothing", {}, playing=False)
    item = obj(state.get("item"))
    playing = bool(state.get("is_playing"))
    if state.get("currently_playing_type") == "ad":
        return _Current("ad", {}, playing)
    if not item:
        return _Current("unknown", {}, playing)
    kind = "episode" if item.get("type") == "episode" else "track"
    progress = state.get("progress_ms")
    return _Current(kind, item, playing, progress if isinstance(progress, int) else None)


def _say(sentence: str) -> Result:
    """Return a finished result whose text and spoken sentence are Jarvis's own."""
    return Result(sentence, spoken=sentence)


def _nothing_playing() -> Result:
    """Return the answer to a player command with no player: nothing was done."""
    return Result(wording.line(wording.FAILED, _NOT_PLAYING), ok=False, spoken=NOTHING_PLAYING)


@dataclass(frozen=True, slots=True)
class _Hit:
    """The best candidate for a request, with how well it matched."""

    kind: str
    item: dict[str, Any]
    score: float


class SpotifyOps:
    """Builds the operations over one API client."""

    def __init__(
        self,
        api: SpotifyApi,
        settings: SpotifyConfig,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Use `api` with the owner's `settings` (device by name, match strictness, limits).

        `rng` orders random picks; by default it draws from the OS entropy source, so the order
        is neither fixed nor predictable. Tests pass a seeded one.
        """
        super().__init__()
        self._api = api
        self._settings = settings
        self._preferred = settings.device_name
        self._rng = rng or random.SystemRandom()
        self._clock = clock
        self._sleep = sleep
        self._names: list[str] = []
        self._warm = False
        self._login_expired = False
        self._not_connected = False
        self._playlist_cache: list[dict[str, Any]] | None = None
        self._playlist_at = 0.0
        self._recent: dict[str, tuple[float, float]] = {}  # identity -> (sent at, song length)

    def artist_names(self) -> list[str]:
        """Return the owner's artist names (top, followed, recently played), most played first.

        Only what `refresh` last loaded: it never touches the network, so a speech hint built from
        it costs the request no time. Empty until the first refresh has finished.
        """
        return self._names

    def refresh(self) -> None:
        """Load the owner's library and artist names once, ahead of any request that needs them.

        How each name sounds is worked out here too, so a request compares names without
        waiting for espeak. A failure, or a refresh in which no part of the library loaded, is
        logged and swallowed, and the previous names are kept.
        """
        self._warm = False
        self._login_expired = False
        self._not_connected = False
        try:
            self._api.ensure_login()
            library = self._api.reload_library()
        except SpotifyLoginExpired:
            self._login_expired = True
            log.warning("Spotify login has expired; run `jarvis spotify-login`")
            return
        except SpotifyError as exc:
            self._not_connected = isinstance(exc, SpotifyAuthError) and not self._api.has_login()
            log.warning("Spotify library refresh failed: %s", exc)
            return
        except Exception:  # a warm-up must never take Jarvis down
            log.exception("Spotify library refresh failed unexpectedly")
            return
        if library is None:
            log.warning("Spotify library refresh failed: no part of it could be loaded")
            return
        artists = library.get("artist", [])
        self._names = list(dict.fromkeys(str(a["name"]) for a in artists if a.get("name")))
        self._warm = True
        try:
            for items in library.values():
                for item in items:
                    espeak.sounds(str(item.get("name", "")))
        except Exception:  # a request works them out itself; the names above are kept
            log.exception("could not work out how the library's names sound")

    def start_refresh(self, stop: threading.Event) -> threading.Thread:
        """Refresh now and then every `library_refresh_s` on a daemon thread, until `stop` is set.

        A refresh that failed (offline at start-up, say) is tried again after a minute, then after
        two, four and so on up to one period. One that failed because the login expired is not
        tried again until the next period, as only a new login can fix that. With no login at all
        it waits quietly, looking for the login file once a minute, and refreshes when it appears.
        """

        def loop() -> None:
            delay = REFRESH_RETRY_S
            while not stop.is_set():
                self.refresh()
                period = self._settings.library_refresh_s
                if self._not_connected:
                    delay = REFRESH_RETRY_S
                    while not self._api.has_login():
                        if stop.wait(REFRESH_RETRY_S):
                            return
                    continue
                if self._warm or self._login_expired:
                    delay, wait = REFRESH_RETRY_S, period
                else:
                    wait, delay = min(delay, period), min(delay * 2, period)
                if stop.wait(wait):
                    return

        thread = threading.Thread(target=loop, name="jarvis-spotify-refresh", daemon=True)
        thread.start()
        return thread

    def _listed_device(self) -> Device | None:
        """Return the player to use from what Spotify lists now, or None when none will do.

        A configured device that is not listed is not silently replaced by another one, unless
        that other one is the only player there is.
        """
        devices = self._api.devices()
        found = pick_device(devices, self._preferred)
        if (
            found is not None
            and self._preferred
            and len(devices) > 1
            and not self._is_preferred(found)
        ):
            return None
        return found

    def _is_preferred(self, device: Device) -> bool:
        return device.name.casefold() == self._preferred.casefold()

    def _bring_up(self, *, play: bool) -> tuple[Device, bool]:
        """Return a player that accepts commands, and whether playback was started on it.

        A listed player that is not active gets playback transferred to it (started when `play`).
        Spotify is never opened here: with no player, the owner is asked first (`open_app`).

        Raises:
            NoDeviceError: no player is available.
        """
        device = self._listed_device()
        if device is None:
            if self._preferred and self._api.devices():
                msg = f"Spotify has no player called {self._preferred!r} right now. {CLOSED}"
                raise NoDeviceError(msg)
            raise NoDeviceError(CLOSED)
        if device.is_active:
            return device, False
        self._api.transfer(device.id, play=play)
        return device, play

    def _player_call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> None:
        """Send a player command; with no active player, bring one up and send it again."""
        try:
            self._api.request(method, path, params=params, json=json)
        except NoDeviceError:
            device, _started = self._bring_up(play=False)
            self._api.request(
                method, path, params={**(params or {}), "device_id": device.id}, json=json
            )

    def _start(self, body: dict[str, Any]) -> None:
        """Start playback of `body`: at once, or on the configured player when there is one."""
        if self._preferred:
            device, _started = self._bring_up(play=False)
            params = {"device_id": device.id}
            self._api.request("PUT", "/me/player/play", params=params, json=body)
        else:
            self._player_call("PUT", "/me/player/play", json=body)

    def _library_match(self, query: str) -> _Hit | None:
        """Return the owner's own item most like `query`, and its kind.

        Speech-to-text often mishears names and the model may guess the wrong kind ("a Glass
        Harbor song" heard as "grass harbor", asked as a track), so every kind in the owner's
        library is compared, not only the one asked for, by spelling and by sound (`likeness`).
        """
        scored = [
            _Hit(k, item, likeness(query, str(item.get("name", ""))))
            for k, items in self._api.library(
                max_age_s=2 * self._settings.library_refresh_s
            ).items()
            for item in items
            if item.get("uri")
        ]
        best = max(scored, key=operator.attrgetter("score"), default=None)
        return best if best and best.score >= self._settings.loose_match else None

    def _playlists_cached(self) -> bool:
        """Return whether the owner's playlists are held from an earlier request."""
        return (
            self._playlist_cache is not None and self._clock() - self._playlist_at < PLAYLIST_TTL_S
        )

    def _playlists(self, *, fresh: bool = False) -> list[dict[str, Any]]:
        """Return the owner's playlists, kept for a few minutes."""
        now = self._clock()
        if fresh or self._playlist_cache is None or now - self._playlist_at >= PLAYLIST_TTL_S:
            self._playlist_cache = self._api.my_playlists()
            self._playlist_at = now
        return self._playlist_cache

    def _score(
        self, item: dict[str, Any], query: str, kind: str, artist: str
    ) -> tuple[bool, bool, float]:
        """Rank one hit: right artist, exact title, then title likeness (API order breaks ties).

        The title is compared with the item's own name only, ignoring its version suffix; the
        artist is checked separately. Both are compared by spelling and by sound (`likeness`).
        """
        name = str(item.get("name", ""))
        if kind in {"track", "album"}:
            score = max(likeness(query, name), likeness(query, _base_title(name)))
            exact = _letters(query) in {_letters(name), _letters(_base_title(name))}
        else:
            score = likeness(query, name)
            exact = _letters(query) == _letters(name)
        if kind == "artist":  # the artist named is the hit itself
            return not artist or likeness(artist, name) >= self._settings.loose_match, exact, score
        by_artist = (
            not artist
            or kind not in {"track", "album"}
            or any(
                likeness(artist, str(a.get("name", ""))) >= self._settings.loose_match
                for a in objs(item.get("artists"))
            )
        )
        return by_artist, exact, score

    def _best_hit(
        self, hits: list[dict[str, Any]], query: str, kind: str, artist: str
    ) -> _Hit | None:
        """Examine every hit and return the best one (an exact title first, then similarity)."""
        ranked = [
            (self._score(item, query, kind, artist), item) for item in hits if item.get("uri")
        ]
        if not ranked:
            return None
        key, item = max(ranked, key=operator.itemgetter(0))
        return _Hit(kind, item, key[2])

    def _search_hits(self, query: str, kind: str, artist: str) -> list[dict[str, Any]]:
        """Search one page; with an artist, filter by title and artist first, then plain text."""
        if artist and kind in {"track", "album"}:
            filtered = f'{kind}:"{_unquoted(query)}" artist:"{_unquoted(artist)}"'
            return self._api.search(filtered, kind) or self._api.search(f"{query} {artist}", kind)
        return self._api.search(query, kind)

    def _beats(self, mine: _Hit, best: _Hit | None, kind: str, query: str, artist: str) -> bool:
        """Whether the owner's item is close and beats the search's best hit outright."""
        outright = best is None or (mine.kind == kind and mine.score > best.score)
        by_artist = self._score(mine.item, query, mine.kind, artist)[0]
        return mine.score >= self._settings.close_match and outright and by_artist

    def _alike(self, hit: _Hit, query: str, artist: str) -> bool:
        """Whether a hit is what was asked: by the artist named, and its name like the request.

        Like by spelling or sound at `loose_match`: its name; its name with its artists, for a
        request that says both ("low tide night circuit"); or, for a playlist, a request of
        `MIN_CONTAINED` letters or more found whole inside its name ("workout" in "Workout Hits").
        """
        by_artist, exact, score = self._score(hit.item, query, hit.kind, artist)
        loose = self._settings.loose_match
        if not by_artist:
            return False
        if exact or score >= loose:
            return True
        name = str(hit.item.get("name", ""))
        title = _base_title(name) if hit.kind in {"track", "album"} else name
        said = _letters(query)
        if hit.kind == "playlist" and len(said) >= MIN_CONTAINED and said in _letters(title):
            return True  # "workout" for "Workout Hits"; a song or artist must be like its name
        who = " ".join(str(a.get("name", "")) for a in objs(hit.item.get("artists")))
        return bool(who) and (
            max(likeness(query, f"{title} {who}"), likeness(query, f"{who} {title}")) >= loose
        )

    def _close(self, hit: _Hit | None, query: str, artist: str) -> bool:
        """Whether a hit is as good as a search gets: close by name and by the artist named."""
        return (
            hit is not None
            and hit.score >= self._settings.close_match
            and self._score(hit.item, query, hit.kind, artist)[0]
        )

    def _widened(
        self,
        hits: list[dict[str, Any]],
        query: str,
        kind: str,
        artist: str,
        deadline: float | None = None,
    ) -> _Hit | None:
        """Search wider for what the first page did not hold, and return the best of everything.

        With an artist named, the title alone (the artist's own name may be spelt otherwise on
        Spotify) and title and artist as plain words; without, the next pages. It stops at the
        first close hit, after `WIDER_SEARCHES`, or at `deadline` (`WIDEN_BUDGET_S` from now).
        """
        deadline = self._clock() + WIDEN_BUDGET_S if deadline is None else deadline
        if artist and kind in {"track", "album"}:
            plan = [(f"{query} {artist}", 0), (query, 0), (query, SEARCH_LIMIT)]
        else:
            plan = [(query, SEARCH_LIMIT * n) for n in range(1, WIDER_SEARCHES + 1)]
        found = list(hits)
        best = self._best_hit(found, query, kind, artist)
        ended: set[str] = set()
        for search, offset in plan[:WIDER_SEARCHES]:
            if search in ended or self._clock() >= deadline:
                continue
            page = self._api.search(search, kind, offset=offset)
            if not page:
                ended.add(search)
                continue
            found += page
            best = self._best_hit(found, query, kind, artist)
            if self._close(best, query, artist):
                break
        return best

    def _find(self, query: str, kind: str, artist: str) -> tuple[_Hit | None, _Hit | None]:
        """Return what to play, or None, and the closest hit seen (to name when none was played).

        A close hit gives way only to an item of the owner's of the same kind that is more alike
        still (by the artist named, when one is), such as their "Tokio Lanterns" heard as "Tokyo
        Lanterns" when Spotify's best hit is "Tokyo Lantern"; nothing beats a hit as alike as can
        be. With nothing close on the first page the search widens (`_widened`), and a hit unlike
        the request, or by another artist than the one named, is never played.
        """
        hits = self._search_hits(query, kind, artist)
        best = self._best_hit(hits, query, kind, artist)
        if best is not None and best.score >= 1.0 and self._close(best, query, artist):
            return best, best
        mine = self._library_match(query)
        if mine is not None and self._beats(mine, best, kind, query, artist):
            return mine, mine
        if not self._close(best, query, artist):
            best = self._widened(hits, query, kind, artist)
            if mine is not None and self._beats(mine, best, kind, query, artist):
                return mine, mine
        if self._close(best, query, artist):
            return best, best
        good = best is not None and self._alike(best, query, artist)
        mine_by = mine is not None and self._score(mine.item, query, mine.kind, artist)[0]
        if mine is not None and mine_by and (not good or best is None or mine.score > best.score):
            return mine, mine
        return (best if good else None), best

    def _find_playlist(self, query: str, *, mine: bool, genre: bool) -> _Hit | None:
        """Return a playlist to play: the owner's own first; a public one only if not `mine`.

        A public playlist asked for by name must be like it (`_alike`); for a genre, which is no
        name, Spotify's own order of hits decides.
        """
        close, loose = self._settings.close_match, self._settings.loose_match
        was_cached = self._playlists_cached()
        own = self._best_hit(self._playlists(), query, "playlist", "")
        if was_cached and (own is None or own.score < close):
            fresh = self._best_hit(self._playlists(fresh=True), query, "playlist", "")
            own = fresh if fresh and (own is None or fresh.score > own.score) else own
        if own is not None and own.score >= close:
            return own
        if mine:
            return own if own is not None and own.score >= loose else None
        hits = self._api.search(query, "playlist")
        public = self._best_hit(hits, query, "playlist", "")
        if public is not None and public.score >= close:
            return public
        if not genre:
            public = self._widened(hits, query, "playlist", "")
            if public is not None and public.score >= close:
                return public
        if own is not None and own.score >= loose and (public is None or own.score > public.score):
            return own
        return public if public is None or genre or self._alike(public, query, "") else None

    def _play_liked(self) -> Result:
        """Play the owner's saved tracks in random order, drawn from the whole library.

        One play takes `SAVED_PAGE` songs. A bigger library is read from its newest page and
        `LIKED_PAGES` - 1 more at random places in it, and the songs are picked from all of them.
        """
        tracks, total = self._api.saved_tracks()
        pages = range(SAVED_PAGE, total, SAVED_PAGE)
        for offset in self._rng.sample(pages, min(LIKED_PAGES - 1, len(pages))):
            tracks += self._api.saved_tracks(offset)[0]
        uris = list(dict.fromkeys(str(t["uri"]) for t in tracks))
        if not uris:
            return Result(
                wording.line(wording.FAILED, "the owner has no saved songs to play"), ok=False
            )
        chosen = self._rng.sample(uris, min(SAVED_PAGE, len(uris)))
        self._start({"uris": chosen})
        some = f"{len(chosen)} of " if len(chosen) < max(total, len(uris)) else ""
        # No name from Spotify is in this text, so it is Jarvis's own and the request holds no
        # outside text because of it.
        return Result(f"Playing {some}the owner's liked songs in random order.")

    @staticmethod
    def _play_query(args: dict[str, Any]) -> str:
        """Return what to search for; every kind but the owner's liked songs needs it.

        Raises:
            OperationError: the request does not say what to play.
        """
        query = str(args.get("query") or "")
        if not query and args["kind"] != "liked":
            raise OperationError(SAY_WHAT_TO_PLAY)
        return query

    def prepare_play(self, args: dict[str, Any]) -> dict[str, Any]:
        """Find what a play request names, before it is decided on.

        The item is bound into the arguments (`found` is its kind, or "" for nothing found, with
        its `uri` and `name`), so the call plays exactly what was found and audited. Liked songs
        need no search. A request that names nothing fails with an `OperationError`.
        """
        query, kind = self._play_query(args), args["kind"]
        if kind == "liked":
            return args
        artist = str(args.get("artist") or "").strip()
        near: _Hit | None = None
        if kind in {"playlist", "genre"}:
            found = self._find_playlist(query, mine=bool(args.get("mine")), genre=kind == "genre")
        else:
            found, near = self._find(query, kind, artist)
        if found is None:
            closest = (
                ""
                if near is None
                else _names(near.item)
                if near.kind in {"track", "album"}
                else str(near.item.get("name", ""))
            )
            return {**args, "found": "", "uri": "", "name": "", "near": _spoken(closest)}
        item = found.item
        label = _names(item) if found.kind in {"track", "album"} else str(item.get("name", query))
        return {**args, "found": found.kind, "uri": str(item["uri"]), "name": label}

    def play(self, args: dict[str, Any]) -> Result:
        """Play what `prepare_play` found, finding it now when it was not prepared.

        Misheard names fall back to the owner's music. A request that names nothing to play
        (every kind but liked needs a query) fails with an `OperationError` that says so.
        """
        bound = args if "found" in args else self.prepare_play(args)
        query, kind = self._play_query(bound), bound["kind"]
        if kind == "liked":
            return self._play_liked()
        if not bound["found"]:
            if kind == "playlist" and bound.get("mine"):
                reason = f'the owner has no playlist called "{query}"'
                return Result(wording.line(wording.FAILED, reason), ok=False)
            by = f" by {bound['artist']}" if bound.get("artist") else ""
            a = "an" if kind[:1] in "aeiou" else "a"
            reason = f'nothing on Spotify matched "{query}"{by} as {a} {kind}, after a wider search'
            near = str(bound.get("near") or "")
            if not near:
                return Result(wording.line(wording.FAILED, reason, wording.TELL_OWNER), ok=False)
            # Only the closest hit's name is Spotify's text; what Jarvis says of it is the note.
            return Result(
                near,
                Origin.SPOTIFY,
                ok=False,
                note=wording.line(
                    wording.FAILED,
                    f"{reason}. The name above is the closest hit, which was not played",
                    wording.TELL_OWNER,
                ),
            )
        kind, uri = bound["found"], bound["uri"]
        body: dict[str, Any] = {"uris": [uri]} if kind == "track" else {"context_uri": uri}
        self._start(body)
        if not self._took(kind, uri):
            self._start(body)  # Spotify answers a play now and then without starting it
            if not self._took(kind, uri):
                now = self._read_current()
                playing = _names(now.item) if now is not None and now.item else "nothing"
                return Result(
                    _spoken(playing),
                    Origin.SPOTIFY,
                    ok=False,
                    note=(
                        f"Spotify took the play twice but did not start the {kind}; the name above "
                        "is what plays instead. Tell the owner, and do not say it plays."
                    ),
                )
        # Only the name is Spotify's text; the note beside it is Jarvis's own.
        return Result(f"{bound['name']}", Origin.SPOTIFY, note=f"The {kind} above is playing now.")

    def _artist_search(self, name: str) -> tuple[str, str]:
        """Return the track search for an artist's own songs, and the artist's URI.

        An artist Spotify (or the owner's library, for a misheard name) does not recognise is
        searched as plain text, with no URI to filter by.
        """
        artists = self._api.search(name, "artist")
        close = self._settings.close_match
        named = best_match(name, artists[:1], close) or best_match(name, artists, close)
        if named is None:
            mine = self._library_match(name)
            named = mine.item if mine is not None and mine.kind == "artist" else None
        if named is None:
            return name, ""
        return f'artist:"{_unquoted(str(named["name"]))}"', str(named["uri"])

    def _collect(
        self, search: str, wanted: int, taken: _Taken, deadline: float, by_artist: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Collect up to `wanted` different new songs, paging through the search results.

        A song counts once whatever its version; one in `taken` is skipped and returned. Only
        tracks like the request are kept (`_by`): the artist's by its URI, or, for a name Spotify
        knew no artist by, those whose artist or title is like it. Paging by the number of
        entries Spotify returned, and stops at the deadline.
        """
        picked: list[dict[str, Any]] = []
        seen: set[str] = set()
        skipped: list[dict[str, Any]] = []
        offset = 0
        for _page in range(self._settings.search_pages):
            if self._clock() >= deadline:
                break
            page = self._api.search_page(search, "track", offset=offset)
            offset += page.returned
            if not page.returned:
                break
            for item in page.items:
                uri, key = _identities(item)
                if not item.get("uri") or key in seen or not self._by(by_artist, item):
                    continue
                seen.add(key)
                if taken.holds(uri) or taken.holds(key):
                    skipped.append(item)
                else:
                    picked.append(item)
            if len(picked) >= wanted:
                break
        return picked, skipped

    def _by(self, wanted: str, item: dict[str, Any]) -> bool:
        """Whether a track is what a request for several songs named.

        By its artist's URI (`spotify:artist:...`); else, for a name Spotify knew no artist by,
        an artist or a title like that name ("Stay" by anyone), never a song unlike it.
        """
        by = objs(item.get("artists"))
        if wanted.startswith("spotify:artist:"):
            return any(a.get("uri") == wanted for a in by)
        loose = self._settings.loose_match
        title = _base_title(str(item.get("name", "")))
        names = [str(a.get("name", "")) for a in by]
        return any(likeness(wanted, name) >= loose for name in [title, *names])

    def _single_song(
        self, query: str, artist: str, taken: _Taken
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return the one song a title (and artist) names: the best of the first page of hits."""
        hits = [h for h in self._search_hits(query, "track", artist) if h.get("uri")]
        best = self._best_hit(hits, query, "track", artist)
        if not self._close(best, query, artist):
            best = self._widened(hits, query, "track", artist)
        if best is None or not self._alike(best, query, artist):
            return [], []  # nothing like the request: none queued rather than something else
        chosen = best.item
        uri, key = _identities(chosen)
        return ([], [chosen]) if taken.holds(uri) or taken.holds(key) else ([chosen], [])

    def _queued_now(self) -> _Taken:
        """Return what is queued or playing, from Spotify and from what Jarvis queued lately.

        Spotify's own list is partial and can lag, so Jarvis also remembers its own queueing for
        a while. When Spotify's list was read, only what was sent within a song's length (and a
        minute) counts: a song that has played is no longer queued. When it cannot be read, the
        memory alone guards, for half an hour.

        Raises:
            SpotifyAuthError: the login is gone.
        """
        now = self._clock()
        self._recent = {k: v for k, v in self._recent.items() if now - v[0] < RECENT_QUEUE_S}
        live: set[str] = set()
        read = True
        try:
            for item in self._api.queue():
                live.update(_identities(item))
        except NoDeviceError:
            pass
        except SpotifyAuthError:
            raise
        except SpotifyError:
            read = False
            log.warning("could not read Spotify's queue; relying on what was queued lately")
        if read:
            self._recent = {
                k: v for k, v in self._recent.items() if now - v[0] < v[1] + QUEUE_LAG_S
            }
        return _Taken(frozenset(live), frozenset(self._recent))

    def _candidates(
        self, args: dict[str, Any], taken: _Taken, deadline: float
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        """Return the songs to queue, the candidates skipped, and how many songs were asked."""
        count = int(args.get("count", 1))
        shuffled = bool(args.get("random_order"))
        query, artist = str(args["query"]), str(args.get("artist") or "").strip()
        if count == 1 and not shuffled:
            pool, skipped = self._single_song(query, artist, taken)
        else:
            named = artist or query  # several songs are an artist's
            search, by_artist = self._artist_search(named)
            wanted = self._settings.queue_max * 2 if shuffled else count
            pool, skipped = self._collect(search, wanted, taken, deadline, by_artist or named)
        chosen = self._rng.sample(pool, min(count, len(pool))) if shuffled else pool[:count]
        return chosen, skipped, count

    def queue(self, args: dict[str, Any]) -> Result:
        """Add one or more different songs to the queue, optionally in random order.

        Songs already queued or playing, and songs queued by Jarvis lately (a send whose outcome is
        unknown counts; once Spotify's queue was read, only for a song's length), are left out
        and replaced from the candidates; the whole operation stops after 30 seconds and reports
        what it queued.

        Raises:
            SpotifyError: Spotify failed before anything was queued.
            UncertainOutcomeError: the first queue request timed out after it was sent.
        """
        deadline = self._clock() + QUEUE_BUDGET_S
        taken = self._queued_now()
        tracks, skipped, count = self._candidates(args, taken, deadline)
        if not tracks:
            if skipped:
                live = any(taken.is_live(item) for item in skipped)
                return Result(ALREADY_QUEUED if live else QUEUED_LATELY, note=IN_QUEUE)
            if self._clock() >= deadline:
                reason = "the search ran out of time, so nothing was queued"
                return Result(wording.line(wording.FAILED, reason, wording.TELL_OWNER), ok=False)
            reason = f'no track matched "{args["query"]}"'
            return Result(wording.line(wording.FAILED, reason, wording.TELL_OWNER), ok=False)
        queued: list[str] = []
        for item in tracks:
            if queued and self._clock() >= deadline:
                return self._partial(queued, count, "it ran out of time")
            try:
                self._player_call("POST", "/me/player/queue", params={"uri": item["uri"]})
            except (SpotifyError, UncertainOutcomeError) as exc:
                uncertain = isinstance(exc, UncertainOutcomeError)
                if uncertain:
                    self._remember(item)
                if not queued:
                    raise
                return self._partial(
                    queued,
                    count,
                    "the next one may not have gone through"
                    if uncertain
                    else "Spotify could not queue the next one",
                    retry=not uncertain,
                )
            queued.append(_names(item))
            self._remember(item)
        named = ", ".join(queued[:_NAMED_IN_REPLY])
        more = len(queued) - _NAMED_IN_REPLY
        tail = f" and {more} more" if more > 0 else ""
        new = " new" if skipped else ""
        fewer = f" (only {len(queued)}{new} found, {count} asked)" if len(queued) < count else ""
        plural = "" if len(queued) == 1 else "s"
        return Result(
            f"Queued {len(queued)} song{plural}{fewer}: {named}{tail}.",
            Origin.SPOTIFY,
            note=IN_QUEUE,
        )

    def _remember(self, item: dict[str, Any]) -> None:
        """Note that Jarvis sent `item` to the queue, so a quick repeat of the ask is not sent."""
        length = item.get("duration_ms")
        seconds = length / _MS if isinstance(length, int) and length > 0 else SONG_S
        self._recent.update(dict.fromkeys(_identities(item), (self._clock(), seconds)))

    @staticmethod
    def _partial(queued: list[str], asked: int, why: str, *, retry: bool = False) -> Result:
        """Report a queue request that stopped part-way: what went in, and why it stopped."""
        return Result(
            f"Queued {len(queued)} of {asked} ({', '.join(queued)}), then {why}.",
            Origin.SPOTIFY,
            note=wording.GO_ON if retry else wording.NO_RETRY,
        )

    def playlists(self, _args: dict[str, Any]) -> Result:
        """List the owner's playlists by name, with how many songs each holds."""
        listed = self._playlists(fresh=True)
        if not listed:
            return Result("The owner has no playlists.", Origin.TOOL_STATUS)
        names = [_listed_playlist(p) for p in listed[:MAX_LISTED_PLAYLISTS]]
        more = len(listed) - len(names)
        rest = f"; and {more} more" if more else ""
        plural = "" if len(listed) == 1 else "s"
        return Result(
            f"The owner has {len(listed)} playlist{plural}: {'; '.join(names)}{rest}.",
            Origin.SPOTIFY,
        )

    def now_playing(self, args: dict[str, Any]) -> Result:
        """Describe what is playing; with `more`, also what is queued next and the devices."""
        result = self._playing_now(more=bool(args.get("more")))
        if not args.get("more"):
            return result
        queued = [_names(item) for item in self._api.queued()[:_UP_NEXT]]
        devices = [
            f"{device.name} (playing now)" if device.is_active else device.name
            for device in self._api.devices()
        ]
        extra = f" Up next: {'; '.join(queued) or 'nothing queued'}."
        extra += f" Devices: {', '.join(devices) or 'none'}."
        return Result(result.text + extra, Origin.SPOTIFY, ok=result.ok, spoken=result.spoken)

    def _playing_now(self, *, more: bool = False) -> Result:
        """Describe what is playing; the device, volume and shuffle only when `more` asks."""
        state = self._api.player()
        current = _current(state)
        if state is None or current.kind == "nothing":
            return _say(NOTHING_PLAYING)
        if current.kind == "ad":
            return _say("An ad is playing.")
        status = "playing" if current.playing else "paused"
        if current.kind == "unknown":
            return Result(
                f"Spotify says it is {status}, but not what.",
                spoken="Spotify does not say what this is.",
            )
        if current.kind == "episode":
            title, show = (
                current.item.get("name", ""),
                obj(current.item.get("show")).get("name", ""),
            )
            what = f"the podcast episode {title}, from {show}"
            said = f"the episode {title}, from {show}"
        else:
            album = obj(current.item.get("album")).get("name", "")
            what = (
                f"{_names(current.item)}, from the album {album}" if album else _names(current.item)
            )
            said = _names(current.item)
        text = f"{'Playing' if current.playing else 'Paused on'} {what}."
        if more:
            device = obj(state.get("device"))
            volume = device.get("volume_percent")
            shuffle = "on" if state.get("shuffle_state") else "off"
            text += f" Device {device.get('name', '')}"
            text += f", volume {volume} percent" if isinstance(volume, int) else ""
            text += f", shuffle {shuffle}."
        return Result(
            text,
            Origin.SPOTIFY,
            spoken=f"This is {said}." if current.playing else f"It's paused on {said}.",
        )

    def _playing_song(self) -> dict[str, Any]:
        """Return the song that is playing now as {"uri", "name"}.

        Raises:
            OperationError: nothing, an ad, an episode or something unreadable is playing.
        """
        current = _current(self._api.player())
        refusals = {
            "nothing": _NOT_PLAYING,
            "ad": "an ad is playing",
            "episode": "a podcast episode is playing, and only songs can be saved",
        }
        if current.kind in refusals:
            raise OperationError(refusals[current.kind])
        if not current.item.get("uri"):
            msg = "Spotify does not say what is playing, so it can't be saved"
            raise OperationError(msg)
        return {"uri": str(current.item["uri"]), "name": _names(current.item)}

    def _prepare_seek(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind a seek to the exact position it goes to, inside what is playing now.

        Raises:
            OperationError: neither or both of `to_s` and `by_s`, or nothing is playing.
        """
        if ("to_s" in args) == ("by_s" in args):
            msg = (
                "it needs exactly one of to_s (a second to jump to) or by_s (seconds forward or "
                "back). Call it again with one of them."
            )
            raise OperationError(msg)
        state = self._api.player()
        if not state or not obj(state.get("item")):
            raise OperationError(_NOT_PLAYING)
        progress = int(state.get("progress_ms") or 0)
        wanted = int(args["to_s"]) * _MS if "to_s" in args else progress + int(args["by_s"]) * _MS
        duration = obj(state.get("item")).get("duration_ms")
        last = duration - _MS if isinstance(duration, int) and duration > _MS else None
        position = max(0, wanted if last is None else min(wanted, last))
        prepared = {**args, "position_ms": position}
        if last is not None and wanted > last:
            prepared["to_end"] = True  # the question says where it really goes
        return prepared

    def _seek(self, args: dict[str, Any]) -> Result:
        """Jump to the position `prepare` bound in what is playing."""
        plan = args if "position_ms" in args else self._prepare_seek(args)
        position = int(plan["position_ms"])
        done = Result(f"Moved to {_clock(position // _MS)} into the track.", spoken="Done.")
        return self._command("PUT", "/me/player/seek", done, position_ms=position)

    def _prepare_resume(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind a named device to the one Spotify lists, so the call is for that device.

        Raises:
            OperationError: no listed device is called anything like that (with the names there
                are, which are Spotify's words), or two or more are about equally like it.
        """
        said = str(args.get("device") or "").strip()
        if not said:
            return args
        devices = self._api.devices()
        found = _named(said, devices, lambda device: device.name)
        if isinstance(found, list):
            msg = _which([device.name for device in found])
            raise OperationError(msg, origin=Origin.SPOTIFY, note=wording.ASK_WHICH)
        if found is None:
            names = ", ".join(_spoken(device.name) for device in devices)
            msg = (
                f"no Spotify device is called that; the devices are {names}"
                if names
                else "no Spotify device is called that, and Spotify lists none"
            )
            raise OperationError(msg, origin=Origin.SPOTIFY, note=wording.ASK_WHICH)
        return {**args, "device_id": found.id, "device_name": found.name}

    def _resume_on(self, args: dict[str, Any]) -> Result:
        """Move playback to the device `_prepare_resume` bound and play there."""
        plan = args if "device_id" in args else self._prepare_resume(args)
        self._api.transfer(str(plan["device_id"]), play=True)
        name = _spoken(plan["device_name"])
        return Result(f"Playing on {name}.", Origin.SPOTIFY, spoken=f"Playing on {name}.")

    def _prepare_library(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind a library change to the song playing now and, to add it, the owner's playlist.

        Only a playlist the owner made or may change (collaborative) is offered.

        Raises:
            OperationError: nothing that can be saved is playing, no playlist was named or none
                of the owner's is called that, two or more are about equally like it, or the login
                was made before Jarvis asked for changing playlists.
        """
        if args["change"] != "unlike":
            self._refuse_playlist_change()  # before Spotify is asked anything
        song = self._playing_song()
        if args["change"] == "unlike":
            return {**args, **song}
        said = str(args.get("playlist") or "").strip()
        if not said:
            msg = "no playlist was named. Ask the owner which playlist to add it to."
            raise OperationError(msg)
        if self._api.granted("playlist-modify-private", "playlist-modify-public") is False:
            msg = f"the Spotify login does not allow changing playlists yet. {LOGIN_AGAIN}"
            raise OperationError(msg)
        me = self._api.my_id()
        mine = [
            p
            for p in self._api.my_playlists()
            if (p.get("collaborative") is True or obj(p.get("owner")).get("id") == me)
            and isinstance(p.get("id"), str)
            and _PLAYLIST_ID.fullmatch(p["id"])  # it goes into the request's path
        ]
        found = _named(said, mine, lambda p: str(p.get("name", "")))
        if isinstance(found, list):
            msg = _which([str(p.get("name", "")) for p in found])
            raise OperationError(msg, origin=Origin.SPOTIFY, note=wording.ASK_WHICH)
        if found is None:
            names = ", ".join(_spoken(p.get("name", "")) for p in mine[:_NAMED_IN_REPLY])
            msg = (
                f"none of the owner's playlists is called that; some they can add to: {names}"
                if names
                else "none of the owner's playlists is called that, and none can be added to"
            )
            raise OperationError(msg, origin=Origin.SPOTIFY, note=wording.ASK_WHICH)
        return {**args, **song, "playlist_id": found["id"], "playlist_name": found.get("name", "")}

    def _refuse_playlist_change(self) -> None:
        """Refuse to change a playlist while `spotify.playlist_changes` is off, or for someone else.

        Only the owner's own request, made now, changes a playlist: not one heard in PC audio
        (with the grant too), a scheduled one, or one begun by a note that a question went
        unanswered, unless `spotify.playlist_changes_by_others` lets them. A change outside any
        request is refused.

        Raises:
            OperationError: playlist changes are switched off.
            OperationRefusedError: the request is not the owner's own and others may not.
        """
        if not self._settings.playlist_changes:
            raise OperationError(PLAYLIST_CHANGES_OFF)
        if self._settings.playlist_changes_by_others:
            return
        request = current_request()
        if request is not None and request.owner_asked and not request.scheduled:
            return
        because = ""
        if request is not None and request.foreign:
            because = wording.HEARD
        elif request is not None and request.scheduled:
            because = wording.SCHEDULED
        raise OperationRefusedError(wording.owner_only("change a playlist", because))

    def _change_library(self, args: dict[str, Any]) -> Result:
        """Make the library change `_prepare_library` bound."""
        plan = args if args.get("uri") else self._prepare_library(args)
        song = _spoken(plan["name"])
        if plan["change"] == "unlike":
            self._api.request("DELETE", "/me/library", params={"uris": plan["uri"]})
            text = f"Removed {song} from the owner's Liked Songs."
            spoken = f"Removed {song} from your Liked Songs."
        else:
            self._refuse_playlist_change()
            self._api.request(
                "POST", f"/playlists/{plan['playlist_id']}/items", json={"uris": [plan["uri"]]}
            )
            text = spoken = f"Added {song} to {_spoken(plan['playlist_name'])}."
        return Result(text, Origin.SPOTIFY, spoken=spoken)

    def like(self, args: dict[str, Any]) -> Result:
        """Save a track to the owner's library: the one `prepare` bound, else the one playing."""
        song = args if args.get("uri") else self._playing_song()
        self._api.request("PUT", "/me/library", params={"uris": song["uri"]})
        return Result(
            f"Saved {song['name']} to the owner's library.",
            Origin.SPOTIFY,
            spoken=f"Saved {song['name']} to your library.",
        )

    def _command(
        self, method: str, path: str, done: Result, *, refusal_check: str = "", **params: object
    ) -> Result:
        """Send a command to the active player; with none, nothing is playing and nothing to do.

        Raises:
            SpotifyError: Spotify refused, and `refusal_check` (pause) did not explain it.
        """
        try:
            self._api.request(method, path, params=dict(params) or None)
        except NoDeviceError:
            return _nothing_playing()
        except SpotifyError as exc:
            if exc.status != HTTPStatus.FORBIDDEN or not refusal_check:
                raise
            return self._already(refusal_check, exc)
        return done

    def _already(self, command: str, refusal: SpotifyError) -> Result:
        """Explain a 403 on pause or resume from the player's state, or pass the refusal on.

        Spotify refuses a pause while paused and a play while playing with a bare 403.
        """
        state = self._api.player()
        playing = bool(state and state.get("is_playing"))
        if command == "pause" and not playing:
            return _say("It's already paused.") if state else _nothing_playing()
        if command == "resume" and playing:
            return _say("It's already playing.")
        raise refusal

    def pause(self, _args: dict[str, Any]) -> Result:
        """Pause playback; it never starts Spotify."""
        return self._command(
            "PUT", "/me/player/pause", Result("Paused.", spoken="Paused."), refusal_check="pause"
        )

    def resume(self, args: dict[str, Any]) -> Result:
        """Resume playback, moving it to a listed player when none is active; never opens Spotify.

        With a `device`, playback moves there and plays (`_prepare_resume` bound it).

        Raises:
            SpotifyError: Spotify refused for a reason other than "already playing".
        """
        if args.get("device") or args.get("device_id"):
            return self._resume_on(args)
        try:
            self._api.request("PUT", "/me/player/play")
        except NoDeviceError:
            device, started = self._bring_up(play=True)
            if not started:
                self._api.request("PUT", "/me/player/play", params={"device_id": device.id})
        except SpotifyError as exc:
            if exc.status != HTTPStatus.FORBIDDEN:
                raise
            return self._already("resume", exc)
        return Result("Resumed.", spoken="Playing again.")

    def next_track(self, args: dict[str, Any]) -> Result:
        """Skip to the next track, or `count` tracks ahead; it never starts Spotify."""
        return self._skip("/me/player/next", int(args.get("count", 1)), back=False)

    def previous_track(self, args: dict[str, Any]) -> Result:
        """Go back a track, or `count` tracks; it never starts Spotify."""
        return self._skip("/me/player/previous", int(args.get("count", 1)), back=True)

    def _read_current(self) -> _Current | None:
        """Return what the player is on, or None when Spotify cannot be read right now."""
        try:
            return _current(self._api.player())
        except SpotifyError, UncertainOutcomeError:
            return None

    def _took(self, kind: str, uri: str) -> bool:
        """Whether the player shows the `kind` at `uri` started, read up to `PLAY_POLLS` times.

        A track counts by its URI or the one it was relinked from; a playlist, album or artist
        by the context playing, or by none named (Spotify leaves some contexts out). A player
        that cannot be read, or shows an ad or no track, is taken as started: only a state that
        shows something else says it did not.
        """
        read = False
        for _ in range(PLAY_POLLS):
            try:
                state = self._api.player()
            except SpotifyError, UncertainOutcomeError:
                state = None
            item = obj(state.get("item")) if state else {}
            if state and item.get("uri") and state.get("currently_playing_type") != "ad":
                read = True
                linked = obj(item.get("linked_from")).get("uri")
                shown: set[object] = {item.get("uri"), linked} if kind == "track" else set()
                context = obj(state.get("context")).get("uri")
                if uri in shown or (kind != "track" and context in {uri, None}):
                    return True
            self._sleep(SKIP_SETTLE_S)
        return not read

    def _settled(self, before_uri: str) -> _Current | None:
        """Return what the player shows once a skip has shown, waiting a moment for Spotify.

        Spotify updates its state a moment after a skip, so the state is read up to
        `SKIP_POLLS` times, `SKIP_SETTLE_S` apart, until it names a track other than
        `before_uri`. The last state read comes back, None when none could be read.
        """
        seen: _Current | None = None
        for _ in range(SKIP_POLLS):
            self._sleep(SKIP_SETTLE_S)
            now = self._read_current()
            if now is None:
                continue
            seen = now
            if str(now.item.get("uri", "")) not in {"", before_uri}:
                break
        return seen

    def _skip(self, path: str, count: int, *, back: bool) -> Result:
        """Send one skip request per track, then say what plays now.

        Raises:
            SpotifyError: Spotify failed before any track was skipped.
            UncertainOutcomeError: the first request timed out after it was sent.
        """
        if back:
            verb = "Went back"
            said = "Went back a track." if count == 1 else f"Went back {count} tracks."
        else:
            verb = "Skipped"
            said = "Skipped to the next track." if count == 1 else f"Skipped {count} tracks."
        before = self._read_current()
        for skipped in range(count):
            try:
                self._api.request("POST", path)
            except NoDeviceError:
                if not skipped:
                    return _nothing_playing()
                return self._skipped_part(verb, skipped, count, "the player went away")
            except (SpotifyError, UncertainOutcomeError) as exc:
                if not skipped:
                    raise
                if isinstance(exc, UncertainOutcomeError):
                    why = "the next one may not have gone through"
                else:
                    why = "Spotify could not do the next one"
                return self._skipped_part(verb, skipped, count, why)
        fallback = "Back to the previous track." if back and count == 1 else said
        return self._after_skip(before, said, fallback, back=back)

    def _after_skip(
        self, before: _Current | None, said: str, fallback: str, *, back: bool
    ) -> Result:
        """Say which track plays after a skip that was sent, or why that is not known.

        The skip counts as done when the new track cannot be read. A track that did not change
        is said plainly: for "previous" Spotify restarts a track that is a few seconds in
        instead of going back.
        """
        was = str(before.item.get("uri", "")) if before is not None else ""
        now = self._settled(was)
        if now is None or now.kind in {"nothing", "unknown"}:
            return Result(f"{said} Which track plays now could not be read.", spoken=fallback)
        if now.kind == "ad":
            return Result(f"{said} An ad is playing now.", spoken=f"{fallback} An ad is on.")
        if not now.item.get("uri"):
            return Result(f"{said} Which track plays now could not be read.", spoken=fallback)
        if str(now.item["uri"]) == was:
            restarted = (
                back
                and before is not None
                and before.progress_ms is not None
                and now.progress_ms is not None
                and now.progress_ms < before.progress_ms
            )
            if restarted:
                reason = (
                    "previous restarted the current track instead of going back a track "
                    "(Spotify does that once a track is a few seconds in)"
                )
                text = wording.line(
                    wording.FAILED, reason, "Call spotify_previous once more to go back a track."
                )
            else:
                reason = "the skip was sent, but Spotify still shows the same track playing"
                text = wording.line(wording.UNCERTAIN, reason, wording.TELL_OWNER)
            return Result(text, ok=False, acted=True)
        names = _names(now.item)
        arrived = f"Back to {_spoken(names)}." if back else f"Skipped to {_spoken(names)}."
        # Only the title is Spotify's text; the note beside it is Jarvis's own.
        return Result(
            names, Origin.SPOTIFY, spoken=arrived, note=f"{said} The track above is playing now."
        )

    @staticmethod
    def _skipped_part(verb: str, skipped: int, count: int, why: str) -> Result:
        """Report a skip that stopped part-way: the tracks it moved by did move."""
        return Result(
            wording.line(
                wording.STOPPED,
                f"{verb.lower()} {skipped} of {count} tracks, then {why}",
                wording.NO_RETRY,
            ),
            ok=False,
            acted=True,
        )

    def _set_volume(self, percent: int) -> Result:
        try:
            self._player_call("PUT", "/me/player/volume", params={"volume_percent": percent})
        except SpotifyError as exc:
            refused = exc.reason == _VOLUME_DISALLOWED or "control device volume" in str(exc)
            if exc.status == HTTPStatus.FORBIDDEN and refused:
                return Result(wording.line(wording.FAILED, NO_VOLUME_CONTROL), ok=False)
            raise
        return Result(
            f"Volume set to {percent} percent.", spoken=f"The volume is at {percent} percent."
        )

    def set_volume(self, args: dict[str, Any]) -> Result:
        """Set the player's volume."""
        return self._set_volume(int(args["percent"]))

    def _volume_plan(self, delta: int) -> dict[str, Any]:
        """Read the volume now and return the one it would change to, as {"current", "target"}.

        Raises:
            OperationError: nothing is playing, the device cannot be turned up from here, or it
                does not say what its volume is.
        """
        state = self._api.player()
        if not state:
            raise OperationError(_NOT_PLAYING)
        device = obj(state.get("device"))
        if device.get("supports_volume") is False:
            raise OperationError(NO_VOLUME_CONTROL)
        current = device.get("volume_percent")
        if not isinstance(current, int):
            msg = "Spotify does not say the current volume"
            raise OperationError(msg)
        return {"current": current, "target": max(0, min(100, current + delta))}

    def prepare_volume(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind a volume change to the exact level it will set."""
        return {**args, **self._volume_plan(int(args["delta"]))}

    def change_volume(self, args: dict[str, Any]) -> Result:
        """Raise or lower the volume by a step: to the level `prepare` bound, else from now."""
        plan = args if "target" in args else self._volume_plan(int(args["delta"]))
        result = self._set_volume(plan["target"])
        if not result.ok:
            return result
        return Result(
            f"Volume changed from {plan['current']} to {plan['target']} percent.",
            spoken=f"The volume is at {plan['target']} percent.",
        )

    def shuffle(self, args: dict[str, Any]) -> Result:
        """Turn shuffle on or off."""
        on = bool(args["on"])
        self._player_call("PUT", "/me/player/shuffle", params={"state": "true" if on else "false"})
        return Result(
            f"Shuffle {'on' if on else 'off'}.", spoken=f"Shuffle's {'on' if on else 'off'}."
        )

    def repeat(self, args: dict[str, Any]) -> Result:
        """Set repeat to off, track or context."""
        self._player_call("PUT", "/me/player/repeat", params={"state": args["mode"]})
        said = {"off": "Repeat's off.", "context": "Repeat's on.", "track": "Repeating this song."}
        return Result(f"Repeat set to {args['mode']}.", spoken=said[args["mode"]])

    def _library_tool(self) -> tuple[str, dict[str, Any]]:
        """Return `spotify_library`'s description and schema: adding to a playlist only if on."""
        if not self._settings.playlist_changes:
            return (
                "Remove the song playing now from the owner's Liked Songs (unlike).",
                {
                    "type": "object",
                    "properties": {"change": {"type": "string", "enum": ["unlike"]}},
                    "required": ["change"],
                    "additionalProperties": False,
                },
            )
        return (
            (
                "Remove the song playing now from the owner's Liked Songs (unlike), or add it "
                "to one of their playlists by name (add_to_playlist)."
            ),
            {
                "type": "object",
                "properties": {
                    "change": {"type": "string", "enum": ["unlike", "add_to_playlist"]},
                    "playlist": {"type": "string", "maxLength": 120},
                },
                "required": ["change"],
                "additionalProperties": False,
            },
        )

    def operations(self) -> list[Operation]:
        """Return every Spotify operation with its schema and default class."""
        return [
            Operation(
                "spotify_play",
                "Play a track, album, artist or playlist on Spotify (query says which), or "
                "kind=liked for the owner's saved songs (shuffled; no query). kind=artist only "
                'when the owner named a person or band. A genre, mood or activity ("some rock", '
                '"something chill", "workout music") is kind=genre, which plays a playlist '
                "for it: never kind=artist, even when an artist is named like it. Use "
                'kind=playlist with mine=true when they said "my" playlist. For "the song X by '
                'Y" set query=X and artist=Y.',
                {
                    "type": "object",
                    "properties": {
                        "query": _QUERY,
                        "kind": {
                            "type": "string",
                            "enum": ["track", "album", "artist", "playlist", "genre", "liked"],
                        },
                        "artist": _ARTIST,
                        "mine": {
                            "type": "boolean",
                            "description": "The owner said it is their own playlist",
                        },
                    },
                    "required": ["kind"],
                    "additionalProperties": False,
                },
                self.play,
                spoken_summary=_play_question,
                prepare=self.prepare_play,
            ),
            Operation(
                "spotify_pause",
                "Pause playback.",
                _NO_ARGS,
                self.pause,
                spoken_summary=lambda _a: "pause the music",
                shortcuts=(_PAUSE,),
            ),
            Operation(
                "spotify_resume",
                "Resume playback, or move it to another Spotify device by its name.",
                {
                    "type": "object",
                    "properties": {
                        "device": {
                            "type": "string",
                            "maxLength": 60,
                            "description": "The device to play on; leave out for where it is",
                        }
                    },
                    "additionalProperties": False,
                },
                self.resume,
                spoken_summary=lambda a: (
                    f"move the music to {_spoken(a['device_name'])}"
                    if a.get("device_name")
                    else "resume the music"
                ),
                prepare=self._prepare_resume,
                shortcuts=(_RESUME,),
            ),
            Operation(
                "spotify_seek",
                "Jump within what is playing: to a second (to_s; 0 restarts it), or forward or "
                "back by seconds (by_s; negative goes back).",
                {
                    "type": "object",
                    "properties": {
                        "to_s": {"type": "integer", "minimum": 0, "maximum": MAX_SEEK_S},
                        "by_s": {"type": "integer", "minimum": -3600, "maximum": 3600},
                    },
                    "additionalProperties": False,
                },
                self._seek,
                clamped=frozenset({"by_s", "to_s"}),
                spoken_summary=_seek_question,
                prepare=self._prepare_seek,
            ),
            Operation(
                "spotify_next",
                "Skip to the next track, or count tracks ahead.",
                _SKIP_ARGS,
                self.next_track,
                clamped=frozenset({"count"}),
                spoken_summary=lambda a: (
                    f"skip {a['count']} tracks" if a.get("count", 1) > 1 else "skip this track"
                ),
                shortcuts=(_NEXT,),
            ),
            Operation(
                "spotify_previous",
                "Go back to the previous track, or count tracks back.",
                _SKIP_ARGS,
                self.previous_track,
                clamped=frozenset({"count"}),
                spoken_summary=lambda a: (
                    f"go back {a['count']} tracks" if a.get("count", 1) > 1 else "go back a track"
                ),
                shortcuts=(_PREVIOUS,),
            ),
            Operation(
                "spotify_set_volume",
                "Set Spotify's own volume (the music player's, not the PC's: pc_volume) to a "
                "percentage. Use it whenever the owner names Spotify or the music.",
                {
                    "type": "object",
                    "properties": {"percent": {"type": "integer", "minimum": 0, "maximum": 100}},
                    "required": ["percent"],
                    "additionalProperties": False,
                },
                self.set_volume,
                clamped=frozenset({"percent"}),
                spoken_summary=lambda a: f"set the volume to {a['percent']} percent",
                shortcuts=(_SET_VOLUME,),
            ),
            Operation(
                "spotify_change_volume",
                "Turn Spotify's own volume (the music player's, not the PC's: pc_volume) up "
                "(positive) or down (negative) by a number of percentage points. Use it whenever "
                "the owner names Spotify or the music.",
                {
                    "type": "object",
                    "properties": {"delta": {"type": "integer", "minimum": -100, "maximum": 100}},
                    "required": ["delta"],
                    "additionalProperties": False,
                },
                self.change_volume,
                clamped=frozenset({"delta"}),
                spoken_summary=lambda a: (
                    f"change the volume from {a['current']} to {a['target']} percent"
                    if "target" in a
                    else _volume_step(int(a["delta"]))
                ),
                prepare=self.prepare_volume,
                shortcuts=(_LOUDER, _QUIETER),
            ),
            Operation(
                "spotify_shuffle",
                "Turn shuffle on or off.",
                {
                    "type": "object",
                    "properties": {"on": {"type": "boolean"}},
                    "required": ["on"],
                    "additionalProperties": False,
                },
                self.shuffle,
                spoken_summary=lambda a: f"turn shuffle {'on' if a['on'] else 'off'}",
                shortcuts=(_SHUFFLE_ON, _SHUFFLE_OFF),
            ),
            Operation(
                "spotify_repeat",
                "Set repeat: off, track (this song) or context (the album or playlist).",
                {
                    "type": "object",
                    "properties": {"mode": {"type": "string", "enum": ["off", "track", "context"]}},
                    "required": ["mode"],
                    "additionalProperties": False,
                },
                self.repeat,
                spoken_summary=lambda a: _REPEAT_QUESTIONS[a["mode"]],
            ),
            Operation(
                "spotify_queue",
                "Add songs to the play queue: one song by title, or several different songs "
                "by an artist in one call (set count, and random_order if asked). "
                "Never call it more than once for one request.",
                {
                    "type": "object",
                    "properties": {
                        "query": _QUERY,
                        "artist": _ARTIST,
                        "count": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": self._settings.queue_max,
                            "description": "How many different songs to queue (default 1)",
                        },
                        "random_order": {
                            "type": "boolean",
                            "description": "Queue them in random order",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                self.queue,
                clamped=frozenset({"count"}),
                spoken_summary=_queue_question,
            ),
            Operation(
                "spotify_like",
                "Save the track that is playing now to the owner's library.",
                _NO_ARGS,
                self.like,
                spoken_summary=lambda a: (
                    f"save {_spoken(a.get('name', 'this track'))} to your library"
                ),
                prepare=lambda _a: self._playing_song(),
                shortcuts=(_LIKE,),
            ),
            Operation(
                "spotify_library",
                *self._library_tool(),
                self._change_library,
                spoken_summary=_library_question,
                prepare=self._prepare_library,
            ),
            Operation(
                "spotify_playlists",
                "List the owner's own playlists by name and size. Use it when they ask what "
                "playlists they have, or when a playlist they named was not found, to pick the one "
                "they meant.",
                _NO_ARGS,
                self.playlists,
                side_effect=False,
                spoken_summary=lambda _a: "list your playlists",
            ),
            Operation(
                "spotify_now_playing",
                "Say what is playing; with more, also the device, the volume, shuffle, what is "
                "queued next and the other devices.",
                {
                    "type": "object",
                    "properties": {"more": {"type": "boolean"}},
                    "additionalProperties": False,
                },
                self.now_playing,
                side_effect=False,
                spoken_summary=lambda _a: "check what's playing",
                shortcuts=(_NOW_PLAYING,),
            ),
        ]


def _listed_playlist(playlist: dict[str, Any]) -> str:
    """Name a playlist with its song count, when Spotify gives one."""
    name = " ".join(str(playlist.get("name") or "(no name)").split())
    total = obj(playlist.get("items") or playlist.get("tracks")).get("total")
    if not isinstance(total, int) or isinstance(total, bool):
        return name
    return f"{name} ({total} song{'' if total == 1 else 's'})"
