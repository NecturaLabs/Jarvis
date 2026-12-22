"""Seeking, moving playback, the queue and devices, and changing the library for what plays."""

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from test_spotify_ops import LOW_TIDE, PC, FakeSpotify, build_ops, find_op, playing_state

from jarvis.config import Config, SpotifyConfig
from jarvis.operations import (
    ArgumentError,
    Operation,
    OperationError,
    request_scope,
    validate_args,
)
from jarvis.policy import Origin
from jarvis.secretfile import write_private_json
from jarvis_host.cli.run import started_fields
from jarvis_host.spotify.auth import SCOPES, scopes
from jarvis_host.spotify.errors import NoDeviceError

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.operations import Result

KITCHEN = {"id": "d2", "name": "Kitchen speaker", "type": "Speaker", "is_active": False}
MINE = {"id": "p1", "name": "Road Trip", "owner": {"id": "me"}, "collaborative": False}
SHARED = {"id": "p2", "name": "Friday Mix", "owner": {"id": "friend"}, "collaborative": True}
THEIRS = {"id": "p3", "name": "Top Hits", "owner": {"id": "spotify"}, "collaborative": False}


def _state(progress_s: int = 60, duration_s: int = 200) -> dict[str, Any]:
    item = {**LOW_TIDE, "duration_ms": duration_s * 1000}
    return {**playing_state(), "item": item, "progress_ms": progress_s * 1000}


def _run(op: Operation, args: dict[str, Any]) -> tuple[Result, dict[str, Any]]:
    checked = validate_args(op, args)
    prepared = op.prepare(checked) if op.prepare else checked
    return op.run(prepared), prepared


def _owners_run(op: Operation, args: dict[str, Any]) -> tuple[Result, dict[str, Any]]:
    """Run `op` for the owner's own request: only that changes a playlist."""
    with request_scope(foreign=False, words="add this song to my playlist"):
        return _run(op, args)


def _positions(fake: FakeSpotify) -> list[str]:
    return [r.url.params["position_ms"] for r in fake.calls("PUT", "/me/player/seek")]


# --- seeking ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "position", "summary"),
    [
        ({"to_s": 0}, "0", "restart this track"),
        ({"to_s": 95}, "95000", "jump 1 minute 35 seconds into this track"),
        ({"by_s": 30}, "90000", "skip ahead 30 seconds"),
        ({"by_s": -90}, "0", "go back 1 minute 30 seconds"),
        ({"by_s": 600}, "199000", "jump to the end of this track"),
        ({"to_s": 900}, "199000", "jump to the end of this track"),
    ],
)
def test_seeking_is_bound_to_its_position_before_it_runs(
    tmp_path: Path, args: dict[str, Any], position: str, summary: str
) -> None:
    fake = FakeSpotify(state=_state())
    seek = find_op(build_ops(fake, tmp_path), "spotify_seek")

    result, prepared = _run(seek, args)

    assert _positions(fake) == [position]
    assert seek.spoken_summary(prepared) == summary
    assert result.ok


def test_a_seek_needs_one_place_to_go(tmp_path: Path) -> None:
    fake = FakeSpotify(state=_state())
    seek = find_op(build_ops(fake, tmp_path), "spotify_seek")
    for args in ({}, {"to_s": 1, "by_s": 1}):
        with pytest.raises(OperationError, match="one of"):
            _run(seek, args)
    assert _positions(fake) == []


def test_seeking_with_nothing_playing_says_so(tmp_path: Path) -> None:
    fake = FakeSpotify(state=None)
    with pytest.raises(OperationError, match="nothing is playing"):
        _run(find_op(build_ops(fake, tmp_path), "spotify_seek"), {"to_s": 0})


# --- moving playback to a device -------------------------------------------------------------


