# ruff: file-ignore[ambiguous-unicode-character-string] - the vowels are Kokoro's IPA symbols
"""Singing with the speaking voice: Kokoro says the words, Praat sets each note's pitch and length.

Kokoro gives how long each phoneme symbol of its speech lasts. Each word is split into its
syllables at its vowels, each syllable is matched to its notes, and Praat's overlap-add
(PSOLA, through `praat-parselmouth`) stretches the vowel to the note's length and moves the voice
to the note's pitch. Consonants keep their own length, so the words stay clear; each note starts
on its beat. The whole song is moved by whole octaves to sit near the voice's own pitch.
It runs on the CPU in a fraction of the song's length, and holds nothing while idle. Between each
phrase's speech and each phrase's singing it checks its `Budget`, so a song that was stopped, or
whose request ran out of time, stops there.
"""

import itertools
import logging
import math
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, cast

import numpy as np

from jarvis_host.pcm import to_int16
from jarvis_host.sing.budget import Budget
from jarvis_host.sing.score import HIGHEST, LOWEST, Kind, Note, Score, hertz

if TYPE_CHECKING:
    from collections.abc import Sequence

    from numpy.typing import NDArray

    from jarvis_host.kokoro import Timed

log = logging.getLogger(__name__)

RATE = 24000
FRAME_SAMPLES = 600  # Kokoro's duration step
SOURCE_SPEED = 0.9  # the words are spoken a little slowly, so a vowel needs less stretching
VOWELS = frozenset("aeiouyæɐɑɒɔəɚɛɜɝɪʊʌɨʉøœɤɯᵊᵻAIOQWYː")
STRESS = frozenset("ˈˌ")
MIN_VOWEL_SHARE = 0.5  # a vowel shrunk below half its length: the whole syllable is shrunk instead
GLIDE_S = 0.04  # how long the voice takes to move from one note's pitch to the next
MAX_LEAD_SHARE = 0.5  # of a note's length: the most the next syllable's first consonants take of it
VIBRATO_AFTER_S = 0.3  # a note held longer than this gets a vibrato, after this long
VIBRATO_RAMP_S = 0.2
VIBRATO_HZ = 5.5
VIBRATO_SEMITONES = 0.25
PITCH_STEP_S = 0.01
FADE_S = 0.005
PEAK = 0.95
SINGING_ABOVE_SPEECH = 8  # semitones: a voice sings a little above where it speaks
MIN_PITCH_HZ, MAX_PITCH_HZ = 60.0, 700.0
MIN_ANALYSIS_SAMPLES = 2400  # 0.1 s: Praat reads a pitch only from three of its lowest periods
EPS_S = 1e-4
PSOLA_ROOM = 3  # Praat's overlap-add output is at most this many times its input
TRAILER = "and"  # said after the words and dropped (`_said`)
TAIL_SAMPLES = 1200  # 50 ms
EARLY_SAMPLES = 480  # Kokoro's sounds come about 20 ms before its durations say (measured)
STEP = 240  # 10 ms, the step the source's loudness and pitch are read in
LOUD_SHARE = 0.1  # of the phrase's loudest step: quieter is no longer the voice
MODAL_LOW, MODAL_HIGH = 0.7, 1.6  # of the phrase's median pitch: the voice's own range


class Speech(Protocol):
    """Speech with the length of each phoneme symbol (`Kokoro.timed`)."""

    def timed(self, text: str, *, speed: float = 1.0) -> list[Timed]:
        """Return the chunks of `text` spoken, with their symbols and lengths."""
        ...

    def symbols(self, text: str) -> tuple[str, ...]:
        """Return the phoneme symbols `text` is said with, making no sound."""
        ...


@dataclass(frozen=True, slots=True)
class _Word:
    """The sound of one word: its samples, its symbols and where each symbol starts."""

    audio: NDArray[np.float32]
    symbols: tuple[str, ...]
    starts: tuple[int, ...]  # sample where each symbol starts, then where the word ends


@dataclass(frozen=True, slots=True)
class _Region:
    """A stretch of the source that plays `factor` times as long in the song."""

    src0: float
    src1: float
    factor: float
    out0: float

    @property
    def out1(self) -> float:
        return self.out0 + (self.src1 - self.src0) * self.factor


def _is_vowel(symbol: str) -> bool:
    return symbol in VOWELS


