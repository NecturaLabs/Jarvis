"""The `sing` operation: its arguments, its policy class, its singer and where it is offered."""

import contextlib
import hashlib
import json
from itertools import starmap
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from test_agent import Clock, ScriptedModel
from test_control import Loop, Mic, Model
from test_sing_psola import Voice
from test_sing_score import rows

from jarvis import operationdata
from jarvis.agent import Agent, Hooks
from jarvis.audit import AuditLog
from jarvis.config import Config
from jarvis.operations import (
    ArgumentError,
    Operation,
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Registry,
    Sound,
    request_scope,
    validate_args,
)
from jarvis.policy import Origin
from jarvis_host import app, control, models
from jarvis_host.app import no_action_operation
from jarvis_host.sing import engines, handover, soulx
from jarvis_host.sing.budget import Budget, OutOfTimeError, SongStoppedError
from jarvis_host.sing.engines import kokoro_voice, singer_for
from jarvis_host.sing.handover import SongQueue
from jarvis_host.sing.ops import MAX_TIMES, PLAYS_FROM_CHAT, SingOps, cut_args
from jarvis_host.sing.psola import PsolaSinger
from jarvis_host.sing.score import MAX_NOTES

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from jarvis_host.sing.score import Score

# An original line, written for these tests.
LINE = "Morn- E4 1, ing G4 1, light C5 2"


class Singer:
    """Renders one second of quiet sound per song and keeps the scores it was given.

    `raises` is raised instead of a song; `during` runs while the song is being made. `seconds`
    is how long the sound is; `None` renders the score's own length, as a real singer does.
    """

    name = "test"

    def __init__(
        self,
        *,
        raises: Exception | None = None,
        during: Callable[[], object] = lambda: None,
        seconds: float | None = 1.0,
    ) -> None:
        super().__init__()
        self.seconds = seconds
        self.raises = raises
        self.during = during
        self.scores: list[Score] = []
        self.budgets: list[Budget] = []

    def render(self, score: Score, budget: Budget, /) -> tuple[np.ndarray, int]:
        self.budgets.append(budget)
        self.during()
        if self.raises is not None:
            raise self.raises
        self.scores.append(score)
        seconds = score.seconds if self.seconds is None else self.seconds
        return np.ones(round(16000 * seconds), dtype=np.int16), 16000


def _op(singer: Singer, made: list[int] | None = None) -> Operation:
    def make() -> Singer:
        if made is not None:
            made.append(1)
        return singer

    (op,) = SingOps(make).operations()
    return op


def test_a_song_is_rendered_and_handed_back_as_sound_with_its_words() -> None:
    singer = Singer()
    op = _op(singer)

    result = op.run(validate_args(op, {"song": "", "notes": rows(LINE), "tempo_bpm": 90}))

    assert result.ok
    assert result.sound is not None
    assert result.sound.rate == 16000
    assert len(result.sound.pcm) == 32000
    assert result.sound.words == "Morning light"
    beat = 60 / 90
    assert result.sound.lyrics == ((0.0, 2 * beat, "Morning"), (2 * beat, 4 * beat, "light"))
    assert singer.scores[0].tempo == 90
    assert "never the lyrics" in result.text


@pytest.mark.parametrize("signal", ["cancelled", "hushed"])
def test_the_song_stops_when_its_request_is_cut_short_or_hushed(signal: str) -> None:
    singer = Singer()
    op = _op(singer)
    stopped = [False]

    with request_scope(
        foreign=False,
        cancelled=lambda: signal == "cancelled" and stopped[0],
        hushed=lambda: signal == "hushed" and stopped[0],
    ):
        op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))
    (budget,) = singer.budgets
    before = budget.stopped()
    stopped[0] = True

    assert (before, budget.stopped()) == (False, True)


def test_the_song_is_given_the_requests_time_left() -> None:
    singer = Singer()
    op = _op(singer)

    with request_scope(foreign=False, time_left=lambda: 12.5):
        op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))

    assert singer.budgets[0].time_left() == pytest.approx(12.5)


