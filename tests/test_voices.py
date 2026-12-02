"""The voice catalogue: the English Kokoro voices Jarvis can speak with, and `jarvis voice`."""

import json

import pytest

from jarvis import config, voices
from jarvis.cli import main
from jarvis.cli import settings as cli_settings
from jarvis.operations import ArgumentError, OperationError, request_scope, validate_args
from jarvis.policy import Verdict, decide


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


@pytest.mark.parametrize("origin", ["memory", "page"])
def test_after_outside_text_the_owner_can_still_change_the_voice_once_they_say_yes(
    origin: str,
) -> None:
    # Voice memory keeps a web search for 15 minutes; refusing then would turn down every
    # voice request after it, as set_persona did. The policy asks the owner first instead.
    chosen: list[voices.Voice] = []
    control = voices.VoiceControl("kokoro:bm_george", chosen.append)
    op = control.operation()

    decision = decide(op, op.name, {}, untrusted_in_context=True)
    with request_scope(foreign=False, words="Use a British voice") as request:
        request.saw(origin)
        args = validate_args(op, {"voice": "bf_emma"})
        assert op.prepare is not None
        result = op.run(op.prepare(args))

    assert decision.verdict is Verdict.CONFIRM
    assert result.ok
    assert [voice.id for voice in chosen] == ["bf_emma"]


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


def test_voice_switches_and_restarts_the_voice_service(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config())
    restarts: list[bool] = []
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: restarts.append(True) or True)

    assert main(["voice", "af_heart"]) == 0

    assert config.load().audio.voice == "kokoro:af_heart"
    assert capsys.readouterr().out.startswith("voice: af_heart (American female, ")
    assert restarts == [True]


def test_voice_refuses_a_name_it_does_not_list(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config())
    monkeypatch.setattr(cli_settings, "restart_if_running", pytest.fail)

    assert main(["voice", "nobody"]) == 2

    assert "`jarvis voice` lists them" in capsys.readouterr().err
    assert config.load().audio.voice == "kokoro:af_heart"


def test_voice_answers_an_agent_with_the_catalogue(capsys: pytest.CaptureFixture[str]) -> None:
    config.save(config.Config())

    assert main(["voice", "--agent"]) == 0

    answer = json.loads(capsys.readouterr().out)
    assert answer["voice"] == "kokoro:af_heart"
    assert len(answer["voices"]) == 28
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
    assert voices.find("af_heart").name == "Heart"  # pyright: ignore[reportOptionalMemberAccess]
    assert voices.find("heart") == voices.find("af_heart")
    assert voices.find("Emma") == voices.find("kokoro:bf_emma")
    for voice in voices.VOICES:
        assert not any(word in voice.about for word in ("graded", "novelty", "Jarvis"))
        assert "women" not in voice.about
        assert "man's" not in voice.about


def test_the_voice_is_known_by_its_name_in_the_list_the_question_and_the_result() -> None:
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
