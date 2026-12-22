"""Spotify operations against an in-process fake of the Web API (httpx.MockTransport)."""

import difflib
import json
import logging
import random
import re
import threading
import time
from dataclasses import dataclass, field
from itertools import starmap
from typing import TYPE_CHECKING, Any, cast, override

import httpx
import pytest

from jarvis import wording
from jarvis.config import SpotifyConfig
from jarvis.operations import (
    ArgumentError,
    Operation,
    OperationError,
    Result,
    UncertainOutcomeError,
    validate_args,
)
from jarvis.policy import Origin
from jarvis.secretfile import write_private_json
from jarvis_host import espeak
from jarvis_host.spotify.api import API, SpotifyApi
from jarvis_host.spotify.auth import TokenStore
from jarvis_host.spotify.errors import (
    NoDeviceError,
    SpotifyAuthError,
    SpotifyError,
    SpotifyLoginExpired,
)
from jarvis_host.spotify.ops import REFRESH_RETRY_S, SpotifyOps, best_match, likeness, similarity

if TYPE_CHECKING:
    from pathlib import Path


Answer = httpx.Response | Exception
PC = {"id": "d1", "name": "pc", "type": "Computer", "is_active": True}


def _artist_uri(name: str) -> str:
    return f"spotify:artist:{name.replace(' ', '').casefold()}"


def _track(name: str, artist: str, uri: str) -> dict[str, Any]:
    return {
        "type": "track",
        "name": name,
        "uri": uri,
        "artists": [{"name": artist, "uri": _artist_uri(artist)}],
        "album": {"name": f"{name} album", "uri": f"spotify:album:{name}"},
    }


@dataclass
class Clock:
    """One fake clock for the client and the operations; sleeping moves it."""

    now: float = 1000.0
    per_request: float = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class FakeSpotify:
    """A tiny Spotify: canned catalogue, library and player state, with every request recorded."""

    search: dict[str, list[dict[str, Any]]] = field(default_factory=dict[str, list[dict[str, Any]]])
    by_query: dict[tuple[str, str], list[dict[str, Any]]] = field(
        default_factory=dict[tuple[str, str], list[dict[str, Any]]]
    )
    top_artists: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    top_tracks: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    playlists: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    saved: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    queue_items: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    playing_item: dict[str, Any] | None = None
    devices: list[dict[str, Any]] = field(default_factory=lambda: [dict(PC)])
    state: dict[str, Any] | None = None
    page_size: int = 10
    scripts: dict[tuple[str, str], list[Answer]] = field(
        default_factory=dict[tuple[str, str], list[Answer]]
    )
    requests: list[httpx.Request] = field(default_factory=list[httpx.Request])
    clock: Clock = field(default_factory=Clock)
    after_skip: list[dict[str, Any] | None] = field(
        default_factory=list[dict[str, Any] | None]
    )  # the state each skip leads to; Spotify shows it a moment later
    lag_reads: int = 0  # state reads after a skip that still show the state from before it
    ignored_plays: int = 0  # plays Spotify answers but does not start (it happens)
    hidden_context: bool = False  # a started context Spotify's player does not name
    start_lag: int = 0  # player reads after a play that still show what played before it
    relinked: dict[str, str] = field(
        default_factory=dict[str, str]
    )  # a track played -> the copy of it the player shows (Spotify's relinking)
    _arriving: list[dict[str, Any] | None] = field(
        default_factory=list[dict[str, Any] | None], repr=False
    )
    _lag_left: int = field(default=0, repr=False)

    def script(self, method: str, path: str, *answers: Answer) -> None:
        """Answer the next requests to `method path` with `answers` before the normal route."""
        self.scripts.setdefault((method, path), []).extend(answers)

    def calls(self, method: str, path: str) -> list[httpx.Request]:
        return [
            r for r in self.requests if (r.method, r.url.path.removeprefix("/v1")) == (method, path)
        ]

    def bodies(self, method: str, path: str) -> list[Any]:
        return [json.loads(r.content) if r.content else {} for r in self.calls(method, path)]

    @property
    def played(self) -> list[dict[str, Any]]:
        return self.bodies("PUT", "/me/player/play")

    @property
    def transfers(self) -> list[dict[str, Any]]:
        return self.bodies("PUT", "/me/player")

    @property
    def queued(self) -> list[str]:
        return [r.url.params["uri"] for r in self.calls("POST", "/me/player/queue")]

    @property
    def searches(self) -> list[tuple[str, str]]:
        return [(r.url.params["q"], r.url.params["type"]) for r in self.calls("GET", "/search")]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.clock.now += self.clock.per_request
        method, path = request.method, request.url.path.removeprefix("/v1")
        scripted = self.scripts.get((method, path))
        if scripted:
            answer = scripted.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if path == "/search":
            return self._search(request)
        if (method, path) == ("PUT", "/me/player"):
            wanted = json.loads(request.content)["device_ids"]
            for device in self.devices:
                device["is_active"] = device["id"] in wanted
        if (method, path) == ("PUT", "/me/player/play") and request.content:
            self._started(json.loads(request.content))
        skipping = method == "POST" and path in {"/me/player/next", "/me/player/previous"}
        if skipping and self.after_skip:
            self._arriving = [self.after_skip.pop(0)]
            self._lag_left = self.lag_reads
        if method in {"PUT", "POST", "DELETE"}:
            return httpx.Response(204)
        return self._read(path, request)

    def _started(self, body: dict[str, Any]) -> None:
        """Show what a play started, as Spotify's player does, unless the play is ignored."""
        if self.ignored_plays:
            self.ignored_plays -= 1
            return
        before = self.state
        self._show_play(body)
        if self.start_lag:
            self._arriving, self.state = [self.state], before
            self._lag_left = self.start_lag

    def _show_play(self, body: dict[str, Any]) -> None:
        if body.get("uris"):
            uri = str(body["uris"][0])
            item = next(
                (t for ts in self.search.values() for t in ts if t.get("uri") == uri),
                {"type": "track", "uri": uri, "name": uri},
            )
            if uri in self.relinked:
                item = {**item, "uri": self.relinked[uri]}
            self.state = {"is_playing": True, "item": item, "context": None}
        elif body.get("context_uri"):
            first = {"type": "track", "uri": "spotify:track:first", "name": "First"}
            self.state = {
                "is_playing": True,
                "item": first,
                "context": None if self.hidden_context else {"uri": body["context_uri"]},
            }

    def _search(self, request: httpx.Request) -> httpx.Response:
        kind = request.url.params["type"]
        offset = int(request.url.params.get("offset", "0"))
        items = self.by_query.get((request.url.params["q"], kind), self.search.get(kind, []))
        page = items[offset : offset + self.page_size]
        return httpx.Response(200, json={f"{kind}s": {"items": page}})

    def _read(self, path: str, request: httpx.Request) -> httpx.Response:
        routes: dict[str, object] = {
            "/me/player/devices": {"devices": self.devices},
            "/me/top/artists": {"items": self.top_artists},
            "/me/top/tracks": {"items": self.top_tracks},
            "/me/following": {"artists": {"items": []}},
            "/me/player/recently-played": {"items": []},
            "/me/playlists": {"items": self.playlists},
            "/me": {"id": "me"},
            "/me/player/queue": {"currently_playing": self.playing_item, "queue": self.queue_items},
        }
        if path == "/me/player":
            if self._arriving and self._lag_left <= 0:
                self.state = self._arriving.pop()
            self._lag_left -= 1
            if self.state is None:
                return httpx.Response(204)
            return httpx.Response(200, json=self.state)
        if path == "/me/tracks":  # one page of the saved songs, as Spotify pages them
            offset = int(request.url.params.get("offset", "0"))
            limit = int(request.url.params.get("limit", "20"))
            page = self.saved[offset : offset + limit]
            items = [{"track": t} for t in page]
            return httpx.Response(200, json={"items": items, "total": len(self.saved)})
        if path in routes:
            return httpx.Response(200, json=routes[path])
        return httpx.Response(404, json={"error": {"message": f"no route {path}"}})


def build_api[T: SpotifyApi](
    fake: FakeSpotify, tmp_path: Path, settings: SpotifyConfig, api_type: type[T]
) -> T:
    """Build a client over `fake` with a valid stored login, no network and no real sleeping."""
    token_file = tmp_path / f"token-{len(list(tmp_path.glob('token-*.json')))}.json"
    write_private_json(
        token_file,
        {"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 3600},
    )
    http = httpx.Client(base_url=API, transport=httpx.MockTransport(fake.handle))
    return api_type(
        TokenStore("client", token_file),
        http,
        sleep=fake.clock.sleep,
        clock=fake.clock,
        library_ttl_s=settings.library_refresh_s,
    )


def build_ops(
    fake: FakeSpotify,
    tmp_path: Path,
    config: SpotifyConfig | None = None,
    *,
    seeded: bool = True,
    api: SpotifyApi | None = None,
) -> SpotifyOps:
    """Build the operations over `fake`: no network and no real sleeping.

    The song order is seeded unless `seeded` is false (then it is the default entropy source).
    `api` lets a test swap in a client that fails on purpose.
    """
    settings = config or SpotifyConfig(device_name="pc")
    return SpotifyOps(
        api or build_api(fake, tmp_path, settings, SpotifyApi),
        settings,
        # ruff: ignore[suspicious-non-cryptographic-random-usage] - song order
        rng=random.Random(7) if seeded else None,
        clock=fake.clock,
        sleep=fake.clock.sleep,
    )


GLASS_HARBOR = {"name": "Glass Harbor", "uri": "spotify:artist:glassharbor"}
LOW_TIDE = _track("Low Tide", "Glass Harbor", "spotify:track:lowtide")
NIGHT_FERRY = _track("Night Ferry", "Glass Harbor", "spotify:track:ferry")


@pytest.mark.parametrize("heard", ["grass harbor", "glass harbour", "glass arbor"])
def test_misheard_artist_matches_by_spelling(heard: str) -> None:
    assert (
        best_match(heard, [{"name": "Paper Moons", "uri": "x"}, GLASS_HARBOR], 0.6) is GLASS_HARBOR
    )


def test_similarity_ignores_case_and_punctuation() -> None:
    assert similarity("Glass-Harbor!", "glass harbor") == pytest.approx(1.0)
    assert similarity("", "glass harbor") == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("heard", "name"),
    [
        ("flocks days", "Phlox Daze"),
        ("7 Nights Sale", "Seven Knights Sail"),
        ("grass harbor", "Glass Harbor"),
    ],
)
def test_a_misheard_name_is_alike_by_its_sound_or_its_spelling(heard: str, name: str) -> None:
    assert likeness(heard, name) >= 0.85
    assert likeness(heard, name) >= similarity(heard, name)


@pytest.mark.parametrize(
    ("heard", "name"), [("breaking news", "Breaking Lanterns"), ("Green Lanterns", "Paper Moons")]
)
def test_names_that_neither_sound_nor_look_the_same_are_not_alike(heard: str, name: str) -> None:
    assert likeness(heard, name) < 0.8


PHLOX_DAZE = {"name": "Phlox Daze", "uri": "spotify:artist:phloxdaze"}
TOKIO_LANTERNS = {"name": "Tokio Lanterns", "uri": "spotify:artist:tokiolanterns"}


def test_a_name_misheard_as_words_that_sound_the_same_plays_the_owners_artist(
    tmp_path: Path,
) -> None:
    # The owner said "Phlox Daze"; speech-to-text wrote the words it sounds like.
    fake = FakeSpotify(
        search={"artist": [{"name": "Flock Of Days", "uri": "spotify:artist:flock"}]},
        top_artists=[GLASS_HARBOR, PHLOX_DAZE],
    )

    build_ops(fake, tmp_path).play({"query": "flocks days", "kind": "artist"})

    assert fake.played == [{"context_uri": "spotify:artist:phloxdaze"}]


def test_a_number_heard_as_digits_plays_the_owners_song_named_in_words(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"track": [_track("7 Nights", "Other", "spotify:track:other")]},
        top_tracks=[_track("Seven Knights Sail", "Night Circuit", "spotify:track:sail")],
    )

    build_ops(fake, tmp_path).play({"query": "7 Nights Sale", "kind": "track"})

    assert fake.played == [{"uris": ["spotify:track:sail"]}]


def test_the_owners_name_that_sounds_the_same_beats_a_hit_spelled_like_the_mishearing(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(
        search={"artist": [{"name": "Tokyo Lantern", "uri": "spotify:artist:tokyolantern"}]},
        top_artists=[TOKIO_LANTERNS],
    )

    build_ops(fake, tmp_path).play({"query": "Tokyo Lanterns", "kind": "artist"})

    assert fake.played == [{"context_uri": "spotify:artist:tokiolanterns"}]


def test_names_in_another_script_are_alike_only_by_spelling() -> None:
    assert likeness("東京", "大阪") == pytest.approx(0.0)


def test_a_hit_as_alike_as_the_owners_item_is_played(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"artist": [{"name": "Paper Moons", "uri": "spotify:artist:hit"}]},
        top_artists=[{"name": "Paper Moons", "uri": "spotify:artist:mine"}],
    )

    build_ops(fake, tmp_path).play({"query": "Paper Moon", "kind": "artist"})

    assert fake.played == [{"context_uri": "spotify:artist:hit"}]


def test_a_close_hit_of_the_kind_asked_beats_the_owners_item_of_another_kind(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(
        search={"track": [_track("Green Lantern", "Paper Moons", "spotify:track:lantern")]},
        top_artists=[{"name": "Green Lanterns", "uri": "spotify:artist:lanterns"}],
    )

    build_ops(fake, tmp_path).play({"query": "Green Lanterns", "kind": "track"})

    assert fake.played == [{"uris": ["spotify:track:lantern"]}]


def test_a_hit_named_with_a_null_character_is_still_played(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"artist": [{"name": "Glass\x00 Harbor", "uri": "spotify:artist:g"}]})

    build_ops(fake, tmp_path).play({"query": "glass harbor", "kind": "artist"})

    assert fake.played == [{"context_uri": "spotify:artist:g"}]


def test_a_library_name_espeak_cannot_take_does_not_spoil_the_refresh(tmp_path: Path) -> None:
    fake = FakeSpotify(
        top_artists=[{"name": "Bad\x00Name", "uri": "spotify:artist:bad"}, GLASS_HARBOR]
    )
    ops = build_ops(fake, tmp_path)

    ops.refresh()

    assert "Glass Harbor" in ops.artist_names()


