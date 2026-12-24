"""Live dictation: words while they are said, and when a request is over."""

import contextlib
import hashlib
import threading
from dataclasses import replace
from typing import TYPE_CHECKING, override
from unittest.mock import Mock

import numpy as np
import pytest
from speech_paths import PATHS, Models, SpeechMaker, making

from jarvis.config import Config
from jarvis_host import models
from jarvis_host.audio.base import FRAME, RATE
from jarvis_host.speechproc.dictation import STEP_S, WINDOW_S, Dictation, LiveListening
from jarvis_host.speechproc.engine import SpeechEngine
from jarvis_host.voice.parts import VadModel
from jarvis_host.webchat.speech import (
    MAX_DICTATIONS,
    Speech,
    SpeechBusyError,
    SpeechError,
    speech_folder,
)
from jarvis_host.webchat.wake_listen import VAD_SETTINGS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from numpy.typing import NDArray


LOUD = np.full(FRAME, 9_000, np.int16)
QUIET = np.zeros(FRAME, np.int16)


class _Vad(VadModel):
    """Speech is any frame with sound in it."""

    @override
    def speech_probability(self, frame: NDArray[np.int16]) -> float:
        return float(np.abs(frame).max() > 100)

    @override
    def reset(self) -> None:
        """Nothing is remembered."""


class _Ears:
    """Counts seconds of sound instead of hearing words."""

    def __init__(self) -> None:
        self.live_calls: list[float] = []
        self.live_sound: list[NDArray[np.int16]] = []
        self.whole_calls: list[float] = []
        self.down = False

    def live(self, samples: NDArray[np.int16]) -> str | None:
        if self.down:
            return None
        self.live_calls.append(len(samples) / RATE)
        self.live_sound.append(samples)
        return f"live{len(self.live_calls)}"

    def hear_all(self, samples: NDArray[np.int16]) -> str:
        self.whole_calls.append(len(samples) / RATE)
        return f"whole{len(self.whole_calls)}"


def _dictation(
    clean: Callable[[NDArray[np.int16]], NDArray[np.int16]] | None = None,
) -> tuple[Dictation, _Ears]:
    ears = _Ears()
    return Dictation(ears, _Vad(), 0.5, clean), ears


def _say(dictation: Dictation, seconds: float, frame: NDArray[np.int16] = LOUD) -> None:
    for _ in range(round(seconds * RATE / FRAME)):
        dictation.add(frame.astype("<i2").tobytes())


def test_silence_is_never_transcribed() -> None:
    dictation, ears = _dictation()
    _say(dictation, 30, QUIET)
    assert not dictation.due
    assert not dictation.finish()
    assert ears.live_calls == ears.whole_calls == []


def test_a_pass_is_due_after_enough_new_speech() -> None:
    dictation, _ = _dictation()
    _say(dictation, STEP_S / 2)
    assert not dictation.due
    _say(dictation, STEP_S)
    assert dictation.due
    assert dictation.listen() == "live1"
    _say(dictation, 0.16, QUIET)
    assert not dictation.due
    _say(dictation, 0.16, QUIET)
    assert dictation.due  # the phrase is over: one pass with its soft ending
    dictation.listen()
    _say(dictation, STEP_S * 2, QUIET)
    assert not dictation.due


def test_the_silence_before_the_first_word_is_left_out() -> None:
    dictation, ears = _dictation()
    _say(dictation, 8, QUIET)
    _say(dictation, 2)
    dictation.listen()
    assert ears.live_calls[0] == pytest.approx(2.5, abs=0.2)


def test_words_heard_to_the_end_are_not_transcribed_again() -> None:
    dictation, ears = _dictation()
    _say(dictation, 2)
    _say(dictation, 0.4, QUIET)
    dictation.listen()
    assert dictation.finish() == "live1"
    assert ears.whole_calls == []


