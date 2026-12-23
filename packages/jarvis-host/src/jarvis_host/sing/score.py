"""The score of a song as the model writes it: notes with words, pitches and lengths, checked.

A score is a list of notes, each with a `syllable`, a `pitch` and its `beats`. The syllable is a
word or one syllable of one; a syllable ending in `-` has its word go on in the next note
(`hap-`, `py`). `~` holds the sound before it on to a new pitch, a pitch of `rest` is a rest, and a
note written without a syllable is sung on "la". The pitch is a note name with its octave (`C4` is
middle C, `F#4`, `Bb3`). Everything is checked here, before any sound is made: the length and the
number of notes have caps, and a song written outside the range of pitches is moved into it by
whole octaves.
"""

import itertools
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from jarvis import contract, operationdata

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

# A note as `sing` takes it.
_NOTE = operationdata.limit("sing", "notes", "items")["properties"]
MIN_TEMPO = operationdata.limit("sing", "tempo_bpm", "minimum")
MAX_TEMPO = operationdata.limit("sing", "tempo_bpm", "maximum")
DEFAULT_TEMPO = operationdata.limit("sing", "tempo_bpm", "default")
MAX_NOTES = operationdata.limit("sing", "notes", "maxItems")
MAX_SECONDS = float(contract.LIMITS["sing"]["seconds"])
MIN_BEATS = _NOTE["beats"]["minimum"]
MAX_BEATS = _NOTE["beats"]["maximum"]
LOWEST = 36  # C2
HIGHEST = 84  # C6
MAX_SYLLABLE_CHARS = _NOTE["syllable"]["maxLength"] - 2
MAX_WORD_CHARS = 64  # a word handed to the voice service (`sing.handover`) is at most this long
MIN_JUDGED = 12  # sung notes a melody needs before how much it moves is judged
REST = "rest"  # the pitch of a rest
# What the `pitch` argument must match: a rest, or a note name in any octave of the piano. A song
# is sung from LOWEST to HIGHEST; one written outside that is moved in by whole octaves (`_placed`).
PITCH_PATTERN = _NOTE["pitch"]["pattern"]

_PITCH = re.compile(r"([A-Ga-g])([#♯b♭]?)([0-8])")
_OCTAVE = 12
_STEPS = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}
_SHARP, _FLAT = "#♯", "b♭"
_DROPPED = re.compile(r"[.,;!?\"\u201c\u201d\u2018()\[\]:]")  # marks a lyric may carry; not sung
_SYLLABLE = re.compile(r"[^\W\d_]+(?:['\u2019][^\W\d_]+)*['\u2019]?")
_HOLD = frozenset({"~", "-", "\u2013"})
_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


class ScoreError(ValueError):
    """The score cannot be sung as written; the message says what to change."""


class Kind(Enum):
    """What a note is: a syllable sung, the syllable before it held on, or a rest."""

    SYLLABLE = "syllable"
    HOLD = "hold"
    REST = "rest"


@dataclass(frozen=True, slots=True)
class Note:
    """One note: what is sung on it, its MIDI pitch (0 for a rest) and how long it lasts.

    `word` is the index of the word it belongs to in `Score.words` (-1 for a rest).
    """

    kind: Kind
    text: str
    midi: int
    seconds: float
    word: int


@dataclass(frozen=True, slots=True)
class Score:
    """A checked song: its notes in order and the words they spell."""

    tempo: int
    notes: tuple[Note, ...]
    words: tuple[str, ...]

    @property
    def seconds(self) -> float:
        """How long the song lasts."""
        return sum(note.seconds for note in self.notes)

    @property
    def lyrics(self) -> str:
        """The words sung, in order."""
        return " ".join(self.words)

    @property
    def timed_words(self) -> tuple[tuple[float, float, str], ...]:
        """Each word with the seconds it is sung in: (start, end, word).

        A word runs from its first note's start to its last note's end, its holds included. A
        word longer than `MAX_WORD_CHARS` (hyphens can join 64 syllables) is given in parts cut
        between its syllables, each with its own seconds.
        """
        spans: dict[int, list[tuple[float, float, str]]] = {}
        at = 0.0
        for note in self.notes:
            if note.kind is not Kind.REST:
                parts = spans.setdefault(note.word, [])
                end = at + note.seconds
                if note.kind is Kind.HOLD:  # it holds the syllable before it
                    start, _, text = parts[-1]
                    parts[-1] = (start, end, text)
                elif parts and len(parts[-1][2]) + len(note.text) <= MAX_WORD_CHARS:
                    start, _, text = parts[-1]
                    parts[-1] = (start, end, text + note.text)
                else:
                    parts.append((at, end, note.text))
            at += note.seconds
        return tuple(part for _, parts in sorted(spans.items()) for part in parts)

    def transposed(self, semitones: int) -> Score:
        """Return the same song moved by `semitones` (rests stay rests)."""
        notes = tuple(
            Note(n.kind, n.text, n.midi + semitones if n.midi else 0, n.seconds, n.word)
            for n in self.notes
        )
        return Score(self.tempo, notes, self.words)


