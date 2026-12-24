"""The score the model writes for `sing`: read, checked and refused before any sound is made."""

import re
from fractions import Fraction
from typing import Any

import pytest

from jarvis import operationdata
from jarvis_host.sing.score import (
    DEFAULT_TEMPO,
    HIGHEST,
    LOWEST,
    MAX_NOTES,
    MAX_SECONDS,
    MAX_WORD_CHARS,
    REST,
    Kind,
    Score,
    ScoreError,
    fitting,
    hertz,
    note_name,
    parse,
    pitch,
    spelled,
)


def rows(text: str) -> list[dict[str, Any]]:
    """Return a text tune as the `sing` tool's `notes`: `hap- G4 1, py E4 1/2, D4 1, _ 0.5`.

    A note is `SYLLABLE PITCH BEATS`, `PITCH BEATS` (sung on "la") or `_ BEATS` (a rest).
    """
    notes: list[dict[str, Any]] = []
    for piece in text.split(","):
        *words, name, length = piece.split()
        note: dict[str, Any] = {
            "pitch": REST if name == "_" else name,
            "beats": float(Fraction(length)),
        }
        if words:
            note["syllable"] = words[0]
        notes.append(note)
    return notes


def tune(text: str, tempo: int = DEFAULT_TEMPO) -> Score:
    """Return the checked score of `text` at `tempo` beats a minute."""
    return parse(rows(text), tempo)


# An original line, written for these tests.
TUNE = "Sun- C4 1, shine E4 0.5, on G4 0.5, the E4 1, wa- D4 1, ter C4 2, ~ D4 1, _ 1"


def test_a_score_is_read_into_notes_words_and_seconds() -> None:
    score = tune(TUNE, 120)

    assert score.words == ("Sunshine", "on", "the", "water")
    assert [n.kind for n in score.notes] == [
        *[Kind.SYLLABLE] * 6,
        Kind.HOLD,
        Kind.REST,
    ]
    assert [n.midi for n in score.notes] == [60, 64, 67, 64, 62, 60, 62, 0]
    assert [n.word for n in score.notes] == [0, 0, 1, 2, 3, 3, 3, -1]
    assert score.seconds == pytest.approx(8 * 0.5)
    assert score.lyrics == "Sunshine on the water"


@pytest.mark.parametrize(
    ("name", "midi"),
    [("C4", 60), ("c4", 60), ("A4", 69), ("F#4", 66), ("Bb3", 58), ("bb3", 58), ("C2", 36),
     ("C6", 84), ("E♭4", 63), ("B1", 35), ("C7", 96), ("A0", 21), ("C8", 108)],
)  # fmt: skip
def test_pitches_are_note_names_with_an_octave(name: str, midi: int) -> None:
    assert pitch(name) == midi


@pytest.mark.parametrize("name", ["C9", "C-1", "72", "H4", "C", "do", "\u00b2"])
def test_a_pitch_that_is_not_a_note_of_the_piano_is_refused(name: str) -> None:
    with pytest.raises(ScoreError):
        pitch(name)


def test_a_song_written_outside_the_range_is_moved_into_it_by_whole_octaves() -> None:
    # Written too high: the tune is kept, every note the same octave lower.
    high = parse(rows("la C6 1, la E6 1, la G6 1, la C7 1"))
    lower = tune("la C5 1, la E5 1, la G5 1, la C6 1")
    assert [n.midi for n in high.notes] == [n.midi for n in lower.notes]

    low = parse(rows("la B1 1, la D2 1, la F#2 1"))
    assert [n.midi for n in low.notes] == [47, 50, 54]


def test_a_song_wider_than_the_range_has_its_far_notes_folded_in_by_octaves() -> None:
    wide = parse(rows("la C1 1, la C4 1, la E4 1, la D8 1, _ 1"))

    assert [n.midi for n in wide.notes] == [36, 72, 76, 74, 0]
    assert all(LOWEST <= n.midi <= HIGHEST for n in wide.notes if n.kind is not Kind.REST)


def test_a_hold_with_nothing_before_it_to_hold_is_sung_on_la() -> None:
    start = parse(rows("~ C4 1, sun E4 1"))
    assert [(n.kind, n.text) for n in start.notes] == [
        (Kind.SYLLABLE, "la"),
        (Kind.SYLLABLE, "sun"),
    ]
    assert start.words == ("la", "sun")

    after_rest = parse(rows("sun C4 1, _ 1, ~ E4 1, ~ G4 1"))
    kinds = [n.kind for n in after_rest.notes]
    assert kinds == [Kind.SYLLABLE, Kind.REST, Kind.SYLLABLE, Kind.HOLD]
    assert after_rest.words == ("sun", "la")