def test_words_said_after_the_last_pass_are_heard_at_the_end() -> None:
    dictation, ears = _dictation()
    _say(dictation, 2)
    dictation.listen()  # ends on the last word itself: its soft ending may be missing
    assert dictation.finish() == "whole1"
    assert ears.whole_calls == [pytest.approx(2, abs=0.1)]


def _quieter(samples: NDArray[np.int16]) -> NDArray[np.int16]:
    """Stand in for the noise removal."""
    return samples // 2


def _loudest(ears: _Ears) -> list[int]:
    return [int(samples.max()) for samples in ears.live_sound]


def test_a_dictation_is_heard_once_more_at_the_end_when_noise_is_turned_down() -> None:
    dictation, ears = _dictation(_quieter)
    _say(dictation, 2)
    _say(dictation, 0.4, QUIET)
    assert dictation.listen() == "live1"
    assert _loudest(ears) == [9_000]  # words that are only shown come as soon as they can
    assert dictation.finish() == "whole1"


def test_a_request_is_cleaned_at_its_pause_and_not_heard_again() -> None:
    dictation, ears = _dictation(_quieter)
    dictation.clean_pauses = True
    _say(dictation, 1)
    dictation.listen()
    _say(dictation, 0.4, QUIET)
    dictation.listen()
    assert _loudest(ears) == [9_000, 4_500]
    _say(dictation, 0.6, QUIET)
    assert dictation.finish() == "live2"
    assert ears.whole_calls == []


def test_a_request_that_goes_on_after_its_pause_is_heard_to_its_end() -> None:
    dictation, ears = _dictation(_quieter)
    dictation.clean_pauses = True
    _say(dictation, 1)
    _say(dictation, 0.4, QUIET)
    dictation.listen()
    _say(dictation, 1)
    assert dictation.finish() == "whole1"
    assert ears.whole_calls == [pytest.approx(2.4, abs=0.1)]


def test_words_settled_in_a_long_dictation_are_cleaned() -> None:
    dictation, ears = _dictation(_quieter)
    _say(dictation, WINDOW_S + 1)
    dictation.listen()
    assert _loudest(ears) == [4_500, 9_000]


def test_noise_is_turned_down_only_when_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis_host.speechproc.engine.for_hearing", lambda _folder: _quieter)
    cfg = Config(data_dir=tmp_path)
    off = cfg.model_copy(update={"audio": cfg.audio.model_copy(update={"clean_speech": False})})
    for settings, expected in ((cfg, _quieter), (off, None)):
        with (
            Models(live_words=lambda _s: "", vad=_Vad)
            .engine(settings)
            .dictation(request=False) as listening
        ):
            assert listening.dictation.clean is expected


def test_a_long_dictation_is_cut_at_a_pause_and_never_heard_twice() -> None:
    dictation, ears = _dictation()
    _say(dictation, 14)
    _say(dictation, 0.4, QUIET)
    _say(dictation, WINDOW_S - 14)
    assert dictation.listen() == "live1 live2"
    assert ears.live_calls[0] == pytest.approx(14.2, abs=0.25)  # the pause
    assert ears.live_calls[1] == pytest.approx(6.2, abs=0.25)
    _say(dictation, 2)
    assert dictation.listen() == "live1 live3"
    assert dictation.finish() == "live1 whole1"


def test_pieces_the_server_could_not_hear_are_heard_at_the_end() -> None:
    dictation, ears = _dictation()
    ears.down = True
    _say(dictation, 25)
    assert dictation.listen() is None
    assert dictation.finish() == "whole1 whole2"
    assert sum(ears.whole_calls) == pytest.approx(25, abs=0.2)


def test_a_piece_missed_once_is_heard_by_the_next_pass() -> None:
    dictation, ears = _dictation()
    ears.down = True
    _say(dictation, 25)
    dictation.listen()
    ears.down = False
    _say(dictation, 1)
    words = dictation.listen()
    assert words is not None
    assert len(words.split()) == 2