@pytest.mark.parametrize(
    ("heard", "name"),
    [
        ("grass harbor", "Glass Harbor"),
        ("secund sun", "Second Sun"),
        ("Glass Harbour", "glass harbor"),
    ],
)
def test_spelling_counts_as_it_did_before_sounds_were_compared(heard: str, name: str) -> None:
    assert likeness(heard, name) >= similarity(heard, name)
    assert similarity(heard, name) == pytest.approx(
        difflib.SequenceMatcher(None, _letters(heard), _letters(name)).ratio()
    )


def test_an_exact_hit_is_played_though_the_owner_has_a_name_that_sounds_close(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(
        search={"artist": [{"name": "Green Lanterns", "uri": "spotify:artist:green"}]},
        top_artists=[{"name": "Grey Lanterns", "uri": "spotify:artist:grey"}],
    )

    build_ops(fake, tmp_path).play({"query": "Green Lanterns", "kind": "artist"})

    assert fake.played == [{"context_uri": "spotify:artist:green"}]


def test_a_hit_by_the_artist_named_beats_the_owners_song_by_another(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"track": [_track("Tokyo Lantern", "Paper Moons", "spotify:track:moons")]},
        top_tracks=[_track("Tokio Lanterns", "Night Circuit", "spotify:track:circuit")],
    )

    build_ops(fake, tmp_path).play(
        {"query": "Tokyo Lanterns", "kind": "track", "artist": "Paper Moons"}
    )

    assert fake.played == [{"uris": ["spotify:track:moons"]}]


def test_exact_search_hit_is_played_with_one_search(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})

    result = build_ops(fake, tmp_path).play({"query": "low tide", "kind": "track"})

    assert result.ok
    assert fake.played == [{"uris": ["spotify:track:lowtide"]}]
    assert fake.searches == [("low tide", "track")]
    assert not fake.calls("GET", "/me/top/artists")


def test_a_song_by_an_artist_searches_with_both_filters(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})

    build_ops(fake, tmp_path).play({"query": "Low Tide", "kind": "track", "artist": "Glass Harbor"})

    assert fake.searches == [('track:"Low Tide" artist:"Glass Harbor"', "track")]
    assert fake.played == [{"uris": ["spotify:track:lowtide"]}]


def test_double_quotes_are_removed_from_the_filter_values(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})

    build_ops(fake, tmp_path).play(
        {"query": 'Low "Tide"', "kind": "track", "artist": 'Glass "Harbor'}
    )

    assert fake.searches == [('track:"Low Tide" artist:"Glass Harbor"', "track")]


def test_an_empty_filtered_search_falls_back_to_plain_text(tmp_path: Path) -> None:
    fake = FakeSpotify(
        by_query={
            ('track:"Low Tide" artist:"Glass Harbor"', "track"): [],
            ("Low Tide Glass Harbor", "track"): [LOW_TIDE],
        }
    )

    result = build_ops(fake, tmp_path).play(
        {"query": "Low Tide", "kind": "track", "artist": "Glass Harbor"}
    )

    assert result.ok
    assert [q for q, _ in fake.searches] == [
        'track:"Low Tide" artist:"Glass Harbor"',
        "Low Tide Glass Harbor",
    ]
    assert fake.played == [{"uris": ["spotify:track:lowtide"]}]


def test_the_title_is_scored_against_the_name_only(tmp_path: Path) -> None:
    # A title-plus-artist query used to score 0.71 against the right song and trigger the
    # library fallback; now the title alone decides, so no library call is made.
    fake = FakeSpotify(search={"track": [LOW_TIDE]})

    build_ops(fake, tmp_path).play({"query": "Low Tide", "kind": "track", "artist": "Glass Harbor"})

    assert not fake.calls("GET", "/me/top/artists")
    assert not fake.calls("GET", "/me/top/tracks")


def test_every_hit_is_examined_not_only_the_first(tmp_path: Path) -> None:
    hits = [
        _track("Low Tide Remixed Megamix", "DJ Nobody", "spotify:track:mix"),
        _track("Slow Tide", "Other", "spotify:track:slow"),
        LOW_TIDE,
    ]
    fake = FakeSpotify(search={"track": hits})

    build_ops(fake, tmp_path).play({"query": "low tide", "kind": "track"})

    assert fake.played == [{"uris": ["spotify:track:lowtide"]}]


def test_an_exact_title_beats_a_closer_spelling_and_ties_keep_api_order(tmp_path: Path) -> None:
    first = _track("Low Tide", "A", "spotify:track:first")
    second = _track("Low Tide", "B", "spotify:track:second")
    fake = FakeSpotify(
        search={"track": [_track("Low Tides", "C", "spotify:track:near"), first, second]}
    )

    build_ops(fake, tmp_path).play({"query": "low tide", "kind": "track"})

    assert fake.played == [{"uris": ["spotify:track:first"]}]


def test_the_requested_artist_decides_between_equal_titles(tmp_path: Path) -> None:
    cover = _track("Low Tide", "Cover Band", "spotify:track:cover")
    fake = FakeSpotify(search={"track": [cover, LOW_TIDE]})

    build_ops(fake, tmp_path).play(
        {"query": "Low Tide", "kind": "track", "artist": "glass harbour"}
    )

    assert fake.played == [{"uris": ["spotify:track:lowtide"]}]


def test_a_title_found_only_by_another_artist_is_not_played_and_is_named(tmp_path: Path) -> None:
    # The owner's rule (2026-12-02): when nothing matches, widen the search, and if it still
    # finds nothing, do not play something else. The closest hit is named, so the owner can be
    # asked about it.
    fake = FakeSpotify(search={"track": [_track("Low Tide", "Cover Band", "spotify:track:cover")]})

    result = build_ops(fake, tmp_path).play(
        {"query": "Low Tide", "kind": "track", "artist": "Night Circuit"}
    )

    assert not result.ok
    assert fake.played == []
    assert result.text == "Low Tide by Cover Band"  # only Spotify's name is its text
    assert result.origin is Origin.SPOTIFY
    assert "not played" in (result.note or "")
    assert len(fake.searches) > 1  # it looked wider before giving up


def test_a_play_spotify_did_not_start_is_sent_once_more(tmp_path: Path) -> None:
    """Spotify answered a play and kept playing what it was on; the owner was told it played."""
    fake = FakeSpotify(
        search={"track": [_track("Low Tide", "Night Circuit", "spotify:track:night")]},
        ignored_plays=1,
        state={"is_playing": True, "item": _track("Emily", "Else", "spotify:track:emily")},
    )

    result = build_ops(fake, tmp_path).play({"query": "Low Tide", "kind": "track"})

    assert result.ok
    assert fake.played == [{"uris": ["spotify:track:night"]}] * 2


def test_a_play_spotify_never_starts_says_what_plays_instead(tmp_path: Path) -> None:
    other = _track("Emily", "Someone Else", "spotify:track:emily")
    fake = FakeSpotify(
        search={"track": [_track("Low Tide", "Night Circuit", "spotify:track:night")]},
        ignored_plays=2,
        state={"is_playing": True, "item": other, "context": None},
    )

    result = build_ops(fake, tmp_path).play({"query": "Low Tide", "kind": "track"})

    assert not result.ok
    assert "Emily by Someone Else" in result.text
    assert result.origin is Origin.SPOTIFY
    assert "did not start" in (result.note or "")


def test_a_relinked_copy_of_the_track_counts_as_started(tmp_path: Path) -> None:
    """Spotify plays another copy of the same recording; the track object has no `linked_from`."""
    track = {**_track("Low Tide", "Night Circuit", "spotify:track:night")}
    track["external_ids"] = {"isrc": "XX0000000001"}
    fake = FakeSpotify(
        search={"track": [track]},
        relinked={"spotify:track:night": "spotify:track:night-copy"},
        state={"is_playing": True, "item": _track("Emily", "Else", "spotify:track:emily")},
    )

    result = build_ops(fake, tmp_path).play({"query": "Low Tide", "kind": "track"})

    assert result.ok
    assert len(fake.played) == 1


def test_a_play_spotify_starts_slowly_is_not_sent_again(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"track": [_track("Low Tide", "Night Circuit", "spotify:track:night")]},
        start_lag=5,  # about two seconds of reads before the player shows it
        state={"is_playing": True, "item": _track("Emily", "Else", "spotify:track:emily")},
    )

    result = build_ops(fake, tmp_path).play({"query": "Low Tide", "kind": "track"})

    assert result.ok
    assert len(fake.played) == 1


def test_an_ad_playing_after_a_play_is_not_taken_as_a_failure(tmp_path: Path) -> None:
    ad = {"is_playing": True, "item": None, "currently_playing_type": "ad", "context": None}
    fake = FakeSpotify(
        search={"track": [_track("Low Tide", "Night Circuit", "spotify:track:night")]},
        ignored_plays=2,
        state=ad,
    )

    result = build_ops(fake, tmp_path).play({"query": "Low Tide", "kind": "track"})

    assert result.ok
    assert len(fake.played) == 1


def test_a_context_that_started_is_known_by_its_uri(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"artist": [GLASS_HARBOR]})

    result = build_ops(fake, tmp_path).play({"query": "Glass Harbor", "kind": "artist"})

    assert result.ok
    assert len(fake.played) == 1


def test_a_context_the_player_does_not_name_still_counts_as_started(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"artist": [GLASS_HARBOR]}, hidden_context=True)

    result = build_ops(fake, tmp_path).play({"query": "Glass Harbor", "kind": "artist"})

    assert result.ok
    assert len(fake.played) == 1


def test_a_different_context_playing_means_the_play_did_not_start(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"artist": [GLASS_HARBOR]},
        ignored_plays=2,
        state={
            "is_playing": True,
            "item": _track("Emily", "Someone Else", "spotify:track:emily"),
            "context": {"uri": "spotify:playlist:other"},
        },
    )

    result = build_ops(fake, tmp_path).play({"query": "Glass Harbor", "kind": "artist"})

    assert not result.ok
    assert len(fake.played) == 2


def test_an_artist_asked_with_its_own_name_as_the_artist_plays(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"artist": [GLASS_HARBOR]})

    result = build_ops(fake, tmp_path).play(
        {"query": "Glass Harbor", "kind": "artist", "artist": "Glass Harbor"}
    )

    assert result.ok


def test_an_artist_named_unlike_the_artist_argument_is_not_played(tmp_path: Path) -> None:
    # The model asked for the artist "Tabula Rasa" while naming the artist "Wind Walkers": the
    # song's title, not the artist. An artist called "Tabula Rasa" is not what was asked.
    title_band = {"type": "artist", "name": "Tabula Rasa", "uri": "spotify:artist:tr"}
    fake = FakeSpotify(search={"artist": [title_band]})

    result = build_ops(fake, tmp_path).play(
        {"query": "Tabula Rasa", "kind": "artist", "artist": "Wind Walkers"}
    )

    assert not result.ok
    assert fake.played == []


def test_a_library_song_by_another_artist_is_not_played(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"track": []},
        top_tracks=[_track("Tabula Rasa", "Mandragora Titania", "spotify:track:mine")],
    )

    result = build_ops(fake, tmp_path).play(
        {"query": "Tabula Rasa", "kind": "track", "artist": "Wind Walkers"}
    )

    assert not result.ok
    assert fake.played == []


def test_songs_of_an_artist_spotify_does_not_know_are_not_queued(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"artist": [], "track": [_track("x", "Cover Band", "spotify:track:cover")]}
    )

    result = build_ops(fake, tmp_path).queue({"query": "x", "count": 3, "artist": "Night Circuit"})

    assert not result.ok
    assert fake.queued == []


def test_songs_of_an_unknown_artist_named_only_as_the_query_are_not_queued(
    tmp_path: Path,
) -> None:
    bar = {"type": "artist", "name": "Bar Tzabary", "uri": "spotify:artist:bt"}
    fake = FakeSpotify(
        search={"artist": [bar], "track": [_track("Song", "Whoever", "spotify:track:w")]}
    )

    result = build_ops(fake, tmp_path).queue({"query": "Tabu Tabu Lrasa", "count": 3})

    assert not result.ok
    assert fake.queued == []


def test_a_song_containing_the_words_asked_is_not_played_for_them(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [_track("Brain Damage", "Someone", "spotify:track:b")]})

    result = build_ops(fake, tmp_path).play({"query": "rain", "kind": "track"})

    assert not result.ok


def test_a_public_playlist_unlike_its_name_is_not_played_but_a_genre_is(tmp_path: Path) -> None:
    odd = {"type": "playlist", "name": "Completely Other", "uri": "spotify:playlist:o"}
    fake = FakeSpotify(search={"playlist": [odd]})
    ops = build_ops(fake, tmp_path)

    assert not ops.play({"query": "Night Drive", "kind": "playlist"}).ok
    assert ops.play({"query": "Night Drive", "kind": "genre"}).ok


def test_a_slightly_misheard_artist_still_plays_the_title(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"track": [_track("Low Tide", "Night Circuit", "spotify:track:night")]}
    )

    build_ops(fake, tmp_path).play({"query": "Low Tide", "kind": "track", "artist": "Nite Circuit"})

    assert fake.played == [{"uris": ["spotify:track:night"]}]


def test_the_named_artists_song_found_by_the_title_alone_is_played(tmp_path: Path) -> None:
    other = _track("Low Tide", "Cover Band", "spotify:track:cover")
    right = _track("Low Tide", "Night Circuit", "spotify:track:night")
    fake = FakeSpotify(
        by_query={
            ('track:"Low Tide" artist:"Night Circuit"', "track"): [],
            ("Low Tide Night Circuit", "track"): [other],
            ("Low Tide", "track"): [other, right],
        }
    )

    build_ops(fake, tmp_path).play(
        {"query": "Low Tide", "kind": "track", "artist": "Night Circuit"}
    )

    assert fake.played == [{"uris": ["spotify:track:night"]}]


def test_a_title_beyond_the_first_page_of_hits_is_played(tmp_path: Path) -> None:
    others = [_track(f"Tidal Song {n}", "Someone", f"spotify:track:o{n}") for n in range(12)]
    right = _track("Low Tide", "Night Circuit", "spotify:track:night")
    fake = FakeSpotify(search={"track": [*others, right]})

    build_ops(fake, tmp_path).play({"query": "Low Tide", "kind": "track"})

    assert fake.played == [{"uris": ["spotify:track:night"]}]


def test_nothing_like_the_request_plays_nothing(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"track": [_track("Completely Different", "Someone", "spotify:track:x")]}
    )

    result = build_ops(fake, tmp_path).play({"query": "Low Tide", "kind": "track"})

    assert not result.ok
    assert fake.played == []