def test_a_song_outside_a_request_cannot_be_stopped() -> None:
    singer = Singer()
    op = _op(singer)

    op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))

    assert not singer.budgets[0].stopped()


def test_a_song_is_made_while_the_voice_listens_for_the_wake_word() -> None:
    inside: list[bool] = []
    listening = [False]

    @contextlib.contextmanager
    def making_sound() -> Generator[None]:
        listening[0] = True
        try:
            yield
        finally:
            listening[0] = False

    op = _op(Singer(during=lambda: inside.append(listening[0])))

    with request_scope(foreign=False, making_sound=making_sound):
        op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))

    assert inside == [True]
    assert not listening[0]


def test_a_song_stopped_while_it_is_made_is_stopped_not_sung() -> None:
    op = _op(Singer(raises=SongStoppedError()))

    with pytest.raises(OperationStoppedError, match="stopped before it played"):
        op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))


def test_a_song_stopped_as_it_was_finished_is_not_handed_back() -> None:
    hushed = [False]
    singer = Singer(during=lambda: hushed.__setitem__(0, True))
    op = _op(singer)

    with (
        request_scope(foreign=False, hushed=lambda: hushed[0]),
        pytest.raises(OperationStoppedError),
    ):
        op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))


def test_a_song_already_stopped_is_not_made_at_all() -> None:
    made: list[int] = []
    singer = Singer()
    op = _op(singer, made)

    with (
        request_scope(foreign=False, cancelled=lambda: True),
        pytest.raises(OperationStoppedError),
    ):
        op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))

    assert not made  # the voice was not even loaded
    assert not singer.budgets


def test_a_song_whose_request_ran_out_of_time_is_an_error() -> None:
    op = _op(Singer(raises=OutOfTimeError()))

    with pytest.raises(OperationError, match="ran out of time"):
        op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))


def test_the_tempo_defaults_and_the_singer_is_made_once_on_the_first_song() -> None:
    made: list[int] = []
    singer = Singer()
    op = _op(singer, made)
    assert not made  # nothing loads until Jarvis sings

    op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))
    op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))

    assert made == [1]
    assert singer.scores[0].tempo == 100


def test_the_singing_fallback_is_rebuilt_when_the_speaking_voice_changes() -> None:
    voice = "first"
    made: list[str] = []

    def make() -> Singer:
        made.append(voice)
        return Singer()

    (op,) = SingOps(make, voice=lambda: voice).operations()
    args = validate_args(op, {"song": "", "notes": rows(LINE)})

    op.run(args)
    voice = "second"
    op.run(args)
    op.run(args)

    assert made == ["first", "second"]


NOTE = {"syllable": "la", "pitch": "C4", "beats": 1}


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"song": "", "notes": rows(LINE), "key": "C"},
        {"song": "", "notes": rows(LINE), "tempo_bpm": "fast"},
        {"song": "", "notes": LINE},  # the score as text, not a list of notes
        {"song": "", "notes": []},
        {"song": "", "notes": [NOTE] * 65},
        {"song": "", "notes": [{**NOTE, "lyrics": "la"}]},  # a key a note does not have
        {"song": "", "notes": [{"syllable": "la", "beats": 1}]},  # no pitch
        {"song": "", "notes": [{"syllable": "la", "pitch": "C4"}]},  # no length
        *({"song": "", "notes": [{**NOTE, "pitch": pitch}]} for pitch in ("C9", "H4", "60", "C")),
        *({"song": "", "notes": [{**NOTE, "beats": beats}]} for beats in (0.1, 9, "1", "1/3")),
        {"song": "", "notes": [{**NOTE, "syllable": "x" * 40}]},
    ],
)
def test_arguments_outside_the_schema_are_refused_before_anything_runs(
    args: dict[str, Any],
) -> None:
    singer = Singer()
    op = _op(singer)

    with pytest.raises(ArgumentError):
        validate_args(op, args)
    assert not singer.scores


def test_a_score_that_cannot_be_sung_is_an_error_the_model_can_fix() -> None:
    singer = Singer()
    op = _op(singer)

    with pytest.raises(OperationError, match=r"nothing was sung: .*would last 36\.0 seconds"):
        op.run(
            validate_args(op, {"song": "", "notes": [{**NOTE, "beats": 8}] * 3, "tempo_bpm": 40})
        )
    assert not singer.scores