def test_lengths_may_be_fractions_and_the_tempo_sets_the_seconds() -> None:
    score = tune("la C4 1/3, la D4 1.5", 60)

    assert [n.seconds for n in score.notes] == pytest.approx([1 / 3, 1.5])


def test_a_hyphen_on_either_side_joins_syllables_into_one_word() -> None:
    assert tune("hel- C4 1, lo D4 1, -o E4 1").words == ("helloo",)


def test_a_rest_ends_a_word_left_open() -> None:
    assert tune("hel- C4 1, _ 1, lo D4 1").words == ("hel", "lo")


def test_marks_around_a_lyric_are_dropped_and_apostrophes_kept() -> None:
    assert tune("\u201cDon\u2019t! C4 1, (go) D4 1").words == ("Don't", "go")


LA = {"syllable": "la", "pitch": "C4", "beats": 1}


@pytest.mark.parametrize(
    ("notes", "says"),
    [
        ([{"syllable": "-lo", "pitch": "C4", "beats": 1}], "starts with '-'"),
        ([{"syllable": "4", "pitch": "C4", "beats": 1}], "write numbers as words"),
        ([{"syllable": "la$", "pitch": "C4", "beats": 1}], "one word or syllable"),
        ([{**LA, "beats": 9}], "out of range"),
        ([{**LA, "beats": 0.1}], "out of range"),
        ([{**LA, "beats": float("nan")}], "out of range"),
        ([{**LA, "pitch": "Q4"}], "is not a pitch"),
        ([{**LA, "pitch": "C9"}], "is not a pitch"),
        ([{"syllable": "la", "pitch": "rest", "beats": 1}], "a rest has no syllable"),
        ([{"pitch": "rest", "beats": 1}] * 2, "no words to sing"),
        (
            [{"syllable": "supercalifragilisticexpialidocious", "pitch": "C4", "beats": 1}],
            "give each syllable its own note",
        ),
    ],
)
def test_what_cannot_be_sung_is_refused_with_what_to_change(
    notes: list[dict[str, Any]], says: str
) -> None:
    with pytest.raises(ScoreError, match=re.escape(says)):
        parse(notes)


@pytest.mark.parametrize(
    "word",
    [
        "\u043f\u0440\u0438\u0432\u0435\u0442",
        "\u3053\u3093\u306b\u3061\u306f",
        "\u4f60\u597d",
        "\u05e9\u05dc\u05d5\u05dd",
        "\u03b3\u03b5\u03b9\u03ac",
        "la\u043f\u0440\u0438",
    ],
)
def test_a_word_not_in_latin_letters_is_refused_as_singing_is_in_english(word: str) -> None:
    """Regression: both engines read such a word as the names of its letters, and it was sung."""
    with pytest.raises(ScoreError, match="in English"):
        tune(f"{word} C4 1")


def test_a_word_with_accents_is_still_latin_and_sung() -> None:
    assert tune("caf\u00e9 C4 1, se\u00f1or D4 1, na\u00efve E4 1").words == (
        "caf\u00e9",
        "se\u00f1or",
        "na\u00efve",
    )


def test_fullwidth_latin_letters_are_folded_to_plain_ones() -> None:
    score = tune("\uff4c\uff41 C4 1, \uff28i D4 1")

    assert score.words == ("la", "Hi")
    assert [n.text for n in score.notes] == ["la", "Hi"]


def _scale(count: int, beats: str) -> str:
    """Return `count` notes up and down a scale, each `beats` long: a melody that moves."""
    steps = ["C4", "D4", "E4", "F4", "G4", "A4", "B4", "C5", "B4", "A4", "G4", "F4", "E4", "D4"]
    return ", ".join(f"la {steps[n % len(steps)]} {beats}" for n in range(count))


def test_more_than_the_most_notes_is_refused() -> None:
    tune(_scale(MAX_NOTES, "0.25"), 200)
    with pytest.raises(ScoreError, match="too many notes"):
        tune(_scale(MAX_NOTES + 1, "0.25"), 200)


def test_a_song_longer_than_the_cap_is_refused() -> None:
    beats = int(MAX_SECONDS)  # at 60 a minute, one second a beat
    tune(_scale(beats, "1"), 60)
    with pytest.raises(ScoreError, match="would last"):
        tune(_scale(beats + 1, "1"), 60)


@pytest.mark.parametrize("tempo", [39, 221])
def test_a_tempo_out_of_range_is_refused(tempo: int) -> None:
    with pytest.raises(ScoreError, match="tempo"):
        tune("la C4 1", tempo)