def _nuclei(symbols: Sequence[str]) -> list[tuple[int, int]]:
    """Return each run of vowel symbols, with the stress mark before it, as (first, past last).

    Kokoro's stress mark lasts a while of its own, and what it sounds is the vowel after it.
    """
    runs: list[tuple[int, int]] = []
    i = 0
    while i < len(symbols):
        j = i
        while j < len(symbols) and symbols[j] in STRESS:
            j += 1
        if j < len(symbols) and _is_vowel(symbols[j]) and symbols[j] != "ː":
            while j < len(symbols) and _is_vowel(symbols[j]):
                j += 1
            runs.append((i, j))
            i = j
        else:
            i = j + 1 if j == i else j
    return runs


def _onset(symbols: Sequence[str], after: int, vowel: int) -> int:
    """Return where the syllable whose vowel starts at `vowel` begins, after the one before.

    The consonant right before the vowel opens the syllable; any before it close the one before.
    """
    start = vowel
    if start > after and symbols[start - 1] not in STRESS and not _is_vowel(symbols[start - 1]):
        start -= 1
    return start


def syllables(symbols: Sequence[str], count: int) -> list[tuple[int, int, int, int]]:
    """Split a word's symbols into at most `count` syllables at its vowels.

    Each is (start, vowel start, vowel end, end) in symbol indices, covering the word in order.
    With more vowels than `count`, neighbouring ones share a syllable and its stressed vowel (or
    else its first) is the one held. With fewer, fewer syllables come back: the caller sings the
    notes left over on the last one's vowel. A word without a vowel is one syllable, all held.
    """
    runs = _nuclei(symbols)
    if not runs or count < 1:
        return [(0, 0, len(symbols), len(symbols))]
    groups = min(count, len(runs))
    grouped = [runs[len(runs) * g // groups : len(runs) * (g + 1) // groups] for g in range(groups)]
    starts = [0]
    for before, after in itertools.pairwise(grouped):
        starts.append(_onset(symbols, before[-1][1], after[0][0]))
    starts.append(len(symbols))
    out: list[tuple[int, int, int, int]] = []
    for g, group in enumerate(grouped):
        held = next((run for run in group if symbols[run[0]] in STRESS), group[0])
        out.append((starts[g], held[0], held[1], starts[g + 1]))
    return out


def _words_of(chunk: Timed) -> list[_Word]:
    """Split one spoken chunk at its spaces into words, each with its own samples."""
    edges = np.concatenate([[0], np.cumsum(chunk.frames)]) * FRAME_SAMPLES + chunk.lead
    edges = np.maximum(0, edges - EARLY_SAMPLES)
    words: list[_Word] = []
    first = 0
    symbols = chunk.symbols
    for i in range(len(symbols) + 1):
        if i < len(symbols) and symbols[i] != " ":
            continue
        if any(s not in STRESS for s in symbols[first:i]):
            # A word keeps the pause after it, up to the next word's start; the last keeps a
            # little of the model's end padding, where its last sound dies away.
            end = int(edges[i + 1]) if i < len(symbols) else int(edges[i]) + TAIL_SAMPLES
            starts = tuple(int(e) - int(edges[first]) for e in edges[first : i + 1])
            words.append(
                _Word(chunk.audio[int(edges[first]) : end], tuple(symbols[first:i]), starts)
            )
        first = i + 1
    return words


def _said(speech: Speech, words: Sequence[str]) -> list[_Word] | None:
    """Return the sound of each of `words` said together, None if they do not line up.

    One more word is said after them and dropped: said last, a word falls in pitch and often
    ends in a creak, which cannot be sung.
    """
    chunks = speech.timed(" ".join([*words, TRAILER]), speed=SOURCE_SPEED)
    if len(chunks) != 1:
        return None
    said = _words_of(chunks[0])
    if len(said) == len(words) + 1:
        return said[: len(words)]
    return _regrouped(speech, said, [*words, TRAILER])


def _regrouped(speech: Speech, said: Sequence[_Word], words: Sequence[str]) -> list[_Word] | None:
    """Split words the speech ran together ("in the" as one) back into `words`, less the last.

    Each spoken word covers a run of `words`: the runs are chosen so that each word's own
    sounds, counted alone, best fill the spoken word's (stress and length marks are not
    counted: a word said alone is stressed as it is not in a phrase), and a spoken word is cut
    between its sounds in that share. None when there are more spoken words than `words`, or a
    run has more words than its spoken word has sounds.
    """
    if not said or len(said) > len(words):
        return None
    alone = [tuple(filter(_is_sound, speech.symbols(word))) or (word,) for word in words]
    runs = _runs([tuple(filter(_is_sound, w.symbols)) for w in said], alone)
    out: list[_Word] = []
    for word, (first, end) in zip(said, runs, strict=True):
        parts = _cut(word, alone[first:end])
        if parts is None:
            return None
        out.extend(parts)
    return out[: len(words) - 1]


def _is_sound(symbol: str) -> bool:
    """Whether a phoneme symbol is a sound, not a space, stress, length or a modifier."""
    category = unicodedata.category(symbol)
    return category.startswith("L") and category != "Lm"


def _runs(
    spoken: Sequence[tuple[str, ...]], alone: Sequence[tuple[str, ...]]
) -> list[tuple[int, int]]:
    """Return, for each spoken word's sounds in `spoken`, the run of words of `alone` it covers.

    The runs cover the words in order, at least one each, with the fewest sounds to change
    between each spoken word and its run's sounds said alone, put together.
    """
    words, said = len(alone), len(spoken)
    best: dict[tuple[int, int], tuple[int, int]] = {(0, 0): (0, 0)}  # (words, said): (cost, from)
    for j in range(1, said + 1):
        for i in range(j, words - (said - j) + 1):
            options = [
                (best[k, j - 1][0] + _distance(spoken[j - 1], sum(alone[k:i], ())), k)
                for k in range(j - 1, i)
                if (k, j - 1) in best
            ]
            if options:
                best[i, j] = min(options)
    runs: list[tuple[int, int]] = []
    end = words
    for j in range(said, 0, -1):
        first = best[end, j][1]
        runs.append((first, end))
        end = first
    return runs[::-1]


def _distance(a: Sequence[str], b: Sequence[str]) -> int:
    """Return how many sounds to add, drop or change to make `a` into `b`."""
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, start=1):
        diagonal, row[0] = row[0], i
        for j, y in enumerate(b, start=1):
            diagonal, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, diagonal + (x != y))
    return row[-1]


