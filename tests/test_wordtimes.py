"""Speech with the time of every word (`jarvis_host.wordtimes`, `jarvisctl say`)."""

import json
import wave
from typing import TYPE_CHECKING, ClassVar

import numpy as np
import pytest

from jarvis import config
from jarvis_host import wordtimes
from jarvis_host.cli import main

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis_host.kokoro import Timed

FRAME_SAMPLES = 600  # Kokoro's own step, as `jarvis_host.kokoro` has it
SAMPLE_RATE = 24000
LEAD = 2 * FRAME_SAMPLES


class _Speech:
    """Speaks each word as its letters, one frame each, and runs `together` into one group.

    A word in `said_as` is said as other sounds (a number as its words).
    """

    def __init__(
        self, together: frozenset[str] = frozenset(), said_as: dict[str, str] | None = None
    ) -> None:
        super().__init__()
        self.together = together
        self.said_as = said_as or {}

    def symbols(self, text: str) -> tuple[str, ...]:
        out: list[str] = []
        for word in text.split():
            if out and word not in self.together:
                out.append(" ")
            out.extend(ch for ch in self.said_as.get(word, word).lower() if ch.isalpha())
        return tuple(out)

    def timed(self, text: str, *, speed: float = 1.0) -> list[Timed]:
        from jarvis_host.kokoro import Timed

        symbols = self.symbols(text)
        frames = np.ones(len(symbols), dtype=np.int64)
        audio = np.full(LEAD + len(symbols) * FRAME_SAMPLES, 0.1 * speed, dtype=np.float32)
        return [Timed(audio, symbols, frames, LEAD)] if symbols else []


def _at(frame: float) -> float:
    return (LEAD + frame * FRAME_SAMPLES) / SAMPLE_RATE


def test_each_word_spans_the_sounds_it_is_said_with() -> None:
    spoken = wordtimes.speak(_Speech(), "go on now")

    # g o _ o n _ n o w: a space lasts a frame too
    assert [(w.text, w.start_s, w.end_s) for w in spoken.words] == [
        ("go", _at(0), _at(2)),
        ("on", _at(3), _at(5)),
        ("now", _at(6), _at(9)),
    ]


def test_words_said_together_are_split_back_by_their_own_sounds() -> None:
    """espeak runs short words into one group ("in the"); each still gets its own time."""
    spoken = wordtimes.speak(_Speech(together=frozenset({"the"})), "in the end")

    assert [(w.text, w.start_s, w.end_s) for w in spoken.words] == [
        ("in", _at(0), _at(2)),
        ("the", _at(2), _at(5)),
        ("end", _at(6), _at(9)),
    ]


def test_a_word_said_as_several_takes_all_of_their_time() -> None:
    spoken = wordtimes.speak(_Speech(said_as={"42": "forty two"}), "paid 42 now")

    paid, number, now = spoken.words
    assert number.start_s == _at(5)
    assert number.end_s == _at(13)
    assert now.start_s > number.end_s > paid.end_s


def test_a_word_with_no_sound_takes_no_time_after_the_word_before() -> None:
    spoken = wordtimes.speak(_Speech(), "yes — no")

    _yes, dash, no = spoken.words
    assert dash.start_s == dash.end_s == spoken.words[0].end_s
    assert no.start_s > dash.end_s


def test_sentences_are_spoken_apart_with_their_own_times() -> None:
    spoken = wordtimes.speak(_Speech(), "Go on. Now stop.")

    first, second = spoken.sentences
    assert first.text == "Go on."
    assert second.start_s == pytest.approx(first.end_s + wordtimes.SENTENCE_GAP_S)
    assert spoken.words[2].start_s > second.start_s
    assert spoken.duration_s == pytest.approx(second.end_s)


def test_the_alignment_changes_the_fewest_sounds() -> None:
    assert wordtimes.align("abcd", "abd") == [0, 1, 3]
    assert wordtimes.align("abc", "axc") == [0, 1, 2]
    assert wordtimes.align("", "ab") == [None, None]