def hertz(midi: float) -> float:
    """Return the frequency of a MIDI pitch (69 is A4, 440 Hz)."""
    return 440.0 * 2.0 ** ((midi - 69) / 12)


def note_name(midi: int) -> str:
    """Return a MIDI pitch as a note name with its octave (60 is C4)."""
    return f"{_NAMES[midi % 12]}{midi // 12 - 1}"


def pitch(text: str) -> int:
    """Return the MIDI number of a note name (`C4`, `F#3`, `Bb4`), in any octave from 0 to 8.

    Raises:
        ScoreError: it is not a note name.
    """
    if not (match := _PITCH.fullmatch(text)):
        msg = f"{text!r} is not a pitch: write a note name with its octave, like C4, F#4 or Bb3"
        raise ScoreError(msg)
    letter, accidental, octave = match.groups()
    shift = 1 if accidental and accidental in _SHARP else -1 if accidental else 0
    return _OCTAVE * (int(octave) + 1) + _STEPS[letter.lower()] + shift


def _outside(midis: Sequence[int], shift: int) -> int:
    return sum(not LOWEST <= midi + shift <= HIGHEST for midi in midis)


def _placed(notes: Sequence[Note]) -> tuple[Note, ...]:
    """Return the notes within LOWEST to HIGHEST, the tune kept as far as it can be.

    The singer moves a song by octaves to its voice anyway, so the octave a song is written in
    says little. The whole song is moved by the fewest octaves that bring the most of its notes
    into the range, which keeps the tune; a note still outside (a song wider than the range) is
    folded in by octaves alone.
    """
    midis = [note.midi for note in notes if note.kind is not Kind.REST]
    if not _outside(midis, 0):
        return tuple(notes)
    shifts = sorted(range(-6 * _OCTAVE, 6 * _OCTAVE + 1, _OCTAVE), key=abs)
    shift = min(shifts, key=lambda by: _outside(midis, by))
    placed: list[Note] = []
    for note in notes:
        midi = note.midi
        if note.kind is not Kind.REST:
            midi += shift
            while midi < LOWEST:
                midi += _OCTAVE
            while midi > HIGHEST:
                midi -= _OCTAVE
        placed.append(Note(note.kind, note.text, midi, note.seconds, note.word))
    return tuple(placed)


def beats(value: float) -> float:
    """Return a length in beats.

    Raises:
        ScoreError: it lies outside MIN_BEATS to MAX_BEATS.
    """
    if not MIN_BEATS <= value <= MAX_BEATS:
        msg = f"a note of {value:g} beats is out of range: from {MIN_BEATS} to {MAX_BEATS:g} beats"
        raise ScoreError(msg)
    return value


def _syllable(text: str) -> tuple[str, bool, bool]:
    """Return a syllable's letters, whether a hyphen joins it to the note before, and to the next.

    Fullwidth letters are folded to plain ones. Singing is in English, so the letters must be
    Latin ones (accents allowed): the singer reads any other script out as the names of its letters.

    Raises:
        ScoreError: it holds anything but Latin letters and apostrophes (a digit, a symbol, a
            letter of another script).
    """
    text = unicodedata.normalize("NFKC", text)
    joins_before = text.startswith("-")
    joins_after = text.endswith("-")
    letters = _DROPPED.sub("", text.strip("-"))
    if not letters or not _SYLLABLE.fullmatch(letters):
        msg = f"{text!r} cannot be sung: a note's text is one word or syllable, in letters"
        if any(ch.isdigit() for ch in text):
            msg += " (write numbers as words)"
        raise ScoreError(msg)
    if any(ch.isalpha() and not unicodedata.name(ch, "").startswith("LATIN") for ch in letters):
        msg = (
            f"{text!r} cannot be sung: singing is in English, so write the word in Latin letters, "
            "as it sounds"
        )
        raise ScoreError(msg)
    if len(letters) > MAX_SYLLABLE_CHARS:
        msg = f"{text!r} is too long for one note: give each syllable its own note"
        raise ScoreError(msg)
    return letters.replace("\u2019", "'"), joins_before, joins_after


HUMMED = "la"  # what a note written without a word is sung on