def _cut(word: _Word, alone: Sequence[tuple[str, ...]]) -> list[_Word] | None:
    """Cut one spoken word into `len(alone)` words, each where its piece best matches its sounds.

    A cut falls before the sound it is at, and before any stress mark that leads into it.
    """
    sounds = [i for i, symbol in enumerate(word.symbols) if _is_sound(symbol)]
    spoken = [word.symbols[i] for i in sounds]
    if len(alone) > len(sounds):
        return None
    marks = [0]
    for number, own in enumerate(alone[:-1], start=1):
        least, most = marks[-1] + 1, len(sounds) - (len(alone) - number)
        marks.append(
            min(range(least, most + 1), key=lambda at: _distance(spoken[marks[-1] : at], own))
        )
    edges = [0]
    for mark in marks[1:]:
        at = sounds[mark]
        while at > edges[-1] + 1 and not _is_sound(word.symbols[at - 1]):
            at -= 1  # a stress mark goes with the sound after it
        edges.append(at)
    edges.append(len(word.symbols))
    out: list[_Word] = []
    for a, b in itertools.pairwise(edges):
        start = word.starts[a]
        audio = word.audio[start:] if b == len(word.symbols) else word.audio[start : word.starts[b]]
        starts = tuple(s - start for s in word.starts[a : b + 1])
        out.append(_Word(audio, word.symbols[a:b], starts))
    return out


def _spoken(speech: Speech, words: Sequence[str]) -> list[_Word]:
    """Return the sound of each word: said together, or one by one if they do not line up."""
    together = _said(speech, words)
    if together is not None:
        return together
    log.info("the words of a phrase did not line up with its speech; saying them one by one")
    out: list[_Word] = []
    for word in words:
        alone = _said(speech, [word])
        out.append(
            alone[0]
            if alone
            else _Word(np.zeros(FRAME_SAMPLES, dtype=np.float32), (), (0, FRAME_SAMPLES))
        )
    return out


@dataclass(frozen=True, slots=True)
class _Piece:
    """One syllable and the notes sung on it, with its place in the phrase's source."""

    notes: tuple[Note, ...]
    start: int
    vowel0: int
    vowel1: int
    end: int