def test_half_a_sample_at_the_end_of_a_message_is_kept_for_the_next() -> None:
    dictation, _ = _dictation()
    sound = LOUD.astype("<i2").tobytes()
    dictation.add(sound[:101])
    dictation.add(sound[101:])
    assert (dictation.samples() == LOUD).all()


# --- with the speech models ---------------------------------------------------------------------


@pytest.fixture(params=PATHS)
def speech_maker(request: pytest.FixtureRequest) -> Iterator[SpeechMaker]:
    with making(request.param) as maker:
        yield maker


@pytest.fixture
def ears() -> Models:
    """What hears here; a test may change it."""
    return Models(lambda _s: "play some jazz", lambda _s: "play jazz", _Vad)


@pytest.fixture
def speech(speech_maker: SpeechMaker, ears: Models) -> Speech:
    return speech_maker(Config(), ears)


def test_only_so_many_people_dictate_at_once(tmp_path: Path, speech: Speech) -> None:
    with contextlib.ExitStack() as others:
        for number in range(MAX_DICTATIONS):
            others.enter_context(speech.dictation(tmp_path / str(number), request=False))
        with (
            pytest.raises(SpeechBusyError),
            speech.dictation(tmp_path / "one more", request=False),
        ):
            pass
    with speech.dictation(tmp_path / "one more", request=False):
        pass


def test_no_live_words_while_a_whole_recording_is_heard() -> None:
    hearing, heard = threading.Event(), threading.Event()

    def slowly(_samples: NDArray[np.int16]) -> str:
        hearing.set()
        assert heard.wait(5)
        return "a whole recording"

    engine = Models(slowly, lambda _s: "play jazz").engine(Config())
    whole = threading.Thread(target=engine.hear_all, args=(LOUD,))
    whole.start()
    assert hearing.wait(5)
    assert engine.live(LOUD) is None
    heard.set()
    whole.join()
    assert engine.live(LOUD) == "play jazz"


def test_without_a_speech_server_there_are_no_live_words() -> None:
    assert SpeechEngine(Config()).live(LOUD) is None


def test_words_in_another_language_are_left_to_the_whole_recording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    says = ["Продолжение следует", "play jazz"]
    monkeypatch.setattr(
        "jarvis_host.cli.run.on_server", lambda _audio, **_how: lambda _s, _hint: says.pop(0)
    )
    engine = SpeechEngine(Config())
    assert engine.live(LOUD) is None
    assert engine.live(LOUD) == "play jazz"


def test_a_missing_speech_detection_model_is_said(
    tmp_path: Path, speech_maker: SpeechMaker
) -> None:
    speech = speech_maker(Config(data_dir=tmp_path))
    with pytest.raises(SpeechError), speech.dictation(tmp_path / "local", request=False):
        pass
    assert not speech_folder(tmp_path / "local").exists()


# --- hands-free: a request after the wake word --------------------------------------------------


def test_a_request_has_the_voice_services_length_limit() -> None:
    dictation, _ = _dictation()
    audio = Config().audio
    _say(dictation, audio.max_utterance_s - 1)
    assert not dictation.ended(audio)
    _say(dictation, 1.1)
    assert dictation.ended(audio)


def test_a_short_pause_does_not_end_a_request() -> None:
    dictation, _ = _dictation()
    audio = Config().audio
    _say(dictation, 2)
    _say(dictation, audio.end_silence_s / 2, QUIET)
    assert not dictation.ended(audio)
    _say(dictation, audio.end_silence_s / 2 + 0.1, QUIET)
    assert dictation.ended(audio)