def test_resume_on_a_named_device_moves_playback_there(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), devices=[dict(PC), dict(KITCHEN)])
    resume = find_op(build_ops(fake, tmp_path), "spotify_resume")

    result, prepared = _run(resume, {"device": "the kitchen speaker"})

    assert fake.transfers == [{"device_ids": ["d2"], "play": True}]
    assert resume.spoken_summary(prepared) == "move the music to Kitchen speaker"
    assert result.origin is Origin.SPOTIFY
    assert "Kitchen speaker" in result.spoken


def test_a_device_no_one_has_is_refused_with_the_names_there_are(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), devices=[dict(PC), dict(KITCHEN)])

    with pytest.raises(OperationError, match="Kitchen speaker") as caught:
        _run(find_op(build_ops(fake, tmp_path), "spotify_resume"), {"device": "garage radio"})

    assert caught.value.origin is Origin.SPOTIFY  # device names are Spotify's words
    assert fake.transfers == []


BEDROOM_1 = {"id": "d3", "name": "Bedroom 1", "type": "Speaker", "is_active": False}
BEDROOM_2 = {"id": "d4", "name": "Bedroom 2", "type": "Speaker", "is_active": False}


@pytest.mark.parametrize("order", [(BEDROOM_1, BEDROOM_2), (BEDROOM_2, BEDROOM_1)])
def test_two_equally_close_devices_are_asked_about_not_picked_by_list_order(
    tmp_path: Path, order: tuple[dict[str, Any], dict[str, Any]]
) -> None:
    fake = FakeSpotify(state=playing_state(), devices=[dict(PC), *map(dict, order)])

    with pytest.raises(OperationError, match=r"Bedroom 1 or Bedroom 2") as caught:
        _run(find_op(build_ops(fake, tmp_path), "spotify_resume"), {"device": "the bedroom"})

    assert caught.value.origin is Origin.SPOTIFY  # device names are Spotify's words
    assert fake.transfers == []


def test_a_device_named_in_full_wins_over_a_longer_name_that_contains_it(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), devices=[dict(BEDROOM_1), dict(BEDROOM_2)])

    _run(find_op(build_ops(fake, tmp_path), "spotify_resume"), {"device": "bedroom 2"})

    assert fake.transfers == [{"device_ids": ["d4"], "play": True}]


LONG_1 = {"id": "d5", "name": "Living Room Soundbar Left 1", "type": "Speaker", "is_active": False}
LONG_2 = {"id": "d6", "name": "Living Room Soundbar Left 2", "type": "Speaker", "is_active": False}


@pytest.mark.parametrize("order", [(LONG_1, LONG_2), (LONG_2, LONG_1)])
@pytest.mark.parametrize(
    ("said", "picked"),
    [("living room soundbar left 1", "d5"), ("living room soundbar left 2", "d6")],
)
def test_a_long_name_said_in_full_wins_over_its_near_twin_in_any_order(
    tmp_path: Path, order: tuple[dict[str, Any], dict[str, Any]], said: str, picked: str
) -> None:
    fake = FakeSpotify(state=playing_state(), devices=[*map(dict, order)])

    _run(find_op(build_ops(fake, tmp_path), "spotify_resume"), {"device": said})

    assert fake.transfers == [{"device_ids": [picked], "play": True}]


@pytest.mark.parametrize(
    "name", ["pc\xa0two", "it's", "a\\b", 'say "it\'s"', "\u200bpc\n\t\U000e0001"]
)
def test_a_device_of_the_settings_that_is_not_there_is_named_as_it_is(
    tmp_path: Path, name: str
) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]}, devices=[dict(KITCHEN), dict(BEDROOM_1)])
    ops = build_ops(fake, tmp_path, config=SpotifyConfig(device_name=name))

    with pytest.raises(NoDeviceError) as caught:
        _run(find_op(ops, "spotify_play"), {"query": "low tide", "kind": "track"})

    assert repr(name) in str(caught.value)