def _pieces(phrase: Sequence[Note], words: Sequence[_Word], first_word: int) -> list[_Piece]:
    """Match each syllable of each word to its notes; sources are offsets in the joined words."""
    pieces: list[_Piece] = []
    offset = 0
    for w, word in enumerate(words):
        notes = [n for n in phrase if n.word == first_word + w]
        sung = [n for n in notes if n.kind is Kind.SYLLABLE]
        parts = syllables(word.symbols, len(sung))
        # Each syllable takes its note and the holds after it; notes past the last syllable
        # (more notes than vowels) are sung on the last syllable's vowel.
        groups: list[list[Note]] = []
        for note in notes:
            if note.kind is Kind.SYLLABLE and len(groups) < len(parts):
                groups.append([note])
            else:
                groups[-1].append(note)
        for (s, v0, v1, e), group in zip(parts, groups, strict=True):
            at = word.starts
            end = word.audio.size if e == len(word.symbols) else at[e]
            pieces.append(
                _Piece(tuple(group), offset + at[s], offset + at[v0], offset + at[v1], offset + end)
            )
        offset += word.audio.size
    return pieces


def _sounding(source: NDArray[np.float32]) -> tuple[NDArray[np.bool_], NDArray[np.bool_]]:
    """Return, for each STEP of `source`, whether it is loud, and whether it is clearly sung.

    Clearly sung is loud and voiced at the voice's own pitch: not the creak a voice drops into at
    the end of a sentence, an octave or more below it, which cannot be moved to a note.
    """
    import parselmouth

    steps = source.size // STEP
    if steps == 0:
        empty = np.zeros(0, dtype=np.bool_)
        return empty, empty
    frames = source[: steps * STEP].reshape(steps, STEP)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
    loud = rms >= LOUD_SHARE * float(rms.max())
    if source.size < MIN_ANALYSIS_SAMPLES:
        return loud, loud
    sound = parselmouth.Sound(source.astype(np.float64), sampling_frequency=RATE)
    track = sound.to_pitch(
        time_step=STEP / RATE, pitch_floor=MIN_PITCH_HZ, pitch_ceiling=MAX_PITCH_HZ
    )
    hz = np.interp(
        (np.arange(steps) + 0.5) * STEP / RATE,
        track.xs(),
        track.selected_array["frequency"],
        left=0.0,
        right=0.0,
    )
    voiced = hz[hz > 0]
    if voiced.size == 0:
        return loud, loud
    middle = float(np.median(voiced))
    modal = (hz >= MODAL_LOW * middle) & (hz <= MODAL_HIGH * middle)
    return loud, loud & modal


def _longest(mask: NDArray[np.bool_]) -> tuple[int, int] | None:
    """Return the longest run of True in `mask` as (first, past the last), None if there is none."""
    best: tuple[int, int] | None = None
    start = -1
    for i, value in enumerate([*mask.tolist(), False]):
        if value and start < 0:
            start = i
        elif not value and start >= 0:
            if best is None or i - start > best[1] - best[0]:
                best = (start, i)
            start = -1
    return best


