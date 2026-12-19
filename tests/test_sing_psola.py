# ruff: file-ignore[ambiguous-unicode-character-string] - the tests hold Kokoro's IPA phoneme symbols
"""The speaking-voice singer, against a stand-in voice whose sounds and lengths are known.

The stand-in says each letter of a word as one symbol: a vowel is a buzz at a steady pitch, a
consonant is noise. Like Kokoro, it counts the silence after its last word into the last sound.
The song it sings is then measured: its length, each note's pitch, and its rests.
"""

import math

import numpy as np
import parselmouth
import pytest
from test_sing_score import tune

from jarvis_host.kokoro import FRAME_SAMPLES, Timed
from jarvis_host.sing import psola
from jarvis_host.sing.budget import Budget, OutOfTimeError, SongStoppedError
from jarvis_host.sing.psola import RATE, PsolaSinger, octave_shift, syllables
from jarvis_host.sing.score import Kind, Score

VOICE_HZ = 120.0
LEAD_FRAMES = 4
VOWEL_FRAMES = 4
CONSONANT_FRAMES = 2
SPACE_FRAMES = 2
SILENT_TAIL_FRAMES = 12  # counted into the last sound, as Kokoro does


def _sound(symbol: str, frames: int, rng: np.random.Generator) -> np.ndarray:
    n = frames * FRAME_SAMPLES
    if symbol == " ":
        return np.zeros(n, dtype=np.float32)
    if symbol in "aeiou":
        t = np.arange(n) / RATE
        return (0.3 * (2 * ((t * VOICE_HZ) % 1.0) - 1)).astype(np.float32)
    return (0.05 * rng.standard_normal(n)).astype(np.float32)


class Voice:
    """Says text letter by letter; `merge` says two words of a phrase as one, `split` a phrase
    as two chunks."""

    def __init__(self, *, merge: bool = False, split: bool = False) -> None:
        super().__init__()
        self.merge = merge
        self.split = split  # also say a phrase as two chunks, which cannot be regrouped
        self.said: list[str] = []

    @staticmethod
    def symbols(text: str) -> tuple[str, ...]:
        return tuple(text.lower())

    def timed(self, text: str, *, speed: float = 1.0) -> list[Timed]:
        assert speed > 0
        self.said.append(text)
        if self.split and text.count(" ") > 1:  # a phrase, not a word said alone
            head, tail = text.split(" ", 1)
            return [*self._timed(head), *self._timed(tail)]
        if self.merge and text.count(" ") > 1:
            text = text.replace(" ", "", 1)
        return self._timed(text)

    @staticmethod
    def _timed(text: str) -> list[Timed]:
        rng = np.random.default_rng(len(text))
        symbols = tuple(text.lower())
        frames = [
            SPACE_FRAMES if s == " " else VOWEL_FRAMES if s in "aeiou" else CONSONANT_FRAMES
            for s in symbols
        ]
        parts = [np.zeros(LEAD_FRAMES * FRAME_SAMPLES, dtype=np.float32)]
        parts += [_sound(s, f, rng) for s, f in zip(symbols, frames, strict=True)]
        parts.append(np.zeros(SILENT_TAIL_FRAMES * FRAME_SAMPLES, dtype=np.float32))
        frames[-1] += SILENT_TAIL_FRAMES
        return [
            Timed(
                np.concatenate(parts),
                symbols,
                np.array(frames, dtype=np.int64),
                LEAD_FRAMES * FRAME_SAMPLES,
            )
        ]


# An original tune, written for these tests: syllables, a hold, a rest and a long last note.
TUNE = "pa C4 1, ta E4 1, ~ G4 1, _ 0.5, ma- D4 0.5, ka C4 2"


def _midi(hz: float) -> float:
    return 69 + 12 * math.log2(hz / 440.0)