def test_an_artist_unlike_the_name_asked_is_not_played(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"artist": [{"type": "artist", "name": "Bar Tzabary", "uri": "spotify:artist:bt"}]}
    )

    result = build_ops(fake, tmp_path).play({"query": "Tabu Tabu Lrasa", "kind": "artist"})

    assert not result.ok
    assert fake.played == []


def test_the_title_and_artist_said_together_as_the_query_still_play(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"track": [_track("Low Tide", "Night Circuit", "spotify:track:night")]}
    )

    build_ops(fake, tmp_path).play({"query": "Low Tide Night Circuit", "kind": "track"})

    assert fake.played == [{"uris": ["spotify:track:night"]}]


def test_a_single_song_unlike_the_request_is_not_queued(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"track": [_track("Completely Different", "Someone", "spotify:track:x")]}
    )

    result = build_ops(fake, tmp_path).queue({"query": "Low Tide", "count": 1})

    assert not result.ok
    assert fake.queued == []


def test_a_remastered_version_still_counts_as_the_title(tmp_path: Path) -> None:
    remaster = _track("Low Tide - Remastered 2011", "Glass Harbor", "spotify:track:remaster")
    fake = FakeSpotify(
        search={"track": [remaster]}, top_tracks=[_track("Low Tides", "X", "spotify:track:x")]
    )

    build_ops(fake, tmp_path).play({"query": "low tide", "kind": "track"})

    assert fake.played == [{"uris": ["spotify:track:remaster"]}]
    assert not fake.calls("GET", "/me/top/tracks")


def test_misheard_artist_asked_as_track_plays_the_owners_artist(tmp_path: Path) -> None:
    # The owner said "play a Glass Harbor song"; speech-to-text heard "grass harbor" and the
    # model asked for a track. Spotify's top track hit is an unrelated song.
    fake = FakeSpotify(
        search={"track": [_track("Harbor Lights", "Paper Moons", "spotify:track:moons")]},
        top_artists=[GLASS_HARBOR],
    )

    build_ops(fake, tmp_path).play({"query": "grass harbor", "kind": "track"})

    assert fake.played == [{"context_uri": "spotify:artist:glassharbor"}]


def test_misheard_track_falls_back_to_owners_track(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"track": [_track("Something Else", "Other", "spotify:track:other")]},
        top_tracks=[_track("Second Sun", "Night Circuit", "spotify:track:sun")],
    )

    build_ops(fake, tmp_path).play({"query": "secund sun", "kind": "track"})

    assert fake.played == [{"uris": ["spotify:track:sun"]}]


def test_owners_playlist_is_preferred(tmp_path: Path) -> None:
    fake = FakeSpotify(
        playlists=[{"name": "2031 NEON TASTE", "uri": "spotify:playlist:mine"}],
        search={"playlist": [{"name": "Neon Classics", "uri": "spotify:playlist:public"}]},
    )

    build_ops(fake, tmp_path).play({"query": "2031 neon taste", "kind": "playlist"})

    assert fake.played == [{"context_uri": "spotify:playlist:mine"}]
    assert not fake.calls("GET", "/search")


def test_a_public_playlist_is_played_when_the_owner_has_none_like_it(tmp_path: Path) -> None:
    fake = FakeSpotify(
        playlists=[{"name": "Gym", "uri": "spotify:playlist:mine"}],
        search={"playlist": [{"name": "Rainy Day Jazz", "uri": "spotify:playlist:public"}]},
    )

    build_ops(fake, tmp_path).play({"query": "rainy day jazz", "kind": "playlist"})

    assert fake.played == [{"context_uri": "spotify:playlist:public"}]


@pytest.mark.parametrize("name", ["spotify_set_volume", "spotify_change_volume"])
def test_the_volume_descriptions_say_they_change_spotifys_volume_not_the_pcs(
    tmp_path: Path, name: str
) -> None:
    # "Volume up to 75 percent on Spotify" turned up the PC instead.
    description = find_op(build_ops(FakeSpotify(), tmp_path), name).description

    assert "Spotify's own volume" in description
    assert "not the PC's" in description
    assert "pc_volume" in description


def test_a_genre_request_plays_a_playlist_and_never_an_artist_named_like_it(
    tmp_path: Path,
) -> None:
    rock_music = {"name": "Rock Music", "uri": "spotify:artist:rockmusic"}
    fake = FakeSpotify(
        search={
            "artist": [rock_music],
            "playlist": [{"name": "Rock Classics", "uri": "spotify:playlist:rockclassics"}],
        }
    )
    play = find_op(build_ops(fake, tmp_path), "spotify_play")

    args = validate_args(play, {"kind": "genre", "query": "rock music"})
    assert play.prepare is not None
    result = play.run(play.prepare(args))

    assert result.ok
    assert fake.played == [{"context_uri": "spotify:playlist:rockclassics"}]
    assert [kind for _query, kind in fake.searches] == ["playlist"]


def test_a_genre_request_prefers_the_owners_own_playlist_of_that_name(tmp_path: Path) -> None:
    fake = FakeSpotify(
        playlists=[{"name": "Rock", "uri": "spotify:playlist:mine"}],
        search={"playlist": [{"name": "Rock Classics", "uri": "spotify:playlist:public"}]},
    )

    build_ops(fake, tmp_path).play({"query": "rock", "kind": "genre"})

    assert fake.played == [{"context_uri": "spotify:playlist:mine"}]


def test_a_genre_nothing_matches_says_so_after_a_playlist_search(tmp_path: Path) -> None:
    fake = FakeSpotify()

    result = build_ops(fake, tmp_path).play({"query": "zzz", "kind": "genre"})

    assert not result.ok
    assert result.text.startswith("Failed: nothing on Spotify matched")
    assert [kind for _query, kind in fake.searches] == ["playlist"]


def test_a_genre_is_asked_about_as_some_of_it(tmp_path: Path) -> None:
    play = find_op(build_ops(FakeSpotify(), tmp_path), "spotify_play")

    assert play.spoken_summary({"kind": "genre", "query": "rock"}) == "play some rock"
    found = {"kind": "genre", "query": "rock", "found": "playlist", "name": "Rock Classics"}
    assert play.spoken_summary(found) == "play the playlist Rock Classics"


def test_the_play_description_sends_a_genre_or_mood_to_the_genre_kind(tmp_path: Path) -> None:
    play = find_op(build_ops(FakeSpotify(), tmp_path), "spotify_play")

    assert "genre" in play.parameters["properties"]["kind"]["enum"]
    assert "kind=genre" in play.description
    assert "named" in play.description  # an artist only when a person or band is named


def test_my_playlist_never_falls_back_to_a_public_one(tmp_path: Path) -> None:
    fake = FakeSpotify(
        playlists=[{"name": "Gym", "uri": "spotify:playlist:mine"}],
        search={"playlist": [{"name": "Rainy Day Jazz", "uri": "spotify:playlist:public"}]},
    )

    result = build_ops(fake, tmp_path).play(
        {"query": "rainy day jazz", "kind": "playlist", "mine": True}
    )

    assert not result.ok
    assert result.text == 'Failed: the owner has no playlist called "rainy day jazz".'
    assert result.origin is Origin.TOOL_STATUS
    assert fake.played == []
    assert not fake.calls("GET", "/search")


def test_my_playlist_accepts_a_loose_spelling_of_the_owners_own(tmp_path: Path) -> None:
    fake = FakeSpotify(playlists=[{"name": "Morning Run Mix", "uri": "spotify:playlist:mine"}])

    build_ops(fake, tmp_path).play({"query": "morning ron", "kind": "playlist", "mine": True})

    assert fake.played == [{"context_uri": "spotify:playlist:mine"}]


def test_the_owners_playlists_are_listed_so_a_loose_name_can_reach_one(tmp_path: Path) -> None:
    # #79: the model said it could not list the owner's playlists, so it never chose one.
    fake = FakeSpotify(
        playlists=[
            {"name": "Rock Classics", "uri": "spotify:playlist:rock", "tracks": {"total": 120}},
            {"name": "Chill", "uri": "spotify:playlist:chill", "items": {"total": 1}},
        ]
    )
    ops = build_ops(fake, tmp_path)

    listed = ops.playlists({})

    assert listed.ok
    assert listed.origin is Origin.SPOTIFY
    assert listed.text == "The owner has 2 playlists: Rock Classics (120 songs); Chill (1 song)."
    ops.play({"query": "Rock Classics", "kind": "playlist", "mine": True})
    assert fake.played == [{"context_uri": "spotify:playlist:rock"}]


def test_listing_playlists_changes_nothing_and_says_when_there_are_none(tmp_path: Path) -> None:
    ops = build_ops(FakeSpotify(), tmp_path)
    (operation,) = [op for op in ops.operations() if op.name == "spotify_playlists"]

    assert not operation.side_effect
    assert ops.playlists({}).text == "The owner has no playlists."


def test_liked_songs_play_the_owners_saved_tracks_shuffled(tmp_path: Path) -> None:
    saved = [_track(f"Song {i}", "Night Circuit", f"spotify:track:{i}") for i in range(30)]
    fake = FakeSpotify(saved=saved)

    result = build_ops(fake, tmp_path).play({"query": "my liked songs", "kind": "liked"})

    assert result.ok
    (body,) = fake.played
    assert sorted(body["uris"]) == sorted(t["uri"] for t in saved)
    assert body["uris"] != [t["uri"] for t in saved]
    assert fake.calls("GET", "/me/tracks")[0].url.params["limit"] == "50"
    assert not fake.calls("GET", "/search")


def test_a_big_library_of_liked_songs_plays_songs_from_all_of_it(tmp_path: Path) -> None:
    saved = [_track(f"Song {i}", "Night Circuit", f"spotify:track:{i}") for i in range(2000)]
    fake = FakeSpotify(saved=saved)

    result = build_ops(fake, tmp_path).play({"query": "my liked songs", "kind": "liked"})

    assert result.ok
    (body,) = fake.played
    played = [int(uri.rsplit(":", 1)[1]) for uri in body["uris"]]
    assert len(played) == len(set(played)) == 50
    assert max(played) >= 50  # not only the newest page
    assert len(fake.calls("GET", "/me/tracks")) <= 4
    assert "50 of the owner's liked songs" in result.text


def test_liked_songs_need_no_query(tmp_path: Path) -> None:
    fake = FakeSpotify(saved=[_track("Song 1", "Night Circuit", "spotify:track:1")])
    play = find_op(build_ops(fake, tmp_path), "spotify_play")

    args = validate_args(play, {"kind": "liked"})
    result = play.run(args)

    assert args == {"kind": "liked"}
    assert result.ok
    assert fake.played == [{"uris": ["spotify:track:1"]}]


@pytest.mark.parametrize("kind", ["track", "album", "artist", "playlist", "genre"])
def test_every_other_kind_says_to_name_what_to_play(tmp_path: Path, kind: str) -> None:
    fake = FakeSpotify()
    play = find_op(build_ops(fake, tmp_path), "spotify_play")
    args = validate_args(play, {"kind": kind})

    assert play.prepare is not None
    with pytest.raises(OperationError, match="Ask the owner what to play"):
        play.prepare(args)
    with pytest.raises(OperationError, match="Ask the owner what to play"):
        play.run(args)
    assert fake.requests == []


def test_an_empty_query_is_still_refused_by_validation(tmp_path: Path) -> None:
    play = find_op(build_ops(FakeSpotify(), tmp_path), "spotify_play")

    with pytest.raises(ArgumentError, match="query must not be empty"):
        validate_args(play, {"kind": "track", "query": " "})


def test_liked_songs_with_nothing_saved_say_so(tmp_path: Path) -> None:
    fake = FakeSpotify()

    result = build_ops(fake, tmp_path).play({"query": "liked songs", "kind": "liked"})

    assert not result.ok
    assert "saved" in result.text
    assert fake.played == []


def test_nothing_found_reports_failure(tmp_path: Path) -> None:
    fake = FakeSpotify()

    result = build_ops(fake, tmp_path).play({"query": "zzzz", "kind": "track"})

    assert not result.ok
    assert fake.played == []


def test_a_found_item_reports_with_spotifys_origin(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})

    result = build_ops(fake, tmp_path).play({"query": "low tide", "kind": "track"})

    assert result.origin is Origin.SPOTIFY
    assert "Low Tide" in result.text


def _catalogue(n: int, artist: str = "Night Circuit") -> list[dict[str, Any]]:
    return [_track(f"Song {i}", artist, f"spotify:track:{i}") for i in range(n)]


def test_queue_one_track_by_default(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(3)})

    build_ops(fake, tmp_path).queue({"query": "song 0"})

    assert fake.queued == ["spotify:track:0"]


def test_queue_several_distinct_tracks_across_search_pages(tmp_path: Path) -> None:
    # "queue up 14 Night Circuit songs": Spotify returns at most 10 results per page.
    fake = FakeSpotify(search={"track": _catalogue(24)})

    result = build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 14})

    assert result.ok
    assert fake.queued == [f"spotify:track:{i}" for i in range(14)]


def test_queue_skips_versions_of_the_same_song(tmp_path: Path) -> None:
    tracks = [
        _track("Low Tide", "Night Circuit", "spotify:track:a"),
        _track("Low Tide - Remix", "Night Circuit", "spotify:track:b"),
        _track("Paper Boats - Single Version", "Night Circuit", "spotify:track:c"),
        _track("Paper Boats", "Night Circuit", "spotify:track:d"),
        _track("Second Sun", "Night Circuit", "spotify:track:e"),
    ]
    fake = FakeSpotify(search={"track": tracks})

    build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 3})

    assert fake.queued == ["spotify:track:a", "spotify:track:c", "spotify:track:e"]


def test_queue_in_random_order_is_a_shuffled_pick(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(30)})

    build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 10, "random_order": True})

    assert len(set(fake.queued)) == 10
    assert fake.queued != [f"spotify:track:{i}" for i in range(10)]
    assert max(int(uri.rsplit(":", 1)[1]) for uri in fake.queued) >= 20  # drawn from the wider pool


def test_random_order_is_not_fixed_by_default(tmp_path: Path) -> None:
    # Two default-built players must not pick the same ten of forty songs in the same order;
    # with a fixed seed they would. A false failure is about 1 in 10**15.
    orders: list[list[str]] = []
    for _run in range(2):
        fake = FakeSpotify(search={"track": _catalogue(40)})
        ops = build_ops(fake, tmp_path, seeded=False)
        ops.queue({"query": "Night Circuit", "count": 10, "random_order": True})
        orders.append(fake.queued)
    assert orders[0] != orders[1]