@pytest.mark.parametrize(
    ("said_s", "live"), [(2 * FRAME / RATE, "play jazz"), (1, "Thank you for watching.")]
)
def test_the_end_of_the_wake_word_or_noise_alone_is_no_request(said_s: float, live: str) -> None:
    audio = Config().audio
    engine = Models(lambda _s: live, lambda _s: live).engine(Config())
    dictation = Dictation(engine, _Vad(), 0.5, None)
    request = LiveListening(dictation, audio, request=True)
    _say(dictation, said_s)
    assert not request.hear().ended
    _say(dictation, audio.no_speech_timeout_s, QUIET)
    assert request.hear().ended
    assert not request.finish()


# --- the wake word and the speech detection model ----------------------------------------------


def test_vad_is_pinned_and_wake_weights_are_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, speech_maker: SpeechMaker
) -> None:
    speech = speech_maker(Config(data_dir=tmp_path))
    pinned = next(m for m in models.KNOWN_MODELS if m.role == "vad")
    digest = hashlib.sha256(b"public").hexdigest()
    monkeypatch.setattr(models, "KNOWN_MODELS", [replace(pinned, file="vad.onnx", sha256=digest)])
    vad_file = tmp_path / "vad.onnx"
    vad_file.write_bytes(b"wrong model")
    assert speech.vad_model_bytes() is None
    vad_file.write_bytes(b"public")
    assert speech.vad_model_bytes() == (b"public", digest)
    vad_file.unlink()
    assert speech.vad_model_bytes() == (b"public", digest)
    with pytest.raises(SpeechError) as missing, speech.wake_session(tmp_path):
        pytest.fail("there is no wake word model")
    assert "no wake word" in str(missing.value.__cause__)
    folder = tmp_path / "wake"
    folder.mkdir()
    word = speech.cfg.audio.wake_words[0]
    private = folder / f"{word}.onnx"
    private.write_bytes(b"private")
    assert speech.wake_info() == {
        "available": True,
        "phrases": [word.replace("_", " ")],
        "vad": dict(VAD_SETTINGS),
    }
    detector = Mock()
    monkeypatch.setattr("jarvis_host.speechproc.engine.WakeWord", detector)
    with speech.wake_session(tmp_path) as active:
        detector.return_value.heard.side_effect = [False, True]
        detector.return_value.take_detection.return_value = None
        assert active.heard(LOUD.tobytes() * 3) == 1
        detector.return_value.note_detections.assert_called_once()
        with pytest.raises(SpeechBusyError), speech.wake_session(tmp_path):
            pytest.fail("duplicate wake session")
    detector.side_effect = ValueError("invalid model")
    with pytest.raises(SpeechError), speech.wake_session(tmp_path):
        pytest.fail("the wake word model is no model")


@pytest.mark.parametrize(
    ("engine", "extension", "factory"),
    [("pockettts", "npz", "PocketTTS"), ("bluetts", "json", "BlueTTS")],
)
def test_custom_voice_previews_use_cached_audio(  # ruff: ignore[too-many-positional-parameters] - three of them are the case
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    speech_maker: SpeechMaker,
    engine: str,
    extension: str,
    factory: str,
) -> None:
    path = tmp_path / f"sample.{extension}"
    path.touch()
    audio = {engine: {"voices": {"sample": {"file": path}}}}
    speech = speech_maker(Config.model_validate({"data_dir": tmp_path, "audio": audio}))
    synth = Mock()
    synth.return_value.pieces.return_value = [LOUD]
    monkeypatch.setattr(f"jarvis_host.{engine}.{factory}", synth)
    setting = f"{engine}:sample"
    with pytest.raises(SpeechError, match="previewed"):
        speech.preview_voice("kokoro:af_heart")
    wav = speech.preview_voice(setting)
    assert wav.startswith(b"RIFF")
    assert speech.preview_voice(setting) == wav
    synth.assert_called_once()
    assert synth.call_args.args[1] == path
    synth.return_value.pieces.assert_called_once()
    synth.return_value.pieces.return_value = [QUIET[:0]]
    with pytest.raises(SpeechError, match="preview failed"):
        speech_maker(speech.cfg).preview_voice(setting)