def _sung(audio: np.ndarray, score: Score) -> list[tuple[float | None, float]]:
    """Return each sung note's median pitch (MIDI) and the share of it heard voiced.

    Each is read after its own first consonants and before its last 80 ms, where the next
    syllable's first consonants (noise) are sung ahead of that syllable's beat. Praat makes the
    noise afresh each time (its overlap-add is not repeatable), so voicing near a consonant
    varies a little between runs.
    """
    track = parselmouth.Sound(audio.astype(np.float64), sampling_frequency=RATE).to_pitch(
        time_step=0.01, pitch_floor=60, pitch_ceiling=800
    )
    hz, times = track.selected_array["frequency"], track.xs()
    out: list[tuple[float | None, float]] = []
    at = 0.0
    for note in score.notes:
        start, end = at + 0.4 * note.seconds, at + note.seconds - 0.08
        at += note.seconds
        if note.kind is Kind.REST:
            continue
        inside = hz[(times >= start) & (times <= end)]
        voiced = inside[inside > 0]
        share = voiced.size / max(1, inside.size)
        out.append((_midi(float(np.median(voiced))) if voiced.size else None, share))
    return out


def _render(voice: Voice, score: Score) -> np.ndarray:
    pcm, rate = PsolaSinger(voice).render(score)
    assert rate == RATE
    assert pcm.dtype == np.int16
    return pcm.astype(np.float32) / 32767


def test_each_note_is_sung_on_its_pitch_for_its_length() -> None:
    score = tune(TUNE, 120)
    audio = _render(Voice(), score)

    assert audio.size == round(score.seconds * RATE)
    shift = octave_shift(score, _midi(VOICE_HZ))
    sung = [n for n in score.notes if n.kind is not Kind.REST]
    for note, (heard, voiced) in zip(sung, _sung(audio, score), strict=True):
        assert heard is not None, note
        assert abs(heard - (note.midi + shift)) < 0.5, (note, heard)
        assert voiced > 0.9, (note, voiced)


def test_the_last_note_is_held_in_voice_not_in_the_silence_after_the_words() -> None:
    score = tune("la C4 1, lo C4 4", 120)
    audio = _render(Voice(), score)

    _, voiced = _sung(audio, score)[-1]
    assert voiced > 0.9


def test_a_rest_is_silent_and_the_words_are_said_with_one_more_after_them() -> None:
    voice = Voice()
    score = tune(TUNE, 120)
    audio = _render(voice, score)

    rest = audio[round(1.5 * RATE) : round(1.75 * RATE)]  # beats 3 to 3.5 at 120 a minute
    assert not np.any(rest)
    assert voice.said == [f"pa ta {psola.TRAILER}", f"maka {psola.TRAILER}"]


def test_words_the_speech_runs_together_are_split_from_the_phrase_not_said_again() -> None:
    # espeak says "in the" as one word: the phrase is split back into its words where each
    # one's own symbols fit, rather than every word said alone (choppy, and slower).
    voice = Voice(merge=True)
    score = tune("pa C4 1, ta E4 1, ka G4 1", 120)
    audio = _render(voice, score)

    assert audio.size == round(score.seconds * RATE)
    assert voice.said == [f"pa ta ka {psola.TRAILER}"]
    assert all(heard is not None for heard, _ in _sung(audio, score))


def test_a_phrase_that_cannot_be_regrouped_is_said_one_by_one() -> None:
    voice = Voice(split=True)
    score = tune("pa C4 1, ta E4 1", 120)
    audio = _render(voice, score)

    assert audio.size == round(score.seconds * RATE)
    assert voice.said[1:] == [f"pa {psola.TRAILER}", f"ta {psola.TRAILER}"]
    assert all(heard is not None for heard, _ in _sung(audio, score))