def test_queue_reports_fewer_when_spotify_has_fewer(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(4)})

    result = build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 10})

    assert result.ok
    assert len(fake.queued) == 4


def test_queue_pages_by_what_spotify_actually_returned(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(12)}, page_size=3)

    build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 7})

    assert fake.queued == [f"spotify:track:{i}" for i in range(7)]


def test_a_playlist_made_after_the_cache_is_found_without_waiting(tmp_path: Path) -> None:
    fake = FakeSpotify(playlists=[{"name": "Gym", "uri": "spotify:playlist:gym"}])
    ops = build_ops(fake, tmp_path)
    ops.play({"query": "gym", "kind": "playlist", "mine": True})

    fake.playlists.append({"name": "Sunday Chores", "uri": "spotify:playlist:chores"})
    result = ops.play({"query": "sunday chores", "kind": "playlist", "mine": True})

    assert result.ok
    assert fake.played[-1] == {"context_uri": "spotify:playlist:chores"}


def test_playlists_are_not_fetched_again_for_every_request(tmp_path: Path) -> None:
    fake = FakeSpotify(playlists=[{"name": "Gym", "uri": "spotify:playlist:gym"}])
    ops = build_ops(fake, tmp_path)

    ops.play({"query": "gym", "kind": "playlist", "mine": True})
    ops.play({"query": "gym", "kind": "playlist", "mine": True})

    assert len(fake.calls("GET", "/me/playlists")) == 1


def test_a_public_playlist_request_fetches_the_owners_playlists_once(tmp_path: Path) -> None:
    fake = FakeSpotify(
        playlists=[{"name": "Chill", "uri": "spotify:playlist:chill"}],
        search={"playlist": [{"name": "Gym Mix", "uri": "spotify:playlist:gym"}]},
    )

    result = build_ops(fake, tmp_path).play({"query": "Gym Mix", "kind": "playlist"})

    assert result.ok
    assert fake.played == [{"context_uri": "spotify:playlist:gym"}]
    assert len(fake.calls("GET", "/me/playlists")) == 1


def test_a_cached_miss_fetches_the_playlists_again_once(tmp_path: Path) -> None:
    fake = FakeSpotify(
        playlists=[{"name": "Chill", "uri": "spotify:playlist:chill"}],
        search={"playlist": [{"name": "Gym Mix", "uri": "spotify:playlist:gym"}]},
    )
    ops = build_ops(fake, tmp_path)
    ops.play({"query": "chill", "kind": "playlist", "mine": True})

    ops.play({"query": "Gym Mix", "kind": "playlist"})

    assert len(fake.calls("GET", "/me/playlists")) == 2


def spotify_error(
    status: int, reason: str, message: str = "Player command failed"
) -> httpx.Response:
    return httpx.Response(
        status, json={"error": {"status": status, "message": message, "reason": reason}}
    )


def no_device() -> httpx.Response:
    return spotify_error(404, "NO_ACTIVE_DEVICE", "Player command failed: No active device found")


def inactive_pc(name: str = "pc", device_id: str = "d1") -> dict[str, Any]:
    return {"id": device_id, "name": name, "type": "Computer", "is_active": False}


def playing_state(
    *,
    playing: bool = True,
    volume: int | None = 40,
    supports_volume: bool = True,
    item: dict[str, Any] | None = None,
    progress_ms: int = 0,
) -> dict[str, Any]:
    return {
        "is_playing": playing,
        "currently_playing_type": "track",
        "item": item or LOW_TIDE,
        "progress_ms": progress_ms,
        "device": {**PC, "volume_percent": volume, "supports_volume": supports_volume},
        "shuffle_state": False,
    }


# --- Where playback goes: devices, transfer and launching (4e, 4f) ---


def test_play_without_a_configured_device_sends_the_command_at_once(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})

    result = build_ops(fake, tmp_path, SpotifyConfig()).play({"query": "low tide", "kind": "track"})

    assert result.ok
    assert fake.played == [{"uris": ["spotify:track:lowtide"]}]
    (request,) = fake.calls("PUT", "/me/player/play")
    assert "device_id" not in request.url.params
    assert not fake.calls("GET", "/me/player/devices")
    assert not fake.transfers
    assert result.origin is Origin.SPOTIFY
    assert "pc" not in result.text


def test_a_listed_but_inactive_device_gets_playback_transferred_then_the_command(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, devices=[inactive_pc()])
    fake.script("PUT", "/me/player/play", no_device())

    result = build_ops(fake, tmp_path, SpotifyConfig()).play({"query": "low tide", "kind": "track"})

    assert result.ok
    assert fake.transfers == [{"device_ids": ["d1"], "play": False}]
    first, second = fake.calls("PUT", "/me/player/play")
    assert "device_id" not in first.url.params
    assert second.url.params["device_id"] == "d1"
    assert fake.played[-1] == {"uris": ["spotify:track:lowtide"]}


def test_play_with_no_player_asks_the_owner_instead_of_opening_spotify(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, devices=[])
    fake.script("PUT", "/me/player/play", no_device())

    with pytest.raises(
        NoDeviceError, match=re.escape("not open on this PC. Ask the owner")
    ) as caught:
        build_ops(fake, tmp_path, SpotifyConfig()).play({"query": "low tide", "kind": "track"})

    assert "open_app" not in str(caught.value)
    assert len(fake.calls("PUT", "/me/player/play")) == 1  # the one try; no player was opened
    assert not fake.transfers


def test_a_configured_device_is_looked_up_first_and_targeted(tmp_path: Path) -> None:
    phone = {"id": "p1", "name": "phone", "type": "Smartphone", "is_active": False}
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, devices=[phone, dict(PC)])

    build_ops(fake, tmp_path).play({"query": "low tide", "kind": "track"})

    (request,) = fake.calls("PUT", "/me/player/play")
    assert request.url.params["device_id"] == "d1"
    assert not fake.transfers


def test_a_configured_device_that_is_inactive_gets_a_transfer_first(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, devices=[inactive_pc()])

    build_ops(fake, tmp_path).play({"query": "low tide", "kind": "track"})

    assert fake.transfers == [{"device_ids": ["d1"], "play": False}]
    assert fake.calls("PUT", "/me/player/play")[0].url.params["device_id"] == "d1"


def test_a_configured_device_that_is_missing_is_asked_about_not_opened(tmp_path: Path) -> None:
    phone = {"id": "p1", "name": "phone", "type": "Smartphone", "is_active": True}
    tablet = {"id": "t1", "name": "tablet", "type": "Tablet", "is_active": False}
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, devices=[phone, tablet])

    with pytest.raises(
        NoDeviceError, match=re.escape("no player called 'pc' right now. Spotify is not open")
    ):
        build_ops(fake, tmp_path).play({"query": "low tide", "kind": "track"})

    assert fake.played == []
    assert not fake.transfers


def test_a_configured_device_that_never_appears_is_reported_not_replaced(tmp_path: Path) -> None:
    phone = {"id": "p1", "name": "phone", "type": "Smartphone", "is_active": True}
    tablet = {"id": "t1", "name": "tablet", "type": "Tablet", "is_active": False}
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, devices=[phone, tablet])

    with pytest.raises(NoDeviceError, match="no player called 'pc'") as caught:
        build_ops(fake, tmp_path).play({"query": "low tide", "kind": "track"})

    assert caught.value.origin is Origin.TOOL_STATUS
    assert fake.played == []


def test_a_configured_device_that_is_missing_is_replaced_only_by_the_only_device(
    tmp_path: Path,
) -> None:
    phone = {"id": "p1", "name": "phone", "type": "Smartphone", "is_active": True}
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, devices=[phone])

    result = build_ops(fake, tmp_path).play({"query": "low tide", "kind": "track"})

    assert result.ok
    assert fake.calls("PUT", "/me/player/play")[0].url.params["device_id"] == "p1"


def test_liked_songs_start_the_same_way(tmp_path: Path) -> None:
    fake = FakeSpotify(saved=[LOW_TIDE], devices=[inactive_pc()])
    fake.script("PUT", "/me/player/play", no_device())

    result = build_ops(fake, tmp_path, SpotifyConfig()).play({"query": "liked", "kind": "liked"})

    assert result.ok
    assert fake.transfers == [{"device_ids": ["d1"], "play": False}]
    assert fake.played[-1] == {"uris": ["spotify:track:lowtide"]}


@pytest.mark.parametrize(
    ("method", "path", "run"),
    [
        ("PUT", "/me/player/pause", "pause"),
        ("POST", "/me/player/next", "next"),
        ("POST", "/me/player/previous", "previous"),
    ],
)
def test_pause_next_and_previous_never_launch_or_look_up_devices(
    tmp_path: Path, method: str, path: str, run: str
) -> None:
    fake = FakeSpotify(devices=[])
    fake.script(method, path, no_device())
    ops = {op.name: op for op in build_ops(fake, tmp_path, SpotifyConfig()).operations()}

    result = ops[f"spotify_{run}"].run({})

    assert not result.ok  # nothing was done, so a reply may not say it was
    assert result.text == "Failed: nothing is playing."
    assert not fake.calls("GET", "/me/player/devices")
    assert not fake.transfers


def test_resume_transfers_to_an_inactive_device_and_starts_it(tmp_path: Path) -> None:
    fake = FakeSpotify(devices=[inactive_pc()])
    fake.script("PUT", "/me/player/play", no_device())
    ops = {op.name: op for op in build_ops(fake, tmp_path, SpotifyConfig()).operations()}

    result = ops["spotify_resume"].run({})

    assert result.ok
    assert fake.transfers == [{"device_ids": ["d1"], "play": True}]
    assert len(fake.calls("PUT", "/me/player/play")) == 1


def test_resume_with_no_player_asks_the_owner_instead_of_opening_spotify(tmp_path: Path) -> None:
    fake = FakeSpotify(devices=[])
    fake.script("PUT", "/me/player/play", no_device())
    ops = {op.name: op for op in build_ops(fake, tmp_path, SpotifyConfig()).operations()}

    with pytest.raises(NoDeviceError, match="Ask the owner whether to open it"):
        ops["spotify_resume"].run({})

    assert not fake.transfers


@pytest.mark.parametrize("name", ["spotify_shuffle", "spotify_repeat", "spotify_set_volume"])
def test_settings_commands_do_not_launch_spotify(tmp_path: Path, name: str) -> None:
    fake = FakeSpotify(devices=[])
    for method, path in [
        ("PUT", "/me/player/shuffle"),
        ("PUT", "/me/player/repeat"),
        ("PUT", "/me/player/volume"),
    ]:
        fake.script(method, path, no_device())
    ops = {op.name: op for op in build_ops(fake, tmp_path, SpotifyConfig()).operations()}
    args = {"spotify_shuffle": {"on": True}, "spotify_repeat": {"mode": "off"}}.get(
        name, {"percent": 30}
    )

    with pytest.raises(NoDeviceError):
        ops[name].run(args)


def test_a_setting_on_an_inactive_device_transfers_then_retries(tmp_path: Path) -> None:
    fake = FakeSpotify(devices=[inactive_pc()])
    fake.script("PUT", "/me/player/shuffle", no_device())
    ops = {op.name: op for op in build_ops(fake, tmp_path, SpotifyConfig()).operations()}

    result = ops["spotify_shuffle"].run({"on": True})

    assert result.ok
    assert fake.transfers == [{"device_ids": ["d1"], "play": False}]
    assert fake.calls("PUT", "/me/player/shuffle")[-1].url.params["device_id"] == "d1"


# --- Already paused, already playing (4g) ---


def find_op(ops: SpotifyOps, name: str) -> Operation:
    return next(op for op in ops.operations() if op.name == name)


def test_pausing_what_is_already_paused_is_a_success(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(playing=False))
    fake.script("PUT", "/me/player/pause", spotify_error(403, "UNKNOWN", "Restriction violated"))

    result = find_op(build_ops(fake, tmp_path), "spotify_pause").run({})

    assert result.ok
    assert result.text == "It's already paused."
    assert result.origin is Origin.TOOL_STATUS
    assert len(fake.calls("GET", "/me/player")) == 1


def test_resuming_what_is_already_playing_is_a_success(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(playing=True))
    fake.script("PUT", "/me/player/play", spotify_error(403, "UNKNOWN", "Restriction violated"))

    result = find_op(build_ops(fake, tmp_path), "spotify_resume").run({})

    assert result.ok
    assert result.text == "It's already playing."


def test_a_refusal_that_the_state_does_not_explain_keeps_its_error(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(playing=True))
    fake.script(
        "PUT", "/me/player/pause", spotify_error(403, "PREMIUM_REQUIRED", "Premium required")
    )

    with pytest.raises(SpotifyError, match="Premium required"):
        find_op(build_ops(fake, tmp_path), "spotify_pause").run({})


