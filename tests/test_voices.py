"""The voice catalogue: the English Kokoro voices Jarvis can speak with, and `jarvisctl voice`."""

import json
from pathlib import Path

import pytest

from jarvis import config, paths
from jarvis.operations import (
    ArgumentError,
    OperationError,
    OperationStoppedError,
    request_scope,
    validate_args,
)
from jarvis_host import voices
from jarvis_host.cli import main
from jarvis_host.cli import run as run_cmd
from jarvis_host.cli import settings as cli_settings


def test_the_catalogue_lists_each_english_voice_once_with_a_description() -> None:
    ids = [v.id for v in voices.VOICES]

    assert len(ids) == len(set(ids)) == 28
    assert all(v.id[:1] in "ab" and v.id[1:2] in "fm" for v in voices.VOICES)
    assert all(v.about and v.grade for v in voices.VOICES)
    assert voices.find("kokoro:bm_george") == voices.find(" BM_George ")
    assert voices.find("zf_xiaobei") is None  # a Mandarin voice: wrong with English sounds


def test_the_default_voice_is_in_the_catalogue() -> None:
    found = voices.find(config.AudioConfig().voice)

    assert found is not None
    assert found.setting == config.AudioConfig().voice


def test_the_owner_can_select_a_catalogue_voice_by_request() -> None:
    chosen: list[voices.Voice] = []
    control = voices.VoiceControl("kokoro:bm_george", chosen.append)
    op = control.operation()

    with request_scope(foreign=False, words="Use a warm British voice"):
        assert op.run(validate_args(op, {"voice": "bf_emma"})).ok

    assert [voice.id for voice in chosen] == ["bf_emma"]
    assert control.setting() == "kokoro:bf_emma"


@pytest.mark.parametrize("source", ["pc_audio", "scheduled"])
def test_a_voice_change_refuses_a_request_that_is_not_the_owners(source: str) -> None:
    chosen: list[voices.Voice] = []
    control = voices.VoiceControl("kokoro:bm_george", chosen.append)
    op = control.operation()

    with (
        request_scope(
            foreign=source == "pc_audio",
            scheduled=source == "scheduled",
            words="Use a British voice",
        ),
        pytest.raises(OperationError, match="owner"),
    ):
        op.run(validate_args(op, {"voice": "bf_emma"}))

    assert not chosen
    assert control.setting() == "kokoro:bm_george"


def test_the_voice_change_only_accepts_catalogue_ids() -> None:
    op = voices.VoiceControl("kokoro:bm_george").operation()

    with pytest.raises(ArgumentError):
        validate_args(op, {"voice": "unknown"})


def test_voice_lists_the_voices_and_marks_the_current_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config.save(config.Config())

    assert main(["voice"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[0] == "voice: af_heart"
    marked = [line for line in out if line.startswith("*")]
    assert len(marked) == 1
    assert "af_heart" in marked[0]
    assert any("af_heart" in line and "American" in line for line in out)


def test_voice_switches_without_restarting_the_voice_service(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config())
    restarts: list[bool] = []
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: restarts.append(True) or True)

    assert main(["voice", "af_heart"]) == 0

    assert config.load().audio.voice == "kokoro:af_heart"
    assert capsys.readouterr().out.startswith("voice: af_heart (American female, ")
    assert restarts == []


def test_voice_refuses_a_name_it_does_not_list(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config())
    monkeypatch.setattr(cli_settings, "restart_if_running", pytest.fail)

    assert main(["voice", "nobody"]) == 2

    assert "`jarvisctl voice` lists them" in capsys.readouterr().err
    assert config.load().audio.voice == "kokoro:af_heart"


def test_voice_answers_an_agent_with_the_catalogue(capsys: pytest.CaptureFixture[str]) -> None:
    config.save(config.Config())

    assert main(["voice", "--agent"]) == 0

    answer = json.loads(capsys.readouterr().out)
    assert answer["voice"] == "kokoro:af_heart"
    assert len(answer["voices"]) == len(voices.catalogue())
    assert [v["id"] for v in answer["voices"] if v["current"]] == ["af_heart"]


def test_each_voice_has_a_level_correction_within_a_few_decibels() -> None:
    gains = [v.gain_db for v in voices.VOICES]

    assert all(-6.0 <= g <= 6.0 for g in gains)
    assert any(g > 0 for g in gains)
    assert any(g < 0 for g in gains)


def test_asking_for_a_female_or_male_voice_picks_the_default_of_each() -> None:
    assert voices.find("female") == voices.find(voices.DEFAULT_FEMALE)
    assert voices.find("male") == voices.find(voices.DEFAULT_MALE)
    assert (voices.DEFAULT_FEMALE, voices.DEFAULT_MALE) == ("af_heart", "am_michael")


def test_voice_switches_to_the_male_default_and_marks_the_defaults(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config())
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: True)

    assert main(["voice"]) == 0
    listing = capsys.readouterr().out
    assert main(["voice", "male"]) == 0

    assert config.load().audio.voice == "kokoro:am_michael"
    rows = listing.splitlines()[1:]  # the first line names the current voice, now the default
    heart = next(line for line in rows if "af_heart" in line)
    assert "female default" in heart