def _trimmed(source: NDArray[np.float32], pieces: Sequence[_Piece]) -> list[_Piece]:
    """Keep only the clearly sung part of each vowel, and end the phrase where its sound ends.

    Kokoro counts the silence after the last word into its last sound, and a vowel can fade in,
    fade out or creak; held on, that would be sung as silence or a rattle. The rest of the vowel
    is kept at its own length.
    """
    loud, sung = _sounding(source)
    out: list[_Piece] = []
    for i, piece in enumerate(pieces):
        v0, v1, end = piece.vowel0, piece.vowel1, piece.end
        first, past = v0 // STEP, -(-v1 // STEP)
        run = _longest(sung[first:past]) or _longest(loud[first:past])
        if run is not None and v1 > v0:
            a, b = (first + run[0]) * STEP, (first + run[1]) * STEP
            v0, v1 = max(v0, a), min(v1, max(b, a + STEP))
        if i == len(pieces) - 1:
            sounding = np.flatnonzero(loud[: -(-end // STEP)])
            if sounding.size:
                end = min(end, max(v1, (int(sounding[-1]) + 1) * STEP + TAIL_SAMPLES))
        out.append(_Piece(piece.notes, piece.start, v0, max(v0, v1), max(v1, end)))
    return out


def _leads(pieces: Sequence[_Piece]) -> list[float]:
    """Return the samples each piece starts before its beat: its first consonants' length.

    A sung syllable is heard on the beat where its vowel starts, so the consonants before the
    vowel are sung ahead of the beat, in the end of the note before. The first piece of a phrase
    has no note before it and starts on its beat.
    """
    leads = [0.0]
    for before, piece in itertools.pairwise(pieces):
        onset = piece.vowel0 - piece.start if piece.vowel1 > piece.vowel0 else 0
        room = sum(n.seconds for n in before.notes) * RATE
        leads.append(min(float(onset), MAX_LEAD_SHARE * room))
    return leads


def _regions(pieces: Sequence[_Piece]) -> list[_Region]:
    """Return how long each part of the source plays so every vowel starts on its note's beat.

    A piece lasts its notes' length, moved earlier by its own first consonants (`_leads`) and
    ended earlier by the next piece's; a phrase lasts its notes' length all the same.
    """
    regions: list[_Region] = []
    out = 0.0
    leads = [*_leads(pieces), 0.0]
    for i, piece in enumerate(pieces):
        want = sum(n.seconds for n in piece.notes) * RATE + leads[i] - leads[i + 1]
        start, v0, v1, end = piece.start, piece.vowel0, piece.vowel1, piece.end
        if v1 <= v0:
            v0, v1 = start, end
        fixed = (v0 - start) + (end - v1)
        vowel = (want - fixed) / (v1 - v0) if v1 > v0 else 0.0
        if vowel < MIN_VOWEL_SHARE:
            # Too short for its consonants: the whole syllable is shrunk alike.
            factor = want / max(1, end - start)
            parts = [(start, end, factor)]
        else:
            parts = [(start, v0, 1.0), (v0, v1, vowel), (v1, end, 1.0)]
        for a, b, factor in parts:
            if b > a:
                regions.append(_Region(a, b, factor, out))
                out = regions[-1].out1
    return regions


def _source_time(regions: Sequence[_Region], out_s: float) -> float:
    """Return the source time (s) heard at `out_s` in the song (s)."""
    out = out_s * RATE
    for region in regions:
        if out <= region.out1 or region is regions[-1]:
            return (region.src0 + (out - region.out0) / region.factor) / RATE
    return 0.0


def pitch_points(notes: Sequence[Note]) -> list[tuple[float, float]]:
    """Return (song time, Hz) points for the notes, with glides between them and a vibrato.

    A note holds its pitch from its beat, where its vowel starts; the voice moves to the next
    pitch in the end of the note, as a singer does, and is on it by the next beat.
    """
    points: list[tuple[float, float]] = []
    at = 0.0
    for note in notes:
        length = note.seconds
        glide = min(GLIDE_S, length / 2)
        t = at
        while t <= at + length - glide + EPS_S:
            into = t - at
            depth = 0.0
            if length > VIBRATO_AFTER_S and into > VIBRATO_AFTER_S / 2:
                depth = VIBRATO_SEMITONES * min(1.0, (into - VIBRATO_AFTER_S / 2) / VIBRATO_RAMP_S)
            wobble = depth * math.sin(2 * math.pi * VIBRATO_HZ * into)
            points.append((t, hertz(note.midi + wobble)))
            t += PITCH_STEP_S
        at += length
    return points


def _sing_phrase(source: NDArray[np.float32], pieces: Sequence[_Piece]) -> NDArray[np.float32]:
    """Return the phrase sung: each vowel stretched to its notes and the voice on their pitch."""
    import parselmouth
    from parselmouth.praat import call

    regions = _regions(pieces)
    notes = [n for piece in pieces for n in piece.notes]
    want = round(sum(n.seconds for n in notes) * RATE)
    # Praat's overlap-add makes at most three times its input's length, and is silent past it:
    # silence after the phrase (played at its own length) gives a long one the room.
    room = max(0, (want - PSOLA_ROOM * source.size) // 2) + TAIL_SAMPLES
    padded = np.concatenate([source, np.zeros(room, dtype=np.float32)])
    sound = parselmouth.Sound(padded.astype(np.float64), sampling_frequency=RATE)
    manipulation = call(sound, "To Manipulation", PITCH_STEP_S, 75, 600)
    durations = call("Create DurationTier", "durations", 0, sound.xmax)
    for region in regions:
        a, b = region.src0 / RATE, region.src1 / RATE
        call(durations, "Add point", a + EPS_S, region.factor)
        call(durations, "Add point", max(a + EPS_S, b - EPS_S), region.factor)
    pitches = call("Create PitchTier", "pitches", 0, sound.xmax)
    for t, hz in pitch_points(notes):
        call(pitches, "Add point", _source_time(regions, t), hz)
    call([manipulation, pitches], "Replace pitch tier")
    call([manipulation, durations], "Replace duration tier")
    sung = cast("parselmouth.Sound", call(manipulation, "Get resynthesis (overlap-add)"))
    audio = np.asarray(sung.values[0], dtype=np.float32)
    audio = audio[:want] if audio.size >= want else np.pad(audio, (0, want - audio.size))
    fade = min(int(FADE_S * RATE), audio.size // 2)
    if fade:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        audio[:fade] *= ramp
        audio[-fade:] *= ramp[::-1]
    return audio


def _phrases(score: Score) -> list[list[Note]]:
    """Split the notes at the rests: each run of sung notes, and each rest alone."""
    out: list[list[Note]] = []
    for note in score.notes:
        if note.kind is Kind.REST or not out or out[-1][0].kind is Kind.REST:
            out.append([note])
        else:
            out[-1].append(note)
    return out


def speaking_pitch(audio: NDArray[np.float32]) -> float | None:
    """Return the median pitch (MIDI) the voice speaks at in `audio`, None if none is heard."""
    import parselmouth

    if audio.size < MIN_ANALYSIS_SAMPLES:
        return None
    sound = parselmouth.Sound(audio.astype(np.float64), sampling_frequency=RATE)
    track = sound.to_pitch(pitch_floor=MIN_PITCH_HZ, pitch_ceiling=MAX_PITCH_HZ)
    hz = track.selected_array["frequency"]
    voiced = hz[hz > 0]
    if voiced.size == 0:
        return None
    return 69 + 12 * math.log2(float(np.median(voiced)) / 440.0)


def octave_shift(score: Score, voice_midi: float | None) -> int:
    """Return the whole octaves to move the song by so its middle sits where the voice sings."""
    if voice_midi is None:
        return 0
    pitches = sorted(n.midi for n in score.notes if n.midi)
    middle = pitches[len(pitches) // 2]
    shift = 12 * round((voice_midi + SINGING_ABOVE_SPEECH - middle) / 12)
    # Never past the range a score may be written in: a wide song moves less, or not at all.
    while shift < 0 and pitches[0] + shift < LOWEST:
        shift += 12
    while shift > 0 and pitches[-1] + shift > HIGHEST:
        shift -= 12
    return shift


_ANY = Budget()  # a song nothing stops, with all the time it needs


class PsolaSinger:
    """Sings a score with the speaking voice (see the module's docstring)."""

    name = "speech"

    def __init__(self, speech: Speech) -> None:
        """Sing with `speech`, the voice that says the words."""
        super().__init__()
        self._speech = speech

    def render(self, score: Score, budget: Budget = _ANY, /) -> tuple[NDArray[np.int16], int]:
        """Return the song as int16 samples at RATE, and RATE (`sing` says what stops it)."""
        pcm, _ = self.sing(score, budget)
        return pcm, RATE

    def sing(self, score: Score, budget: Budget = _ANY) -> tuple[NDArray[np.int16], Score]:
        """Return the song as int16 samples at RATE, and the score as sung (moved by octaves).

        `budget.check()` runs before each phrase is said and before each is sung, so a stopped
        song raises `SongStoppedError` there, and one whose request ran out of time
        `OutOfTimeError`.
        """
        phrases = _phrases(score)
        spoken: list[list[_Word]] = []
        for phrase in phrases:
            budget.check()
            if phrase[0].kind is Kind.REST:
                spoken.append([])
                continue
            first, last = phrase[0].word, phrase[-1].word
            spoken.append(_spoken(self._speech, score.words[first : last + 1]))
        said = [w.audio for words in spoken for w in words]
        shift = octave_shift(score, speaking_pitch(np.concatenate(said)) if said else None)
        if shift:
            log.debug("singing %+d semitones from the score, to suit the voice", shift)
            score = score.transposed(shift)
            phrases = _phrases(score)
        parts: list[NDArray[np.float32]] = []
        for phrase, words in zip(phrases, spoken, strict=True):
            if not words:
                parts.append(np.zeros(round(phrase[0].seconds * RATE), dtype=np.float32))
                continue
            budget.check()
            source = np.concatenate([w.audio for w in words])
            pieces = _trimmed(source, _pieces(phrase, words, phrase[0].word))
            parts.append(_sing_phrase(source[: pieces[-1].end], pieces))
        audio = np.concatenate(parts)
        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        if peak > PEAK:
            audio *= PEAK / peak
        return to_int16(np.clip(audio, -1.0, 1.0)), score