def test_a_score_moves_by_semitones_and_rests_stay_rests() -> None:
    moved = tune("la C4 1, _ 1").transposed(-12)

    assert [n.midi for n in moved.notes] == [48, 0]


def test_pitch_helpers_agree_with_concert_pitch() -> None:
    assert hertz(69) == pytest.approx(440.0)
    assert hertz(57) == pytest.approx(220.0)
    assert note_name(60) == "C4"
    assert note_name(70) == "A#4"


def test_each_word_is_given_the_seconds_it_is_sung_in() -> None:
    score = tune("hap- C4 1, py E4 1, ~ G4 1, _ 1, day C4 2", 120)

    assert score.timed_words == ((0.0, 1.5, "happy"), (2.0, 3.0, "day"))


def test_a_word_too_long_for_the_wire_is_given_in_parts_that_end_with_it() -> None:
    # Hyphens join up to 64 notes of 24 letters into one word: the words handed to the voice
    # service are at most MAX_WORD_CHARS long, so such a word is cut between its syllables.
    syllables = ["a" * 24, "b" * 24, "c" * 24, "d" * 24]
    score = tune(", ".join(f"{part}- C4 1" for part in syllables[:-1]) + f", {syllables[-1]} C4 2")

    assert score.words == ("".join(syllables),)
    assert [a for a, _, _ in score.timed_words] == pytest.approx([0.0, 1.2])
    assert [b for _, b, _ in score.timed_words] == pytest.approx([1.2, 3.0])
    assert [text for _, _, text in score.timed_words] == ["a" * 24 + "b" * 24, "c" * 24 + "d" * 24]
    assert all(len(text) <= MAX_WORD_CHARS for _, _, text in score.timed_words)


def test_a_note_without_a_word_is_sung_on_la() -> None:
    # Regression: a melody written as bare notes ("D4 1, A3 1"), as one found online is, was
    # refused note by note, and the owner heard that singing did not work.
    score = tune("D4 1, A3 0.5, _ 1, F4 1", 120)

    assert score.words == ("la", "la", "la")
    assert [n.midi for n in score.notes] == [62, 57, 0, 65]
    assert score.seconds == pytest.approx(3.5 * 0.5)


def test_a_lyric_may_carry_the_commas_of_its_sentence() -> None:
    notes = [{**LA, "syllable": "well,"}, {**LA, "syllable": "yes;"}]

    assert parse(notes).words == ("well", "yes")


def test_every_pitch_the_schema_allows_can_be_sung() -> None:
    note = operationdata.limit("sing", "notes", "items")["properties"]
    pattern = re.compile(note["pitch"]["pattern"])
    names = (f"{n}{a}{o}" for n in "ABCDEFG" for a in ("", "#", "b") for o in range(10))
    for name in filter(pattern.fullmatch, names):
        assert LOWEST <= parse([{**LA, "pitch": name}]).notes[0].midi <= HIGHEST, name


def test_a_note_names_its_place_when_it_cannot_be_sung() -> None:
    with pytest.raises(ScoreError, match="note 2"):
        parse([LA, {**LA, "pitch": "Q4"}])


def test_the_rows_of_a_text_tune_are_what_the_tool_takes() -> None:
    assert rows("hap- G4 1, ~ C5 1/2, D4 1, _ 2") == [
        {"syllable": "hap-", "pitch": "G4", "beats": 1.0},
        {"syllable": "~", "pitch": "C5", "beats": 0.5},
        {"pitch": "D4", "beats": 1.0},
        {"pitch": "rest", "beats": 2.0},
    ]


def test_a_melody_that_barely_moves_is_refused_with_what_to_change() -> None:
    # A song the model could not recall came out as one note droned: 7 of 12 on A4.
    drone = ", ".join(
        ["la A4 0.5"] * 7 + ["la B4 0.5", "la A4 0.5"][:1] + ["la G4 0.5"] * 2 + ["la B4 1"] * 2
    )

    with pytest.raises(ScoreError, match="barely moves"):
        tune(drone)


def test_a_short_phrase_or_a_moving_melody_on_one_repeated_note_is_kept() -> None:
    assert tune("la A4 1, la A4 1, la A4 1, la G4 1")  # too short to judge
    assert tune(TUNE)
    assert tune(
        ", ".join(
            ["la A4 0.5"] * 6
            + ["la C5 0.5", "la B4 0.5", "la G4 0.5", "la E4 0.5", "la F4 0.5", "la D4 0.5"]
        )
    )