def test_pausing_with_no_player_state_after_a_refusal_says_nothing_is_playing(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(state=None)
    fake.script("PUT", "/me/player/pause", spotify_error(403, "UNKNOWN", "Restriction violated"))

    result = find_op(build_ops(fake, tmp_path), "spotify_pause").run({})

    assert not result.ok
    assert result.text == "Failed: nothing is playing."


def test_resuming_while_paused_with_a_refusal_keeps_the_error(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(playing=False))
    fake.script("PUT", "/me/player/play", spotify_error(403, "UNKNOWN", "Restriction violated"))

    with pytest.raises(SpotifyError, match="does not allow"):
        find_op(build_ops(fake, tmp_path), "spotify_resume").run({})


# --- What is playing: ads, podcasts, a missing item (4h) ---

EPISODE = {
    "type": "episode",
    "name": "Quiet Hours",
    "uri": "spotify:episode:quiet",
    "show": {"name": "Evening Notes"},
}


def test_an_ad_is_named_as_an_ad(tmp_path: Path) -> None:
    fake = FakeSpotify(state={**playing_state(), "item": None, "currently_playing_type": "ad"})

    result = find_op(build_ops(fake, tmp_path), "spotify_now_playing").run({})

    assert result.ok
    assert result.text == "An ad is playing."


def test_a_podcast_episode_is_named(tmp_path: Path) -> None:
    fake = FakeSpotify(
        state={**playing_state(), "item": EPISODE, "currently_playing_type": "episode"}
    )

    result = find_op(build_ops(fake, tmp_path), "spotify_now_playing").run({})

    assert result.ok
    assert "Quiet Hours" in result.text
    assert "Evening Notes" in result.text
    assert result.origin is Origin.SPOTIFY


def test_a_state_without_an_item_says_what_is_known(tmp_path: Path) -> None:
    fake = FakeSpotify(state={**playing_state(), "item": None, "currently_playing_type": "unknown"})

    result = find_op(build_ops(fake, tmp_path), "spotify_now_playing").run({})

    assert result.ok
    assert "playing" in result.text
    assert "Nothing is playing" not in result.text


def test_with_no_player_state_nothing_is_playing(tmp_path: Path) -> None:
    result = find_op(build_ops(FakeSpotify(), tmp_path), "spotify_now_playing").run({})

    assert result.ok
    assert result.text == "Nothing is playing."


def test_now_playing_describes_a_track(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state())

    result = find_op(build_ops(fake, tmp_path), "spotify_now_playing").run({})

    assert result.origin is Origin.SPOTIFY
    assert "Low Tide by Glass Harbor" in result.text
    assert result.text == "Playing Low Tide by Glass Harbor, from the album Low Tide album."
    assert fake.calls("GET", "/me/player")[0].url.params["additional_types"] == "episode"


def test_like_saves_the_playing_track(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state())

    result = find_op(build_ops(fake, tmp_path), "spotify_like").run({})

    assert result.ok
    (request,) = fake.calls("PUT", "/me/library")
    assert request.url.params["uris"] == "spotify:track:lowtide"
    assert "Low Tide" in result.text


@pytest.mark.parametrize(
    ("state", "said"),
    [
        (None, "nothing is playing"),
        ({"item": None, "currently_playing_type": "ad", "is_playing": True}, "an ad is playing"),
        ({"item": EPISODE, "currently_playing_type": "episode", "is_playing": True}, "podcast"),
        ({"item": None, "currently_playing_type": "unknown", "is_playing": True}, "does not say"),
    ],
)
def test_like_declines_what_is_not_a_song(
    tmp_path: Path, state: dict[str, Any] | None, said: str
) -> None:
    fake = FakeSpotify(state=state)

    with pytest.raises(OperationError, match=said) as caught:
        find_op(build_ops(fake, tmp_path), "spotify_like").run({})

    assert caught.value.origin is Origin.TOOL_STATUS
    assert not fake.calls("PUT", "/me/library")


# --- Volume (4i) ---


def test_change_volume_clamps_to_the_range(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(volume=95))

    result = find_op(build_ops(fake, tmp_path), "spotify_change_volume").run({"delta": 10})

    assert result.ok
    (request,) = fake.calls("PUT", "/me/player/volume")
    assert request.url.params["volume_percent"] == "100"


def test_a_step_past_the_end_of_spotify_s_volume_lands_on_the_end(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(volume=20))
    op = find_op(build_ops(fake, tmp_path), "spotify_change_volume")

    op.run(validate_args(op, {"delta": 80}))

    assert fake.calls("PUT", "/me/player/volume")[0].url.params["volume_percent"] == "100"


def test_change_volume_cannot_go_below_zero(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(volume=5))

    find_op(build_ops(fake, tmp_path), "spotify_change_volume").run({"delta": -50})

    assert fake.calls("PUT", "/me/player/volume")[0].url.params["volume_percent"] == "0"


def test_change_volume_says_so_when_the_volume_is_unknown(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(volume=None))

    with pytest.raises(OperationError, match="does not say the current volume"):
        find_op(build_ops(fake, tmp_path), "spotify_change_volume").run({"delta": 10})

    assert not fake.calls("PUT", "/me/player/volume")


def test_a_device_without_volume_control_is_refused_without_sending(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(supports_volume=False))

    with pytest.raises(OperationError, match="does not allow volume control"):
        find_op(build_ops(fake, tmp_path), "spotify_change_volume").run({"delta": 10})

    assert not fake.calls("PUT", "/me/player/volume")


def test_a_volume_refusal_from_spotify_gets_the_same_answer(tmp_path: Path) -> None:
    fake = FakeSpotify()
    fake.script(
        "PUT",
        "/me/player/volume",
        spotify_error(
            403, "VOLUME_CONTROL_DISALLOW", "Player command failed: Cannot control device volume"
        ),
    )

    result = find_op(build_ops(fake, tmp_path), "spotify_set_volume").run({"percent": 30})

    assert not result.ok
    assert result.text == "Failed: this device does not allow volume control from here."
    assert result.origin is Origin.TOOL_STATUS


def test_another_volume_refusal_keeps_its_error(tmp_path: Path) -> None:
    fake = FakeSpotify()
    fake.script(
        "PUT", "/me/player/volume", spotify_error(403, "PREMIUM_REQUIRED", "Premium required")
    )

    with pytest.raises(SpotifyError, match="Premium required"):
        find_op(build_ops(fake, tmp_path), "spotify_set_volume").run({"percent": 30})


# --- The queue: no song twice (5) ---

ALREADY_QUEUED = "That song is already in the queue, so nothing was added."
QUEUED_LATELY = "That song was sent to the queue a few minutes ago, so nothing was added."
IN_QUEUE = "That is in the queue now. Don't queue it again in this request."


def test_asking_for_the_same_song_twice_in_a_row_queues_it_once(tmp_path: Path) -> None:
    # Spotify's queue read can lag or be cut short; Jarvis remembers what it queued itself.
    fake = FakeSpotify(search={"track": [LOW_TIDE]})
    ops = build_ops(fake, tmp_path)

    first = ops.queue({"query": "low tide"})
    second = ops.queue({"query": "low tide"})

    assert first.ok
    assert "Low Tide" in first.text
    assert first.note == IN_QUEUE
    assert second.ok
    assert second.text == QUEUED_LATELY
    assert second.note == IN_QUEUE
    assert second.origin is Origin.TOOL_STATUS
    assert fake.queued == ["spotify:track:lowtide"]


def test_a_later_request_is_still_a_repeat_when_spotifys_queue_cannot_be_read(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})
    ops = build_ops(fake, tmp_path)
    ops.queue({"query": "low tide"})

    fake.script("GET", "/me/player/queue", spotify_error(500, "", "boom"))
    fake.clock.now += 29 * 60
    again = ops.queue({"query": "low tide"})

    assert again.ok
    assert again.text == QUEUED_LATELY
    assert fake.queued == ["spotify:track:lowtide"]


def test_a_song_that_has_played_and_left_spotifys_queue_may_be_queued_again(
    tmp_path: Path,
) -> None:
    song = {**LOW_TIDE, "duration_ms": 200_000}
    fake = FakeSpotify(search={"track": [song]})
    ops = build_ops(fake, tmp_path)
    ops.queue({"query": "low tide"})

    fake.clock.now += 20 * 60  # it played long ago; Spotify's queue was read and does not hold it
    again = ops.queue({"query": "low tide"})

    assert again.ok
    assert again.text.startswith("Queued 1 song")
    assert fake.queued == ["spotify:track:lowtide"] * 2


def test_a_song_still_within_its_own_length_is_a_repeat_even_if_the_queue_read_lags(
    tmp_path: Path,
) -> None:
    song = {**LOW_TIDE, "duration_ms": 200_000}
    fake = FakeSpotify(search={"track": [song]})
    ops = build_ops(fake, tmp_path)
    ops.queue({"query": "low tide"})

    fake.clock.now += 120
    again = ops.queue({"query": "low tide"})

    assert again.text == QUEUED_LATELY
    assert fake.queued == ["spotify:track:lowtide"]


def test_after_half_an_hour_the_song_may_be_queued_again(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})
    ops = build_ops(fake, tmp_path)
    ops.queue({"query": "low tide"})

    fake.clock.now += 31 * 60
    again = ops.queue({"query": "low tide"})

    assert again.ok
    assert fake.queued == ["spotify:track:lowtide"] * 2


def test_a_song_already_in_spotifys_queue_is_not_added_again(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, queue_items=[LOW_TIDE])

    result = build_ops(fake, tmp_path).queue({"query": "low tide"})

    assert result.ok
    assert result.text == ALREADY_QUEUED
    assert result.note == IN_QUEUE
    assert fake.queued == []
    assert len(fake.calls("GET", "/me/player/queue")) == 1


def test_the_song_playing_now_is_not_queued_again(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, playing_item=LOW_TIDE)

    result = build_ops(fake, tmp_path).queue({"query": "low tide"})

    assert result.text == ALREADY_QUEUED
    assert fake.queued == []


@pytest.mark.parametrize(
    "version",
    [
        "Low Tide (Live at Harbor Hall)",
        "Low Tide - Live at Harbor Hall",
        "Low Tide (Remastered 2011)",
        "Low Tide - Remastered 2011",
        "Low Tide (2011 Remaster)",
        "Low Tide (feat. Paper Moons)",
        "Low Tide feat. Paper Moons",
        "Low Tide [Live]",
    ],
)
def test_another_version_of_a_queued_song_counts_as_the_same_song(
    tmp_path: Path, version: str
) -> None:
    other = _track(version, "Glass Harbor", "spotify:track:other")
    fake = FakeSpotify(search={"track": [other]}, queue_items=[LOW_TIDE])

    result = build_ops(fake, tmp_path).queue({"query": "low tide"})

    assert result.text == ALREADY_QUEUED
    assert fake.queued == []


def test_versions_of_one_song_in_one_request_count_once(tmp_path: Path) -> None:
    tracks = [
        _track("Low Tide (Live at Harbor Hall)", "Glass Harbor", "spotify:track:live"),
        _track("Low Tide - Remastered 2011", "Glass Harbor", "spotify:track:remaster"),
        _track("Second Sun (feat. Paper Moons)", "Glass Harbor", "spotify:track:sun"),
        _track("Second Sun", "Glass Harbor", "spotify:track:sun2"),
        _track("Paper Boats", "Glass Harbor", "spotify:track:boats"),
    ]
    fake = FakeSpotify(search={"track": tracks})

    build_ops(fake, tmp_path).queue({"query": "Glass Harbor", "count": 3})

    assert fake.queued == ["spotify:track:live", "spotify:track:sun", "spotify:track:boats"]


def test_replacements_come_from_the_pool_so_the_count_is_still_met(tmp_path: Path) -> None:
    catalogue = _catalogue(8)
    fake = FakeSpotify(search={"track": catalogue}, queue_items=[catalogue[1], catalogue[2]])

    result = build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 4})

    assert result.ok
    assert fake.queued == [
        "spotify:track:0",
        "spotify:track:3",
        "spotify:track:4",
        "spotify:track:5",
    ]


def test_several_songs_skip_another_version_of_one_already_in_the_queue(tmp_path: Path) -> None:
    tracks = [
        _track("Low Tide (Remastered 2011)", "Glass Harbor", "spotify:track:remaster"),
        _track("Second Sun", "Glass Harbor", "spotify:track:sun"),
        _track("Paper Boats", "Glass Harbor", "spotify:track:boats"),
    ]
    fake = FakeSpotify(search={"track": tracks}, queue_items=[LOW_TIDE])

    build_ops(fake, tmp_path).queue({"query": "Glass Harbor", "count": 2})

    assert fake.queued == ["spotify:track:sun", "spotify:track:boats"]


def test_a_second_request_for_more_songs_by_the_artist_adds_different_ones(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(search={"track": _catalogue(12)})
    ops = build_ops(fake, tmp_path)

    ops.queue({"query": "Night Circuit", "count": 4})
    ops.queue({"query": "Night Circuit", "count": 4})

    assert len(fake.queued) == 8
    assert len(set(fake.queued)) == 8


def test_when_every_candidate_is_queued_nothing_is_sent(tmp_path: Path) -> None:
    catalogue = _catalogue(3)
    fake = FakeSpotify(search={"track": catalogue}, queue_items=catalogue)

    result = build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 3})

    assert result.ok
    assert result.text == ALREADY_QUEUED
    assert fake.queued == []


def test_fewer_new_songs_than_asked_says_so(tmp_path: Path) -> None:
    catalogue = _catalogue(4)
    fake = FakeSpotify(search={"track": catalogue}, queue_items=[catalogue[0]])

    result = build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 6})

    assert result.ok
    assert len(fake.queued) == 3
    assert "only 3 new" in result.text
    assert "6 asked" in result.text


def test_an_unreadable_queue_still_leaves_the_memory_of_what_was_added(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})
    ops = build_ops(fake, tmp_path)
    fake.script("GET", "/me/player/queue", spotify_error(500, "", "boom"))

    first = ops.queue({"query": "low tide"})
    fake.script("GET", "/me/player/queue", spotify_error(500, "", "boom"))
    second = ops.queue({"query": "low tide"})

    assert first.ok
    assert second.text == QUEUED_LATELY
    assert fake.queued == ["spotify:track:lowtide"]


def test_a_song_in_the_live_queue_and_one_queued_lately_are_told_apart(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})
    ops = build_ops(fake, tmp_path)
    ops.queue({"query": "low tide"})

    lately = ops.queue({"query": "low tide"})
    fake.queue_items.append(LOW_TIDE)
    live = ops.queue({"query": "low tide"})

    assert fake.queued == ["spotify:track:lowtide"]
    assert (lately.ok, lately.text, lately.origin) == (True, QUEUED_LATELY, Origin.TOOL_STATUS)
    assert (live.ok, live.text, live.origin) == (True, ALREADY_QUEUED, Origin.TOOL_STATUS)


def test_the_same_title_by_another_artist_is_a_different_song(tmp_path: Path) -> None:
    stay_a = _track("Stay", "Glass Harbor", "spotify:track:a")
    stay_b = _track("Stay", "Night Circuit", "spotify:track:b")
    fake = FakeSpotify(search={"track": [stay_b]}, queue_items=[stay_a])

    result = build_ops(fake, tmp_path).queue({"query": "Stay", "artist": "Night Circuit"})

    assert result.text.startswith("Queued 1 song")
    assert fake.queued == ["spotify:track:b"]


def test_the_same_title_by_another_artist_is_not_held_back_by_the_memory(tmp_path: Path) -> None:
    stay_a = _track("Stay", "Glass Harbor", "spotify:track:a")
    stay_b = _track("Stay", "Night Circuit", "spotify:track:b")
    fake = FakeSpotify(
        by_query={
            ('track:"Stay" artist:"Glass Harbor"', "track"): [stay_a],
            ('track:"Stay" artist:"Night Circuit"', "track"): [stay_b],
        }
    )
    ops = build_ops(fake, tmp_path)

    ops.queue({"query": "Stay", "artist": "Glass Harbor"})
    again = ops.queue({"query": "Stay", "artist": "Night Circuit"})
    repeat = ops.queue({"query": "Stay", "artist": "Glass Harbor"})

    assert again.text.startswith("Queued 1 song")
    assert repeat.text == QUEUED_LATELY
    assert fake.queued == ["spotify:track:a", "spotify:track:b"]