def test_two_devices_with_the_same_name_are_not_a_question(tmp_path: Path) -> None:
    twin = {**KITCHEN, "id": "d9"}
    fake = FakeSpotify(state=playing_state(), devices=[dict(KITCHEN), twin])

    _run(find_op(build_ops(fake, tmp_path), "spotify_resume"), {"device": "kitchen speaker"})

    assert fake.transfers == [{"device_ids": ["d2"], "play": True}]


def test_resume_without_a_device_resumes_where_it_plays(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(playing=False))
    resume = find_op(build_ops(fake, tmp_path), "spotify_resume")

    _, prepared = _run(resume, {})

    assert fake.transfers == []
    assert len(fake.calls("PUT", "/me/player/play")) == 1
    assert resume.spoken_summary(prepared) == "resume the music"


# --- what is queued, and the devices ---------------------------------------------------------


def test_now_playing_can_also_say_what_is_queued_and_the_devices(tmp_path: Path) -> None:
    queued = [{**LOW_TIDE, "name": f"Song {n}", "uri": f"spotify:track:{n}"} for n in range(8)]
    fake = FakeSpotify(
        state=playing_state(),
        playing_item=LOW_TIDE,
        queue_items=queued,
        devices=[dict(PC), dict(KITCHEN)],
    )
    now = find_op(build_ops(fake, tmp_path), "spotify_now_playing")

    result, _ = _run(now, {"more": True})

    assert "Up next: Song 0 by Glass Harbor; Song 1" in result.text
    assert "Song 4" in result.text
    assert "Song 5" not in result.text
    assert "Devices: pc (playing now), Kitchen speaker." in result.text
    assert result.origin is Origin.SPOTIFY


def test_now_playing_alone_asks_for_nothing_more(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state())

    _run(find_op(build_ops(fake, tmp_path), "spotify_now_playing"), {})

    assert not fake.calls("GET", "/me/player/queue")
    assert not fake.calls("GET", "/me/player/devices")


# --- changing the library for the song playing -----------------------------------------------


ALL_SCOPES = " ".join(scopes(playlist_changes=True))
CHANGES_ON = SpotifyConfig(device_name="pc", playlist_changes=True)


def _with_scopes(
    fake: FakeSpotify, tmp_path: Path, granted: str, config: SpotifyConfig = CHANGES_ON
) -> Operation:
    ops = build_ops(fake, tmp_path, config)
    (token,) = tmp_path.glob("token-*.json")
    stored = json.loads(token.read_text(encoding="utf-8"))
    write_private_json(token, {**stored, "scope": granted})
    return find_op(ops, "spotify_library")


def test_unlike_removes_the_song_playing_from_liked_songs(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state())
    library = find_op(build_ops(fake, tmp_path), "spotify_library")

    result, prepared = _run(library, {"change": "unlike"})

    (request,) = fake.calls("DELETE", "/me/library")
    assert request.url.params["uris"] == "spotify:track:lowtide"
    assert (
        library.spoken_summary(prepared) == "remove Low Tide by Glass Harbor from your Liked Songs"
    )
    assert "Removed Low Tide" in result.spoken


@pytest.mark.parametrize(("said", "playlist"), [("road trip", "p1"), ("friday mix", "p2")])
def test_adding_to_a_playlist_of_the_owners_binds_it_first(
    tmp_path: Path, said: str, playlist: str
) -> None:
    fake = FakeSpotify(state=playing_state(), playlists=[MINE, SHARED, THEIRS])
    library = _with_scopes(fake, tmp_path, ALL_SCOPES)

    result, prepared = _owners_run(library, {"change": "add_to_playlist", "playlist": said})

    assert [json.loads(r.content) for r in fake.calls("POST", f"/playlists/{playlist}/items")] == [
        {"uris": ["spotify:track:lowtide"]}
    ]
    assert library.spoken_summary(prepared).startswith(
        "add Low Tide by Glass Harbor to your playlist "
    )
    assert result.origin is Origin.SPOTIFY