def test_a_failing_singer_is_an_error_not_a_crash() -> None:
    op = _op(Singer(raises=RuntimeError("no GPU")))

    with pytest.raises(OperationError, match="singing voice failed"):
        op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))


def test_singing_is_safe_and_counts_as_an_action() -> None:
    op = _op(Singer())
    assert op.side_effect


def test_the_model_is_told_to_write_the_words_in_latin_letters() -> None:
    # The score refuses words in another script, so the model is told before it writes one.
    assert "Latin letters" in _op(Singer()).description


def test_the_summary_of_a_song_holds_all_of_its_words() -> None:
    op = _op(Singer())
    # The same harmless start; what follows differs.
    first = "Sun- C4 1, ny E4 1, days G4 1, are C4 1, here D4 1, a- E4 1, gain F4 1, friend G4 2"
    second = "Sun- C4 1, ny E4 1, days G4 1, are C4 1, here D4 1, a- E4 1, gain F4 1, foe G4 2"

    asked = [
        op.spoken_summary({"song": "", "notes": rows(first)}),
        op.spoken_summary({"song": "", "notes": rows(second)}),
    ]

    assert asked[0] == "sing a 5-second song with these words: Sunny days are here again friend"
    assert asked[1].endswith("again foe")


def test_a_score_that_cannot_be_sung_is_refused_before_anyone_is_asked() -> None:
    op = _op(Singer())
    assert op.prepare is not None

    with pytest.raises(OperationError, match=r"nothing was sung: .*would last"):
        op.prepare(
            validate_args(op, {"song": "", "notes": [{**NOTE, "beats": 8}] * 3, "tempo_bpm": 40})
        )
    args = validate_args(op, {"song": "", "notes": rows(LINE)})
    assert op.prepare(args) == args


def test_a_song_asked_for_several_times_is_rendered_once_and_played_that_often() -> None:
    singer = Singer()
    op = _op(singer)

    result = op.run(validate_args(op, {"song": "", "notes": rows(LINE), "times": 3}))

    assert result.sound is not None
    assert result.sound.times == 3
    assert len(result.sound.pcm) == 32000  # one pass: the speaker plays it three times
    assert len(singer.scores) == 1
    assert "3 times" in result.text


def test_a_song_plays_once_unless_asked_for_more() -> None:
    op = _op(Singer())

    result = op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))

    assert result.sound is not None
    assert result.sound.times == 1


def test_the_summary_of_a_repeated_song_says_how_often_it_plays() -> None:
    op = _op(Singer())

    asked = op.spoken_summary({"song": "", "notes": rows(LINE), "times": 4})

    assert asked == "sing a 2-second song 4 times with these words: Morning light"


def test_a_loop_longer_than_the_limit_is_refused_before_it_runs() -> None:
    singer = Singer()
    op = _op(singer)
    assert op.prepare is not None
    long_line = [{**NOTE, "beats": 8}] * 3  # 12 seconds at a tempo of 120

    with pytest.raises(OperationError, match=r"nothing was sung: .*at most 300 seconds"):
        op.prepare(
            validate_args(op, {"song": "", "notes": long_line, "tempo_bpm": 120, "times": 26})
        )
    assert op.prepare(
        validate_args(op, {"song": "", "notes": long_line, "tempo_bpm": 120, "times": 25})
    )
    assert not singer.scores


@pytest.mark.parametrize(("times", "sung"), [(0, 1), (51, MAX_TIMES)])
def test_a_count_outside_the_schema_runs_at_its_end(times: int, sung: int) -> None:
    # Changed on purpose (owner, 2026-12-02): an amount out of range runs at the nearest end.
    op = _op(Singer())

    assert validate_args(op, {"song": "", "notes": rows(LINE), "times": times})["times"] == sung