def test_every_voice_has_a_plain_name_and_the_description_grades_none() -> None:
    names = [v.name for v in voices.VOICES]

    assert len(names) == len(set(names))
    heart = voices.find("af_heart")
    assert heart is not None
    assert heart.name == "Heart"
    assert voices.find("heart") == voices.find("af_heart")
    assert voices.find("Emma") == voices.find("kokoro:bf_emma")
    for voice in voices.VOICES:
        assert not any(word in voice.about for word in ("graded", "novelty", "Jarvis"))
        assert "women" not in voice.about
        assert "man's" not in voice.about


def test_the_voice_name_appears_in_the_list_spoken_summary_and_result() -> None:
    chosen: list[voices.Voice] = []
    control = voices.VoiceControl("kokoro:bm_george", chosen.append)
    op = control.operation()

    with request_scope(foreign=False, words="Use a warm British voice"):
        args = validate_args(op, {"voice": "bf_emma"})
        result = op.run(args)

    assert "bf_emma (Emma): British female, warm narrator, bright" in op.description
    assert "never its ID" in op.description
    assert op.spoken_summary(args) == "switch my speaking voice to Emma"
    assert result.text == "The speaking voice is now Emma."
    assert "bf_emma" not in result.text


def test_a_voice_change_that_is_not_the_owners_says_why_in_one_shape() -> None:
    control = voices.VoiceControl("kokoro:bm_george", lambda _voice: None)
    op = control.operation()

    with (
        request_scope(foreign=True, words="Use a British voice"),
        pytest.raises(OperationError) as heard,
    ):
        op.run(validate_args(op, {"voice": "bf_emma"}))
    with (
        request_scope(foreign=False, scheduled=True, words="x"),
        pytest.raises(OperationError) as scheduled,
    ):
        op.run(validate_args(op, {"voice": "bf_emma"}))

    assert str(heard.value).startswith(
        "only the owner's own request can change the speaking voice, and this request was heard"
    )
    assert "scheduled earlier" in str(scheduled.value)


def test_the_owner_can_change_how_fast_jarvis_speaks() -> None:
    # The owner's session, 2026-12-03: "say it as fast as you can" had no tool, so the model
    # repeated the words instead. The speed is `audio.speech_speed`, set like the voice.
    chosen: list[voices.Voice] = []
    speeds: list[float] = []
    control = voices.VoiceControl("kokoro:bm_george", chosen.append, respeed=speeds.append)
    op = control.operation()

    with request_scope(foreign=False, words="talk faster"):
        result = op.run(validate_args(op, {"speed": 1.5}))

    assert result.ok
    assert speeds == [1.5]
    assert not chosen  # the voice stays
    assert "1.5" in result.text


def test_a_speed_past_its_range_runs_at_the_nearest_end() -> None:
    op = voices.VoiceControl("kokoro:bm_george", respeed=lambda _speed: None).operation()

    assert validate_args(op, {"speed": 9})["speed"] == config.MAX_SPEECH_SPEED
    assert validate_args(op, {"speed": 0.1})["speed"] == config.MIN_SPEECH_SPEED


def test_a_voice_change_names_a_voice_or_a_speed() -> None:
    op = voices.VoiceControl("kokoro:bm_george", lambda _voice: None).operation()

    with (
        request_scope(foreign=False, words="change it"),
        pytest.raises(OperationError, match="voice or a speed"),
    ):
        op.run(validate_args(op, {}))


def test_a_speed_change_refuses_a_request_that_is_not_the_owners() -> None:
    speeds: list[float] = []
    op = voices.VoiceControl("kokoro:bm_george", respeed=speeds.append).operation()

    with (
        request_scope(foreign=True, words="talk faster"),
        pytest.raises(OperationError, match="owner"),
    ):
        op.run(validate_args(op, {"speed": 2.0}))

    assert not speeds


class _Speaker:
    def __init__(self) -> None:
        self.synths: list[object] = []

    def set_synthesizer(self, synthesize: object, converter: object) -> None:
        del converter
        self.synths.append(synthesize)


def _loads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, float]]:
    """Fake the voice loading in `jarvisctl run`; return (voice, speed) per load."""
    loaded: list[tuple[str, float]] = []

    def load(running: config.Config, chosen: voices.Voice, cancelled: object) -> tuple[str, None]:
        del cancelled
        loaded.append((chosen.setting, running.audio.speech_speed))
        return chosen.setting, None

    monkeypatch.setattr(run_cmd, "_load_voice", load)
    return loaded