def test_two_equally_close_playlists_are_asked_about_not_picked_by_list_order(
    tmp_path: Path,
) -> None:
    road_1 = {**MINE, "id": "p7", "name": "Road Trip 1"}
    road_2 = {**MINE, "id": "p8", "name": "Road Trip 2"}
    fake = FakeSpotify(state=playing_state(), playlists=[road_1, road_2])
    library = _with_scopes(fake, tmp_path, ALL_SCOPES)

    with pytest.raises(OperationError, match=r"Road Trip 1 or Road Trip 2") as caught:
        _owners_run(library, {"change": "add_to_playlist", "playlist": "road trip"})

    assert caught.value.origin is Origin.SPOTIFY
    assert not fake.calls("POST", "/playlists/p7/items")
    assert not fake.calls("POST", "/playlists/p8/items")


def test_a_playlist_someone_else_owns_is_not_offered(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), playlists=[MINE, THEIRS])
    library = _with_scopes(fake, tmp_path, ALL_SCOPES)

    with pytest.raises(OperationError, match="Road Trip"):
        _owners_run(library, {"change": "add_to_playlist", "playlist": "top hits"})
    assert not fake.calls("POST", "/playlists/p3/items")


def test_adding_to_a_playlist_needs_its_name(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), playlists=[MINE])
    with pytest.raises(OperationError, match="Ask the owner which playlist"):
        _owners_run(_with_scopes(fake, tmp_path, ALL_SCOPES), {"change": "add_to_playlist"})


def test_a_login_from_before_playlists_could_be_changed_says_to_log_in_again(
    tmp_path: Path,
) -> None:
    fake = FakeSpotify(state=playing_state(), playlists=[MINE])
    library = _with_scopes(fake, tmp_path, " ".join(SCOPES))

    with pytest.raises(OperationError, match="log in again"):
        _owners_run(library, {"change": "add_to_playlist", "playlist": "road trip"})
    assert not [r for r in fake.requests if r.method == "POST"]


def test_the_login_asks_for_changing_playlists_only_when_they_are_on() -> None:
    changing = {"playlist-modify-private", "playlist-modify-public"}
    assert changing <= set(scopes(playlist_changes=True))
    assert not changing & set(scopes(playlist_changes=False))
    assert "playlist-read-private" in scopes(playlist_changes=False)


def test_playlist_changes_are_off_by_default() -> None:
    assert SpotifyConfig().playlist_changes is False


def test_with_playlist_changes_off_the_tool_offers_only_unlike(tmp_path: Path) -> None:
    library = find_op(build_ops(FakeSpotify(), tmp_path), "spotify_library")

    assert library.parameters["properties"] == {"change": {"type": "string", "enum": ["unlike"]}}
    assert "playlist" not in library.description
    with pytest.raises(ArgumentError, match="unlike"):
        validate_args(library, {"change": "add_to_playlist", "playlist": "road trip"})


def test_with_playlist_changes_off_a_playlist_change_is_refused_in_code(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), playlists=[MINE])
    off = SpotifyConfig(device_name="pc")
    library = _with_scopes(fake, tmp_path, ALL_SCOPES, off)
    assert library.prepare is not None
    asked = {"change": "add_to_playlist", "playlist": "road trip"}

    with pytest.raises(OperationError, match="switched off"):
        library.prepare(asked)
    assert fake.requests == []  # refused before Spotify is asked anything
    bound = {**asked, "uri": "spotify:track:lowtide", "name": "Low Tide", "playlist_id": "p1"}
    with pytest.raises(OperationError, match="switched off"):
        library.run(bound)
    assert not [r for r in fake.requests if r.method == "POST"]