@pytest.mark.parametrize(
    ("engine", "installed", "chosen"),
    [
        ("auto", False, "speech"),
        ("auto", True, "soulx"),
        ("soulx", False, "speech"),  # said in the log
        ("soulx", True, "soulx"),
        ("speech", True, "speech"),
    ],
)
def test_the_engine_is_soulx_when_set_up_and_else_the_speaking_voice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, installed: bool, chosen: str
) -> None:
    cfg = Config.model_validate({"data_dir": str(tmp_path), "sing": {"engine": engine}})
    speech = PsolaSinger(Voice())

    def speech_singer(_cfg: Config) -> PsolaSinger:
        return speech

    monkeypatch.setattr(engines, "speech_singer", speech_singer)
    if installed:
        found = soulx.files(tmp_path)
        for path in (found.binary, found.model):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"")

    assert singer_for(cfg)().name == chosen


def _offered(registry: Registry) -> set[str]:
    return {schema["function"]["name"] for schema in registry.tool_schemas()}


def test_sing_is_offered_by_voice_and_deny_switches_it_off() -> None:
    cfg = Config()
    voice = app.channel_registry(cfg, [], app.channel_limits(cfg, "voice"), "voice")

    assert "sing" in _offered(voice)
    off = Config.model_validate({"boundaries": {"classes": {"sing": "deny"}}})
    assert "sing" in app.switched_off(off)
    assert not app.unknown_overrides(off, [])


def test_sing_is_offered_in_the_chat_only_while_the_voice_service_runs() -> None:
    # Changed on purpose (owner, 2026-12-03, #109): the chat used to have no `sing`; it now hands
    # the song to the voice service, so it is offered exactly while that service answers.
    cfg = Config()
    limits = app.channel_limits(cfg, "chat")
    running = app.channel_registry(cfg, [], limits, "chat", lambda: True)
    stopped = app.channel_registry(cfg, [], limits, "chat", lambda: False)

    assert "sing" in _offered(running)
    assert "sing" not in _offered(stopped)
    assert stopped.get("sing") is not None  # known, so a call to it is answered, not run


def test_a_song_made_for_the_chat_says_the_voice_service_plays_it() -> None:
    singer = Singer()
    (sing,) = SingOps(lambda: singer, plays=PLAYS_FROM_CHAT).operations()

    result = sing.run({"song": "", "notes": rows(LINE)})

    assert PLAYS_FROM_CHAT in result.text
    assert "after what you said" not in result.text
    assert result.sound is not None  # the chat's play hook hands it to the voice service


def test_a_song_the_model_sings_in_the_chat_is_played_by_the_voice_service() -> None:
    # The whole way: the chat's agent calls `sing`, its play hook hands the song to the control
    # socket, and the voice service ends up holding the sound, words and all, for its loop.
    songs = SongQueue()
    controls = control.Controls(Loop(), Mic(), Model(), songs=songs)
    server = control.ControlServer(controls, songs=controls.play_song)
    server.start()
    try:
        (sing,) = SingOps(
            lambda: Singer(seconds=None), offered=lambda: True, plays=PLAYS_FROM_CHAT
        ).operations()
        args = {"song": "", "notes": rows(LINE), "tempo_bpm": 120}  # four beats: two seconds
        call = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "sing", "arguments": json.dumps(args)},
                }
            ],
        }
        model = ScriptedModel([call, {"role": "assistant", "content": "Sung."}])
        agent = Agent(
            model,
            Registry([sing, no_action_operation()]),
            "system",
            AuditLog(None),
            {},
            clock=Clock(),
        )
        stops: list[int | None] = [None]

        def play(sound: Sound) -> None:
            stops[0] = control.hand_over_song(sound, stops[0])

        assert agent.handle("sing me a line", Hooks(play=play)) == "Sung."
    finally:
        server.close()

    sound = songs.take()
    assert sound is not None
    assert (sound.rate, len(sound.pcm), sound.words) == (16000, 64000, "Morning light")
    assert stops == [0]
    assert not list(handover.songs_dir().glob("*"))  # the service removed the file it read
    assert PLAYS_FROM_CHAT in str(model.seen[1][-1]["content"])