def test_two_artists_songs_with_one_title_are_both_collected(tmp_path: Path) -> None:
    tracks = [
        _track("Stay", "Glass Harbor", "spotify:track:a"),
        _track("Stay", "Night Circuit", "spotify:track:b"),
        _track("Stay (Live)", "Night Circuit", "spotify:track:b-live"),
    ]
    fake = FakeSpotify(search={"track": tracks})

    build_ops(fake, tmp_path).queue({"query": "Stay", "count": 3})

    assert fake.queued == ["spotify:track:a", "spotify:track:b"]


def test_a_version_by_the_same_artist_without_a_uri_is_the_same_song(tmp_path: Path) -> None:
    def unlinked(name: str, artist: str, uri: str) -> dict[str, Any]:
        return {**_track(name, artist, uri), "artists": [{"name": artist}]}

    queued = unlinked("Low Tide", "Glass Harbor", "spotify:track:queued")
    fake = FakeSpotify(
        search={"track": [unlinked("Low Tide (Live)", "glass harbor", "spotify:track:live")]},
        queue_items=[queued],
    )
    other = FakeSpotify(
        search={"track": [unlinked("Low Tide", "Night Circuit", "spotify:track:cover")]},
        queue_items=[queued],
    )

    same = build_ops(fake, tmp_path).queue({"query": "low tide"})
    different = build_ops(other, tmp_path).queue({"query": "low tide"})

    assert same.text == ALREADY_QUEUED
    assert different.text.startswith("Queued 1 song")


def test_a_song_whose_outcome_is_unknown_is_remembered_as_queued(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})
    ops = build_ops(fake, tmp_path)
    fake.script("POST", "/me/player/queue", httpx.ReadTimeout("slow"))

    with pytest.raises(UncertainOutcomeError):
        ops.queue({"query": "low tide"})
    again = ops.queue({"query": "low tide"})

    assert again.text == QUEUED_LATELY
    assert len(fake.calls("POST", "/me/player/queue")) == 1


def test_a_song_whose_outcome_is_unknown_part_way_is_remembered_too(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(6)})
    ops = build_ops(fake, tmp_path)
    fake.script("POST", "/me/player/queue", httpx.Response(204), httpx.ReadTimeout("slow"))

    ops.queue({"query": "Night Circuit", "count": 3})
    again = ops.queue({"query": "Night Circuit", "count": 2})

    assert fake.queued == [f"spotify:track:{i}" for i in range(4)]
    assert again.text.startswith("Queued 2 songs")


def test_a_song_whose_queueing_failed_may_be_asked_for_again(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})
    ops = build_ops(fake, tmp_path)
    fake.script("POST", "/me/player/queue", spotify_error(500, "", "boom"))

    with pytest.raises(SpotifyError):
        ops.queue({"query": "low tide"})
    result = ops.queue({"query": "low tide"})

    assert result.ok
    assert fake.queued == ["spotify:track:lowtide"] * 2


def test_a_single_title_queues_the_best_matching_hit_not_the_first(tmp_path: Path) -> None:
    hits = [
        _track("Low Tide Remixed Megamix", "DJ Nobody", "spotify:track:mix"),
        _track("Slow Tide", "Other", "spotify:track:slow"),
        LOW_TIDE,
    ]
    fake = FakeSpotify(search={"track": hits})

    build_ops(fake, tmp_path).queue({"query": "low tide"})

    assert fake.queued == ["spotify:track:lowtide"]


def test_a_single_song_by_an_artist_uses_the_filtered_search(tmp_path: Path) -> None:
    cover = _track("Low Tide", "Cover Band", "spotify:track:cover")
    fake = FakeSpotify(
        by_query={('track:"Low Tide" artist:"Glass Harbor"', "track"): [cover, LOW_TIDE]}
    )

    build_ops(fake, tmp_path).queue({"query": "Low Tide", "artist": "Glass Harbor"})

    assert fake.searches == [('track:"Low Tide" artist:"Glass Harbor"', "track")]
    assert fake.queued == ["spotify:track:lowtide"]


def test_a_repeat_of_a_single_title_does_not_queue_the_next_best_song(tmp_path: Path) -> None:
    hits = [LOW_TIDE, _track("Low Tides", "Other", "spotify:track:near")]
    fake = FakeSpotify(search={"track": hits}, queue_items=[LOW_TIDE])

    result = build_ops(fake, tmp_path).queue({"query": "low tide"})

    assert result.text == ALREADY_QUEUED
    assert fake.queued == []


def test_queueing_by_artist_keeps_only_that_artists_tracks(tmp_path: Path) -> None:
    own = [_track(f"Song {i}", "Glass Harbor", f"spotify:track:own{i}") for i in range(2)]
    featuring = _track("Duet", "Paper Moons", "spotify:track:duet")
    featuring["artists"].append({"name": "Glass Harbor", "uri": _artist_uri("Glass Harbor")})
    stranger = _track("Glass Harbor Blues", "Harbor Glass Tribute", "spotify:track:tribute")
    fake = FakeSpotify(
        search={"artist": [GLASS_HARBOR]},
        by_query={('artist:"Glass Harbor"', "track"): [stranger, own[0], featuring, own[1]]},
    )

    build_ops(fake, tmp_path).queue({"query": "Glass Harbor", "count": 3})

    assert fake.queued == ["spotify:track:own0", "spotify:track:duet", "spotify:track:own1"]


def test_the_whole_queue_operation_stops_after_thirty_seconds(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(10)})
    fake.clock.per_request = 4.0

    result = build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 10})

    assert 0 < len(fake.queued) < 10
    assert result.ok
    assert f"Queued {len(fake.queued)} of 10" in result.text
    assert "ran out of time" in result.text
    assert result.origin is Origin.SPOTIFY


def test_running_out_of_time_before_anything_is_queued_says_so(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(10)})
    fake.clock.per_request = 40.0

    result = build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 5})

    assert not result.ok
    assert "ran out of time" in result.text
    assert fake.queued == []


def test_a_failure_part_way_reports_what_was_queued(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(6)})
    fake.script(
        "POST",
        "/me/player/queue",
        httpx.Response(204),
        httpx.Response(204),
        spotify_error(500, "", "boom"),
    )

    result = build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 5})

    assert result.ok
    assert result.text.startswith(
        "Queued 2 of 5 (Song 0 by Night Circuit, Song 1 by Night Circuit)"
    )
    assert "Spotify could not queue the next one" in result.text
    assert result.note == wording.GO_ON
    assert result.origin is Origin.SPOTIFY
    assert fake.queued == ["spotify:track:0", "spotify:track:1", "spotify:track:2"]


def test_a_timeout_part_way_says_not_to_retry(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(6)})
    fake.script(
        "POST",
        "/me/player/queue",
        httpx.Response(204),
        httpx.ReadTimeout("slow"),
    )

    result = build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 3})

    assert result.text.startswith("Queued 1 of 3")
    assert "may not have gone through" in result.text
    assert result.note == wording.NO_RETRY


def test_a_failure_before_anything_is_queued_is_raised(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(3)})
    fake.script("POST", "/me/player/queue", spotify_error(500, "", "boom"))

    with pytest.raises(SpotifyError):
        build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 2})


def test_a_timeout_on_the_first_song_is_uncertain(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": _catalogue(3)})
    fake.script("POST", "/me/player/queue", httpx.ReadTimeout("slow"))

    with pytest.raises(UncertainOutcomeError):
        build_ops(fake, tmp_path).queue({"query": "Night Circuit", "count": 2})


def test_queueing_on_an_inactive_player_transfers_then_retries(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, devices=[inactive_pc()])
    fake.script("POST", "/me/player/queue", no_device())

    result = build_ops(fake, tmp_path, SpotifyConfig()).queue({"query": "low tide"})

    assert result.ok
    assert fake.transfers == [{"device_ids": ["d1"], "play": False}]
    assert fake.calls("POST", "/me/player/queue")[-1].url.params["device_id"] == "d1"


def test_queueing_with_no_player_does_not_launch_spotify(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, devices=[])
    fake.script("POST", "/me/player/queue", no_device())

    with pytest.raises(NoDeviceError):
        build_ops(fake, tmp_path, SpotifyConfig()).queue({"query": "low tide"})


# --- Binding what a call acts on (6) ---


def test_like_binds_the_track_that_is_playing_when_it_is_prepared(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state())
    like = find_op(build_ops(fake, tmp_path), "spotify_like")
    assert like.prepare is not None

    bound = like.prepare({})

    assert bound == {"uri": "spotify:track:lowtide", "name": "Low Tide by Glass Harbor"}
    assert like.spoken_summary(bound) == "save Low Tide by Glass Harbor to your library"


def test_like_saves_exactly_the_track_it_asked_about(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state())
    like = find_op(build_ops(fake, tmp_path), "spotify_like")
    assert like.prepare is not None
    bound = like.prepare({})
    fake.state = {
        **playing_state(),
        "item": _track("Second Sun", "Night Circuit", "spotify:track:sun"),
    }

    result = like.run(bound)

    assert result.ok
    (request,) = fake.calls("PUT", "/me/library")
    assert request.url.params["uris"] == "spotify:track:lowtide"
    assert "Low Tide" in result.text


def test_like_prepare_refuses_when_nothing_is_playing(tmp_path: Path) -> None:
    like = find_op(build_ops(FakeSpotify(), tmp_path), "spotify_like")
    assert like.prepare is not None

    with pytest.raises(OperationError, match=r"^nothing is playing$"):
        like.prepare({})


def test_play_binds_the_item_it_asks_about(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})
    play = find_op(build_ops(fake, tmp_path), "spotify_play")
    assert play.prepare is not None

    bound = play.prepare({"query": "low tide", "kind": "track"})

    assert bound["uri"] == "spotify:track:lowtide"
    assert play.spoken_summary(bound) == "play Low Tide by Glass Harbor"


def test_play_plays_exactly_what_it_asked_about(tmp_path: Path) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})
    play = find_op(build_ops(fake, tmp_path), "spotify_play")
    assert play.prepare is not None
    bound = play.prepare({"query": "low tide", "kind": "track"})
    fake.search = {"track": [_track("Low Tide", "Night Circuit", "spotify:track:other")]}

    result = play.run(bound)

    assert result.ok
    assert fake.played == [{"uris": ["spotify:track:lowtide"]}]
    assert fake.searches == [("low tide", "track")]


def test_play_that_found_nothing_when_asked_does_not_search_again(tmp_path: Path) -> None:
    fake = FakeSpotify()
    play = find_op(build_ops(fake, tmp_path), "spotify_play")
    assert play.prepare is not None
    bound = play.prepare({"query": "low tide", "kind": "track"})
    searched = len(fake.searches)

    result = play.run(bound)

    assert not result.ok
    assert fake.played == []
    assert len(fake.searches) == searched


def test_a_long_or_odd_track_name_is_spoken_short_and_plain(tmp_path: Path) -> None:
    odd = _track("Low Tide\n" + "la " * 300, "Glass Harbor", "spotify:track:odd")
    fake = FakeSpotify(state={**playing_state(), "item": odd})
    like = find_op(build_ops(fake, tmp_path), "spotify_like")
    assert like.prepare is not None

    question = like.spoken_summary(like.prepare({}))

    assert len(question) <= 140
    assert "\n" not in question
    assert question.startswith("save Low Tide la")


def test_change_volume_binds_the_level_it_will_set(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(volume=40))
    volume = find_op(build_ops(fake, tmp_path), "spotify_change_volume")
    assert volume.prepare is not None

    bound = volume.prepare({"delta": 10})

    assert bound == {"delta": 10, "current": 40, "target": 50}
    assert volume.spoken_summary(bound) == "change the volume from 40 to 50 percent"


def test_change_volume_sets_the_bound_level_even_if_the_volume_moved(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(volume=40))
    volume = find_op(build_ops(fake, tmp_path), "spotify_change_volume")
    assert volume.prepare is not None
    bound = volume.prepare({"delta": 10})
    fake.state = playing_state(volume=80)

    result = volume.run(bound)

    assert result.ok
    assert fake.calls("PUT", "/me/player/volume")[0].url.params["volume_percent"] == "50"
    assert "from 40 to 50" in result.text


def test_change_volume_binds_a_clamped_level(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(volume=95))
    volume = find_op(build_ops(fake, tmp_path), "spotify_change_volume")
    assert volume.prepare is not None

    assert volume.prepare({"delta": 50})["target"] == 100
    fake.state = playing_state(volume=10)
    assert volume.prepare({"delta": -50})["target"] == 0


def test_change_volume_prepare_refuses_without_a_player_or_a_level(tmp_path: Path) -> None:
    volume = find_op(build_ops(FakeSpotify(), tmp_path), "spotify_change_volume")
    assert volume.prepare is not None
    with pytest.raises(OperationError, match=r"^nothing is playing$"):
        volume.prepare({"delta": 10})

    fake = FakeSpotify(state=playing_state(volume=None))
    volume = find_op(build_ops(fake, tmp_path), "spotify_change_volume")
    assert volume.prepare is not None
    with pytest.raises(OperationError, match="does not say the current volume"):
        volume.prepare({"delta": 10})


# --- Warm-up: the speech hint never waits on Spotify (8) ---


class _Waits(threading.Event):
    """An event whose waits return at once: the first `rounds` say "go on", then "stop"."""

    def __init__(self, rounds: int) -> None:
        super().__init__()
        self.rounds = rounds
        self.waited: list[float | None] = []

    @override
    def wait(self, timeout: float | None = None) -> bool:
        self.waited.append(timeout)
        return len(self.waited) > self.rounds


class _Failing(SpotifyApi):
    """A client whose login check fails on demand."""

    failure: Exception | None = None

    @override
    def ensure_login(self) -> None:
        if self.failure is not None:
            raise self.failure
        super().ensure_login()


def _failing_ops(fake: FakeSpotify, tmp_path: Path) -> tuple[SpotifyOps, _Failing]:
    api = build_api(fake, tmp_path, SpotifyConfig(device_name="pc"), _Failing)
    return build_ops(fake, tmp_path, api=api), api


def test_artist_names_never_touch_the_network(tmp_path: Path) -> None:
    fake = FakeSpotify(top_artists=[GLASS_HARBOR])
    ops = build_ops(fake, tmp_path)

    assert ops.artist_names() == []
    fake.clock.now += SpotifyConfig().library_refresh_s * 3
    assert ops.artist_names() == []

    assert fake.requests == []