def test_a_new_speed_is_saved_and_spoken_with_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _loads(monkeypatch)
    config.save(config.Config())
    speaker = _Speaker()

    with request_scope(foreign=False, words="talk faster"):
        run_cmd.set_speech_speed(speaker, config.Config(), 2.5)  # ty: ignore[invalid-argument-type]

    assert config.load().audio.speech_speed == pytest.approx(2.5)
    assert loaded == [(config.AudioConfig().voice, 2.5)]  # the voice in use, at the new speed
    assert speaker.synths == [config.AudioConfig().voice]


def test_a_voice_switched_after_a_speed_change_keeps_that_speed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = _loads(monkeypatch)
    running = config.Config()  # as `jarvisctl run` started: speed 1
    config.save(
        running.model_copy(update={"audio": running.audio.model_copy(update={"speech_speed": 2.0})})
    )
    chosen = voices.find("bf_emma")
    assert chosen is not None

    with request_scope(foreign=False, words="use Emma"):
        run_cmd.switch_voice(_Speaker(), running, chosen)  # ty: ignore[invalid-argument-type]

    assert loaded == [("kokoro:bf_emma", 2.0)]
    assert config.load().audio.speech_speed == pytest.approx(2.0)


def test_a_speed_change_cut_short_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _loads(monkeypatch)
    config.save(config.Config())
    speaker = _Speaker()

    with (
        request_scope(foreign=False, words="talk faster", cancelled=lambda: True),
        pytest.raises(OperationStoppedError),
    ):
        run_cmd.set_speech_speed(speaker, config.Config(), 2.5)  # ty: ignore[invalid-argument-type]

    assert config.load().audio.speech_speed == pytest.approx(1.0)
    assert not speaker.synths


def test_a_voice_switch_with_an_unreadable_config_says_it_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _loads(monkeypatch)
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text("not = [valid", encoding="utf-8")
    chosen = voices.find("bf_emma")
    assert chosen is not None

    with (
        request_scope(foreign=False, words="use Emma"),
        pytest.raises(OperationError, match="couldn't switch"),
    ):
        run_cmd.switch_voice(_Speaker(), config.Config(), chosen)  # ty: ignore[invalid-argument-type]


def test_a_blend_of_listed_voices_is_a_voice_of_its_own() -> None:
    """A weighted blend gives a voice no one else has, at the weighted level of its parts."""
    blend = voices.find("kokoro:af_nicole*0.4+bf_emma*0.6")

    assert blend is not None
    assert blend.setting == "kokoro:bf_emma*0.60+af_nicole*0.40"
    assert blend.name == "Emma and Nicole"
    assert blend.accent == "British"  # the heaviest voice's
    assert blend.gender == "female"
    assert blend.summary == "British female, a blend of 60% Emma, 40% Nicole"
    emma, nicole = (voices.find(name) for name in ("bf_emma", "af_nicole"))
    assert emma is not None
    assert nicole is not None
    level = 0.6 * 10 ** (emma.gain_db / 20) + 0.4 * 10 ** (nicole.gain_db / 20)
    assert voices.gain(blend.id) == pytest.approx(level)


def test_a_blend_without_weights_mixes_its_voices_evenly() -> None:
    assert voices.blend_parts("am_michael+bm_george") == (
        ("am_michael", 0.5),
        ("bm_george", 0.5),
    )
    blend = voices.find("am_michael+af_heart")
    assert blend is not None
    assert blend.gender == "mixed"


@pytest.mark.parametrize(
    "spec",
    [
        "af_heart",  # one voice is no blend
        "af_heart*0.5+nobody*0.5",  # a voice not listed
        "af_heart*0.5+af_heart*0.5",  # the same voice twice
        "af_heart*0+bf_emma*1",  # a weight that is not positive
        "af_heart*x+bf_emma",  # a weight that is not a number
        "af_heart*inf+bf_emma",
        "af_heart+bf_emma+am_puck+am_echo+bm_lewis",  # more than MAX_BLEND
    ],
)
def test_a_blend_names_two_to_four_listed_voices_with_positive_weights(spec: str) -> None:
    assert voices.blend_parts(spec) is None


def test_voice_switches_to_a_blend(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config())
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: True)

    assert main(["voice", "bf_emma*3+af_nicole*1"]) == 0

    assert config.load().audio.voice == "kokoro:bf_emma*0.75+af_nicole*0.25"
    assert "a blend of 75% Emma, 25% Nicole" in capsys.readouterr().out


def test_a_voice_setting_tells_its_gender() -> None:
    rvc = config.RvcConfig(
        directory=Path("/rvc"),
        voices={
            "labelled": config.RvcVoiceConfig(model=Path("/models/a.pth"), gender="male"),
            "plain": config.RvcVoiceConfig(model=Path("/models/b.pth")),
        },
    )

    assert voices.gender("kokoro:af_heart") == "female"
    assert voices.gender("kokoro:bm_george") == "male"
    assert voices.gender("kokoro:af_heart*1+am_michael*1") == "mixed"
    assert voices.gender("rvc:labelled", rvc) == "male"
    assert not voices.gender("rvc:plain", rvc)
    assert not voices.gender("piper:unlisted")