def test_a_call_to_sing_that_comes_after_the_voice_service_stopped_costs_no_render() -> None:
    singer = Singer()
    up = [True]
    (sing,) = SingOps(lambda: singer, offered=lambda: up[0]).operations()
    assert sing.offered is not None
    assert sing.offered()
    up[0] = False  # the service stopped after the tool list was built

    assert not sing.offered()
    with pytest.raises(OperationError, match="singing needs the voice"):
        sing.run(validate_args(sing, {"song": "", "notes": rows(LINE)}))

    assert not singer.scores
    assert not singer.budgets  # nothing was rendered


def test_the_singing_voice_is_the_speaking_kokoro_voice_or_the_default() -> None:
    assert kokoro_voice(Config()) == "af_heart"
    kokoro = Config.model_validate({"audio": {"voice": "kokoro:af_heart"}})
    assert kokoro_voice(kokoro) == "af_heart"
    piper = Config.model_validate({"audio": {"voice": "en_US-lessac-medium"}})
    assert kokoro_voice(piper) == engines.DEFAULT_KOKORO_VOICE


def test_without_the_kokoro_files_singing_says_what_is_missing(tmp_path: Path) -> None:
    cfg = Config.model_validate({"data_dir": str(tmp_path)})

    with pytest.raises(OperationError, match="Kokoro voice is not installed"):
        singer_for(cfg)()


def _installed(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    executable: bool = True,
    libraries: bool = True,
) -> None:
    """Put a runner bundle in place and pin it as the release: the runner and one library."""
    bundle = {soulx.BINARY: b"the runner", "libggml-vulkan.so": b"a library"}
    monkeypatch.setattr(
        models,
        "SOULX_RUNNER",
        tuple(
            models.RunnerFile(n, len(d), hashlib.sha256(d).hexdigest()) for n, d in bundle.items()
        ),
    )
    found = soulx.files(data_dir)
    found.binary.parent.mkdir(parents=True, exist_ok=True)
    found.binary.write_bytes(bundle[soulx.BINARY])
    found.binary.chmod(0o755 if executable else 0o644)
    found.model.write_bytes(b"")
    if libraries:
        (found.binary.parent / "libggml-vulkan.so").write_bytes(bundle["libggml-vulkan.so"])


def _singer_checks(data_dir: Path, engine: str = "auto") -> dict[str, bool]:
    cfg = Config.model_validate({"data_dir": str(data_dir), "sing": {"engine": engine}})
    checks, _notes = engines.doctor_checks(cfg)
    return {label.split(" ")[0]: ok for ok, label, _fix in checks}


def test_the_doctor_passes_an_installed_runner_that_can_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(tmp_path, monkeypatch)

    checks = _singer_checks(tmp_path)

    assert checks["executable"]
    assert checks["runner"]


@pytest.mark.parametrize(
    ("flaw", "failed"),
    [({"executable": False}, "executable"), ({"libraries": False}, "runner")],
    ids=["not-executable", "no-libraries"],
)
def test_the_doctor_fails_a_runner_that_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flaw: dict[str, bool], failed: str
) -> None:
    _installed(tmp_path, monkeypatch, **flaw)

    checks = _singer_checks(tmp_path)

    assert not checks[failed]


def test_the_doctor_fails_a_bundle_with_a_library_that_is_not_the_pinned_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(tmp_path, monkeypatch)
    (soulx.files(tmp_path).binary.parent / "libggml-vulkan.so").write_bytes(b"another build")

    assert not _singer_checks(tmp_path)["runner"]


def test_the_doctor_leaves_the_runner_alone_when_soulx_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(tmp_path, monkeypatch, executable=False, libraries=False)

    assert "executable" not in _singer_checks(tmp_path, "speech")


def test_the_phoneme_cache_is_bounded() -> None:
    assert soulx._phones.cache_info().maxsize is not None


def test_numbers_in_the_lyrics_belong_to_the_syllables_not_to_the_beats() -> None:
    properties = _op(Singer()).parameters["properties"]
    notes = properties["notes"]

    assert "Numbers are written in words" in properties["lyrics"]["description"]
    assert "words" not in notes["items"]["properties"]["beats"]["description"]