def goes_on(row: Mapping[str, Any], *, going: bool) -> bool:
    """Return whether a word is still open after this note: its next syllable has yet to come.

    `going` says whether one was open before it. A hold keeps the word as it was, a rest ends it,
    and a syllable leaves it open when it ends in a hyphen (a fullwidth one counts, as in a score).
    """
    text = unicodedata.normalize("NFKC", str(row.get("syllable") or "")).strip()
    if str(row.get("pitch") or "").strip().lower() == REST:
        return False
    if text in _HOLD:
        return going
    return text.endswith("-")


_VOWELS = "aeiouy"
_VOWEL_RUN = re.compile(f"[{_VOWELS}]+")
_SYLLABIC = re.compile(r"[^\W\d_]", re.UNICODE)


def _plain(word: str) -> str:
    """Return a word's letters in lower case without accents, to count its vowels."""
    folded = unicodedata.normalize("NFKD", word.lower())
    return "".join(ch for ch in folded if ch.isalpha() and not unicodedata.combining(ch))


def _syllable_count(word: str) -> int:
    """Return how many syllables an English word most likely has (at least one).

    Counted from its spelling: each run of vowels is one, less an `e` or `ed` at the end that is
    not said (like, above, walked). A word the count gets wrong can be written with hyphens.
    """
    letters = _plain(word)
    count = len(_VOWEL_RUN.findall(letters))
    before = letters[-3:-2]  # the letter before a two-letter ending
    silent_e = letters.endswith("e") and letters[-2:-1] not in _VOWELS
    said_le = letters.endswith("le") and bool(before) and before not in _VOWELS
    silent_ed = letters.endswith("ed") and bool(before) and before not in _VOWELS + "td"
    if count > 1 and ((silent_e and not said_le) or silent_ed):
        count -= 1
    return max(1, count)


def _parts(word: str, count: int) -> list[str]:
    """Split a word's letters into `count` parts, each ending after a run of vowels."""
    if count <= 1:
        return [word]
    ends = [m.end() for m in _VOWEL_RUN.finditer(word.lower())][: count - 1]
    cuts = [0, *[e for e in ends if 0 < e < len(word)], len(word)]
    return [word[a:b] for a, b in itertools.pairwise(cuts) if b > a]


def _lyric_words(lyrics: str) -> list[list[str]]:
    """Return each word of a lyric as the syllables to sing it on (hyphens split a word)."""
    words: list[list[str]] = []
    for raw in unicodedata.normalize("NFKC", lyrics).split():
        text = _DROPPED.sub("", raw).strip("-\u2013\u2014")
        if not text or not (_SYLLABIC.search(text) or any(ch.isdigit() for ch in text)):
            continue  # a dash or a mark standing alone
        written = [part for part in text.split("-") if part]
        words.append(written if len(written) > 1 else _parts(text, _syllable_count(text)))
    return words


def spelled(notes: Sequence[Mapping[str, Any]], lyrics: str) -> tuple[list[dict[str, Any]], int]:
    """Lay the words of `lyrics` on `notes`, a syllable a note, and count the words left over.

    The model gives a song's words as one text and its melody as notes, and never has to split
    and line them up itself. Each sung note takes the next syllable: a word written with hyphens
    is split there, any other by its vowels. Rests and `~` holds keep their place and take no
    word. Notes past the last word hold it. With fewer notes than syllables, words are sung on
    fewer notes than they have syllables, the last words first, so a count that is off by a
    little loses no word; only with fewer notes than words are the last words not sung, and
    their number is returned.
    """
    slots = [
        i
        for i, row in enumerate(notes)
        if str(row.get("pitch") or "").strip().lower() != REST
        and str(row.get("syllable") or "").strip() not in _HOLD
    ]
    rows = [dict(row) for row in notes]
    words = _lyric_words(lyrics)
    spare = sum(len(word) for word in words) - len(slots)
    for word in reversed(words):  # too few notes: the last long words give a syllable up each
        while spare > 0 and len(word) > 1:
            word[-2:] = ["".join(word[-2:])]
            spare -= 1
    at = sung = 0
    for word in words:
        if at >= len(slots):
            break
        parts = word
        for n, part in enumerate(parts):
            rows[slots[at + n]]["syllable"] = part + ("-" if n < len(parts) - 1 else "")
        at += len(parts)
        sung += 1
    for slot in slots[at:]:
        rows[slot]["syllable"] = "~" if at else HUMMED
    return rows, len(words) - sung