def test_a_refresh_loads_the_names_distinct_and_in_order(tmp_path: Path) -> None:
    fake = FakeSpotify(
        top_artists=[GLASS_HARBOR, GLASS_HARBOR, {"name": "Night Circuit", "uri": "u"}]
    )
    ops = build_ops(fake, tmp_path)

    ops.refresh()
    fetched = len(fake.requests)

    assert ops.artist_names() == ["Glass Harbor", "Night Circuit"]
    assert len(fake.requests) == fetched


def test_a_refresh_learns_how_the_library_sounds_ahead_of_any_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    espeak.sounds.cache_clear()
    said: list[str] = []
    real = espeak.clauses

    def clauses(text: str, voice: str) -> list[tuple[str, str, bool]]:
        said.append(text)
        return real(text, voice)

    monkeypatch.setattr(espeak, "clauses", clauses)
    fake = FakeSpotify(top_artists=[GLASS_HARBOR, PHLOX_DAZE], top_tracks=[LOW_TIDE])

    build_ops(fake, tmp_path).refresh()

    assert {"Glass Harbor", "Phlox Daze", "Low Tide"} <= set(said)


def test_names_that_cannot_be_sounded_out_still_reach_the_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_text: str) -> str:
        msg = "espeak failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(espeak, "sounds", broken)
    ops = build_ops(FakeSpotify(top_artists=[GLASS_HARBOR]), tmp_path)

    ops.refresh()

    assert ops.artist_names() == ["Glass Harbor"]


def test_every_refresh_reloads_even_inside_the_cache_time(tmp_path: Path) -> None:
    fake = FakeSpotify(top_artists=[GLASS_HARBOR])
    ops = build_ops(fake, tmp_path)

    ops.refresh()
    fake.top_artists.append({"name": "Night Circuit", "uri": "u"})
    fake.clock.now += 60
    ops.refresh()

    assert ops.artist_names() == ["Glass Harbor", "Night Circuit"]
    assert len(fake.calls("GET", "/me/top/artists")) == 2


def test_a_failed_refresh_keeps_the_previous_names_and_raises_nothing(tmp_path: Path) -> None:
    fake = FakeSpotify(top_artists=[GLASS_HARBOR])
    ops, api = _failing_ops(fake, tmp_path)
    ops.refresh()

    api.failure = SpotifyError("Spotify is down")
    ops.refresh()

    assert ops.artist_names() == ["Glass Harbor"]