@pytest.mark.parametrize("failure", [OutOfTimeError(), RuntimeError("boom")])
def test_a_song_that_could_not_be_made_says_why_in_the_models_words(failure: Exception) -> None:
    op = _op(Singer(raises=failure))

    with pytest.raises(OperationError) as caught:
        op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))

    assert not any(word in str(caught.value) for word in ("I ", "Jarvis"))
    assert str(caught.value) in {
        "the request ran out of time while the song was made",
        "the singing voice failed",
    }


def test_a_stopped_song_does_not_name_jarvis() -> None:
    singer = Singer(raises=SongStoppedError())
    op = _op(singer)

    with pytest.raises(OperationStoppedError) as caught:
        op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))

    assert "Jarvis" not in str(caught.value)


def _cut(notes: str, head: str = "") -> str:
    return "{" + head + '"notes": [' + notes


def _row(syllable: str, pitch: str, beats: int) -> str:
    return json.dumps({"syllable": syllable, "pitch": pitch, "beats": beats}) + ", "


NOTE_ROWS = "".join(
    starmap(
        _row,
        (
            ("twin-", "C4", 1),
            ("kle", "C4", 1),
            ("lit-", "G4", 1),
            ("tle", "G4", 1),
            ("star", "A4", 2),
        ),
    )
)


def test_a_cut_sing_call_keeps_the_notes_that_arrived_whole_up_to_the_last_whole_word() -> None:
    assert SingOps(Singer).operations()[0].cut_args is cut_args

    kept = cut_args(_cut(NOTE_ROWS + '{"syllable": "how", "pitch": "F4", "beats": 1}, {"syll'))

    assert kept is not None
    assert [note["syllable"] for note in kept["notes"]] == [
        "twin-",
        "kle",
        "lit-",
        "tle",
        "star",
        "how",
    ]


def test_a_cut_sing_call_never_ends_in_the_middle_of_a_word_and_keeps_its_tempo() -> None:
    kept = cut_args(
        _cut(
            NOTE_ROWS + '{"syllable": "won-", "pitch": "F4", "beats": 1}, {"syll',
            '"tempo_bpm": 90, ',
        )
    )

    assert kept is not None
    assert kept["notes"][-1]["syllable"] == "star"
    assert kept["tempo_bpm"] == 90


@pytest.mark.parametrize(
    "raw",
    [
        "",
        '{"tempo_bpm": 90',
        _cut('{"syllable": "la", "pitch": "C4", "beats": 1}, {"syll'),
        _cut(NOTE_ROWS.replace('"C4"', "C4")),
        '{"song": "", "notes": "la la la',
    ],
    ids=["nothing", "no-notes-yet", "too-few", "not-json", "not-a-list"],
)
def test_a_cut_sing_call_with_too_little_to_sing_keeps_nothing(raw: str) -> None:
    assert cut_args(raw) is None


@pytest.mark.parametrize(
    "last",
    [
        _row("won-", "F4", 1) + _row("~", "G4", 1),
        _row("won\uff0d", "F4", 1),
    ],
    ids=["held-open-word", "fullwidth-hyphen"],
)
def test_a_cut_sing_call_reads_an_open_word_as_the_score_does(last: str) -> None:
    # Review: a hold after "won-" keeps the word open, and the score folds a fullwidth hyphen.
    kept = cut_args(_cut(NOTE_ROWS + last + '{"syllable": "der", "pi'))

    assert kept is not None
    assert kept["notes"][-1]["syllable"] == "star"


def test_a_cut_sing_call_keeps_the_models_own_text_and_no_repeat_count() -> None:
    # Review: a tempo the schema refuses must reach it as written, not rounded into a valid one.
    kept = cut_args(_cut(NOTE_ROWS + '{"syll', '"times": 3, "tempo_bpm": 90.5, '))

    assert kept == {"tempo_bpm": 90.5, "notes": json.loads(f"[{NOTE_ROWS.rstrip(', ')}]")}
    with pytest.raises(ArgumentError):
        validate_args(SingOps(Singer).operations()[0], kept)