def test_a_refused_change_is_said_plainly(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), playlists=[MINE])
    fake.script(
        "POST", "/playlists/p1/items", httpx.Response(403, json={"error": {"message": "nope"}})
    )
    library = _with_scopes(fake, tmp_path, ALL_SCOPES)

    with pytest.raises(Exception, match="nope"):
        _owners_run(library, {"change": "add_to_playlist", "playlist": "road trip"})


# --- whose request may change a playlist --------------------------------------------------------

OTHERS_ON = SpotifyConfig(device_name="pc", playlist_changes=True, playlist_changes_by_others=True)
_ROAD_TRIP = {"change": "add_to_playlist", "playlist": "road trip"}
# Each request that is not the owner's own and present: heard in PC audio (with the grant, a
# delegated one), scheduled earlier, and begun by the note that a question went unanswered.
_SOMEONE_ELSE: dict[str, dict[str, Any]] = {
    "pc_audio": {"foreign": True},
    "pc_audio_granted": {"foreign": True, "delegated": True},
    "scheduled": {"foreign": False, "scheduled": True},
    "unanswered_note": {"foreign": False, "noted": "timed_out"},
    "closed_note": {"foreign": False, "noted": "closed"},
    "near_pc_audio": {"foreign": False, "pc_overlap": True},
}


@pytest.mark.parametrize(
    ("words", "noted"),
    [("add this to road trip", ""), ("", ""), ("", "answer")],
    ids=["spoken", "typed", "picked_answer"],
)
def test_the_owners_own_request_changes_a_playlist(tmp_path: Path, words: str, noted: str) -> None:
    fake = FakeSpotify(state=playing_state(), playlists=[MINE])
    library = _with_scopes(fake, tmp_path, ALL_SCOPES)

    with request_scope(foreign=False, words=words, noted=noted):  # microphone, chat, picked answer
        result, _prepared = _run(library, _ROAD_TRIP)

    assert fake.calls("POST", "/playlists/p1/items")
    assert "Added Low Tide" in result.text


@pytest.mark.parametrize("who", sorted(_SOMEONE_ELSE))
def test_someone_elses_request_is_refused_before_spotify_is_asked(tmp_path: Path, who: str) -> None:
    fake = FakeSpotify(state=playing_state(), playlists=[MINE])
    library = _with_scopes(fake, tmp_path, ALL_SCOPES)
    assert library.prepare is not None
    bound = {**_ROAD_TRIP, "uri": "spotify:track:lowtide", "name": "Low Tide", "playlist_id": "p1"}

    with request_scope(words="add this to road trip", **_SOMEONE_ELSE[who]):
        with pytest.raises(OperationError, match="only the owner's own request"):
            library.prepare(validate_args(library, _ROAD_TRIP))
        assert fake.requests == []
        with pytest.raises(OperationError, match="only the owner's own request"):
            library.run(bound)

    assert not [r for r in fake.requests if r.method == "POST"]


# Without the grant, a request heard in PC audio never reaches the tool, whatever this switch
# says: the agent denies its side effect first (`tests/test_agent.py`,
# `test_pc_audio_without_the_owners_grant_changes_nothing`).
@pytest.mark.parametrize("who", sorted(set(_SOMEONE_ELSE) - {"pc_audio"}))
def test_someone_else_changes_a_playlist_only_with_its_own_switch(tmp_path: Path, who: str) -> None:
    fake = FakeSpotify(state=playing_state(), playlists=[MINE])
    library = _with_scopes(fake, tmp_path, ALL_SCOPES, OTHERS_ON)

    with request_scope(words="add this to road trip", **_SOMEONE_ELSE[who]):
        _run(library, _ROAD_TRIP)

    assert fake.calls("POST", "/playlists/p1/items")


def test_a_playlist_change_outside_any_request_is_refused(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), playlists=[MINE])
    library = _with_scopes(fake, tmp_path, ALL_SCOPES)

    with pytest.raises(OperationError, match="only the owner's own request"):
        _run(library, _ROAD_TRIP)
    assert fake.requests == []