def test_a_lost_login_is_logged_as_a_warning_that_names_the_login_command(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ops, api = _failing_ops(FakeSpotify(top_artists=[GLASS_HARBOR]), tmp_path)
    ops.refresh()

    api.failure = SpotifyLoginExpired("expired")
    with caplog.at_level(logging.WARNING, logger="jarvis_host.spotify.ops"):
        ops.refresh()

    assert any(
        r.levelno == logging.WARNING and "jarvisctl spotify-login" in r.getMessage()
        for r in caplog.records
    )
    assert ops.artist_names() == ["Glass Harbor"]


def test_a_refresh_makes_sure_the_login_is_valid_first(tmp_path: Path) -> None:
    fake = FakeSpotify()
    ops, api = _failing_ops(fake, tmp_path)
    api.failure = SpotifyAuthError("no login; run `jarvisctl spotify-login`")

    ops.refresh()

    assert fake.requests == []


def test_the_refresh_thread_refreshes_now_and_every_period_until_stopped(tmp_path: Path) -> None:
    fake = FakeSpotify(top_artists=[GLASS_HARBOR])
    ops = build_ops(fake, tmp_path)
    stop = _Waits(rounds=2)

    thread = ops.start_refresh(stop)
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert thread.daemon
    assert stop.waited == [SpotifyConfig().library_refresh_s] * 3
    assert len(fake.calls("GET", "/me/top/artists")) == 3
    assert ops.artist_names() == ["Glass Harbor"]


def test_the_refresh_thread_does_nothing_when_already_stopped(tmp_path: Path) -> None:
    fake = FakeSpotify(top_artists=[GLASS_HARBOR])
    stop = threading.Event()
    stop.set()

    thread = build_ops(fake, tmp_path).start_refresh(stop)
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert fake.requests == []


def test_the_refresh_thread_survives_a_surprise(tmp_path: Path) -> None:
    fake = FakeSpotify(top_artists=[GLASS_HARBOR])
    ops, api = _failing_ops(fake, tmp_path)
    api.failure = RuntimeError("unexpected")
    stop = _Waits(rounds=1)

    thread = ops.start_refresh(stop)
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert len(stop.waited) == 2


def test_a_fuzzy_match_uses_the_warmed_library_even_past_its_time(tmp_path: Path) -> None:
    fake = FakeSpotify(
        search={"track": [_track("Something Else", "Other", "spotify:track:other")]},
        top_tracks=[_track("Second Sun", "Night Circuit", "spotify:track:sun")],
    )
    ops = build_ops(fake, tmp_path)
    ops.refresh()
    fake.clock.now += SpotifyConfig().library_refresh_s + 10

    ops.play({"query": "secund sun", "kind": "track"})

    assert fake.played == [{"uris": ["spotify:track:sun"]}]
    assert len(fake.calls("GET", "/me/top/tracks")) == 1


def test_a_failed_refresh_is_tried_again_after_a_minute_not_a_period(tmp_path: Path) -> None:
    fake = FakeSpotify(top_artists=[GLASS_HARBOR])
    ops, api = _failing_ops(fake, tmp_path)
    api.failure = SpotifyError("Spotify is down")
    stop = _Waits(rounds=1)

    thread = ops.start_refresh(stop)
    thread.join(timeout=5)

    assert stop.waited == [REFRESH_RETRY_S, REFRESH_RETRY_S * 2]


def test_a_refresh_in_which_every_part_of_the_library_failed_is_tried_again_soon(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(top_artists=[GLASS_HARBOR])
    parts = ("/me/top/artists", "/me/following", "/me/top/tracks", "/me/player/recently-played")
    for path in parts:
        fake.script("GET", path, spotify_error(500, "SERVER_ERROR", "Internal error"))
    ops = build_ops(fake, tmp_path)
    stop = _Waits(rounds=1)

    thread = ops.start_refresh(stop)
    thread.join(timeout=5)

    assert stop.waited == [REFRESH_RETRY_S, SpotifyConfig().library_refresh_s]
    assert ops.artist_names() == ["Glass Harbor"]  # the retry a minute later loaded them


def test_an_expired_login_is_not_retried_every_minute(tmp_path: Path) -> None:
    ops, api = _failing_ops(FakeSpotify(top_artists=[GLASS_HARBOR]), tmp_path)
    api.failure = SpotifyLoginExpired("expired")
    stop = _Waits(rounds=2)

    thread = ops.start_refresh(stop)
    thread.join(timeout=5)

    assert stop.waited == [SpotifyConfig().library_refresh_s] * 3


def test_a_spotify_that_is_not_connected_is_not_retried_or_logged_every_minute(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeSpotify(top_artists=[GLASS_HARBOR])
    ops = build_ops(fake, tmp_path)
    (tmp_path / "token-0.json").unlink()  # `jarvisctl spotify-login` was never run
    stop = _Waits(rounds=5)

    with caplog.at_level(logging.WARNING, logger="jarvis_host.spotify.ops"):
        thread = ops.start_refresh(stop)
        thread.join(timeout=5)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1  # said once, not every minute
    assert fake.requests == []  # and nothing reached Spotify


def test_a_login_that_appears_later_is_picked_up_without_a_restart(tmp_path: Path) -> None:
    fake = FakeSpotify(top_artists=[GLASS_HARBOR])
    ops = build_ops(fake, tmp_path)
    token_file = tmp_path / "token-0.json"
    saved = token_file.read_text()
    token_file.unlink()

    class _LoginAppears(_Waits):
        @override
        def wait(self, timeout: float | None = None) -> bool:
            if len(self.waited) == 1:  # the owner logs in during the second wait
                token_file.write_text(saved)
                token_file.chmod(0o600)
            return super().wait(timeout)

    stop = _LoginAppears(rounds=2)
    thread = ops.start_refresh(stop)
    thread.join(timeout=5)

    assert ops.artist_names() == ["Glass Harbor"]


def test_a_library_that_keeps_failing_is_tried_less_and_less_often(tmp_path: Path) -> None:
    ops, api = _failing_ops(FakeSpotify(top_artists=[GLASS_HARBOR]), tmp_path)
    api.failure = SpotifyError("Spotify is down")
    stop = _Waits(rounds=12)
    period = SpotifyConfig().library_refresh_s

    thread = ops.start_refresh(stop)
    thread.join(timeout=5)

    waits = [w for w in stop.waited if w is not None]
    assert waits[:3] == [REFRESH_RETRY_S, REFRESH_RETRY_S * 2, REFRESH_RETRY_S * 4]
    assert max(waits) == period  # it never waits longer than a normal period
    assert waits == sorted(waits)


# --- What goes over the wire, and what ships (9) ---


ALBUM = {"name": "Tide Pools", "uri": "spotify:album:pools", "artists": [GLASS_HARBOR]}
WIRE_SEARCH = {
    "track": [LOW_TIDE],
    "album": [ALBUM],
    "artist": [GLASS_HARBOR],
    "playlist": [{"name": "Gym", "uri": "spotify:playlist:gym"}],
}


@dataclass(frozen=True, slots=True)
class WireCase:
    """One operation and the request it must send."""

    name: str
    args: dict[str, Any]
    method: str
    path: str
    params: dict[str, str]
    body: Any


_WIRE_ROWS: list[tuple[str, dict[str, Any], str, str, dict[str, str], Any]] = [
    (
        "spotify_play",
        {"query": "Low Tide", "kind": "track"},
        "PUT",
        "/me/player/play",
        {},
        {"uris": ["spotify:track:lowtide"]},
    ),
    (
        "spotify_play",
        {"query": "Tide Pools", "kind": "album"},
        "PUT",
        "/me/player/play",
        {},
        {"context_uri": "spotify:album:pools"},
    ),
    (
        "spotify_play",
        {"query": "Glass Harbor", "kind": "artist"},
        "PUT",
        "/me/player/play",
        {},
        {"context_uri": "spotify:artist:glassharbor"},
    ),
    (
        "spotify_play",
        {"query": "Gym", "kind": "playlist"},
        "PUT",
        "/me/player/play",
        {},
        {"context_uri": "spotify:playlist:gym"},
    ),
    (
        "spotify_play",
        {"query": "liked songs", "kind": "liked"},
        "PUT",
        "/me/player/play",
        {},
        {"uris": ["spotify:track:lowtide"]},
    ),
    ("spotify_pause", {}, "PUT", "/me/player/pause", {}, None),
    ("spotify_resume", {}, "PUT", "/me/player/play", {}, None),
    ("spotify_next", {}, "POST", "/me/player/next", {}, None),
    ("spotify_previous", {}, "POST", "/me/player/previous", {}, None),
    (
        "spotify_set_volume",
        {"percent": 35},
        "PUT",
        "/me/player/volume",
        {"volume_percent": "35"},
        None,
    ),
    (
        "spotify_change_volume",
        {"delta": -15},
        "PUT",
        "/me/player/volume",
        {"volume_percent": "25"},
        None,
    ),
    ("spotify_shuffle", {"on": True}, "PUT", "/me/player/shuffle", {"state": "true"}, None),
    ("spotify_shuffle", {"on": False}, "PUT", "/me/player/shuffle", {"state": "false"}, None),
    ("spotify_repeat", {"mode": "track"}, "PUT", "/me/player/repeat", {"state": "track"}, None),
    (
        "spotify_queue",
        {"query": "Low Tide"},
        "POST",
        "/me/player/queue",
        {"uri": "spotify:track:lowtide"},
        None,
    ),
    ("spotify_like", {}, "PUT", "/me/library", {"uris": "spotify:track:lowtide"}, None),
    ("spotify_now_playing", {}, "GET", "/me/player", {"additional_types": "episode"}, None),
]


WIRE = list(starmap(WireCase, _WIRE_ROWS))


@pytest.mark.parametrize("case", WIRE, ids=lambda c: f"{c.name}-{c.args}")
def test_every_operation_sends_the_documented_request(tmp_path: Path, case: WireCase) -> None:
    fake = FakeSpotify(
        search=WIRE_SEARCH,
        saved=[LOW_TIDE],
        state=playing_state(volume=40),
        after_skip=[playing_state(volume=40, item=NIGHT_FERRY)],
    )
    operation = find_op(build_ops(fake, tmp_path, SpotifyConfig()), case.name)

    result = operation.run(operation.prepare(case.args) if operation.prepare else case.args)

    assert result.ok
    sent = fake.calls(case.method, case.path)[-1]
    assert dict(sent.url.params) == case.params
    assert (json.loads(sent.content) if sent.content else None) == case.body


def test_searches_ask_for_ten_at_a_time_from_the_start(tmp_path: Path) -> None:
    fake = FakeSpotify(search=WIRE_SEARCH)

    build_ops(fake, tmp_path, SpotifyConfig()).play({"query": "Low Tide", "kind": "track"})

    (search,) = fake.calls("GET", "/search")
    assert dict(search.url.params) == {
        "q": "Low Tide",
        "type": "track",
        "limit": "10",
        "offset": "0",
    }


@pytest.mark.parametrize("case", WIRE, ids=lambda c: f"{c.name}-{c.args}")
def test_a_configured_player_is_targeted_by_play_only(tmp_path: Path, case: WireCase) -> None:
    fake = FakeSpotify(search=WIRE_SEARCH, saved=[LOW_TIDE], state=playing_state())
    operation = find_op(build_ops(fake, tmp_path), case.name)

    operation.run(operation.prepare(case.args) if operation.prepare else case.args)

    targeted = [r for r in fake.requests if "device_id" in r.url.params]
    assert bool(targeted) is (case.name == "spotify_play")


NO_ARGUMENTS: dict[str, Any] = {"additionalProperties": False, "properties": {}, "type": "object"}
SKIP_ARGUMENTS: dict[str, Any] = {
    "type": "object",
    "properties": {"count": {"type": "integer", "minimum": 1, "maximum": 10}},
    "additionalProperties": False,
}
SHIPPED: list[tuple[str, bool, dict[str, Any]]] = [
    (
        "spotify_play",
        True,
        {
            "additionalProperties": False,
            "properties": {
                "artist": {"maxLength": 120, "type": "string"},
                "kind": {
                    "enum": ["track", "album", "artist", "playlist", "genre", "liked"],
                    "type": "string",
                },
                "mine": {"type": "boolean"},
                "query": {"maxLength": 120, "minLength": 1, "type": "string"},
            },
            "required": ["kind"],
            "type": "object",
        },
    ),
    ("spotify_pause", True, NO_ARGUMENTS),
    (
        "spotify_resume",
        True,
        {
            "additionalProperties": False,
            "properties": {"device": {"maxLength": 60, "type": "string"}},
            "type": "object",
        },
    ),
    (
        "spotify_seek",
        True,
        {
            "additionalProperties": False,
            "properties": {
                "by_s": {"maximum": 3600, "minimum": -3600, "type": "integer"},
                "to_s": {"maximum": 21600, "minimum": 0, "type": "integer"},
            },
            "type": "object",
        },
    ),
    ("spotify_next", True, SKIP_ARGUMENTS),
    ("spotify_previous", True, SKIP_ARGUMENTS),
    (
        "spotify_set_volume",
        True,
        {
            "additionalProperties": False,
            "properties": {"percent": {"maximum": 100, "minimum": 0, "type": "integer"}},
            "required": ["percent"],
            "type": "object",
        },
    ),
    (
        "spotify_change_volume",
        True,
        {
            "additionalProperties": False,
            # Changed on purpose (owner, 2026-12-02): a step reaches either end of the range.
            "properties": {"delta": {"maximum": 100, "minimum": -100, "type": "integer"}},
            "required": ["delta"],
            "type": "object",
        },
    ),
    (
        "spotify_shuffle",
        True,
        {
            "additionalProperties": False,
            "properties": {"on": {"type": "boolean"}},
            "required": ["on"],
            "type": "object",
        },
    ),
    (
        "spotify_repeat",
        True,
        {
            "additionalProperties": False,
            "properties": {"mode": {"enum": ["off", "track", "context"], "type": "string"}},
            "required": ["mode"],
            "type": "object",
        },
    ),
    (
        "spotify_queue",
        True,
        {
            "additionalProperties": False,
            "properties": {
                "artist": {"maxLength": 120, "type": "string"},
                "count": {"maximum": 20, "minimum": 1, "type": "integer"},
                "query": {"maxLength": 120, "minLength": 1, "type": "string"},
                "random_order": {"type": "boolean"},
            },
            "required": ["query"],
            "type": "object",
        },
    ),
    ("spotify_like", True, NO_ARGUMENTS),
    (
        "spotify_library",
        True,
        {
            "additionalProperties": False,
            "properties": {
                "change": {"enum": ["unlike"], "type": "string"},
            },
            "required": ["change"],
            "type": "object",
        },
    ),
    (
        "spotify_playlists",
        False,
        {"additionalProperties": False, "properties": {}, "type": "object"},
    ),
    (
        "spotify_now_playing",
        False,
        {
            "additionalProperties": False,
            "properties": {"more": {"type": "boolean"}},
            "type": "object",
        },
    ),
]
SUMMARIES: list[tuple[str, dict[str, Any], str]] = [
    ("spotify_play", {"kind": "track", "query": "Low Tide"}, "play Low Tide"),
    ("spotify_play", {"kind": "artist", "query": "Glass Harbor"}, "play songs by Glass Harbor"),
    ("spotify_play", {"kind": "album", "query": "Tidal"}, "play the album Tidal"),
    ("spotify_play", {"kind": "playlist", "query": "Chill"}, "play the playlist Chill"),
    ("spotify_play", {"kind": "liked"}, "play your liked songs"),
    ("spotify_play", {"kind": "liked", "query": "my liked songs"}, "play your liked songs"),
    ("spotify_pause", {}, "pause the music"),
    ("spotify_resume", {}, "resume the music"),
    ("spotify_next", {}, "skip this track"),
    ("spotify_next", {"count": 3}, "skip 3 tracks"),
    ("spotify_previous", {}, "go back a track"),
    ("spotify_previous", {"count": 2}, "go back 2 tracks"),
    ("spotify_set_volume", {"percent": 40}, "set the volume to 40 percent"),
    ("spotify_change_volume", {"delta": 10}, "turn the volume up by 10 percent"),
    ("spotify_change_volume", {"delta": -10}, "turn the volume down by 10 percent"),
    (
        "spotify_change_volume",
        {"delta": 10, "current": 40, "target": 50},
        "change the volume from 40 to 50 percent",
    ),
    ("spotify_shuffle", {"on": True}, "turn shuffle on"),
    ("spotify_shuffle", {"on": False}, "turn shuffle off"),
    ("spotify_repeat", {"mode": "track"}, "repeat this track"),
    ("spotify_repeat", {"mode": "context"}, "repeat the album or playlist"),
    ("spotify_repeat", {"mode": "off"}, "turn repeat off"),
    (
        "spotify_queue",
        {"query": "Night Circuit", "count": 3},
        "queue 3 different songs by Night Circuit",
    ),
    (
        "spotify_queue",
        {"query": "Night Circuit", "count": 4, "random_order": True},
        "queue 4 different songs by Night Circuit, in random order",
    ),
    ("spotify_queue", {"query": "Low Tide"}, "queue Low Tide"),
    (
        "spotify_queue",
        {"query": "Low Tide", "artist": "Glass Harbor"},
        "queue Low Tide by Glass Harbor",
    ),
    ("spotify_like", {}, "save this track to your library"),
    (
        "spotify_like",
        {"uri": "u", "name": "Low Tide by Glass Harbor"},
        "save Low Tide by Glass Harbor to your library",
    ),
    ("spotify_playlists", {}, "list your playlists"),
    ("spotify_now_playing", {}, "check what's playing"),
]


def _shape(schema: object) -> object:
    """Return a schema without its prose, which is the model's to read and not a contract."""
    if isinstance(schema, dict):
        found = cast("dict[str, object]", schema)
        return {k: _shape(v) for k, v in found.items() if k != "description"}
    return schema


def test_every_shipped_operation_is_pinned(tmp_path: Path) -> None:
    ops = build_ops(FakeSpotify(), tmp_path).operations()

    assert [(op.name, op.side_effect, _shape(op.parameters)) for op in ops] == SHIPPED
    assert all(op.description for op in ops)


@pytest.mark.parametrize(("name", "args", "summary"), SUMMARIES)
def test_every_spoken_summary_is_pinned(
    tmp_path: Path, name: str, args: dict[str, Any], summary: str
) -> None:
    operation = find_op(build_ops(FakeSpotify(), tmp_path), name)

    assert operation.spoken_summary(args) == summary


def test_the_queue_size_limit_follows_the_owners_setting(tmp_path: Path) -> None:
    ops = build_ops(FakeSpotify(), tmp_path, SpotifyConfig(queue_max=7))

    queue = find_op(ops, "spotify_queue")

    assert queue.parameters["properties"]["count"]["maximum"] == 7


# --- A skip says what plays now ---


def _skip(
    tmp_path: Path, fake: FakeSpotify, name: str, args: dict[str, Any] | None = None
) -> Result:
    op = find_op(build_ops(fake, tmp_path), name)
    return op.run(validate_args(op, args or {}))


@pytest.mark.parametrize(
    ("name", "said", "spoken"),
    [
        ("spotify_next", "Skipped to the next track.", "Skipped to Night Ferry by Glass Harbor."),
        ("spotify_previous", "Went back a track.", "Back to Night Ferry by Glass Harbor."),
    ],
)
def test_a_skip_names_the_track_that_plays_now(
    tmp_path: Path, name: str, said: str, spoken: str
) -> None:
    fake = FakeSpotify(state=playing_state(), after_skip=[playing_state(item=NIGHT_FERRY)])

    result = _skip(tmp_path, fake, name)

    assert result.ok
    assert result.text == "Night Ferry by Glass Harbor"
    assert result.origin is Origin.SPOTIFY  # the title is Spotify's text, kept as data
    assert result.note == f"{said} The track above is playing now."
    assert result.spoken == spoken


def test_a_skip_waits_for_spotify_to_show_the_new_track(tmp_path: Path) -> None:
    fake = FakeSpotify(
        state=playing_state(), after_skip=[playing_state(item=NIGHT_FERRY)], lag_reads=2
    )
    started = fake.clock.now

    result = _skip(tmp_path, fake, "spotify_next")

    assert result.text == "Night Ferry by Glass Harbor"
    assert fake.clock.now - started <= 2  # a bounded wait


def test_a_skip_that_still_shows_the_old_track_says_so_after_a_bounded_wait(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(state=playing_state())
    started = fake.clock.now

    result = _skip(tmp_path, fake, "spotify_next")

    assert not result.ok
    assert result.acted  # the skip was sent
    assert result.origin is Origin.TOOL_STATUS
    assert result.text.startswith("Uncertain: the skip was sent, but Spotify still shows")
    assert not result.spoken  # the model words it
    assert fake.clock.now - started <= 3


def test_previous_that_restarted_the_track_says_it_did_not_go_back(tmp_path: Path) -> None:
    fake = FakeSpotify(
        state=playing_state(progress_ms=95_000),
        after_skip=[playing_state(progress_ms=300)],
    )

    result = _skip(tmp_path, fake, "spotify_previous")

    assert not result.ok
    assert result.acted
    assert result.text.startswith("Failed: previous restarted the current track")
    assert "go back a track" in result.text
    assert "Low Tide" not in result.text  # no outside text: the owner knows what plays


def test_a_skip_whose_new_track_cannot_be_read_still_counts_as_done(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), after_skip=[None])

    result = _skip(tmp_path, fake, "spotify_next")

    assert result.ok
    assert result.origin is Origin.TOOL_STATUS
    assert result.text == "Skipped to the next track. Which track plays now could not be read."
    assert result.spoken == "Skipped to the next track."


def test_a_skip_still_names_the_track_when_the_one_before_could_not_be_read(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(state=None, after_skip=[playing_state(item=NIGHT_FERRY)])

    result = _skip(tmp_path, fake, "spotify_next")

    assert result.ok
    assert result.text == "Night Ferry by Glass Harbor"


def test_a_skip_reads_the_player_only_after_sending_it(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), after_skip=[playing_state(item=NIGHT_FERRY)])

    _skip(tmp_path, fake, "spotify_next")

    sent = [(r.method, r.url.path.removeprefix("/v1")) for r in fake.requests]
    assert sent[0] == ("GET", "/me/player")  # what plays before the skip
    assert sent.index(("POST", "/me/player/next")) == 1
    assert sent[-1] == ("GET", "/me/player")


# --- Skipping several tracks ---


@pytest.mark.parametrize(
    ("name", "path", "said"),
    [
        ("spotify_next", "/me/player/next", "Skipped 3 tracks."),
        ("spotify_previous", "/me/player/previous", "Went back 3 tracks."),
    ],
)
def test_a_count_skips_that_many_tracks(tmp_path: Path, name: str, path: str, said: str) -> None:
    fake = FakeSpotify(state=playing_state(), after_skip=[playing_state(item=NIGHT_FERRY)])
    op = find_op(build_ops(fake, tmp_path), name)

    result = op.run(validate_args(op, {"count": 3}))

    assert result.ok
    assert result.text == "Night Ferry by Glass Harbor"
    assert result.note == f"{said} The track above is playing now."
    assert len(fake.calls("POST", path)) == 3


def test_skipping_is_one_track_without_a_count(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), after_skip=[playing_state(item=NIGHT_FERRY)])
    op = find_op(build_ops(fake, tmp_path), "spotify_next")

    assert op.run(validate_args(op, {})).spoken == "Skipped to Night Ferry by Glass Harbor."
    assert len(fake.calls("POST", "/me/player/next")) == 1


def test_a_count_is_capped(tmp_path: Path) -> None:
    # Changed on purpose (owner, 2026-12-02): an amount out of range runs at the nearest end.
    op = find_op(build_ops(FakeSpotify(), tmp_path), "spotify_next")

    assert validate_args(op, {"count": 11}) == {"count": 10}


def test_a_skip_that_fails_part_way_says_how_far_it_got(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state())
    fake.script("POST", "/me/player/next", httpx.Response(204), httpx.ReadTimeout("slow"))
    op = find_op(build_ops(fake, tmp_path), "spotify_next")

    result = op.run(validate_args(op, {"count": 3}))

    assert not result.ok
    assert result.acted
    assert result.text.startswith("Stopped: skipped 1 of 3 tracks")
    assert result.text.endswith("Don't try it again in this request.")
    assert len(fake.calls("POST", "/me/player/next")) == 2


def test_a_skip_that_fails_at_once_raises(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state())
    fake.script("POST", "/me/player/next", httpx.ReadTimeout("slow"))
    op = find_op(build_ops(fake, tmp_path), "spotify_next")

    with pytest.raises(UncertainOutcomeError):
        op.run(validate_args(op, {"count": 2}))


def _letters(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


_SEEKS: list[tuple[str, dict[str, Any]]] = [
    ("spotify_seek", {"by_s": 30, "position_ms": 30000}),
    ("spotify_seek", {"by_s": -90, "position_ms": 0}),
    ("spotify_seek", {"to_s": 95, "position_ms": 95000}),
    ("spotify_seek", {"to_s": 0, "position_ms": 0}),
    ("spotify_seek", {"to_s": 900, "position_ms": 199000, "to_end": True}),
    ("spotify_library", {"change": "unlike", "name": "Low Tide by Glass Harbor"}),
    (
        "spotify_library",
        {"change": "add_to_playlist", "name": "Low Tide", "playlist_name": "Road Trip"},
    ),
    ("spotify_resume", {"device_name": "Kitchen speaker", "device": "kitchen"}),
]
_SYMBOLS = re.compile(r"[%:/\\_<>{}\[\]|~^*=+#@]|\bNone\b|…|\b[0-9A-Za-z]{22}\b|-\d")


@pytest.mark.parametrize(
    ("name", "args"),
    [(name, args) for name, args, _summary in SUMMARIES] + _SEEKS,
    ids=[f"{name}-{n}" for n, (name, _args, _s) in enumerate(SUMMARIES)]
    + [f"{name}-{n}" for n, (name, _args) in enumerate(_SEEKS, start=len(SUMMARIES))],
)
def test_every_summary_reads_without_symbols_or_ids(
    tmp_path: Path, name: str, args: dict[str, Any]
) -> None:
    summary = find_op(build_ops(FakeSpotify(), tmp_path), name).spoken_summary(args)

    assert not _SYMBOLS.search(summary), summary