class _Kokoro(_Speech):
    """`jarvis_host.kokoro.Kokoro` as `jarvisctl say` loads it."""

    made: ClassVar[list[str]] = []  # the voices loaded, read by the test

    def __init__(self, _model: object, _pack: object, voice: str, **_options: object) -> None:
        super().__init__()
        _Kokoro.made.append(voice)


@pytest.fixture
def kokoro(monkeypatch: pytest.MonkeyPatch) -> type[_Kokoro]:
    from jarvis_host import kokoro as kokoro_module

    _Kokoro.made = []
    monkeypatch.setattr(kokoro_module, "Kokoro", _Kokoro)
    return _Kokoro


def test_say_writes_the_speech_and_the_time_of_every_word(
    tmp_path: Path, kokoro: type[_Kokoro], capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config())
    wav, times = tmp_path / "out.wav", tmp_path / "out.json"

    code = main(["say", "Go on now.", "--wav", str(wav), "--timings", str(times), "--speed", "1.5"])

    assert code == 0
    assert kokoro.made == ["af_heart"]
    with wave.open(str(wav)) as audio:
        assert (audio.getnchannels(), audio.getframerate()) == (1, SAMPLE_RATE)
    written = json.loads(times.read_text())
    assert written["version"] == 1
    assert written["voice"] == "kokoro:af_heart"
    assert written["speed"] == pytest.approx(1.5)
    assert [w["text"] for w in written["words"]] == ["Go", "on", "now."]
    assert "said 3 words" in capsys.readouterr().out


def test_say_speaks_with_a_blend(tmp_path: Path, kokoro: type[_Kokoro]) -> None:
    config.save(config.Config())

    code = main(["say", "Hi.", "--wav", str(tmp_path / "a.wav"), "--voice", "bf_emma+af_nicole"])

    assert code == 0
    assert kokoro.made == ["bf_emma*0.50+af_nicole*0.50"]


def test_say_keeps_a_file_that_exists_unless_forced(
    tmp_path: Path, kokoro: type[_Kokoro], capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config())
    wav = tmp_path / "out.wav"
    wav.write_bytes(b"mine")

    assert main(["say", "Hi.", "--wav", str(wav)]) == 2
    assert wav.read_bytes() == b"mine"
    assert "--force" in capsys.readouterr().err
    assert main(["say", "Hi.", "--wav", str(wav), "--force"]) == 0
    assert wav.read_bytes() != b"mine"
    assert kokoro.made == ["af_heart"]


@pytest.mark.parametrize("voice", ["rvc:nobody", "en_GB-alan-medium", "nobody"])
def test_say_refuses_a_voice_that_is_not_kokoro(
    tmp_path: Path, kokoro: type[_Kokoro], voice: str
) -> None:
    config.save(config.Config())

    assert main(["say", "Hi.", "--wav", str(tmp_path / "a.wav"), "--voice", voice]) == 2
    assert kokoro.made == []


def test_say_reads_its_text_from_a_file(tmp_path: Path, kokoro: type[_Kokoro]) -> None:
    config.save(config.Config())
    text = tmp_path / "script.txt"
    text.write_text("One. Two.", encoding="utf-8")
    times = tmp_path / "t.json"

    code = main(
        ["say", "--text-file", str(text), "--wav", str(tmp_path / "a.wav"), "--timings", str(times)]
    )

    assert code == 0
    assert len(json.loads(times.read_text())["sentences"]) == 2
    assert kokoro.made == ["af_heart"]


def test_say_answers_an_agent_with_where_it_wrote(
    tmp_path: Path, kokoro: type[_Kokoro], capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config())
    wav = tmp_path / "a.wav"

    assert main(["say", "Go on.", "--wav", str(wav), "--agent"]) == 0

    answer = json.loads(capsys.readouterr().out)
    assert answer["command"] == "say"
    assert answer["wav"] == str(wav)
    assert answer["timings"] is None
    assert answer["words"] == 2
    assert kokoro.made == ["af_heart"]