def test_the_notes_that_fit_one_song_end_on_a_whole_word_within_the_longest_song() -> None:
    # At 60 a minute a beat is a second: 28 fit, the word begun on the 29th would end past 30.
    long = rows(_scale(28, "1") + ", mor- C4 1, ning D4 1.5, light E4 1")
    assert fitting(long, 60) == 28

    assert fitting(rows(_scale(30, "1")), 60) == 30  # a song of exactly the longest length
    assert fitting(rows(_scale(31, "1")), 60) == 30
    # A hold belongs to the word before it; a rest that fits is kept.
    assert fitting(rows(_scale(28, "1") + ", sun C4 1, ~ D4 1, ~ E4 1"), 60) == 30
    assert fitting(rows(_scale(29, "1") + ", _ 1, la C4 1"), 60) == 30


def test_a_song_that_fits_is_all_of_it_even_with_its_last_word_left_open() -> None:
    assert fitting(rows("sun- C4 1, shine E4 1, mor- G4 1"), 60) == 3


def _pitched(count: int) -> list[dict[str, Any]]:
    steps = ["C4", "C4", "G4", "G4", "A4", "A4", "G4", "F4", "F4", "E4", "E4", "D4", "D4", "C4"]
    return [{"pitch": steps[n % len(steps)], "beats": 1} for n in range(count)]


@pytest.mark.parametrize(
    "lyrics", ["Twin-kle twin-kle lit-tle star", "Twinkle, twinkle little star!"]
)
def test_the_words_of_a_song_are_laid_on_its_notes_a_syllable_a_note(lyrics: str) -> None:
    notes, left = spelled(_pitched(7), lyrics)

    assert left == 0
    score = parse(notes)
    assert score.words == ("Twinkle", "twinkle", "little", "star")
    assert [n.word for n in score.notes] == [0, 0, 1, 1, 2, 2, 3]
    assert [n.kind for n in score.notes] == [Kind.SYLLABLE] * 7


@pytest.mark.parametrize(
    ("word", "count"),
    [("star", 1), ("you", 1), ("are", 1), ("like", 1), ("above", 2), ("wonder", 2), ("little", 2),
     ("while", 1), ("walked", 1), ("wanted", 2), ("banana", 3), ("sky", 1), ("the", 1),
     ("di-a-mond", 3), ("rhythm", 1), ("I'm", 1)],
)  # fmt: skip
def test_a_word_takes_as_many_notes_as_it_has_syllables(word: str, count: int) -> None:
    notes, _ = spelled(_pitched(count + 1), f"{word} la")

    score = parse(notes)
    assert [n.word for n in score.notes] == [0] * count + [1]


def test_rests_and_holds_take_no_word_and_keep_their_place() -> None:
    notes = [*_pitched(2), {"pitch": "rest", "beats": 1}, *_pitched(1),
             {"syllable": "~", "pitch": "E4", "beats": 1}]  # fmt: skip

    laid, left = spelled(notes, "lit-tle star")

    assert left == 0
    score = parse(laid)
    assert [n.kind for n in score.notes] == [
        Kind.SYLLABLE, Kind.SYLLABLE, Kind.REST, Kind.SYLLABLE, Kind.HOLD
    ]  # fmt: skip
    assert score.words == ("little", "star")


def test_notes_past_the_last_word_hold_it_and_words_past_the_last_note_are_counted() -> None:
    more_notes, left = spelled(_pitched(4), "lit-tle star")
    assert left == 0
    assert [n.kind for n in parse(more_notes).notes][-2:] == [Kind.SYLLABLE, Kind.HOLD]

    more_words, left = spelled(_pitched(3), "little star how I wonder")
    assert left == 2  # every word on one note, and still two words too many
    assert parse(more_words).words == ("little", "star", "how")


def test_with_a_few_notes_too_few_every_word_is_still_sung_the_last_long_ones_on_fewer() -> None:
    notes, left = spelled(_pitched(4), "little banana")

    assert left == 0
    score = parse(notes)
    assert score.words == ("little", "banana")
    assert [n.word for n in score.notes] == [0, 0, 1, 1]

    # One note short over a line: no word is dropped, and the first words keep their notes.
    line, left = spelled(_pitched(6), "Twin-kle twin-kle lit-tle star")
    assert left == 0
    assert [n.word for n in parse(line).notes] == [0, 0, 1, 1, 2, 3]


def test_words_laid_on_notes_replace_what_the_notes_said_and_are_checked_like_any() -> None:
    said = [{"syllable": "la", "pitch": "C4", "beats": 1}] * 2

    notes, _ = spelled(said, "lit-tle")
    assert parse(notes).words == ("little",)

    notes, _ = spelled(said, "4 you")
    with pytest.raises(ScoreError, match="write numbers as words"):
        parse(notes)