def test_changing_playlists_for_others_is_off_by_default_and_needs_playlist_changes(
    tmp_path: Path,
) -> None:
    assert SpotifyConfig().playlist_changes_by_others is False
    fake = FakeSpotify(state=playing_state(), playlists=[MINE])
    others_only = SpotifyConfig(device_name="pc", playlist_changes_by_others=True)
    library = _with_scopes(fake, tmp_path, ALL_SCOPES, others_only)
    assert library.prepare is not None

    with request_scope(foreign=True), pytest.raises(OperationError, match="switched off"):
        library.prepare(_ROAD_TRIP)  # the schema does not offer it either
    assert fake.requests == []


def test_unliking_stays_open_to_any_request_the_tool_runs_for(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state())
    library = find_op(build_ops(fake, tmp_path, CHANGES_ON), "spotify_library")

    with request_scope(foreign=True, delegated=True):
        _run(library, {"change": "unlike"})

    assert fake.calls("DELETE", "/me/library")


# --- a call acts on what was bound -------------------------------------------------------------


def test_a_seek_goes_where_it_was_bound_though_the_track_moved_on(tmp_path: Path) -> None:
    fake = FakeSpotify(state=_state(progress_s=60))
    seek = find_op(build_ops(fake, tmp_path), "spotify_seek")
    assert seek.prepare is not None
    bound = seek.prepare(validate_args(seek, {"by_s": 30}))
    fake.state = _state(progress_s=120)  # the track played on before the call ran

    seek.run(bound)

    assert _positions(fake) == ["90000"]


def test_a_move_goes_to_the_device_it_was_bound_to(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state(), devices=[dict(PC), dict(KITCHEN)])
    resume = find_op(build_ops(fake, tmp_path), "spotify_resume")
    assert resume.prepare is not None
    bound = resume.prepare(validate_args(resume, {"device": "kitchen speaker"}))
    renamed = {**KITCHEN, "id": "d3"}  # another device now answers to the name
    fake.devices = [dict(PC), renamed]

    resume.run(bound)

    assert fake.transfers == [{"device_ids": ["d2"], "play": True}]


def test_an_unlike_removes_the_song_it_was_bound_to(tmp_path: Path) -> None:
    fake = FakeSpotify(state=playing_state())
    library = find_op(build_ops(fake, tmp_path), "spotify_library")
    assert library.prepare is not None
    bound = library.prepare(validate_args(library, {"change": "unlike"}))
    next_song = {**LOW_TIDE, "uri": "spotify:track:other", "name": "Other"}
    fake.state = {**playing_state(), "item": next_song}  # the next song started meanwhile

    library.run(bound)

    (request,) = fake.calls("DELETE", "/me/library")
    assert request.url.params["uris"] == "spotify:track:lowtide"


@pytest.mark.parametrize("playlist_id", [None, "../me/player", ""])
def test_a_playlist_with_an_odd_id_is_not_offered(tmp_path: Path, playlist_id: str | None) -> None:
    odd = {**MINE, "id": playlist_id}
    fake = FakeSpotify(state=playing_state(), playlists=[odd])
    library = _with_scopes(fake, tmp_path, ALL_SCOPES)

    with pytest.raises(OperationError, match="none of the owner's playlists"):
        _owners_run(library, {"change": "add_to_playlist", "playlist": "road trip"})
    assert not [r for r in fake.requests if r.method == "POST"]


@pytest.mark.parametrize(
    ("changes", "others", "recorded"),
    [(True, True, {"playlist_changes_by_others": True}), (True, False, {}), (False, True, {})],
)
def test_each_start_records_whether_others_may_change_playlists(
    *, changes: bool, others: bool, recorded: dict[str, object]
) -> None:
    spotify = SpotifyConfig(playlist_changes=changes, playlist_changes_by_others=others)

    assert started_fields(Config(spotify=spotify)) == recorded
