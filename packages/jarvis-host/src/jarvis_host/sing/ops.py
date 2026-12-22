"""The `sing` operation: the model writes a song as notes, Jarvis checks it and sings it.

The song is the model's own score (`jarvis_host.sing.score`), never a stored tune or phrase. It is
checked before any sound is made, rendered by the configured singer, and handed back as the
result's `sound`, which the voice plays like a reply: after the words before it, spoken over by
the wake word, ended by `jarvisctl hush` and silent while Jarvis is paused. The same signals stop a
song while it is still being made, and the voice listens for the wake word meanwhile. In the chat
window the same operation is offered while the voice service runs: the chat renders the song and
hands it to the service (`jarvis_host.sing.handover`), which plays it, so the same signals stop it.
"""

import json
import logging
import re
import threading
from contextlib import nullcontext
from itertools import starmap
from typing import TYPE_CHECKING, Any, Protocol, cast

from jarvis.operations import (
    Lyric,
    Operation,
    OperationError,
    OperationNudgeError,
    OperationStoppedError,
    Result,
    Sound,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.sing.budget import Budget, OutOfTimeError, SongStoppedError
from jarvis_host.sing.score import (
    DEFAULT_TEMPO,
    MAX_BEATS,
    MAX_NOTES,
    MAX_SECONDS,
    MAX_SYLLABLE_CHARS,
    MAX_TEMPO,
    MIN_BEATS,
    MIN_TEMPO,
    PITCH_PATTERN,
    Score,
    ScoreError,
    fitting,
    goes_on,
    parse,
    spelled,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.operations import Request

log = logging.getLogger(__name__)

MAX_TIMES = 50
MAX_LOOP_SECONDS = 300.0  # all of a song's passes together: five minutes


class Singer(Protocol):
    """Turns a checked score into sound."""

    name: str

    def render(self, score: Score, budget: Budget, /) -> tuple[NDArray[np.int16], int]:
        """Return the song as int16 mono samples and their sample rate.

        It checks `budget` between its pieces of work and stops as soon as it says so.

        Raises:
            SongStoppedError: the song was stopped while it was being made.
            OutOfTimeError: the request ran out of time first.
        """
        ...


STOPPED = "the song was stopped before it played (the owner spoke over it, hushed it or paused it)"


def _budget(request: Request | None) -> Budget:
    """Return what a song made in `request` may spend: it stops once nothing more can be heard."""
    if request is None:
        return Budget()
    return Budget(
        stopped=lambda: request.cancelled() or request.hushed(), time_left=request.time_left
    )


MIN_KEPT = 4  # the notes the start of a song needs to be sung without the rest of it
LEFT_OUT = "left_out"  # set by `_fitted`: how many notes at the end of the call are not sung
WORDS_LEFT = "words_left"  # set by `_fitted`: how many words of the lyrics found no note
MAX_LYRICS_CHARS = 1200


def _fitted(args: dict[str, Any]) -> dict[str, Any]:
    """Return the arguments with a song longer than one song may be cut to the part that fits.

    A song a little over the longest is not refused: it is sung up to its last whole word that
    fits, and the result tells the model to sing the notes left out next (`LEFT_OUT` counts
    them). With fewer than `MIN_KEPT` notes fitting it is left as it is, for `parse` to refuse.
    """
    if args.get("lyrics"):
        # The words given as one text are laid on the notes here (`score.spelled`); from then
        # on the call is its notes with their words, which is what the owner is asked about.
        laid, unsung = spelled(args["notes"], str(args["lyrics"]))
        args = {k: v for k, v in args.items() if k != "lyrics"} | {"notes": laid}
        if unsung:
            args[WORDS_LEFT] = unsung
    notes: list[dict[str, Any]] = args["notes"]
    tempo = int(args.get("tempo_bpm", DEFAULT_TEMPO))
    if not MIN_TEMPO <= tempo <= MAX_TEMPO:
        return args
    kept = fitting(notes, tempo)
    if kept == len(notes) or kept < MIN_KEPT:
        return args
    left = len(notes) - kept + int(args.get(LEFT_OUT, 0))
    return {**args, "notes": notes[:kept], LEFT_OUT: left}


def _score(args: dict[str, Any]) -> Score:
    """Return the checked score of a call's arguments, its passes within the loop's limit.

    Raises:
        OperationError: it cannot be sung as written; the message says what to change.
    """
    args = _fitted(args)
    try:
        score = parse(args["notes"], int(args.get("tempo_bpm", DEFAULT_TEMPO)))
    except ScoreError as exc:
        msg = f"nothing was sung: {exc}. Call it again with the notes corrected."
        raise OperationError(msg) from exc
    times = _times(args)
    if times > 1 and score.seconds * times > MAX_LOOP_SECONDS + 1e-9:
        msg = (
            f"nothing was sung: {times} times {score.seconds:.0f} seconds is too long, all of it "
            f"together at most {MAX_LOOP_SECONDS:.0f} seconds. Call it again with fewer times."
        )
        raise OperationError(msg)
    return score


def _times(args: dict[str, Any]) -> int:
    return int(args.get("times", 1))


def _checked(args: dict[str, Any]) -> dict[str, Any]:
    """Check the score before the owner is asked about it (the operation's `prepare`).

    A score that cannot be sung raises `_score`'s OperationError, so nobody is asked about it.
    A song too long is bound to the part of it that is sung (`_fitted`), which is what the owner
    is asked about.

    Raises:
        OperationNudgeError: a real song is named and nothing was looked up in this request;
            once, then the same call runs.
    """
    _score(args)
    request = current_request()
    if (
        str(args.get("song") or "").strip()
        and request is not None
        and Origin.WEB.value not in request.outside
        and request.refuse_once(LOOK_UP_KEY)
    ):
        # A real song with nothing read from the web in this request: the model is writing the
        # words and the tune from memory, which it cannot recall. Once; then it may sing.
        raise OperationNudgeError(LOOK_UP_FIRST)
    return _fitted(args)


def _summary(args: dict[str, Any]) -> str:
    """Return what a call sings, in words: the song's length and every word it sings."""
    try:
        score = _score(args)
    except OperationError:
        return "sing a song"  # never asked: `prepare` refuses the score first
    times = _times(args)
    often = f" {times} times" if times > 1 else ""
    return f"sing a {score.seconds:.0f}-second song{often} with these words: {score.lyrics}"


DESCRIPTION = (
    "Sing only when asked to; humming at you is no request. Write it as notes. "
    "For a real song, first look up its piano letter notes with lyrics and sing those; none "
    "found, say the tune is yours. Sing the whole song unless asked for part: a verse "
    f"a call, in order, at most {MAX_SECONDS:g} seconds and {MAX_NOTES} notes each. It plays "
    "after your words; then say a few words at most, never the lyrics again. To repeat it, "
    "write it once, set times. Sing in English, every word in Latin letters as it sounds."
)
VERSES = "one verse in each call, sung one after the other"
_NOTES_START = re.compile(r'"notes"\s*:\s*\[\s*')
_NEXT_NOTE = re.compile(r"\s*,\s*")


def _whole_notes(raw: str, at: int) -> list[tuple[int, bool]] | None:
    """Return where each whole note from `at` ends and whether its word goes on (None: no notes)."""
    decoder, going = json.JSONDecoder(), False
    ends: list[tuple[int, bool]] = []
    while len(ends) < MAX_NOTES:
        try:
            note, end = decoder.raw_decode(raw, at)
        except ValueError, RecursionError:
            break
        if not isinstance(note, dict):
            return None
        going = goes_on(cast("dict[str, Any]", note), going=going)
        ends.append((end, going))
        comma = _NEXT_NOTE.match(raw, end)
        if comma is None:
            break
        at = comma.end()
    return ends


def cut_args(raw: str) -> dict[str, Any] | None:
    """Return the arguments of a cut `sing` call up to the last note that arrived whole, or None.

    They are the model's own text, ended after a note and closed: nothing is rebuilt, so what the
    schema would refuse in a whole call it refuses here. The notes are kept up to the last one
    that ends a word, so no word is sung in half; fewer than `MIN_KEPT` are not worth a song of
    their own. A repeat count is left out, as it was meant for the whole song.
    """
    start = _NOTES_START.search(raw)
    ends = _whole_notes(raw, start.end()) if start is not None else None
    while ends and ends[-1][1]:
        ends.pop()
    if not ends or len(ends) < MIN_KEPT:
        return None
    try:
        kept = json.loads(f"{raw[: ends[-1][0]]}]}}")
    except ValueError, RecursionError:
        return None
    args = cast("dict[str, Any]", kept) if isinstance(kept, dict) else {}
    notes = args.get("notes")
    if not isinstance(notes, list) or len(cast("list[Any]", notes)) != len(ends):
        return None  # the notes found were not this call's own list
    args.pop("times", None)
    return args


PLAYS_NOW = "It plays now, after what you said."
PLAYS_FROM_CHAT = "It plays now through the voice service, and its words show in the chat window."
MIN_PART = 12  # notes: a call with fewer is a line, not a verse, and the model is told so
SHORT_PART = (
    " That was one line: a call holds a whole verse or more, all its lines together, up to "
    f"{MAX_NOTES} notes. Sing the rest of the song in as few calls as you can."
)
LOOK_UP_KEY = "sing: look the song up first"
LOOK_UP_FIRST = (
    "Nothing was sung yet: this is a real song and nothing was looked up in this request, so "
    "these words and notes are from memory, which gets them wrong. Search the web for the "
    "song's piano letter notes with lyrics, read a result, then sing those words and pitches. "
    "Only if nothing is found, call sing again and tell the owner the tune is your own."
)
SONG = "Title and artist of a real song; empty for your own."
LYRICS = (
    "The words of this part. Each note takes the next syllable; a hyphen splits a word "
    "(di-a-mond). Numbers are written in words."
)
NOTES = "The melody in order. '~' as a note's syllable holds the sound before it on to a new pitch."
NOTE = {
    "type": "object",
    "properties": {
        "syllable": {
            "type": "string",
            "maxLength": MAX_SYLLABLE_CHARS + 2,
            "description": "Only without lyrics: one word or syllable",
        },
        "pitch": {
            "type": "string",
            "pattern": PITCH_PATTERN,
            "description": "A note name with its octave, C2 to C6 (F#4, Bb3), or rest",
        },
        "beats": {
            "type": "number",
            "minimum": MIN_BEATS,
            "maximum": MAX_BEATS,
            "description": "How long it lasts, in beats (0.5, 1, 1.5)",
        },
    },
    "required": ["pitch", "beats"],
}


class SingOps:
    """The `sing` operation over a singer that is made on the first song and kept."""

    def __init__(
        self,
        singer: Callable[[], Singer],
        *,
        voice: Callable[[], str] | None = None,
        offered: Callable[[], bool] | None = None,
        plays: str = PLAYS_NOW,
    ) -> None:
        """Sing with what `singer` returns; it raises OperationError when no singer can run.

        `offered` says whether the model is offered the tool now: the chat has it only while the
        voice service runs, which plays the song (`plays` says so in the result, as the chat's
        way of playing it differs from the voice's own).
        """
        super().__init__()
        self._offered = offered
        self._plays = plays
        self._make = singer
        self._singer: Singer | None = None
        self._voice = voice
        self._singer_voice = ""
        self._lock = threading.Lock()

    def _get(self) -> Singer:
        with self._lock:
            voice = "" if self._voice is None else self._voice()
            if self._singer is None or voice != self._singer_voice:
                self._singer = self._make()
                self._singer_voice = voice
            return self._singer

    def _sing(self, args: dict[str, Any]) -> Result:
        """Check the score, render it and hand the song back to be played.

        Raises:
            OperationError: the score cannot be sung as written (the model can fix it), no
                singer can run, the request ran out of time, or the chat's voice service is gone.
            OperationStoppedError: the song was stopped before it could be played.
        """
        if self._offered is not None and not self._offered():
            # The voice service stopped after this call's tool list was made: no render for it.
            msg = "the voice service is not running, and only it can sing: singing needs the voice"
            raise OperationError(msg)
        args = _fitted(args)
        score = _score(args)
        request = current_request()
        budget = _budget(request)
        if budget.stopped():
            raise OperationStoppedError(STOPPED)
        singer = self._get()
        try:
            with request.making_sound() if request is not None else nullcontext():
                pcm, rate = singer.render(score, budget)
        except SongStoppedError as exc:
            raise OperationStoppedError(STOPPED) from exc
        except OutOfTimeError as exc:
            msg = "the request ran out of time while the song was made"
            raise OperationError(msg) from exc
        except OperationError:
            raise
        except Exception as exc:
            log.exception("the %s singer failed", singer.name)
            msg = "the singing voice failed"
            raise OperationError(msg) from exc
        if budget.stopped():  # stopped as it was finished: it is not played
            raise OperationStoppedError(STOPPED)
        seconds = pcm.size / rate
        times = _times(args)
        often = f", {times} times" if times > 1 else ""
        left = int(args.get(LEFT_OUT, 0))
        cut = (
            f" It was too long for one call, so only the first {len(score.notes)} of "
            f"{len(score.notes) + left} notes are sung: sing the other {left} in your next call."
            if left
            else ""
        )
        unsung = int(args.get(WORDS_LEFT, 0))
        if unsung:
            cut += (
                f' There were more words than notes: the lyrics after "{score.words[-1]}" '
                f"({unsung} words) are not sung yet. Sing only those, with their notes, in your "
                "next call."
            )
        if str(args.get("song") or "").strip() and len(score.notes) < MIN_PART:
            cut += SHORT_PART  # a known song sung a line a call comes out in pieces
        return Result(
            f"The song is ready: {len(score.notes)} notes, {round(seconds)} "
            f"second{'' if round(seconds) == 1 else 's'}{often}.{cut} {self._plays} "
            "If the song has more (and the owner did not ask for only a part), sing "
            "the next verse in your next call, and so on to the song's end. Once all of it is "
            "sung, say a few words at most, never the lyrics.",
            sound=Sound(pcm.tobytes(), rate, tuple(starmap(Lyric, score.timed_words)), times),
        )

    def operations(self) -> list[Operation]:
        """Return the `sing` operation."""
        return [
            Operation(
                "sing",
                DESCRIPTION,
                {
                    "type": "object",
                    "properties": {
                        "song": {"type": "string", "maxLength": 120, "description": SONG},
                        "lyrics": {
                            "type": "string",
                            "maxLength": MAX_LYRICS_CHARS,
                            "description": LYRICS,
                        },
                        "notes": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": MAX_NOTES,
                            "items": NOTE,
                            "description": NOTES,
                        },
                        "tempo_bpm": {
                            "type": "integer",
                            "minimum": MIN_TEMPO,
                            "maximum": MAX_TEMPO,
                            "default": DEFAULT_TEMPO,
                            "description": "Beats a minute.",
                        },
                        "times": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_TIMES,
                            "default": 1,
                            "description": (
                                "How many times to sing the song back to back, when asked for it "
                                "more than once or on a loop; all of it together at most "
                                f"{MAX_LOOP_SECONDS:.0f} seconds."
                            ),
                        },
                    },
                    "required": ["song", "notes"],
                    "additionalProperties": False,
                },
                self._sing,
                targets=("song",),  # the lyrics are the model's own work
                clamped=frozenset({"tempo_bpm", "times"}),
                spoken_summary=_summary,
                prepare=_checked,
                offered=self._offered,
                in_parts=VERSES,
                cut_args=cut_args,
                contained=True,
            )
        ]