@pytest.mark.parametrize(
    "raw",
    [
        '{"wrapper": {"song": "", "notes": [' + NOTE_ROWS,
        _cut(NOTE_ROWS.replace("}, {", "} {")),
        _cut(NOTE_ROWS, '"notes": [], '),
        _cut(NOTE_ROWS + '"la"'),
    ],
    ids=["nested", "no-commas", "two-lists", "not-a-note"],
)
def test_a_cut_sing_call_that_is_not_the_calls_own_list_of_notes_keeps_nothing(raw: str) -> None:
    assert cut_args(raw) is None


def test_a_cut_sing_call_with_a_value_nested_too_deep_does_not_fail() -> None:
    deep = '{"syllable": ' + "[" * 100_000

    kept = cut_args(_cut(NOTE_ROWS + deep))

    assert kept is not None
    assert len(kept["notes"]) == 5


def test_a_cut_sing_call_reads_no_more_notes_than_one_song_holds() -> None:
    kept = cut_args(_cut(_row("la", "C4", 1) * (MAX_NOTES + 40)))

    assert kept is not None
    assert len(kept["notes"]) == MAX_NOTES


def test_notes_sent_as_the_text_of_a_list_are_read_as_the_list() -> None:
    singer = Singer()
    op = _op(singer)

    args = validate_args(op, {"song": "", "notes": json.dumps(rows(LINE))})

    assert args["notes"] == rows(LINE)
    op.run(args)
    assert singer.scores[0].lyrics == "Morning light"


@pytest.mark.parametrize(
    "notes", ['[{"syllable": "la", "pitch": "H4", "beats": 1}]', "[1]", "[", '{"a": 1}', "[]"]
)
def test_notes_sent_as_text_are_checked_like_any_others(notes: str) -> None:
    with pytest.raises(ArgumentError):
        validate_args(_op(Singer()), {"song": "", "notes": notes})


def _too_long() -> list[dict[str, Any]]:
    """Thirty-three seconds at 60 a minute: 28 one-beat words, a two-note word, then three more."""
    steps = ["C4", "D4", "E4", "F4", "G4", "A4", "B4", "C5", "B4", "A4", "G4", "F4", "E4", "D4"]
    text = ", ".join(f"la {steps[n % len(steps)]} 1" for n in range(28))
    return rows(f"{text}, mor- C4 1, ning D4 1.5, light E4 1, is F4 1, here G4 1")


def test_a_song_a_little_too_long_is_sung_up_to_its_last_whole_word_that_fits() -> None:
    singer = Singer()
    op = _op(singer)
    assert op.prepare is not None

    bound = op.prepare(validate_args(op, {"song": "", "notes": _too_long(), "tempo_bpm": 60}))
    result = op.run(bound)

    (score,) = singer.scores
    assert len(score.notes) == 28
    assert score.seconds == pytest.approx(28.0)
    assert "light" not in score.lyrics
    assert "first 28 of 33 notes" in result.text
    assert "next call" in result.text
    assert op.prepare(bound) == bound  # bound once: what was agreed to is what is sung


def test_the_summary_of_a_song_too_long_names_only_the_words_it_sings() -> None:
    op = _op(Singer())
    assert op.prepare is not None
    assert op.spoken_summary is not None

    asked = {"song": "", "notes": _too_long(), "tempo_bpm": 60}
    for args in (asked, op.prepare(validate_args(op, asked))):
        summary = op.spoken_summary(args)
        assert summary.startswith("sing a 28-second song")
        assert "light" not in summary


def test_a_song_too_long_run_without_its_check_is_cut_the_same_way() -> None:
    singer = Singer()
    op = _op(singer)

    result = op.run(validate_args(op, {"song": "", "notes": _too_long(), "tempo_bpm": 60}))

    assert len(singer.scores[0].notes) == 28
    assert "first 28 of 33 notes" in result.text


def test_a_song_that_fits_says_nothing_of_notes_left_out() -> None:
    op = _op(Singer())

    result = op.run(validate_args(op, {"song": "", "notes": rows(LINE)}))

    assert "first" not in result.text
    assert "too long" not in result.text