def test_the_song_is_moved_by_whole_octaves_towards_the_voice() -> None:
    score = tune("la C5 1, la E5 1, la G5 1")

    assert octave_shift(score, 55.0) == -12  # 13 semitones above where this voice sings
    assert octave_shift(score, 47.0) == -24
    assert octave_shift(score, 66.0) == 0
    assert octave_shift(score, None) == 0
    wide = tune("la C2 1, la C5 1, la C6 1")  # three octaves: there is no room to move it down
    assert octave_shift(wide, 40.0) == 0


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (2, [(0, 1, 3, 3), (3, 4, 5, 5)]),  # hap-py: the p opens the second syllable
        (1, [(0, 1, 3, 5)]),  # one note: the stressed vowel is the one held
        (3, [(0, 1, 3, 3), (3, 4, 5, 5)]),  # more notes than vowels: no more syllables
    ],
)
def test_a_word_is_split_into_syllables_at_its_vowels(
    count: int, expected: list[tuple[int, int, int, int]]
) -> None:
    assert syllables(("h", "ˈ", "æ", "p", "ɪ"), count) == expected


def test_a_word_without_a_vowel_is_one_syllable_held_whole() -> None:
    assert syllables(("ʃ", "ʃ"), 2) == [(0, 0, 2, 2)]


def test_a_song_stopped_while_it_is_made_stops_before_its_next_phrase() -> None:
    voice = Voice()

    with pytest.raises(SongStoppedError):
        PsolaSinger(voice).render(tune(TUNE, 120), Budget(stopped=lambda: bool(voice.said)))

    assert voice.said == [f"pa ta {psola.TRAILER}"]  # the second phrase was never said


def test_a_song_stopped_before_it_starts_says_nothing() -> None:
    voice = Voice()

    with pytest.raises(SongStoppedError):
        PsolaSinger(voice).render(tune(TUNE, 120), Budget(stopped=lambda: True))

    assert not voice.said


def test_a_song_whose_request_runs_out_of_time_stops_too() -> None:
    voice = Voice()
    left = iter([5.0, 0.0])

    with pytest.raises(OutOfTimeError):
        PsolaSinger(voice).render(tune(TUNE, 120), Budget(time_left=lambda: next(left, 0.0)))

    assert len(voice.said) == 1


def _loudness(audio: np.ndarray, start_s: float, end_s: float) -> float:
    part = audio[round(start_s * RATE) : round(end_s * RATE)]
    return float(np.sqrt(np.mean(part.astype(np.float64) ** 2)))


def test_a_vowel_starts_on_its_beat_and_its_consonant_comes_before_it() -> None:
    # At 120 a minute "ta" has its beat at 0.5 s and "ka" at 1.0 s. The stand-in's consonant is
    # 50 ms of quiet noise and its vowel a loud buzz: the buzz starts on the beat.
    score = tune("pa C4 1, ta E4 1, ka G4 2", 120)
    audio = _render(Voice(), score)

    for beat in (0.5, 1.0):
        vowel = _loudness(audio, beat + 0.15, beat + 0.35)
        assert _loudness(audio, beat + 0.005, beat + 0.045) > 0.5 * vowel, beat
        assert _loudness(audio, beat - 0.04, beat - 0.01) < 0.5 * vowel, beat


def test_the_first_consonant_of_a_phrase_starts_with_the_phrase() -> None:
    score = tune("pa C4 1, ta E4 1", 120)
    audio = _render(Voice(), score)

    vowel = _loudness(audio, 0.2, 0.4)
    assert _loudness(audio, 0.01, 0.04) < 0.5 * vowel
    assert audio.size == round(score.seconds * RATE)


def test_the_voice_is_on_a_notes_pitch_by_its_beat_gliding_before_it() -> None:
    score = tune("la C4 2, la E4 2", 120)
    first, second = score.notes

    points = psola.pitch_points(score.notes)

    on_first = [t for t, hz in points if abs(_midi(hz) - first.midi) < 0.3 and t < 1.0]
    on_second = [t for t, hz in points if abs(_midi(hz) - second.midi) < 0.3 and t >= 1.0 - 1e-6]
    assert max(on_first) <= 1.0 - psola.GLIDE_S + 1e-6
    assert min(on_second) == pytest.approx(1.0, abs=1e-6)
    assert min(t for t, _ in points) == pytest.approx(0.0, abs=1e-6)
