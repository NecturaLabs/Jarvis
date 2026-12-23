"""Spotify through the Rust program, seen from Python: what holds when the program fails (ADR 0075).

A small script stands in for the program. What the program itself does is tested in `host-rs`, and
with Spotify's own tests through `rust_spotify_plugin`.
"""

from __future__ import annotations

import dataclasses
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import pytest
from scripted_program import scripts
from test_spotify_ops import LOW_TIDE, FakeSpotify, build_api, build_ops, find_op, playing_state

from jarvis.config import Config, SpotifyConfig, ToolsConfig
from jarvis.operations import Operation, OperationError, UncertainOutcomeError
from jarvis.policy import Origin
from jarvis_host import app, espeak
from jarvis_host.spotify import rustspotify
from jarvis_host.spotify.api import SpotifyApi
from jarvis_host.spotify.errors import (
    NoDeviceError,
    SpotifyAuthError,
    SpotifyError,
    SpotifyLoginExpired,
)
from jarvis_host.spotify.ops import QUEUED_LATELY, SpotifyOps
from jarvis_host.spotify.rustspotify import RustSpotifyOps, save_callback, spotify_ops
from jarvis_host.webchat import gateway_spotify, profile
from jarvis_host.webchat.auth import AuthStore, Identity

if TYPE_CHECKING:
    from collections.abc import Iterator

    from scripted_program import Make, Scripted

_FREE = {"blocked": None, "queued": []}
_CRASH = "hear()\n"  # and the script ends without an answer
_DONE = {
    "ok": True,
    "text": "Paused.",
    "outside": False,
    "spoken": "Paused.",
    "note": "",
    "acted": False,
}


def _answers(kept: dict[str, Any] | None = None, **said: object) -> str:
    """Return a script that answers every call the same."""
    said["kept"] = kept or _FREE
    return (
        f"said = json.loads({json.dumps(said)!r})\n"
        "while True:\n"
        "    call = hear()\n"
        "    if call['type'] == 'tool_call': answer(call, **said)\n"
    )


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    with scripts(tmp_path, monkeypatch) as make:
        yield make


_SETTINGS = SpotifyConfig(device_name="pc")


def _ops(
    fake: FakeSpotify, folder: Path, script: Scripted, config: SpotifyConfig = _SETTINGS
) -> RustSpotifyOps:
    return RustSpotifyOps(
        build_api(fake, folder, config, SpotifyApi),
        config,
        ("client", folder / "token.json"),
        script.link,
        clock=fake.clock,
        sleep=fake.clock.sleep,
    )


def _calls(script: Scripted) -> list[dict[str, Any]]:
    return [said for said in script.told if said["type"] == "tool_call"]


# --- answers ------------------------------------------------------------------------------------


def test_the_programs_answer_is_the_operations(tmp_path: Path, program: Make) -> None:
    fake = FakeSpotify()
    answer = _DONE | {"text": "Low Tide", "outside": True, "note": "It plays."}

    result = find_op(_ops(fake, tmp_path, program(_answers(answer=answer))), "spotify_play").run(
        {"kind": "track", "query": "low tide"}
    )

    assert (result.text, result.origin, result.note) == ("Low Tide", Origin.SPOTIFY, "It plays.")
    assert fake.requests == []


def test_an_operation_is_the_same_but_for_who_does_it(tmp_path: Path, program: Make) -> None:
    fake = FakeSpotify()
    rust = _ops(fake, tmp_path, program(_CRASH)).operations()
    python = build_ops(fake, tmp_path).operations()

    for ours, theirs in zip(rust, python, strict=True):
        # All that the policy goes by, and what the model and the owner are told.
        for field in dataclasses.fields(Operation):
            if field.name not in {"run", "prepare"} and not callable(getattr(theirs, field.name)):
                assert getattr(ours, field.name) == getattr(theirs, field.name), field.name
        assert (ours.prepare is None) == (theirs.prepare is None)
    assert sum(op.side_effect for op in rust) == 13