class _Builder:
    """Collects notes and the words they spell while a score is read."""

    def __init__(self, tempo: int) -> None:
        super().__init__()
        self.beat_s = 60.0 / tempo
        self.notes: list[Note] = []
        self.words: list[str] = []
        self.open = False  # the last word ended in a hyphen: the next syllable joins it

    def read(self, row: Mapping[str, Any]) -> None:
        """Take one note of the score: a rest, a hold, a syllable or a note without a word.

        Raises:
            ScoreError: it cannot be sung as written.
        """
        text = str(row.get("syllable") or "").strip()
        name, length = str(row["pitch"]).strip(), float(row["beats"])
        if name.lower() == REST:
            if text:
                msg = "a rest has no syllable (leave it out)"
                raise ScoreError(msg)
            self.rest(length)
        elif text in _HOLD:
            self.hold(name, length)
        else:
            self.syllable(text or HUMMED, name, length)  # no word: a melody on "la"

    def rest(self, length: float) -> None:
        self.notes.append(Note(Kind.REST, "", 0, beats(length) * self.beat_s, -1))
        self.open = False

    def hold(self, name: str, length: float) -> None:
        if not self.notes or self.notes[-1].kind is Kind.REST:
            # Nothing sounds before it to hold (the song's start, or a rest): it is sung as a
            # note without a word, and the holds after it hold that.
            self.syllable(HUMMED, name, length)
            return
        word = self.notes[-1].word
        self.notes.append(Note(Kind.HOLD, "", pitch(name), beats(length) * self.beat_s, word))

    def syllable(self, text: str, name: str, length: float) -> None:
        letters, before, after = _syllable(text)
        midi, seconds = pitch(name), beats(length) * self.beat_s
        joins = (self.open or before) and bool(self.words) and self.notes[-1].kind is not Kind.REST
        if joins:
            self.words[-1] += letters
        else:
            if before:
                msg = f"{text!r} starts with '-' but no word goes on into it"
                raise ScoreError(msg)
            self.words.append(letters)
        self.notes.append(Note(Kind.SYLLABLE, letters, midi, seconds, len(self.words) - 1))
        self.open = after


def parse(notes: Sequence[Mapping[str, Any]], tempo: int = DEFAULT_TEMPO) -> Score:
    """Read and check a score (see the module's docstring) at `tempo` beats a minute.

    Raises:
        ScoreError: what cannot be sung, and why, in words the model can act on.
    """
    if not MIN_TEMPO <= tempo <= MAX_TEMPO:
        msg = f"a tempo of {tempo} is out of range: from {MIN_TEMPO} to {MAX_TEMPO} beats a minute"
        raise ScoreError(msg)
    build = _Builder(tempo)
    for number, row in enumerate(notes, start=1):
        if len(build.notes) >= MAX_NOTES:
            msg = f"too many notes: at most {MAX_NOTES}"
            raise ScoreError(msg)
        try:
            build.read(row)
        except ScoreError as exc:
            msg = f"note {number}: {exc}"
            raise ScoreError(msg) from exc
    score = Score(tempo, _placed(build.notes), tuple(build.words))
    if not score.words:
        msg = "the score has no words to sing"
        raise ScoreError(msg)
    if score.seconds > MAX_SECONDS + 1e-9:
        msg = (
            f"the song would last {score.seconds:.1f} seconds; sing at most {MAX_SECONDS:g}"
            " (fewer notes, shorter ones or a faster tempo)"
        )
        raise ScoreError(msg)
    _check_moves(score)
    return score


def fitting(notes: Sequence[Mapping[str, Any]], tempo: int) -> int:
    """Return how many of `notes`, from the first, fit one song at `tempo` beats a minute.

    All of them when the song lasts at most MAX_SECONDS. Of a longer one, the notes up to the
    last that ends a word within that time, so no word is sung in half (0: not even one word
    fits). A note that cannot be read ends the count; `parse` says what is wrong with it.
    """
    beat_s = 60.0 / tempo
    at, going, whole = 0.0, False, 0
    for number, row in enumerate(notes, start=1):
        try:
            at += float(row["beats"]) * beat_s
        except KeyError, TypeError, ValueError:
            return len(notes)
        if at > MAX_SECONDS + 1e-9:
            return whole
        going = goes_on(row, going=going)
        if not going:
            whole = number
    return len(notes)


def _check_moves(score: Score) -> None:
    """Refuse a melody of `MIN_JUDGED` notes or more that sits on one pitch for most of them.

    A song the model cannot recall comes out as one note droned, which sings like speech.

    Raises:
        ScoreError: more than half of the sung notes share one pitch.
    """
    sung = [note.midi for note in score.notes if note.kind is not Kind.REST]
    if len(sung) < MIN_JUDGED:
        return
    common, count = Counter(sung).most_common(1)[0]
    if count * 2 > len(sung):
        msg = (
            f"the melody barely moves: {count} of {len(sung)} notes are {note_name(common)}. "
            "Write a melody that rises and falls, in steps and a few leaps, over about an octave"
        )
        raise ScoreError(msg)