MELODY = [{"pitch": p, "beats": 1} for p in ("C4", "C4", "G4", "G4", "A4", "A4", "G4")]


def test_a_song_given_as_its_words_and_its_notes_is_sung_with_the_words_on_the_notes() -> None:
    singer = Singer()
    op = _op(singer)
    assert op.prepare is not None

    bound = op.prepare(
        validate_args(op, {"song": "", "lyrics": "Twinkle, twinkle little star", "notes": MELODY})
    )
    result = op.run(bound)

    assert "lyrics" not in bound  # bound to the notes with their words, as the owner is asked
    assert singer.scores[0].words == ("Twinkle", "twinkle", "little", "star")
    assert "not sung" not in result.text
    assert op.prepare(bound) == bound


def test_words_that_found_no_note_are_named_so_the_model_sings_them_next() -> None:
    op = _op(Singer())

    result = op.run(
        validate_args(
            op,
            {
                "song": "",
                "lyrics": "Twinkle twinkle little star how I wonder what you are",
                "notes": MELODY,
            },
        )
    )

    assert 'after "wonder"' in result.text
    assert "3 words" in result.text


def test_the_lyrics_come_before_the_notes_so_a_cut_call_keeps_them() -> None:
    (op,) = SingOps(Singer).operations()

    assert list(op.parameters["properties"])[:3] == ["song", "lyrics", "notes"]
    raw = (
        '{"song": "", "lyrics": "lit-tle star so bright", "notes": ['
        + ", ".join(json.dumps(note) for note in MELODY[:5])
        + ', {"pitch": "A'
    )
    kept = cut_args(raw)
    assert kept is not None
    assert kept["lyrics"] == "lit-tle star so bright"
    assert len(kept["notes"]) == 5


def _real_song() -> dict[str, Any]:
    return {"song": "Morning Light, a known song", "lyrics": "Morning light", "notes": MELODY[:3]}


def test_a_real_song_nothing_was_looked_up_for_is_refused_once_then_sung() -> None:
    singer = Singer()
    op = _op(singer)
    assert op.prepare is not None

    with request_scope(foreign=False) as request:
        with pytest.raises(OperationRefusedError, match="nothing was looked up"):
            op.prepare(validate_args(op, _real_song()))
        assert not singer.scores
        request.next_message()  # the model read the refusal and answers in its next message
        op.run(op.prepare(validate_args(op, _real_song())))  # nothing found: its own tune

    assert len(singer.scores) == 1


def test_a_real_song_looked_up_in_the_request_is_sung_at_once() -> None:
    singer = Singer()
    op = _op(singer)
    assert op.prepare is not None

    with request_scope(foreign=False) as request:
        request.saw(Origin.WEB.value)
        op.run(op.prepare(validate_args(op, _real_song())))

    assert len(singer.scores) == 1


def test_a_made_up_song_needs_no_look_up_and_a_song_must_be_named_or_left_empty() -> None:
    singer = Singer()
    op = _op(singer)
    assert op.prepare is not None

    with request_scope(foreign=False):
        op.run(op.prepare(validate_args(op, {**_real_song(), "song": ""})))
    assert len(singer.scores) == 1

    with pytest.raises(ArgumentError):
        validate_args(op, {"notes": MELODY})  # no `song`: the model must say which it is


def test_a_line_of_a_real_song_sung_alone_tells_the_model_to_sing_whole_verses() -> None:
    op = _op(Singer())

    with request_scope(foreign=False) as request:
        request.saw(Origin.WEB.value)
        line = op.run(validate_args(op, _real_song()))
        made_up = op.run(validate_args(op, {**_real_song(), "song": ""}))

    assert "a call holds a whole verse" in line.text
    assert "whole verse" not in made_up.text  # a short song of its own is a song


def test_the_description_says_to_sing_only_when_asked() -> None:
    """Regression (owner, 2026-12-02): a caller's "na na na na" was sung back, though unasked."""
    assert (
        operationdata.definition("sing")
        .fields["description"]
        .startswith("Sing only when asked to; humming at you is no request.")
    )