def test_what_the_program_is_told(tmp_path: Path, program: Make) -> None:
    script = program(_answers(args={"position_ms": 5000}))
    ops = _ops(
        FakeSpotify(),
        tmp_path,
        script,
        SpotifyConfig(device_name="pc", queue_max=7, playlist_changes=True),
    )
    seek = find_op(ops, "spotify_seek")
    assert seek.prepare is not None

    assert seek.prepare({"to_s": 5}) == {"position_ms": 5000}

    (call,) = _calls(script)
    config = SpotifyConfig()
    assert call["name"] == "spotify_seek"
    assert call["args"] == {"step": "prepare", "args": {"to_s": 5}}
    left = call["setting"].pop("until") - time.clock_gettime(time.CLOCK_BOOTTIME)
    assert 0 < left <= rustspotify.WITHIN_S / 2  # it sends no command after that
    assert call["setting"] == {
        "client_id": "client",
        "file": str(tmp_path / "token.json"),
        "device_name": "pc",
        "close_match": config.close_match,
        "loose_match": config.loose_match,
        "queue_max": 7,
        "search_pages": config.search_pages,
        "library_refresh_s": config.library_refresh_s,
        "playlist_changes": True,
        "before": {"blocked": None, "queued": []},
    }


def test_the_program_is_told_where_the_login_is_from_any_folder(
    tmp_path: Path, program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = program(_answers(answer=_DONE))
    api = build_api(FakeSpotify(), tmp_path, _SETTINGS, SpotifyApi)
    monkeypatch.chdir(tmp_path)
    ops = RustSpotifyOps(api, _SETTINGS, ("client", Path("token.json")), script.link)

    find_op(ops, "spotify_pause").run({})

    (call,) = _calls(script)
    assert call["setting"]["file"] == str(tmp_path / "token.json")


@pytest.mark.parametrize(
    ("kind", "failure"),
    [
        ("spotify", SpotifyError),
        ("no_device", NoDeviceError),
        ("auth", SpotifyAuthError),
        ("expired", SpotifyLoginExpired),
    ],
)
def test_a_failure_of_spotifys_is_the_same_as_pythons(
    tmp_path: Path, program: Make, kind: str, failure: type[SpotifyError]
) -> None:
    failed = {
        "kind": kind,
        "text": "refused it",
        "outside": True,
        "status": 403,
        "reason": "WHY",
        "note": "",
    }
    ops = _ops(FakeSpotify(), tmp_path, program(_answers(failed=failed)))

    with pytest.raises(failure, match="refused it") as caught:
        find_op(ops, "spotify_pause").run({})

    assert type(caught.value) is failure
    assert caught.value.origin is Origin.SPOTIFY
    assert (caught.value.status, caught.value.reason) == (403, "WHY")


def test_a_refusal_and_an_unknown_outcome_are_the_same_as_pythons(
    tmp_path: Path, program: Make
) -> None:
    refused = {
        "kind": "operation",
        "text": "it could be A or B",
        "outside": True,
        "status": None,
        "reason": "",
        "note": "Ask.",
    }
    ops = _ops(FakeSpotify(), tmp_path, program(_answers(failed=refused)))
    with pytest.raises(OperationError, match="A or B") as caught:
        find_op(ops, "spotify_resume").run({"device": "x"})
    assert not isinstance(caught.value, SpotifyError)
    assert (caught.value.origin, caught.value.note) == (Origin.SPOTIFY, "Ask.")

    unknown = refused | {"kind": "uncertain", "outside": False}
    ops = _ops(FakeSpotify(), tmp_path, program(_answers(failed=unknown)))
    with pytest.raises(UncertainOutcomeError):
        find_op(ops, "spotify_pause").run({})


# --- without the program ------------------------------------------------------------------------


@pytest.mark.parametrize("missing", [True, False])
def test_python_does_what_the_program_does_not_take(
    tmp_path: Path, program: Make, *, missing: bool
) -> None:
    fake = FakeSpotify(state=playing_state())
    script = program(
        "call = hear()\n"
        "say(type='tool_result', request=call['request'], id=call['id'], result=None)\n"
    )
    if missing:
        script.path.unlink()

    result = find_op(_ops(fake, tmp_path, script), "spotify_pause").run({})

    assert result.text == "Paused."
    assert len(fake.calls("PUT", "/me/player/pause")) == 1


def test_a_command_the_program_had_when_it_ended_is_not_sent_again(
    tmp_path: Path, program: Make
) -> None:
    fake = FakeSpotify(state=playing_state())

    for name, args in (
        ("spotify_pause", {}),
        ("spotify_queue", {"query": "low tide"}),
        ("spotify_next", {}),
        ("spotify_like", {"uri": "u", "name": "n"}),
    ):
        with pytest.raises(UncertainOutcomeError, match="may or may not have run"):
            find_op(_ops(fake, tmp_path, program(_CRASH)), name).run(args)

    assert fake.requests == []


def test_a_command_the_program_hangs_on_is_not_sent_again(
    tmp_path: Path, program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rustspotify, "WITHIN_S", 0.2)
    fake = FakeSpotify(state=playing_state())

    with pytest.raises(UncertainOutcomeError):
        find_op(_ops(fake, tmp_path, program("while True: hear()\n")), "spotify_pause").run({})

    assert fake.requests == []


def test_python_reads_again_what_the_program_read_when_it_ended(
    tmp_path: Path, program: Make
) -> None:
    fake = FakeSpotify(state=playing_state(), search={"track": [LOW_TIDE]})
    now = find_op(_ops(fake, tmp_path, program(_CRASH)), "spotify_now_playing").run({})
    assert "Low Tide" in now.text

    play = find_op(_ops(fake, tmp_path, program(_CRASH)), "spotify_play")
    assert play.prepare is not None
    found = play.prepare({"kind": "track", "query": "low tide"})

    assert found["uri"] == LOW_TIDE["uri"]


def test_a_read_that_took_long_before_the_program_ended_has_failed(
    tmp_path: Path, program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rustspotify, "AGAIN_S", 0.05)
    fake = FakeSpotify(state=playing_state())
    ops = _ops(fake, tmp_path, program("hear()\ntime.sleep(0.2)\n"))

    with pytest.raises(SpotifyError, match="did not answer in time"):
        find_op(ops, "spotify_now_playing").run({})

    assert fake.requests == []


# --- what holds after a crash -------------------------------------------------------------------


def _keeps(**kept: object) -> str:
    """Return a script that tells what holds later requests back, and ends within the call."""
    kept = _FREE | kept
    return (
        "call = hear()\n"
        f"kept = json.loads({json.dumps(kept)!r})\n"
        "say(type='keep', request=call['request'], id=call['id'], kept=kept)\n"
    )


@pytest.mark.parametrize("quota", [False, True])
def test_a_limit_the_program_met_holds_after_it_ended(
    tmp_path: Path, program: Make, quota: bool
) -> None:
    fake = FakeSpotify(state=playing_state())
    script = program(_keeps(blocked=[37, quota]))
    ops = _ops(fake, tmp_path, script)

    with pytest.raises(SpotifyError, match="daily request limit" if quota else "in 37 seconds"):
        find_op(ops, "spotify_now_playing").run({})  # the read Python makes again
    assert fake.requests == []

    script.path.unlink()
    fake.clock.now += 38
    assert "Low Tide" in find_op(ops, "spotify_now_playing").run({}).text


def test_a_song_the_program_queued_is_not_queued_again_after_it_ended(
    tmp_path: Path, program: Make
) -> None:
    fake = FakeSpotify(search={"track": [LOW_TIDE]})
    script = program(_keeps(queued=[[LOW_TIDE["uri"], 1.0, 200.0]]))
    queue = find_op(_ops(fake, tmp_path, script), "spotify_queue")
    with pytest.raises(UncertainOutcomeError):
        queue.run({"query": "low tide"})
    script.path.unlink()

    result = queue.run({"query": "low tide"})

    assert result.text == QUEUED_LATELY
    assert fake.queued == []


def test_a_new_program_is_told_what_holds_requests_back(tmp_path: Path, program: Make) -> None:
    fake = FakeSpotify()
    script = program(_answers({"blocked": [37, False], "queued": [["a", 5, 200]]}, answer=_DONE))
    ops = _ops(fake, tmp_path, script)
    find_op(ops, "spotify_pause").run({})
    fake.clock.now += 7

    find_op(ops, "spotify_pause").run({})

    assert _calls(script)[1]["setting"]["before"] == {
        "blocked": [30, False],
        "queued": [["a", 12, 200]],
    }


# --- who asks -----------------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["prepare", "run"])
def test_a_change_that_is_not_the_owners_never_reaches_the_program(
    tmp_path: Path, program: Make, step: str
) -> None:
    script = program(_answers(answer=_DONE, args={}))
    library = find_op(
        _ops(FakeSpotify(), tmp_path, script, SpotifyConfig(playlist_changes=True)),
        "spotify_library",
    )
    asked = {"change": "add_to_playlist", "playlist": "road trip", "uri": "u", "name": "n"}

    with pytest.raises(OperationError, match="only the owner's own request"):
        getattr(library, step)(asked)  # outside any request

    assert _calls(script) == []


def test_each_set_of_operations_has_a_session_of_its_own(tmp_path: Path, program: Make) -> None:
    script = program(_answers(answer=_DONE))
    first, second = (_ops(FakeSpotify(), tmp_path, script) for _ in range(2))
    for ops in (first, second, first):
        find_op(ops, "spotify_pause").run({})

    one, two, again = [call["session"] for call in _calls(script)]
    assert one == again != two
    del first, ops
    find_op(second, "spotify_pause").run({})
    assert [said["session"] for said in script.told if said["type"] == "forget"] == [one]


# --- names that are heard -----------------------------------------------------------------------


def test_the_program_learns_how_names_sound(tmp_path: Path, program: Make) -> None:
    script = program(
        "call = hear()\n"
        "say(type='sounds', request=call['request'], id=call['id'], names=['Phlox Daze', ''])\n"
        "hear()\n"
        f"answer(call, **json.loads({json.dumps({'answer': _DONE, 'kept': _FREE})!r}))\n"
    )

    find_op(_ops(FakeSpotify(), tmp_path, script), "spotify_pause").run({})

    (said,) = [said for said in script.told if said["type"] == "sounds"]
    assert said["sounds"] == [espeak.sounds("Phlox Daze"), ""]
    assert said["sounds"][0]


# --- the library, and signing in ----------------------------------------------------------------


def test_a_refresh_takes_the_names_from_the_program(tmp_path: Path, program: Make) -> None:
    fake = FakeSpotify()
    ops = _ops(fake, tmp_path, program(_answers(artists=["Glass Harbor"])))

    ops.refresh()

    assert ops.artist_names() == ["Glass Harbor"]
    assert fake.requests == []


@pytest.mark.parametrize(
    ("said", "logged"),
    [
        ({"artists": None}, "no part of it could be loaded"),
        (
            {
                "failed": {
                    "kind": "expired",
                    "text": "gone",
                    "outside": False,
                    "status": None,
                    "reason": "",
                    "note": "",
                }
            },
            "jarvisctl spotify-login",
        ),
    ],
)
def test_a_refresh_that_failed_is_logged_and_keeps_the_names(
    tmp_path: Path,
    program: Make,
    caplog: pytest.LogCaptureFixture,
    said: dict[str, Any],
    logged: str,
) -> None:
    good, bad = json.dumps({"artists": ["A"], "kept": _FREE}), json.dumps(said | {"kept": _FREE})
    script = program(f"for said in ({good!r}, {bad!r}): answer(hear(), **json.loads(said))\n")
    ops = _ops(FakeSpotify(), tmp_path, script)
    ops.refresh()

    ops.refresh()

    assert ops.artist_names() == ["A"]
    assert logged in caplog.text


def _yes() -> bool:
    return True


def _saved(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    saved: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        rustspotify.auth, "save_callback", lambda *given, **_may_save: saved.append(given)
    )
    return saved


def test_a_login_is_saved_by_the_program_and_by_python_without_one(
    tmp_path: Path, program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    by_python = _saved(monkeypatch)
    script = program(_answers(answer=_DONE))
    given = {"callback": "http://127.0.0.1:1/callback", "code": "c", "verifier": "v"}
    file = tmp_path / "token.json"
    rust = ToolsConfig(spotify="rust", program=str(script.path))

    save_callback(rust, "client", file, **given, may_save=_yes)

    (call,) = _calls(script)
    assert (call["name"], call["args"]) == ("spotify_sign_in", {"step": "run", "args": given})
    assert by_python == []

    save_callback(ToolsConfig(), "client", file, **given, may_save=_yes)
    missing = ToolsConfig(spotify="rust", program=str(tmp_path / "missing"))
    save_callback(missing, "client", file, **given, may_save=_yes)
    assert by_python == [("client", file, *given.values())] * 2


@pytest.mark.parametrize("may", [True, False])
def test_the_program_is_told_whether_a_login_may_still_be_saved(
    tmp_path: Path, program: Make, may: bool
) -> None:
    script = program(
        "call = hear()\n"
        "say(type='save', request=call['request'], id=call['id'])\n"
        "told = hear()\n"
        "assert told['type'] == 'save' and told['id'] == call['id']\n"
        "done = {'answer': {}} if told['go'] else {'failed': {'kind': 'auth', 'text': 'no', "
        "'outside': False, 'status': None, 'reason': '', 'note': ''}}\n"
        f"answer(call, **done, kept={_FREE!r})\n"
    )
    ops = _ops(FakeSpotify(), tmp_path, script)

    if may:
        assert ops.sign_in("u", "c", "v", lambda: may)
    else:
        with pytest.raises(SpotifyAuthError, match=r"^no$"):
            ops.sign_in("u", "c", "v", lambda: may)


def test_a_code_the_program_had_when_it_ended_is_not_sent_again(
    tmp_path: Path, program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    by_python = _saved(monkeypatch)
    rust = ToolsConfig(spotify="rust", program=str(program(_CRASH).path))

    with pytest.raises(SpotifyAuthError, match="could not be reached"):
        save_callback(
            rust,
            "client",
            tmp_path / "t.json",
            callback="u",
            code="c",
            verifier="v",
            may_save=_yes,
        )

    assert by_python == []


# --- the setting --------------------------------------------------------------------------------

type _Side = Literal["python", "rust"]
_SIDES: list[_Side] = ["python", "rust"]


def test_the_program_is_the_default() -> None:
    assert ToolsConfig().spotify == "rust"


def test_a_place_without_the_program_leaves_nothing_to_it() -> None:
    settings = ToolsConfig.without_program().model_dump()
    assert not settings.pop("program")
    assert set(settings.values()) == {"python"}, "a group was added: its side here is Python"


@pytest.mark.parametrize("side", _SIDES)
def test_the_setting_chooses_who_does_the_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: _Side
) -> None:
    tools = ToolsConfig(spotify=side, program=str(tmp_path / "jarvis-tools"))
    made: list[SpotifyOps] = []

    def make(
        client_id: str, token_file: Path, settings: SpotifyConfig, tools: ToolsConfig
    ) -> SpotifyOps:
        made.append(spotify_ops(client_id, token_file, settings, tools))
        return made[-1]

    monkeypatch.setattr(app, "spotify_ops", make)
    app.spotify_operations(Config(spotify=SpotifyConfig(client_id="client"), tools=tools))

    assert [type(ops) for ops in made] == [RustSpotifyOps if side == "rust" else SpotifyOps]


@pytest.mark.parametrize("side", _SIDES)
def test_a_testers_login_goes_the_way_the_owners_settings_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: _Side
) -> None:
    tools = ToolsConfig(spotify=side)
    asked: list[ToolsConfig] = []
    monkeypatch.setattr(profile, "save_callback", lambda tools, *_, **__: asked.append(tools))
    store = AuthStore(tmp_path / "access.sqlite3")
    link = profile.SpotifyLink("client", store, tools)
    callback = "https://jarvis.example/spotify/callback"

    _, state = link.begin(tmp_path, callback, "session")
    link.finish(
        tmp_path,
        callback,
        "session",
        browser=state,
        state=state,
        code="c",
        may_link=lambda _profile: True,
    )
    store.allow_discord("77", permitted=True)
    someone = Identity("77", "someone", email="someone@example.com")
    assert store.grant(someone)
    started = gateway_spotify.start_cli_oauth(
        link, gateway_spotify.begin_cli_ticket(link, someone.profile), callback
    )
    assert started
    gateway_spotify.finish_cli_oauth(
        link,
        tmp_path,
        callback=callback,
        browser_state=started[1],
        state=started[1],
        code="c",
        may_link=lambda name: name == someone.profile,
    )

    assert asked == [tools, tools]
