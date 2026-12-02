"""The voice loop: IDLE -> CAPTURE -> TRANSCRIBE -> THINK -> CONFIRM? -> SPEAK -> IDLE.

One thread owns the microphone and listens for the wake word while IDLE. While Jarvis works or
speaks, a watcher listens for it too (`audio.barge_in`): the owner saying it holds the speech and
the work while the request after it is heard; with one, the request in flight ends and the loop
answers the new one, and without, Jarvis goes on. A wake word that came alone is greeted aloud. A
sentence that would trigger the wake word by itself cannot be spoken over, and Jarvis's own voice
is drained from the capture once it is done. Every state has a timeout, and a request that fails is
apologised for without ending the loop.
"""

import contextlib
import functools
import itertools
import logging
import math
import os
import queue
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

import numpy as np

from jarvis import announce, modes
from jarvis.activity import research_topic, spoken_working, working_label
from jarvis.agent import Declined, Hooks, NoReason
from jarvis.audio import (
    FRAME,
    RATE,
    AudioError,
    Cue,
    KeepsDetections,
    MicPausedError,
    OverSpeech,
    is_phantom,
    keyword_tail,
    write_wav,
)
from jarvis.confirmkey import boot_clock
from jarvis.echo import OVERLAP_S, PcEcho, echo_of
from jarvis.levels import levels
from jarvis.policy import Origin, is_yes
from jarvis.schedule import missed_words, reminder_words, scheduled_request
from jarvis.sentences import MAX_SPOKEN_CHARS, split_sentences
from jarvis.shortcuts import Reach

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Iterator, Sequence

    from numpy.typing import NDArray

    from jarvis.config import AudioConfig
    from jarvis.confirmkey import ConfirmKey, Waiting
    from jarvis.operations import Sound
    from jarvis.schedule import Due, Job, Outcome
    from jarvis.wakeclips import WakeClips, WakeEnd

log = logging.getLogger(__name__)

_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_MD_EMPHASIS = re.compile(r"(\*{1,3}|`+|(?<!\w)_{1,3})(\S(?:.*?\S)?)\1(?!\w)")
_MD_LINE_MARK = re.compile(r"^\s{0,3}(?:#{1,6}|[-*+]|\d+[.)]|>)\s+", re.MULTILINE)
_NOT_SPOKEN = re.compile(r"[\U0001F000-\U0001FAFF☀-➿️‍]")
_WEB_ADDRESS = re.compile(
    r"https?://(?:www\.)?([^\s/?#)\]>]+)[^\s)\]>]*?(?=[.,;:!?]*(?:[\s)\]>]|$))"
)
_FENCE = re.compile(r"^[ \t]*(?:```|~~~).*$", re.MULTILINE)
_TABLE_RULE = re.compile(
    r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(?:\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*$", re.MULTILINE
)
_TABLE_ROW = re.compile(r"^[ \t]*\|(.+?)\|?[ \t]*$", re.MULTILINE)
# The unit signs Jarvis's own tools write after a number, as the words a voice should say: the
# speech engine spells the signs out letter by letter ("k m slash h").
_UNIT_WORDS = {
    "°C": "degrees Celsius",
    "°F": "degrees Fahrenheit",
    "°": "degrees",
    "km/h": "kilometres per hour",
    "m/s": "metres per second",
    "mph": "miles per hour",
    "mm": "millimetres",
    "km": "kilometres",
    "KB": "kilobytes",
    "MB": "megabytes",
    "GB": "gigabytes",
    "TB": "terabytes",
    "KB/s": "kilobytes per second",
    "MB/s": "megabytes per second",
    "GB/s": "gigabytes per second",
    "Mbit/s": "megabits per second",
    "Gbit/s": "gigabits per second",
}
_SIGNS = "|".join(re.escape(sign) for sign in sorted(_UNIT_WORDS, key=len, reverse=True))
# Where a figure with its unit sign ends, as lookbehinds (a lookbehind needs one width each).
_AFTER_FIGURE = (
    "|".join(f"(?<=\\d{sign})" for sign in map(re.escape, _UNIT_WORDS))
    + "|(?<=[\\d%°])|(?<=[aApP]\\.[mM]\\.)|(?<=\\d[aApP][mM])"
)
_AFTER_SPACED_FIGURE = (
    "|".join(f"(?<=\\d {sign})" for sign in map(re.escape, _UNIT_WORDS))
    + "|(?<=°[CF])|(?<=\\d [aApP][mM])"
)
_NUMBER = r"\d+(?:[.,]\d+)*"
# An en dash read "to" where a figure touches it: after a figure, a time or a unit sign, or before
# a figure or a currency sign, spaced or not (Open 9am to 5pm, $5 to $10, -5 to -3, 5 km to 10 km).
_RANGE = re.compile(
    rf"(?:{_AFTER_FIGURE})[\u2012\u2013](?=[\w$€£\u2212+-])"
    r"|(?<=[\w°%])[\u2012\u2013](?=[$€£]|[\u2212+-]?\d)"
    rf"|(?:{_AFTER_FIGURE}|{_AFTER_SPACED_FIGURE})\s?[\u2012\u2013]\s?(?=[$€£\u2212+-]?\d)"
)
# An unspaced en dash between two capitalised words (Mon to Fri, Paris to London); between plain
# words it is a pause.
_NAMES = re.compile(r"\b([A-Z][^\W\d_]*)[\u2012\u2013]([A-Z][^\W\d_]*)")
# A hyphen between two figures with a unit sign or a percent after (5-10 km, 10-20%); a date, a
# version or an address range (more than two parts) is read as written.
_FIGURE = r"\d+(?:[.,]\d+)?"  # one figure; a dotted or dashed run of them is a date or a version
_HYPHEN_RANGE = re.compile(
    rf"(?<![\w.,:/+\-\u2212$€£])({_FIGURE})-({_FIGURE})(?![.,\-]\d)"
    rf"(?=\s?(?:{_SIGNS})(?![\w/°])|%)"
)
# A dash that takes one thing from another in a sum ends in "=" (3 - 2 = 1).
_TERM = r"(?:[\d.,()]+|[A-Za-z]\b)"
_MINUS = re.compile(
    rf"(?:(?<=[\d)])|(?<=(?<![A-Za-z])[A-Za-z]))\s?[\u2012\u2013]\s?(?={_TERM}(?:\s*[-+*/\u00d7\u00f7\u2212\u2013]\s*{_TERM})*\s*=)"
)
# A long dash anywhere, or a hyphen set off by spaces between words (between numbers it is a minus).
_DASH = re.compile(r"\s*,?\s*[\u2012-\u2015]\s*|(?<=[^\d\s]),?\s+-{1,2}\s+(?=\D)")
_MINUS_BEFORE = re.compile(r"(?<!\w)(\d*)([A-Za-z])$")
_MINUS_AFTER = re.compile(r"\d*[A-Za-z](?![\w'])")
_ARROW = re.compile(r"\s*(?:\u2192|->)\s*")
_ABOUT = re.compile(r"(?<![\w/])~(?=\d)")
_ABOUT_TILDE = re.compile(r"\b(about\s+)~(?=\d)", re.IGNORECASE)
_UNIT = re.compile(rf"(?<![\w.])({_NUMBER})\s?({_SIGNS})(?![\w/°])")
_SINGULAR = re.compile(
    r"^(degree|kilometre|metre|mile|millimetre|kilobyte|megabyte|gigabyte|terabyte"
    r"|megabit|gigabit)s"
)
_QUESTION_MARKS = re.compile(r"[\[\]()`*_]")
# A currency sign before its figure: espeak-ng reads "$50" as "dollar fifty".
CENT_DIGITS = 2  # "$4.99": dollars and cents, said "4 dollars 99"
_CURRENCY_WORDS = {"$": ("dollar", "dollars"), "€": ("euro", "euros"), "£": ("pound", "pounds")}
_CURRENCY = re.compile(
    r"(?<![\w$€£])([$€£])\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
    r"(?:\s?(thousand|million|billion|trillion)\b)?(?![\d.,]\d)"
)
# What a voice spells out sign by sign: a path, a file name, a hash, an ID. A path or a file is
# said as its name's words ("~/Music/mix-2026-11-28.wav" as "mix"); a hash or an ID is left out.
# A bare file name is one of these types; "Node.js" or "Next.js" is a name, so script types count
# only inside a path.
_FILE_TYPES = (
    "wav|ogg|mp3|flac|m4a|aac|opus|py|json|yaml|yml|toml|md|txt|csv|xlsx|xls|pdf|png|jpg|jpeg"
    "|gif|webp|svg|log|sql|sh|bash|zsh|java|rb|php|html|css|lock|tar|gz|zip|db|sqlite|onnx|bin"
    "|ini|conf|cfg|xml|docx|pptx|mp4|mkv|webm|desktop|service"
)
_PATH = re.compile(
    rf"(?<![\w/~.])(?:~|\.{{1,2}})?/(?:[\w.+-]+/)*([\w+-]+(?:\.[\w+-]+)*)"
    rf"|(?<![\w/.])([\w+-]+(?:\.[\w+-]+)*)\.(?:{_FILE_TYPES})(?![\w/])",
    re.IGNORECASE,
)
_UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE)
_HASH = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}\b", re.IGNORECASE)
_NAME_WORDS = re.compile(r"[^\W\d_]+")
_LEFT_GAP = re.compile(r"[ \t]+(?=[,.;:!?])|(?<=[ \t])[ \t]+")  # where a left-out word was
_FILE_TYPE = re.compile(rf"\.(?:{_FILE_TYPES}|js|jsx|ts|tsx|mjs|rs|go|c|h|cpp)$", re.IGNORECASE)


SLEPT_S = 2.0  # the boot clock running this far ahead of the monotonic one is a suspend


def time_asleep() -> float:
    """Return how long the PC has been suspended since it booted, in seconds.

    The boot clock counts the time asleep and the monotonic clock does not (Linux).
    """
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()


def _unit_words(found: re.Match[str]) -> str:
    number, words = found.group(1), _UNIT_WORDS[found.group(2)]
    return f"{number} {_SINGULAR.sub(r'\1', words) if number == '1' else words}"


def _is_term(before: str) -> bool:
    """Whether the text ends in a letter standing for a number ("x", "3x").

    A capital counts only after no word: after a word it is a name ("Vitamin C", "Option B"),
    and a dash after it is a pause.
    """
    term = _MINUS_BEFORE.search(before)
    if term is None:
        return False
    digits, letter = term.groups()
    if digits or letter.islower():
        return True
    earlier = before[: term.start()].rstrip()
    return not earlier or not earlier[-1].isalnum()


def _pause(found: re.Match[str]) -> str:
    """Return a dash as a pause; a spaced hyphen between single-letter terms is a minus."""
    before, after = found.string[: found.start()], found.string[found.end() :]
    if "-" in found.group() and _is_term(before) and _MINUS_AFTER.match(after):
        return found.group()
    return " " if before.endswith((".", ",", ";", ":", "!", "?")) else ", "


def _money(found: re.Match[str]) -> str:
    """Return a sum of money as words after its figure.

    "$4.99" is "4 dollars 99", "$1" is "1 dollar" and "$2.5 million" is "2.5 million dollars".
    """
    one, many = _CURRENCY_WORDS[found.group(1)]
    whole, part, scale = found.group(2), found.group(3), found.group(4)
    if scale:
        figure = f"{whole}.{part}" if part else whole
        return f"{figure} {scale} {many}"
    word = one if whole == "1" else many
    if part and len(part) == CENT_DIGITS:
        return f"{whole} {word}" if part == "00" else f"{whole} {word} {part}"
    return f"{whole}.{part} {many}" if part else f"{whole} {word}"


def _named(found: re.Match[str]) -> str:
    """Return a path or a file as the words of its name, without its type."""
    name = _FILE_TYPE.sub("", found.group(1) or found.group(2) or "")
    return " ".join(_NAME_WORDS.findall(name))


def _table_row(found: re.Match[str]) -> str:
    return ", ".join(cell.strip() for cell in found.group(1).split("|") if cell.strip())


def speakable(text: str) -> str:
    """Return a reply as the words a voice can say, lines joined as sentences.

    Markdown marks, emoji, code fences and a table's rules are left out; a table row is read
    cell by cell and a web address as its site. A dash becomes a pause (between figures, or
    capitalised names, "to"; in a sum, "minus"), and a unit sign after a number its word, since
    the speech engine runs on over the first and spells out the second.
    """
    text = _MD_LINK.sub(r"\1", text[:MAX_SPOKEN_CHARS])
    text = _WEB_ADDRESS.sub(r"\1", text)
    text = _LEFT_GAP.sub("", _HASH.sub("", _UUID.sub("", _PATH.sub(_named, text))))
    text = _TABLE_RULE.sub("", _FENCE.sub("", text))
    text = _TABLE_ROW.sub(_table_row, text)
    text = _MD_LINE_MARK.sub("", text)
    for _ in range(3):
        text = _MD_EMPHASIS.sub(r"\2", text)
    text = _NOT_SPOKEN.sub("", text)
    text = _RANGE.sub(" to ", _MINUS.sub(" minus ", text))
    text = _NAMES.sub(r"\1 to \2", _HYPHEN_RANGE.sub(r"\1 to \2", text))
    text = _UNIT.sub(_unit_words, text)  # a range before its unit signs
    text = _CURRENCY.sub(_money, text)
    text = _ARROW.sub(" to ", text)
    text = _ABOUT.sub("about ", _ABOUT_TILDE.sub(r"\1", _DASH.sub(_pause, text)))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    joined = " ".join(line if line[-1] in ".!?:;," else f"{line}." for line in lines[:-1])
    return f"{joined} {lines[-1]}".strip() if lines else ""


def spoken_question(text: str) -> str:
    """Return a confirmation question as words, keeping every word of it.

    Unlike a reply, nothing is dropped: a markdown link's target is spoken too, so a name that
    hides other words behind link syntax cannot hide them from the owner being asked.
    """
    text = _QUESTION_MARKS.sub(" ", text[:MAX_SPOKEN_CHARS])
    return " ".join(_NOT_SPOKEN.sub("", text).split())


FRAME_S = FRAME / RATE
MIN_ANSWER_SPEECH_S = 0.15  # two 80 ms frames; a click or knock is usually one
# The same minimum for a request after the wake word: saying it already shows the intent, so only
# what Whisper turns into words from a click or a knock (one frame) is dropped, and a short command
# such as "stop" is not.
MIN_REQUEST_SPEECH_S = MIN_ANSWER_SPEECH_S
# A request heard without the wake word must hold more speech than a cough, a click or a word
# from the room: four 80 ms frames.
MIN_FOLLOW_UP_SPEECH_S = 0.3
# The frames kept from before speech is detected, the detected one included: 320 ms of lead, so
# a soft first sound the detector was not yet sure of is not cut off.
PRE_ROLL_FRAMES = 5
# The wake word's tail is kept only when speech follows it within this many frames (160 ms):
# then the request was said straight after the wake word and may start inside the tail.
TAIL_GAP_FRAMES = 2
WAKE_DEDUPE_S = 2.0
# How long the owner has to start a request after the wake word said over Jarvis's speech, which
# is held meanwhile: with no request by then, the reply goes on from the sentence it cut. LiveKit
# Agents resumes after the same 2 s (`false_interruption_timeout`).
RESUME_AFTER_S = 2.0
# With `audio.barge_in_mode = "speech"`, this much unbroken speech in the microphone while Jarvis
# speaks holds the speech as the wake word does; the frames heard stay the start of the request.
BARGE_SPEECH_S = 0.5
# Trailing silence after which a request is transcribed early, while the end of speech is still
# waited for (`audio.end_silence_s`); the result is used only when nothing more was said.
EARLY_AFTER_S = 0.3
PC_ECHO_WAIT_S = 2 * FRAME_S  # give the PC wake detector two frames to catch up to the mic
SCREEN_GRACE_S = 10.0  # no screen check starts this soon after a request, speech or a line
SCREEN_LOCK_CACHE_S = 5.0  # how long the answer to "is the screen locked" is kept
PAUSED_POLL_S = 1.0  # how often a paused PC-audio watcher looks whether Jarvis was resumed
SCREEN_LOCK_MAX_S = 60.0  # the longest it is kept while the screen stays locked (it doubles)
SORRY_INTERNAL = "Something went wrong on my side, so that request stopped."
NO_SPEECH = "no speech"  # why a capture that timed out before any speech ended
END_OF_SPEECH = "end of speech"  # why a capture that ended on trailing silence ended
WAKING = "One moment, waking up."
STILL_WAITING = "Still loading the model."
# After the first working line (`audio.working_line_s`), the seconds from one line to the next
# while still nothing was said: lines at 3, 23 and 63 s by default, three at most in a request
# (the owner, 2026-12-02: closer lines said nothing new).
PROGRESS_AGAIN_S = (20.0, 40.0)
# The answers to a question that are lost, not a no: the question is asked once more, after
# these words ({source} is the PC audio source).
ASKED_AGAIN: dict[NoReason, str] = {
    NoReason.NO_ANSWER: "I didn't hear an answer.",
    NoReason.TOO_SHORT: "I didn't catch that.",
    NoReason.UNTRANSCRIBED: "I couldn't make that out.",
    NoReason.PC_SPEECH: "I heard speech from {source} over your answer.",
}
# Said instead when the work has not changed since the last line.
STILL_LINES = ("Still working on it.", "This one is taking a while.")
PRESS_KEY = "Only the confirm key allows it, not a spoken yes."
# The key takes no wait while another question waits for it or a stray press held it off.
KEY_HELD_OFF = "The confirm key isn't ready, so nothing was done. Ask again in half a minute."


class State(StrEnum):
    """Where the loop is."""

    IDLE = "idle"
    CAPTURE = "capture"
    TRANSCRIBE = "transcribe"
    THINK = "think"
    CONFIRM = "confirm"
    SPEAK = "speak"
    FOLLOW_UP = "follow-up"  # listening for a request without the wake word after a reply
    NO_MIC = "no-mic"  # the microphone's capture ended on its own; waiting to reopen it


# A wake word alone is greeted aloud, never the same way twice running, and the request after it
# is taken without another wake word. Heard in PC audio (the owner's choice, 2026-11-28), a bare
# wake word is greeted at once; at the microphone the chime plays at once and the greeting follows
# when nothing is said for `audio.wake_greeting_s` (the owner, 2026-12-01: too little was said aloud
# when Jarvis heard its name, so an owner who waited after it thought it had not heard).
GREETINGS = (
    "Yes?",
    "Hi.",
    "I'm listening.",
    "Go ahead.",
    "Listening.",
    "Yes, go ahead.",
    "Here. What do you need?",
    "Hi, I'm listening.",
)
PC_PROMPT_WAIT_S = 10.0
MAX_PC_REQUESTS = 16  # bound the RAM held by requests from outside the microphone


class _Mic(Protocol):
    def frames(self) -> Iterator[NDArray[np.int16]]: ...
    def drain(self) -> None: ...


class _PcAudio(Protocol):
    def sessions(
        self,
    ) -> Generator[Generator[NDArray[np.int16]]]: ...
    def drain(self) -> None: ...


class _Wake(Protocol):
    def heard(self, frame: NDArray[np.int16]) -> bool: ...
    def reset(self) -> None: ...


@runtime_checkable
class _Leads(Protocol):
    """A wake word heard late (the Azure helper), which keeps the audio up to its detection.

    That audio starts `audio.AZURE_LEAD_BACK` before the keyword ended.
    """

    def after_wake(self) -> list[NDArray[np.int16]]: ...


class _SpeechRun:
    """Tell when the owner has spoken `BARGE_SPEECH_S` without a break; keep what they said."""

    def __init__(self, vad: _Vad, threshold: float) -> None:
        super().__init__()
        self._vad = vad
        self._threshold = threshold
        self._needed = max(1, round(BARGE_SPEECH_S / FRAME_S))
        self.frames: list[NDArray[np.int16]] = []

    def reset(self) -> None:
        self._vad.reset()
        self.frames = []

    def clear(self) -> None:
        """Break the run (Jarvis stopped speaking): what was heard is no longer a start."""
        self.frames = []

    def heard(self, frame: NDArray[np.int16]) -> bool:
        """Add `frame`; True once the run of speech is long enough (its frames are `frames`)."""
        if self._vad.speech_probability(frame) < self._threshold:
            self.frames = []
            return False
        self.frames.append(frame)
        return len(self.frames) >= self._needed


def _with_lead(
    wake: object, frames: Iterator[NDArray[np.int16]]
) -> tuple[Iterator[NDArray[np.int16]], int]:
    """Return `frames` after those a late wake word kept, and how many of those are its keyword."""
    lead = wake.after_wake() if isinstance(wake, _Leads) else []
    return itertools.chain(lead, frames), keyword_tail(lead)


class _Hearing(Protocol):
    @property
    def wants(self) -> bool: ...
    def feed(self, frame: NDArray[np.int16]) -> None: ...
    def forget(self) -> None: ...
    def forget_recall(self) -> None: ...


class _Vad(Protocol):
    def speech_probability(self, frame: NDArray[np.int16]) -> float: ...
    def reset(self) -> None: ...


class _Responder(Protocol):
    def handle(
        self,
        text: str,
        hooks: Hooks,
        origin: Origin = Origin.OWNER_SPEECH,
        *,
        steered_by: Collection[str] = (),
        scheduled: bool = False,
    ) -> str: ...


class _Audit(Protocol):
    def record(self, event: str, **fields: object) -> None: ...


class Watching(Protocol):
    """Screen watches (`pc/watch.py`): whether one is due, and the checks that make lines to say."""

    def ready(self) -> bool:
        """Whether a check is due now (cheap: asked between audio frames)."""
        ...

    def check_due(self, stop: Callable[[], bool]) -> list[str]:
        """Make the checks that are due, dropping one when `stop()` turns true; return the lines."""
        ...

    @property
    def written_lines(self) -> list[str]:
        """The last check's lines as they read written (with PIDs and exact seconds), in order."""
        ...


@dataclass(slots=True)
class _Screens:
    """The screen watches' checks as the loop runs them: what they said, and the one in progress."""

    watching: Watching
    lines: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])  # said, written
    thread: threading.Thread | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    activity: int = 0  # counts what is not idleness: a wake word, a request, a line said
    active_at: float = -math.inf  # when the last of them happened (the loop's clock)
    locked_at: float = -math.inf  # when the screen lock was last asked about, and what it said
    locked: bool = False
    locked_for: float = SCREEN_LOCK_CACHE_S  # how long that answer is kept


class _Speaker(Protocol):
    @property
    def busy(self) -> bool: ...
    @property
    def interruptible(self) -> bool: ...
    def say(self, text: str) -> None: ...
    def queue(self, text: str, *, track_reply: bool = False) -> None: ...
    def queue_sound(
        self,
        pcm: bytes,
        rate: int,
        lyrics: Sequence[tuple[float, float, str]] = (),
        times: int = 1,
    ) -> None: ...
    def wait(self) -> None: ...
    def hush(self) -> None: ...
    def hold(self) -> None: ...
    def resume(self) -> None: ...
    def take_heard(self) -> list[str]: ...
    def take_first_audio(self) -> float | None: ...
    def chime(self, kind: Cue = "listening", started: Callable[[], None] | None = None) -> None: ...


@dataclass(frozen=True, slots=True)
class PcListener:
    """A second ear on what the PC plays (Discord by default), with its own wake word and VAD."""

    audio: _PcAudio
    wake: _Wake
    vad: _Vad
    hearing: _Hearing | None = None  # what `pc_audio_listen` hears, fed every frame read


@dataclass(frozen=True, slots=True)
class Utterance:
    """Captured speech, or why there is none."""

    samples: NDArray[np.int16] | None
    reason: str
    speech_s: float = 0.0  # how long the VAD rated the audio as speech


@dataclass(slots=True)
class _Window:
    """What the follow-up window has seen so far."""

    woke_at: float | None = None  # when the wake word was heard in it
    slept: bool = False  # the PC slept meanwhile
    read: int = 0  # frames read since it opened


@dataclass(frozen=True, slots=True)
class _PcRequest:
    samples: NDArray[np.int16] | None  # None: the wake word came alone, so Jarvis asks
    wake_at: float
    generation: int  # the listening period that heard this request
    answered: threading.Event | None = None  # set once that answer has been said


@dataclass(slots=True)
class _PcCapture:
    generation: int
    blocked: bool = False


@dataclass(slots=True)
class _MicWake:
    at: float
    echoed: bool = False
    outcome: WakeEnd = "cut_off"  # how it ended, for its clip; set once known to be otherwise


@dataclass(frozen=True, slots=True)
class _PcBeside:
    """What PC audio did around a microphone request, for its agent call and audit (#86)."""

    overlap: bool  # PC audio played, held the wake word or was captured within `OVERLAP_S`
    wake_gap_s: float | None  # from PC audio's last wake word to this request's; None: none
    echo: str  # what the signal check found: "echo", "none" or "not_run"

    @property
    def played(self) -> bool:
        """Whether the speakers played the request: the signal check found it in PC audio."""
        return self.echo == "echo"


class EarlyTranscript:
    """Transcribes a request at its last pause, while the end of speech is still waited for.

    `pause` is `capture_utterance`'s `on_pause`: it starts a transcription unless one is still
    running (at most one at a time) or the speech so far is too short for a request (`begin`).
    `settle` keeps the result for the capture only when the request ended on the silence of the
    pause it was made at; `take` hands it over once. Whatever is not taken is never used, so a
    request gets one transcript: this one or its own.
    """

    def __init__(self, transcribe: Callable[[NDArray[np.int16]], str]) -> None:
        """Transcribe with `transcribe`, which may raise `AudioError`."""
        super().__init__()
        self._transcribe = transcribe
        self._min_speech_s = 0.0
        self._may_start: Callable[[], bool] = lambda: True
        self._lock = threading.Lock()
        self._last: object | None = None  # the capture's last pause, told apart by identity
        self._run: tuple[object, threading.Thread, list[str | AudioError]] | None = None
        self._ready: NDArray[np.int16] | None = None  # the capture the result belongs to

    def begin(self, min_speech_s: float, may_start: Callable[[], bool] = lambda: True) -> None:
        """Start a capture whose request needs at least `min_speech_s` of speech.

        `may_start` is asked at a pause before a transcription starts; False holds it back.
        What an earlier capture left (a result never taken, a run that ended) goes now.
        """
        with self._lock:
            self._min_speech_s, self._last, self._may_start = min_speech_s, None, may_start
            self._ready = None
            if self._run is not None and not self._run[1].is_alive():
                self._run = None

    def pause(self, samples: NDArray[np.int16], speech_s: float) -> None:
        """Start transcribing `samples`, the speech so far, unless one runs or it is too short.

        Nor when the capture's `may_start` (`begin`) says the speech may not be a request yet.
        """
        with self._lock:
            self._last = pause = object()
            running = self._run is not None and self._run[1].is_alive()
            if running or speech_s < self._min_speech_s:
                return
            may_start = self._may_start
        if not may_start():  # asked outside the lock: it may take a moment
            return
        with self._lock:
            if self._last is not pause or (self._run is not None and self._run[1].is_alive()):
                return
            out: list[str | AudioError] = []
            thread = threading.Thread(
                target=self._work, args=(samples, out), name="jarvis-stt-early", daemon=True
            )
            self._run = (pause, thread, out)
            thread.start()

    def _work(self, samples: NDArray[np.int16], out: list[str | AudioError]) -> None:
        try:
            out.append(self._transcribe(samples))
        except AudioError as exc:
            out.append(exc)

    def settle(self, heard: Utterance) -> None:
        """Keep the early result for `heard` when nothing was said after the pause it is from."""
        with self._lock:
            run = self._run
            ended = heard.reason == END_OF_SPEECH and heard.samples is not None
            self._ready = (
                heard.samples if ended and run is not None and run[0] is self._last else None
            )
            self._last = None

    def wait_out(self) -> None:
        """Wait for a transcription still running, so another one does not start beside it."""
        with self._lock:
            run = self._run
        if run is not None:
            run[1].join()

    def take(self, samples: NDArray[np.int16]) -> str | None:
        """Return the early transcript of `samples`, waiting for it; None when there is none.

        A transcription made for other speech is waited out and dropped, so two never run at
        once.
        """
        with self._lock:
            run, ready = self._run, self._ready
            self._run = self._ready = None
        if run is None:
            return None
        run[1].join()
        if ready is not samples or not run[2] or isinstance(run[2][0], AudioError):
            return None  # a failed early run: the request is transcribed again on its own
        return run[2][0]


def _same_wake(first: float | None, second: float) -> bool:
    return first is not None and abs(first - second) <= WAKE_DEDUPE_S


@dataclass(slots=True)
class _Pause:
    """Tells `capture_utterance`'s `on_pause` once in each run of trailing silence."""

    call: Callable[[NDArray[np.int16], float], None] | None
    end_s: float  # the silence that ends the request: no pause is told then
    told: bool = False

    def after(self, silent_s: float, kept: list[NDArray[np.int16]], speech_s: float) -> None:
        if not silent_s:
            self.told = False
        elif self.call is not None and not self.told and EARLY_AFTER_S <= silent_s < self.end_s:
            self.told = True
            self.call(np.concatenate(kept), speech_s)


def capture_utterance(  # ruff: ignore[too-many-arguments] - the capture's settings and its pause hook
    frames: Iterator[NDArray[np.int16]],
    vad: _Vad,
    cfg: AudioConfig,
    *,
    lead_frames: int = 0,
    wake_window_s: float = 0.0,
    on_pause: Callable[[NDArray[np.int16], float], None] | None = None,
) -> Utterance:
    """Collect speech until trailing silence, a no-speech timeout or the length cap.

    Speech starts at a probability of `vad_threshold` and goes on while it stays above
    `vad_exit_threshold`, so a breath or a soft syllable inside a sentence is not silence. Only
    frames at the entry threshold count toward `speech_s`. The first `lead_frames` frames are the
    wake word's own tail: they neither start the request nor count as its speech, and are kept
    only when the request starts within `TAIL_GAP_FRAMES` after them, so a pause after the wake
    word is waited out like the silence before any other request. Otherwise up to
    `PRE_ROLL_FRAMES` from before speech are kept, none of them the tail's. When speech
    starts immediately, keep listening through `wake_window_s` before ending on silence,
    since that first speech may still be the wake phrase.

    `on_pause` is told the speech so far, and its `speech_s`, each time trailing silence first
    reaches `EARLY_AFTER_S` (and before it ends the request), so the request can be transcribed
    while the end is still being waited for. When the request then ends on that silence, nothing
    was said after the last pause it was told of.
    """
    vad.reset()
    kept: list[NDArray[np.int16]] = []
    recent: list[tuple[int, NDArray[np.int16]]] = []
    started = False
    silent_s = 0.0
    waited_s = 0.0
    speech_s = 0.0
    earliest_end_s = 0.0
    pause = _Pause(on_pause, cfg.end_silence_s)
    exit_threshold = cfg.vad_exit_threshold
    for number, frame in enumerate(frames):
        probability = vad.speech_probability(frame)
        speech = probability >= cfg.vad_threshold and number >= lead_frames
        if speech:
            speech_s += FRAME_S
        if not started:
            recent.append((number, frame))
            if number >= lead_frames + TAIL_GAP_FRAMES:  # too late for the tail to be kept
                del recent[:-PRE_ROLL_FRAMES]
            if number >= lead_frames:  # the wait starts once the wake word has ended
                waited_s += FRAME_S
            if speech:
                started = True
                tail_kept = number < lead_frames + TAIL_GAP_FRAMES
                earliest_end_s = wake_window_s if tail_kept else 0.0
                first = 0 if tail_kept else max(lead_frames, number + 1 - PRE_ROLL_FRAMES)
                kept.extend(f for n, f in recent if n >= first)
            elif waited_s >= cfg.no_speech_timeout_s:
                return Utterance(None, NO_SPEECH)
            continue
        kept.append(frame)
        silent_s = 0.0 if probability >= exit_threshold else silent_s + FRAME_S
        pause.after(silent_s, kept, speech_s)
        if silent_s >= cfg.end_silence_s and (number + 1) * FRAME_S >= earliest_end_s:
            return Utterance(np.concatenate(kept), END_OF_SPEECH, speech_s)
        if len(kept) * FRAME_S >= cfg.max_utterance_s:
            return Utterance(np.concatenate(kept), "length cap", speech_s)
    return Utterance(np.concatenate(kept) if kept else None, "stream ended", speech_s)


def _no_request(heard: Utterance) -> str:
    """Say why a capture after the wake word holds no request."""
    if heard.samples is None:
        return heard.reason
    return f"{heard.speech_s:.2f} s of speech is too little"


def keep_for_debugging(samples: NDArray[np.int16]) -> Path | None:
    """Save the owner's utterance when `JARVIS_DEBUG_AUDIO_DIR` is set, readable by the owner only.

    Debugging never gets in the way of a request: a folder that cannot be written is logged.
    """
    folder = os.environ.get("JARVIS_DEBUG_AUDIO_DIR", "")
    if not folder:
        return None
    path = Path(folder) / f"utterance-{time.time_ns()}.wav"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".utterance-") as handle:
            write_wav(handle, samples)
            handle.flush()
            os.link(handle.name, path, follow_symlinks=False)
    except OSError as exc:
        log.warning("could not keep the utterance for debugging: %s", exc)
        return None
    log.info("saved the utterance to %s", path)
    return path


class VoiceLoop:
    """Runs the listen-think-speak cycle until stopped."""

    _asking_confirmation = False
    _work_wake_at = 0.0
    _greeted = ""  # the last greeting a bare wake word got
    _pc_wake_at: float | None = None  # when PC audio last held the wake word
    _reply_origin: Origin | None = None  # origin of a request being answered aloud
    _state = State.IDLE
    _outcome: Outcome | None = None  # how the agent said the last request ended
    # A request heard over Jarvis's held speech, and how long hearing it took.
    _barged_request: tuple[NDArray[np.int16], float] | None = None

    def __init__(  # ruff: ignore[too-many-arguments, too-many-positional-arguments, too-many-statements] - collaborators, each a test seam
        self,
        agent: _Responder,
        mic: _Mic,
        wake: _Wake,
        vad: _Vad,
        speaker: _Speaker,
        cfg: AudioConfig,
        transcribe: Callable[[NDArray[np.int16]], str],
        prewarm: Callable[[], object] = lambda: None,
        pc: PcListener | None = None,
        *,
        transcribe_answer: Callable[[NDArray[np.int16]], str] | None = None,
        names: Sequence[str] = (),
        language: Callable[[], str] = lambda: "",
        clock: Callable[[], float] = boot_clock,
        pc_retry_s: float = 1.0,
        dictating: Callable[[], bool | None] = lambda: False,
        meeting: Callable[[], bool] = lambda: False,
        media_playing: Callable[[], bool | None] = lambda: False,
        audit: _Audit | None = None,
        paused: Callable[[], bool] = lambda: False,
        until_resumed: Callable[[], None] = lambda: None,
        reopen: Callable[[], bool] | None = None,
        locked: Callable[[], bool] = lambda: False,
        asleep_s: Callable[[], float] = time_asleep,
        after_sleep: Callable[[], None] = lambda: None,
        keys: ConfirmKey | None = None,
        due: Callable[[], Sequence[Due]] = tuple,
        ran: Callable[[Job, Outcome], None] = lambda _job, _outcome: None,
        begin: Callable[[Job], bool] = lambda _job: True,
        schedule_ready: Callable[[], bool] = lambda: True,
        watching: Watching | None = None,
        notices: Callable[[], list[str]] = list,
        clips: WakeClips | None = None,
    ) -> None:
        """Wire the loop to its parts.

        `pc` also takes requests heard in PC audio. `transcribe_answer` hears a yes or no to a
        confirmation (by default `transcribe`; give one without a vocabulary hint, so the
        hint cannot turn noise into words). `names` are the assistant's names, allowed beside
        a yes. `clock` times wake words for telling one request heard twice from two.
        `dictating` says whether the owner's own dictation is recording or transcribing, and None
        when that is not known: a wake word heard meanwhile is ignored (and said to `audit`), and
        no follow-up is taken (also while the answer is unknown). `meeting` says whether a Voxtype
        meeting is running, which blocks follow-ups too. Both must answer at once: they are asked
        on this thread. `media_playing` says whether another program plays audio (None when not
        known); no follow-up is taken then either, as what it plays is not the owner speaking to
        Jarvis. `paused` says whether
        `jarvis pause` let go of the microphone: a request in flight then ends without an
        apology, and PC audio is not listened to; `until_resumed` returns once it is over.
        `reopen` starts the microphone again after its capture ended on its own (PipeWire
        restarted, the microphone unplugged) and answers False once Jarvis is stopping; without
        it, that end ends the loop. While `locked` is true, a wake word or a PC request is
        ignored (it is asked only then). `asleep_s` is how long the PC has slept since boot: when
        it grows, the loop listens afresh and calls `after_sleep`. `keys` is the confirm key a
        `strong` action waits for (`jarvis confirm`); without it such an action is refused.
        `due` takes the reminders and scheduled requests whose time came (`JobStore.take_due`);
        it is asked between every two frames, so it must be cheap. What it gives waits while the
        owner dictates or a meeting runs, and `ran` keeps how each one went (`JobStore.note`); one
        that `begin` says was cancelled meanwhile is not run (`JobStore.begin`, which also notes
        the others started).
        `watching` makes the screen watches' checks, one at a time on a thread of their own, only
        while the loop is idle (nothing said or heard, not dictating or paused); the lines they
        make are said between requests.
        `clips` keeps the audio of each microphone wake and how it ended (`audio.keep_wake_clips`);
        a wake PC audio heard too is never kept.
        """
        super().__init__()
        if clips is not None and isinstance(wake, KeepsDetections):
            wake.keep_audio()
        self._clips = clips
        self._agent = agent
        self._mic = mic if clips is None else clips.tap(mic, self._forget_wake_audio, dictating)
        self._wake = wake
        self._vad = vad
        self._speaker = speaker
        self._cfg = cfg
        self._transcribe = transcribe
        self._transcribe_answer = transcribe_answer or transcribe
        self._early = EarlyTranscript(transcribe)
        self._prewarm = prewarm
        self._pc = pc
        self._names = tuple(names)
        self._language = language  # the language replies are in: its yes words count too
        self._clock = clock
        self._pc_retry_s = pc_retry_s
        self._dictating = dictating
        self._meeting = meeting
        self._media_playing = media_playing
        self._audit = audit
        self._paused = paused
        self._until_resumed = until_resumed
        self._reopen = reopen
        self._locked = locked
        self._keys = keys
        self._due, self._ran, self._begin = due, ran, begin
        self._schedule_ready = schedule_ready
        self._notices = notices  # the voice service's own lines to say, between requests
        self._screens = None if watching is None else _Screens(watching)
        self._due_failed = False  # the last look at the due jobs failed (logged once)
        self._held: list[tuple[Due, float]] = []  # due jobs waiting for dictation to end, and when
        self._held_notices: list[str] = []  # the service's own lines, waiting the same way
        self._asleep_s = asleep_s
        self._after_sleep = after_sleep
        self._asleep = asleep_s()  # the sleep seen so far
        self._muted = False  # `jarvis hush` came during this request: say nothing more
        self._answered = False  # the last request was the owner's and was answered by voice
        self._said_nothing = False  # the last reply had no words, or the owner asked for quiet
        self._should_stop: Callable[[], bool] = lambda: False
        self._pc_heard: queue.Queue[_PcRequest] = queue.Queue(maxsize=MAX_PC_REQUESTS)
        self._pc_queued_at: float | None = None
        self._pc_generation = 0  # advanced when a pause or suspend invalidates captures
        self._pc_woke = threading.Event()
        self._pc_capture_at: float | None = None  # wake already being captured directly
        self._pc_captured_at: float | None = None  # when the last PC capture ended
        # The PC audio kept to compare microphone requests with (#86).
        self._pc_echo = None if pc is None else PcEcho(clock)
        self._mic_wake: _MicWake | None = None
        self._pc_speech = 0  # PC speech frames heard while waiting for an answer
        self._chiming: threading.Thread | None = None
        self._cue_at: float | None = None  # when the wake chime's player started (`clock`)
        # Listens while Jarvis works or speaks, with the event that ends it (one per watcher).
        self._watcher: tuple[threading.Thread, threading.Event] | None = None
        # `_hearing` is held while the wake watcher holds the speech to hear whether a request
        # follows: the agent waits at its next step meanwhile, so nothing is done under a stop.
        self._watch_lock, self._hearing = threading.Lock(), threading.Lock()
        self._barged_at: float | None = None  # when the owner spoke over Jarvis
        self._making = False  # an operation is making a sound: listen for the wake word
        self._first_words: float | None = None
        # The working line (`audio.working_line_s`): said under `_words_lock`, which also guards
        # the first words, so it is never queued after the answer's.
        self._words_lock = threading.Lock()
        self._work_label: str | None = None  # what the request is doing, from its audit events
        self._work_topic = ""  # what the request's first search looked for, said while researching
        # A line about waiting was said, or a question asked: Jarvis has spoken, so the working
        # line is not.
        self._told = False
        self._progress: list[str] = []  # the working lines said in this request
        self._progress_at = 0.0  # when the last of them was said (`time.monotonic`)
        self._progress_on = False  # this request may say working lines at all
        self.state = State.IDLE

    @property
    def state(self) -> State:
        """Where the loop is."""
        return self._state

    @state.setter
    def state(self, state: State) -> None:
        """Move the loop to `state`, and audit the move (`voice_state`), never any words.

        The chat follows the whole spoken process from these: the wake word heard, the words
        being made out, the answer, a question, speech, the follow-up window, and back to idle,
        which ends it however the request ended.
        """
        if state is self._state:
            return
        self._state = state
        if self._audit is not None:
            origin = self._reply_origin
            self._audit.record(
                "voice_state", state=state.value, **({"origin": origin.value} if origin else {})
            )

    def _mark_idle(self) -> None:
        """Say the loop is idle even if it already was, ending any line an earlier run left."""
        self._state = State.CAPTURE  # any other state, so the move to idle is audited
        self.state = State.IDLE

    def _chime(self, kind: Cue = "listening", started: Callable[[], None] | None = None) -> None:
        try:
            self._speaker.chime(kind, started)
        except Exception:
            log.exception("could not play the chime")

    def _listening_chime(self) -> None:
        """Play the wake chime and keep when its player started, for `voice_timing`."""

        def started() -> None:
            self._cue_at = self._clock()

        self._chime("listening", started)

    def _begin_speaking(self) -> None:
        chiming, self._chiming = self._chiming, None
        if chiming is not None:
            chiming.join()
        self.state = State.SPEAK
        self._watch()

    def _watch(self) -> None:
        """Start the wake watcher for an active request unless barge-in is off.

        A watcher whose thread ended (its microphone read failed) is replaced, so speaking over
        Jarvis works again for the rest of the request.
        """
        if self._cfg.barge_in:
            with self._watch_lock:
                if self._watcher is None or not self._watcher[0].is_alive():
                    done = threading.Event()
                    watcher = threading.Thread(
                        target=self._watch_speech, args=(done,), name="jarvis-barge-in", daemon=True
                    )
                    self._watcher = (watcher, done)
                    watcher.start()

    def _watch_work(self) -> None:
        if not self._cancelled():
            # Let a reply or a confirmation that is ready immediately take the microphone first.
            # Frames stay queued so a wake heard during that first frame is still available.
            self._work_wake_at = time.monotonic() + FRAME_S
            self.state = State.THINK
            self._watch()

    @contextlib.contextmanager
    def _making_sound(self) -> Generator[None]:
        """Listen for the wake word while an operation makes a sound (the `making_sound` hook).

        A song takes a while to make with nothing playing meanwhile; spoken over with a request,
        the request in flight is cancelled, which stops it being made, and the new one is taken.
        """
        self._making = True
        self._watch()
        try:
            yield
        finally:
            self._making = False

    def _watch_speech(self, done: threading.Event) -> None:
        """Listen for the wake word while Jarvis works or speaks; on it, hear what follows.

        The loop joins the watcher before taking the microphone for an answer to a question,
        or for the next request.
        """
        try:
            self._listen_while_working(done)
        except AudioError:
            log.warning("the microphone stopped while Jarvis was speaking")
        except Exception:
            log.exception("listening while speaking failed")

    def _listen_while_working(self, done: threading.Event) -> None:
        self._wake.reset()
        run = self._speech_run()
        frames = self._mic.frames()
        while not done.is_set():
            speaking = self._speaker.busy
            thinking = (
                bool(self._work_wake_at)
                and not self._asking_confirmation
                and time.monotonic() >= self._work_wake_at
            )
            if not (speaking or thinking or self._making):
                done.wait(0.02)
                continue
            frame = next(frames, None)
            if frame is None or done.is_set():
                return
            if not self._speaker.interruptible:
                continue
            speaking = self._speaker.busy
            if not speaking and self._asking_confirmation:
                continue
            if self._held_on_speech(run, frame, frames, speaking=speaking):
                return
            woke = self._heard_over_speech(frame) if speaking else self._wake.heard(frame)
            if woke and self._stopped_by_wake(frames, speaking=speaking):
                return

    def _stopped_by_wake(self, frames: Iterator[NDArray[np.int16]], *, speaking: bool) -> bool:
        """Act on a wake word heard while Jarvis works or speaks; True when listening is over."""
        wake_at = self._clock()
        if self._direct_pc_wake(wake_at) or self._echo_over_owner_reply(wake_at):
            return False
        self._keep_clip(wake_at)
        if not self._asking_confirmation:
            # Spoken to while it speaks or works, Jarvis stops to listen: with a request, it
            # answers that; without, it goes on.
            if self._hold_for_request(frames, wake_at, speaking=speaking):
                return True
            self._wake.reset()
            return False
        self._barged_at = wake_at
        log.info("wake word while %s: stopping to listen", "speaking" if speaking else "working")
        self._speaker.hush()
        return True

    def _speech_run(self) -> _SpeechRun | None:
        """Return the watch for speech over Jarvis's voice, with `barge_in_mode = "speech"`."""
        if self._cfg.barge_in_mode != "speech":
            return None
        run = _SpeechRun(self._vad, self._cfg.vad_threshold)
        run.reset()
        return run

    def _held_on_speech(
        self,
        run: _SpeechRun | None,
        frame: NDArray[np.int16],
        frames: Iterator[NDArray[np.int16]],
        *,
        speaking: bool,
    ) -> bool:
        """Hold Jarvis's speech on a run of the owner's speech over it; True with a request.

        `audio.barge_in_mode = "speech"`: what was said is the start of the request, heard as one
        said after the wake word over the speech (`_hold_for_request`), and the model reads it as
        said over the reply. A question being asked is answered as before, not held, and nothing is
        held while another program plays audio, whose voices reach the microphone too. With no
        request after the run, the reply goes on.
        """
        if run is None:
            return False
        if not speaking or self._asking_confirmation:
            run.clear()
            return False
        if not run.heard(frame):
            return False
        lead = run.frames
        run.reset()
        if self._media_playing() is True:
            # Voices in a video or a call reach the microphone too: only the wake word holds then.
            log.info("speech over Jarvis while other audio plays: not held")
            return False
        if self._hold_for_request(frames, self._clock(), lead=lead):
            return True
        self._wake.reset()
        return False

    def _hold_for_request(
        self,
        frames: Iterator[NDArray[np.int16]],
        wake_at: float,
        *,
        speaking: bool = True,
        lead: Sequence[NDArray[np.int16]] | None = None,
    ) -> bool:
        """Hold the speech and hear the request said over it; True when there is one.

        With a request, the request in flight ends and the one heard is answered next; without
        one (nothing said within `RESUME_AFTER_S`, or too little), the speech goes on from the
        sentence it cut, as it does when the microphone fails meanwhile. `lead` is speech that
        already held it (`_held_on_speech`), kept as the request's start. Meanwhile the agent
        waits at its next step (`_cancelled_once_heard`). When the owner's dictation starts
        meanwhile, it takes what was said, and Jarvis says nothing more of this request.
        """
        started = time.perf_counter()
        heard: Utterance | Literal["failed"] | None = "failed"
        try:
            with self._hearing:
                try:
                    self._speaker.hold()
                    log.info(
                        "%s while %s: holding to listen",
                        "wake word" if lead is None else "speech",
                        "speaking" if speaking else "working",
                    )
                    heard = self._hear_over_held(frames, lead)
                finally:
                    # Speech that held it is not yet a request: a cough or a word to someone
                    # else lets the reply go on; more speech after it makes it one.
                    held_by = len(lead) * FRAME_S if lead is not None else 0.0
                    self._take_held_request(
                        heard, wake_at, time.perf_counter() - started, held_by=held_by
                    )
                    if self._barged_request is None:  # else `handle_wake` ends its clip
                        self._end_held_clip(heard, wake_at)
        finally:  # the agent goes on now, and sees the request to stop if there is one
            if self._barged_request is not None or heard is None:
                self._speaker.hush()
            else:
                why = _no_request(heard) if isinstance(heard, Utterance) else "microphone failed"
                what = "wake" if lead is None else "speech over Jarvis"
                log.info("%s without a request (%s): going on", what, why)
                self._speaker.resume()
        return self._barged_request is not None

    def _end_held_clip(self, heard: Utterance | Literal["failed"] | None, wake_at: float) -> None:
        """End the clip of a wake whose held speech brought no request."""
        if heard is None:  # dictation took what was said: its audio is dictation
            self._drop_clip(wake_at)
        else:
            self._end_clip("no_request" if isinstance(heard, Utterance) else "cut_off", wake_at)

    def _take_held_request(
        self,
        heard: Utterance | Literal["failed"] | None,
        wake_at: float,
        capture_s: float,
        *,
        held_by: float = 0.0,
    ) -> None:
        """Keep a request heard over held speech to be answered next; mute after dictation.

        `held_by` is the speech that held it (`_held_on_speech`), which does not count toward it.
        """
        if isinstance(heard, Utterance) and heard.samples is not None:
            if heard.speech_s - held_by >= MIN_REQUEST_SPEECH_S:
                self._barged_request = (heard.samples, capture_s)
                self._barged_at = wake_at
        elif heard is None:
            self._muted = True

    def _hear_over_held(
        self,
        frames: Iterator[NDArray[np.int16]],
        spoken: Sequence[NDArray[np.int16]] | None = None,
    ) -> Utterance | None:
        """Hear a request while the speech is held; None when the owner's dictation took it.

        `spoken` is speech that held it, the start of the request; else the wake word's lead.
        """
        threading.Thread(target=self._prewarm, name="jarvis-prewarm", daemon=True).start()
        chiming = threading.Thread(target=self._chime, name="jarvis-chime", daemon=True)
        chiming.start()
        started = time.perf_counter()
        if spoken is None:
            lead_frames, lead = _with_lead(self._wake, frames)
        else:
            lead_frames, lead = itertools.chain(spoken, frames), 0
        held_s = len(spoken) * FRAME_S if spoken is not None else 0.0  # not yet a request
        dictated = [False]

        def until_dictation() -> Iterator[NDArray[np.int16]]:
            for frame in lead_frames:
                if self._dictating() is True:
                    dictated[0] = True
                    return
                yield frame

        timeout_s = min(self._cfg.no_speech_timeout_s, RESUME_AFTER_S)
        cfg = self._cfg.model_copy(update={"no_speech_timeout_s": timeout_s})
        heard = self._capture_request(
            until_dictation(), cfg, lead=lead, min_speech_s=MIN_REQUEST_SPEECH_S + held_s
        )
        chiming.join()
        if dictated[0]:
            self._note_dictation_ignored(
                "a request said over Jarvis", reason="dictation started mid-request"
            )
            return None
        log.debug("heard over the held speech in %.2f s", time.perf_counter() - started)
        return heard

    def _echo_over_owner_reply(self, wake_at: float) -> bool:
        """Give the PC stream a chance to identify a mic wake as an echo before stopping speech."""
        if self._pc is None or self._reply_origin is not Origin.OWNER_SPEECH:
            return False
        self._pc_woke.clear()
        if not _same_wake(self._pc_wake_at, wake_at):
            self._pc_woke.wait(PC_ECHO_WAIT_S)
        return _same_wake(self._pc_wake_at, wake_at)

    def _heard_over_speech(self, frame: NDArray[np.int16]) -> bool:
        wake = self._wake
        return wake.heard_over_speech(frame) if isinstance(wake, OverSpeech) else wake.heard(frame)

    def _note_closest_miss(self) -> None:
        """Log the best wake score Jarvis's speech drowned, so a missed barge-in can be told."""
        if not isinstance(self._wake, OverSpeech):
            return
        missed = self._wake.closest_miss()
        if missed is not None and self._barged_at is None:
            log.info("no wake word while speaking; the closest was %s", missed)

    def _end_speaking(self) -> None:
        """Wait for the speech to finish (or be spoken over), then put the mic back to rest.

        A failed speech raises the speaker's `AudioError` once the mic is back to rest.
        """
        try:
            self._speaker.wait()
        finally:
            with self._watch_lock:
                watching = self._watcher
                if watching is not None:
                    watcher, done = watching
                    done.set()
                    watcher.join()
                    self._watcher = None
            if watching is not None:
                self._note_closest_miss()
            if self._barged_at is None:
                # Jarvis's own voice is in what the mics heard meanwhile; after a barge-in the
                # owner's request follows the wake word, so nothing is dropped then.
                self._mic.drain()
                self._wake.reset()
                if self._pc is not None and not self._cfg.pc_audio_apps:
                    self._pc.audio.drain()

    def _silent(self) -> bool:
        """Whether this request may say nothing more: spoken over, hushed or paused."""
        return self._barged_at is not None or self._muted or self._paused()

    def _speak(self, words: str) -> None:
        if self._silent():
            return
        self._begin_speaking()
        self._speaker.queue(words)
        if self._silent():  # spoken over or hushed while it was being queued
            self._speaker.hush()
        self._end_speaking()

    def _note_first_words(self) -> None:
        with self._words_lock:
            if self._first_words is None:
                self._first_words = time.perf_counter()

    def _note_told(self) -> None:
        """Note that Jarvis said a line or asked a question, so the working line is not said."""
        with self._words_lock:
            self._told = True

    def _work_event(self, entry: dict[str, object]) -> None:
        """Keep what the request is doing, for the working line (the agent's `recorded` hook)."""
        label = working_label(entry)
        if label is not None:
            self._work_label = label
        if not self._work_topic:
            self._work_topic = research_topic(entry)

    def _say_working(self) -> None:
        """Queue progress without changing the request state or taking the microphone."""
        try:
            chiming = self._chiming
            if chiming is not None:
                chiming.join()
            self._queue_working()
        except Exception:
            log.exception("could not say what the request is doing")

    def _queue_working(self) -> None:
        """Queue only if the request has stayed quiet and still accepts speech.

        A line that would repeat the one before says the work goes on instead (`STILL_LINES`).
        """
        with self._words_lock:
            if len(self._progress) > len(PROGRESS_AGAIN_S) or not self._still_quiet():
                return
            line = speakable(spoken_working(self._work_label, self._work_topic))
            if line in self._progress:
                line = STILL_LINES[min(len(self._progress), len(STILL_LINES)) - 1]
                if self._work_topic and line == STILL_LINES[0]:
                    line = speakable(f"Still researching {self._work_topic}.")
            self._progress.append(line)
            self._progress_at = time.monotonic()
            self._speaker.queue(line)
            if self._silent():  # spoken over or hushed while it was being queued
                self._speaker.hush()

    def _still_quiet(self) -> bool:
        """Whether nothing was said or asked in this request and it still accepts speech."""
        return (
            self._first_words is None
            and not self._told
            and not self._asking_confirmation
            and not self._silent()
            and not self._speaker.busy
        )

    def _started_slow(self, op: str) -> None:
        """Say what a slow operation does as it starts (the agent's `started_slow` hook).

        Only for a request that may say working lines (`_working_timer`).
        """
        if not self._progress_on:
            return
        label = working_label({"event": "tool_call", "op": op})
        if label is not None:
            self._work_label = label
        self._say_working()

    def _progress_ladder(self, done: threading.Event) -> None:
        """Say the working lines while the request stays quiet, until `done` is set.

        Each is due its gap after the request began or the last line said, whichever is later,
        so a line said when a slow operation started puts the next one back.
        """
        began = time.monotonic()
        for gap in (self._cfg.working_line_s, *PROGRESS_AGAIN_S):
            while True:
                left = max(began, self._progress_at) + gap - time.monotonic()
                if left <= 0:
                    break
                if done.wait(left):
                    return
            self._say_working()
            began = time.monotonic()

    def _utter(self, text: str) -> None:
        """Queue part of a reply while the agent works on (the agent's `speak` hook)."""
        words = speakable(text)
        if not words or self._silent():
            return
        self._note_first_words()
        self._begin_speaking()
        for sentence in split_sentences(words):
            self._speaker.queue(sentence, track_reply=True)
        if self._silent():  # spoken over or hushed while these were being queued
            self._speaker.hush()

    def _play(self, sound: Sound) -> None:
        """Queue a sound an operation made (a song) after the reply's words (the `play` hook).

        It plays like speech: spoken over with the wake word, ended by `jarvis hush`, and not
        played at all while paused or after a hush.
        """
        if self._silent():
            return
        self._note_first_words()
        self._begin_speaking()
        self._speaker.queue_sound(sound.pcm, sound.rate, sound.lyrics, sound.times)
        if self._silent():  # spoken over or hushed while it was being queued
            self._speaker.hush()

    def _hush(self) -> None:
        """Drop the reply's words not heard yet (the agent's `hush` hook)."""
        self._speaker.hush()
        if self.state is State.SPEAK:
            self.state = State.THINK

    def _asked_quiet(self) -> None:
        """Note that the owner asked for silence (the agent's `quiet` hook): no follow-up."""
        self._note_told()
        self._said_nothing = True

    @property
    def paused(self) -> bool:
        """Whether Jarvis is paused (`jarvis pause`): it holds no microphone and no model."""
        return self._paused()

    @property
    def pc_echo(self) -> PcEcho | None:
        """The PC audio kept to compare microphone requests with; None without PC audio (#86)."""
        return self._pc_echo

    def _cancelled(self) -> bool:
        return self._should_stop() or self._paused() or self._barged_at is not None

    def _cancelled_once_heard(self) -> bool:
        """Say whether the request must stop, once a request said over the speech is heard out.

        It is the agent's `cancelled` hook: while the wake watcher holds the speech to hear
        whether a request follows the wake word, the agent waits here, so it takes no step under
        a request to stop. Only the agent's own thread calls it, never the wake watcher.
        """
        with self._hearing:
            return self._cancelled()

    def hush(self) -> None:
        """Stop speaking now (`jarvis hush`, from another thread).

        The request in flight carries on but says nothing more; the next one speaks again. The
        loop's state is left to the loop's own thread.
        """
        self._muted = True
        self._speaker.hush()

    def _say(self, text: str) -> None:
        self._speak(speakable(text))

    def _try_say(self, text: str) -> None:
        try:
            self._say(text)
        except Exception:
            log.exception("could not say %r", text)

    def _cue(self, text: str) -> None:
        """Say a line while the agent works, then let the loop carry on thinking."""
        self._note_told()
        self._try_say(text)
        if self.state is State.SPEAK:
            self._watch_work()

    def _confirm(self, question: str) -> bool | Declined:
        """Ask the owner; anything but a clear spoken yes, a failure included, is no."""
        self._note_told()
        try:
            return self._ask(question)
        except AudioError as exc:
            log.warning(
                "the microphone failed while the answer was awaited (%s); counting it as no", exc
            )
            return Declined(NoReason.MIC_LOST)
        except Exception:
            log.exception("the confirmation failed; counting it as no")
            return Declined(NoReason.FAILED)
        finally:
            self._watch_work()

    def _ask(self, question: str) -> bool | Declined:
        """Ask, and once more when the answer was lost; the second answer stands.

        An answer that never came, was too short, could not be made out or had PC audio speaking
        over it is not the owner's no. The whole question is said again, and its answer is heard
        under the same rules as the first.
        """
        answer = self._ask_once(spoken_question(question), last=False)
        if isinstance(answer, Declined) and answer.reason in ASKED_AGAIN:
            log.info("the answer was lost (%s); asking once more", answer.reason.value)
            if self._audit is not None:  # the `confirmation` event carries the second answer
                self._audit.record("confirmation_asked_again", reason=answer.reason.value)
            again = ASKED_AGAIN[answer.reason].format(source=self._cfg.pc_audio_source)
            answer = self._ask_once(f"{again} {spoken_question(question)}", last=True)
        return answer

    def _ask_once(self, words: str, *, last: bool) -> bool | Declined:
        heard_out = self._said_in_full(words)
        if self._barged_at is not None:
            log.info("the owner spoke over the question; counting it as no")
            return Declined(NoReason.SPOKEN_OVER)
        if not heard_out:
            log.info(
                "the question was not heard out (hushed, paused or not played); counting it as no"
            )
            return Declined(NoReason.NOT_HEARD)
        return self._hear_answer(last=last)

    def _said_in_full(self, words: str) -> bool:
        """Speak a question; True only if it played to its end, unhushed and unpaused."""
        self._asking_confirmation = True
        try:
            self._speak(words)
        except AudioError:
            log.warning("the question could not be played; counting it as no", exc_info=True)
            return False
        finally:
            self._asking_confirmation = False
        return not self._silent()

    def _capture_answer(self, cfg: AudioConfig) -> Utterance | None:
        """Listen for the answer to a question; None when the PC slept meanwhile (a no)."""
        slept = [False]

        def awake() -> Iterator[NDArray[np.int16]]:
            for frame in self._mic.frames():
                if self._slept():
                    slept[0] = True
                    return
                yield frame

        heard = capture_utterance(awake(), self._vad, cfg)
        if slept[0]:
            log.info("the PC slept while the answer was awaited; counting it as no")
            return None
        return heard

    def _hear_answer(self, *, last: bool) -> bool | Declined:
        """Hear the answer; `last` says a lost one is not asked for again, so it is said why."""
        pc_speech = self._pc_speech
        self.state = State.CONFIRM
        heard = self._answer_text()
        if isinstance(heard, Declined):
            return heard
        answer, samples = heard
        log.info("confirmation answer: %r", answer)
        blocks = self._pc is not None and self._cfg.confirm_blocks_on_pc_speech
        # Checked before the words: an answer that is PC audio through the speakers may hold a
        # yes. The owner's own voice counts whatever PC audio did meanwhile (owner, 2026-12-02).
        if blocks and self._pc_speech != pc_speech and not self._own_voice(samples):
            log.info("PC audio held speech while waiting for the answer; not counting it")
            if last:
                self._try_say(
                    f"I heard speech from {self._cfg.pc_audio_source} over your answer,"
                    " so nothing was done."
                )
            return Declined(NoReason.PC_SPEECH)
        if not is_yes(answer, self._names, self._language()):
            return Declined(NoReason.SAID_NO)
        return True

    def _own_voice(self, samples: NDArray[np.int16]) -> bool:
        """Whether an answer heard while PC audio spoke is not that audio played back (`echo_of`).

        A check that cannot run cannot clear the answer.
        """
        echo = self._pc_echo
        if echo is None:
            return False
        try:
            found = echo_of(samples, echo.snapshot())
        except Exception:
            log.exception("the echo check of the answer failed; it does not count")
            return False
        log.info("answer echo check: %s", "echo" if found.echo else "none")
        return not found.echo

    def _answer_text(self) -> tuple[str, NDArray[np.int16]] | Declined:
        """Hear the answer and transcribe it, or say why there is nothing that could be a yes."""
        cfg = self._cfg.model_copy(update={"no_speech_timeout_s": self._cfg.confirm_window_s})
        heard = self._capture_answer(cfg)
        if heard is None:
            return Declined(NoReason.SLEPT)
        if heard.samples is None:
            # Only a timeout ends a capture with nothing heard; otherwise the mic stream ended.
            gone = heard.reason != NO_SPEECH
            return Declined(NoReason.MIC_LOST if gone else NoReason.NO_ANSWER)
        if heard.speech_s < MIN_ANSWER_SPEECH_S:
            # Whisper turns a short noise into "Okay." or "Yes."; a spoken yes is longer.
            log.info("the answer held %.2f s of speech; too little for a yes", heard.speech_s)
            return Declined(NoReason.TOO_SHORT)
        try:
            self._early.wait_out()  # one speech-to-text run at a time
            words = self._transcribe_answer(heard.samples)
        except AudioError:
            return Declined(NoReason.UNTRANSCRIBED)
        return (words, heard.samples) if words.strip() else Declined(NoReason.UNTRANSCRIBED)

    def _confirm_key(self, question: str, action: str) -> bool | Declined:
        """Ask about one exact action and wait for the confirm key; anything else is no."""
        self._note_told()
        try:
            return self._await_key(question, action)
        except AudioError as exc:
            log.warning("the microphone failed while waiting for the confirm key (%s); no", exc)
            return Declined(NoReason.MIC_LOST)
        except Exception:
            log.exception("waiting for the confirm key failed; counting it as no")
            return Declined(NoReason.FAILED)
        finally:
            self._watch_work()

    def _await_key(self, question: str, action: str) -> bool | Declined:
        """Speak the question, then wait for the key while still listening for the wake word.

        Whatever ends the wait first decides: a press the key took before it (so what `jarvis
        confirm` printed holds), else no. The wait's own time runs on the key's clock.
        """
        keys = self._keys
        if keys is None:
            return Declined(NoReason.NO_KEY)
        heard_out = self._said_in_full(f"{spoken_question(question)} {PRESS_KEY}")
        if self._barged_at is not None:
            log.info("the owner spoke over the confirm key question; counting it as no")
            return Declined(NoReason.SPOKEN_OVER)
        if not heard_out:
            log.info("the confirm key question was not heard out; counting it as no")
            return Declined(NoReason.NOT_HEARD)
        waiting = keys.arm(action, question, self._cfg.confirm_key_s)
        if waiting is None:
            self._try_say(KEY_HELD_OFF)
            return Declined(NoReason.KEY_HELD_OFF)
        self.state = State.CONFIRM
        why = "failed"
        try:
            why = self._wait_for_key(keys, waiting)
        finally:
            approved = keys.disarm(waiting, why)
        self._wake.reset()
        return approved

    def _wait_for_key(self, keys: ConfirmKey, waiting: Waiting) -> str:
        """Read the mic until the key is pressed or the wait ends; return what ended it."""
        self._wake.reset()
        pc_speech = self._pc_speech
        for frame in self._mic.frames():
            if waiting.pressed.is_set():
                return "pressed"
            if self._silent():
                return "hushed, paused or spoken over"
            if not keys.open(waiting):
                return "no longer waiting (timed out, pressed too soon or cancelled)"
            if self._wake.heard(frame):
                wake_at = self._clock()
                if self._direct_pc_wake(wake_at):
                    continue
                log.info("the wake word while waiting for the confirm key; counting it as no")
                self._barged_at = wake_at  # what follows it is the next request
                if self._pc_speech == pc_speech:  # else PC audio may be what said it
                    self._keep_clip(wake_at)
                return "the wake word"
        return "the microphone ended"

    def _serve(self, request: Callable[[], None] | None) -> None:
        """Run one request, then each one the owner starts by speaking over Jarvis or follows on.

        A failure is logged and apologised for, and the loop carries on; one that came from a
        lost microphone or speaker is not apologised for.
        """
        while request is not None:
            self._answered = False
            self._muted = False
            self._note_activity()
            try:
                request()
            except MicPausedError:
                log.info("the request ended: Jarvis was paused")
            except AudioError as exc:  # the microphone or speaker is gone: an apology helps nobody
                log.warning("the request ended: %s", exc)
            except Exception:
                log.exception("the request failed")
                if not self._cancelled():
                    self._try_say(SORRY_INTERNAL)
            finally:
                self.state = State.IDLE
                self._note_activity()
            request = self._next_request()
        self._end_clip("cut_off")  # a wake whose request was dropped

    def _next_request(self) -> Callable[[], None] | None:
        """Return the request that follows the last one: spoken over it, or in the follow-up."""
        barged_at, self._barged_at = self._barged_at, None
        barged, self._barged_request = self._barged_request, None
        if self._should_stop() or self._paused():
            return None
        if barged_at is not None:
            if self._ignored_while_locked("a request spoken over Jarvis"):
                return None
            if self._ignored_while_dictating("a request spoken over Jarvis"):
                return None
            return functools.partial(self.handle_wake, barged_at, barged, barged_in=True)
        follow_up = self._follow_up()
        if follow_up is not None and self._ignored_while_locked("a follow-up request"):
            return None  # asked once one was heard, so a lock during the window counts too
        return follow_up

    def _follow_up(self) -> Callable[[], None] | None:
        """Listen for `follow_up_s` after a spoken reply; return the request heard, if any.

        Only after a reply to the owner's own voice has finished playing, and never while the
        owner dictates (speech in the window then is dictation, not a request) or another
        program plays audio (sung lyrics, a video, a call). A pause ends the
        window, and nothing heard in it is taken once Jarvis is paused. Speech heard while
        PC audio also held speech is dropped, as it may be a voice from the PC. Speech too short
        for a request (a cough, a click) is dropped untranscribed and the window listens on for
        the rest of its time. The wake word inside the window starts a request the usual way.
        """
        window_s = self._cfg.follow_up_s
        if (
            window_s <= 0
            or not self._answered
            or self._pc_capture_at is not None
            or not self._pc_heard.empty()
        ):
            return None
        if self._using_voxtype():
            log.info("no follow-up: the owner is dictating or in a meeting")
            return None
        if self._over_audio():
            log.info("no follow-up: other audio is playing, or that is not known")
            return None
        self.state = State.FOLLOW_UP
        pc_speech = self._pc_speech
        started = time.perf_counter()
        try:
            woke_at, samples = self._listen_for_follow_up(window_s)
        finally:
            # What the window heard (it may be PC audio) leads no later wake's clip.
            self._forget_wake_audio()
            self.state = State.IDLE
        if woke_at is not None:
            log.info("wake word in the follow-up window")
            return functools.partial(self.handle_wake, woke_at)
        if samples is None or not self._keeps_follow_up(pc_speech):
            return None
        log.info("follow-up request without the wake word")
        return functools.partial(
            self._answer,
            samples,
            Origin.OWNER_SPEECH,
            capture_s=time.perf_counter() - started,
            follow_up=True,
            commands=Reach.MULTI_WORD,
        )

    def _listen_for_follow_up(
        self, window_s: float
    ) -> tuple[float | None, NDArray[np.int16] | None]:
        """Listen through the window; return when the wake word was heard, or the request heard.

        Speech too short for a request is dropped, and the rest of the window listened to. A
        sleep of the PC ends the window: it counts audio frames, which stand still meanwhile.
        """
        window = _Window()
        pc_speech = self._pc_speech
        self._wake.reset()
        while (left_s := window_s - window.read * FRAME_S) > 0:
            cfg = self._cfg.model_copy(update={"no_speech_timeout_s": left_s})
            heard = self._capture_request(
                self._window_frames(window),
                cfg,
                min_speech_s=MIN_FOLLOW_UP_SPEECH_S,
                may_start=lambda: self._may_follow_up(pc_speech),
            )
            if window.slept:
                log.info("the PC slept in the follow-up window; it is over")
                return None, None
            if window.woke_at is not None:
                if self._pc_speech == pc_speech:  # else PC audio may be what said it
                    self._keep_clip(window.woke_at)
                return window.woke_at, None
            if heard.samples is None:
                return None, None
            if heard.speech_s >= MIN_FOLLOW_UP_SPEECH_S:
                return None, heard.samples
            log.info("dropped %.2f s of speech in the follow-up window: too short", heard.speech_s)
        return None, None

    def _capture_request(
        self,
        frames: Iterator[NDArray[np.int16]],
        cfg: AudioConfig,
        *,
        lead: int = 0,
        min_speech_s: float,
        may_start: Callable[[], bool] = lambda: True,
    ) -> Utterance:
        """Capture a request at the microphone, transcribing it early when it may (`may_start`)."""
        early = self._early if self._cfg.transcribe_early else None
        if early is not None:
            early.begin(min_speech_s, may_start)
        heard = capture_utterance(
            frames,
            self._vad,
            cfg,
            lead_frames=lead,
            on_pause=None if early is None else early.pause,
        )
        if early is not None:
            early.settle(heard)
        if self._pc_echo is not None and heard.samples is not None:
            # What PC audio played up to now, for the request's echo check (`_beside_pc`).
            self._pc_echo.keep_for(heard.samples)
        return heard

    def _window_frames(self, window: _Window) -> Iterator[NDArray[np.int16]]:
        """The mic's frames until the window is stopped, paused, slept through or woken."""
        for frame in self._mic.frames():
            if self._should_stop() or self._paused():
                return
            if self._slept():  # the frame count stood still while the PC slept
                window.slept = True
                return
            if self._wake.heard(frame):
                window.woke_at = self._clock()
                return
            window.read += 1
            yield frame

    def _may_follow_up(self, pc_speech: int) -> bool:
        """Whether speech in the follow-up window may still be a request, asked without a log line.

        Speech that will be dropped is not sent to speech-to-text early (`EarlyTranscript`).
        """
        return not (
            self._should_stop()
            or self._paused()
            or self._using_voxtype()
            or self._over_audio()
            or self._pc_speech != pc_speech
        )

    def _keeps_follow_up(self, pc_speech: int) -> bool:
        """Whether speech heard in the follow-up window may be taken as a request.

        `pc_speech` is the PC speech count when the window opened.
        """
        if self._should_stop():
            return False
        if self._paused():
            log.info("dropped a follow-up: Jarvis was paused meanwhile")
            return False
        if self._using_voxtype():
            log.info("dropped a follow-up: the owner started dictating or a meeting")
            return False
        if self._over_audio():
            log.info("dropped a follow-up: other audio started playing")
            return False
        if self._pc_speech != pc_speech:
            log.info("dropped a follow-up: PC audio held speech meanwhile")
            return False
        return True

    def handle_wake(
        self,
        wake_at: float | None = None,
        heard: tuple[NDArray[np.int16], float] | None = None,
        *,
        barged_in: bool = False,
    ) -> None:
        """Capture one request after the wake word (heard at `wake_at`) and answer it.

        `heard` is a request already heard over Jarvis's held speech, and how long that took.
        A request that began as a `barged_in` over Jarvis's own speech takes no plain command:
        "Jarvis, stop" there means stop talking.
        """
        commands = Reach.NONE if barged_in else Reach.ANY
        wake_at = self._clock() if wake_at is None else wake_at
        wake = _MicWake(wake_at)
        self._mic_wake = wake
        self._cue_at = None  # set by this request's own chime, if it gets one
        if _same_wake(self._pc_wake_at, wake_at):
            wake.echoed = True
        try:
            if heard is None:
                self._capture_mic(wake_at, commands)
            else:
                samples, capture_s = heard
                self._answer(
                    samples,
                    Origin.OWNER_SPEECH,
                    wake_at=wake_at,
                    capture_s=capture_s,
                    commands=commands,
                )
        finally:
            self._mic_wake = None
            self._end_clip(wake.outcome, wake_at)

    def _capture_mic(self, wake_at: float, commands: Reach = Reach.NONE) -> None:
        threading.Thread(target=self._prewarm, name="jarvis-prewarm", daemon=True).start()
        # The chime plays while the request is already being heard: words said right after the
        # wake word are kept. Measured: Silero rates the chime far below speech, and it does not
        # change what Whisper hears even at full level over the first words.
        self._cue_at = None
        self._chiming = threading.Thread(
            target=self._listening_chime, name="jarvis-chime", daemon=True
        )
        self._chiming.start()
        self.state = State.CAPTURE
        started = time.perf_counter()
        frames, lead = _with_lead(self._wake, self._mic.frames())
        greet_s = self._cfg.wake_greeting_s
        greets = 0 < greet_s < self._cfg.no_speech_timeout_s
        first = self._cfg.model_copy(update={"no_speech_timeout_s": greet_s}) if greets else None
        heard = self._hear_request(frames, lead, first or self._cfg)
        if greets and heard is not None and heard.samples is None and heard.reason == NO_SPEECH:
            if self._heard_on_pc(wake_at):
                # PC audio said it too (a video): no greeting, the rest of the usual wait.
                rest = self._cfg.model_copy(
                    update={"no_speech_timeout_s": self._cfg.no_speech_timeout_s - greet_s}
                )
                heard = self._hear_request(self._mic.frames(), 0, rest)
            else:
                # The wake word came alone and the owner is waiting to be answered: say so
                # aloud, then hear the request without another wake word. Words begun as the
                # greeting starts are drained with its echo.
                log.info("a wake word came alone: greeting")
                self._greet()
                if self._silent():  # spoken over: the loop takes the new wake word
                    self.state = State.IDLE
                    return
                self.state = State.CAPTURE
                started = time.perf_counter()
                heard = self._hear_request(self._mic.frames(), 0, self._cfg)
        if heard is None:
            self.state = State.IDLE
            return
        if heard.samples is None or heard.speech_s < MIN_REQUEST_SPEECH_S:
            log.info("wake without a request (%s)", _no_request(heard))
            self._note_wake_end("no_request")
            if self._cfg.heard_cue and not self._heard_on_pc(wake_at) and not self._silent():
                self._chime("dropped")  # the owner hears that nothing was taken
            self.state = State.IDLE
            return
        self._answer(
            heard.samples,
            Origin.OWNER_SPEECH,
            wake_at=wake_at,
            capture_s=time.perf_counter() - started,
            commands=commands,
        )

    def _hear_request(
        self, frames: Iterator[NDArray[np.int16]], lead: int, cfg: AudioConfig
    ) -> Utterance | None:
        """Hear a request at the microphone; None when dictation or sleep took it."""
        dictated = [False]
        slept = [False]

        def until_dictation() -> Iterator[NDArray[np.int16]]:
            for frame in frames:
                if self._dictating() is True:
                    dictated[0] = True
                    return
                if self._slept():
                    slept[0] = True
                    return
                yield frame

        heard = self._capture_request(
            until_dictation(), cfg, lead=lead, min_speech_s=MIN_REQUEST_SPEECH_S
        )
        if dictated[0] or self._dictating() is True:
            # The owner's own dictation started meanwhile: what was said is going into it.
            self._note_dictation_ignored(
                "a request being captured", reason="dictation started mid-request"
            )
            if self._mic_wake is not None:  # what its clip holds may be dictation
                self._drop_clip(self._mic_wake.at)
            return None
        if slept[0]:
            log.info("the PC slept after the wake word; dropping the request and listening afresh")
            return None
        return heard

    def _greet(self) -> None:
        """Answer a wake word that came alone, never with the same words twice running."""
        self._greeted = secrets.choice([line for line in GREETINGS if line != self._greeted])
        self._try_say(self._greeted)

    def _heard_on_pc(self, wake_at: float) -> bool:
        mic = self._mic_wake
        return (mic is not None and mic.at == wake_at and mic.echoed) or _same_wake(
            self._pc_wake_at, wake_at
        )

    def note_pc_wake(self, wake_at: float) -> None:
        """Note PC audio held the wake word at `wake_at`: a microphone wake then is not kept."""
        self._pc_wake_at = wake_at
        self._pc_woke.set()
        mic = self._mic_wake
        if mic is not None and _same_wake(mic.at, wake_at):
            mic.echoed = True
        if self._clips is not None:  # a wake PC audio heard too is not kept
            self._clips.drop(functools.partial(_same_wake, wake_at))

    def _keep_clip(self, wake_at: float) -> None:
        """Hold the audio of a microphone wake for its clip.

        Never one PC audio heard too, nor one while the owner dictates: that audio is dictation.
        """
        clips, wake = self._clips, self._wake
        if clips is None or not isinstance(wake, KeepsDetections) or self._dictating() is True:
            return
        detection = wake.take_detection()
        if detection is None:
            return
        clips.heard(wake_at, detection)
        # Asked once it is held: a PC wake noted after this drops it itself (`note_pc_wake`).
        if self._heard_on_pc(wake_at):
            self._drop_clip(wake_at)

    def _drop_clip(self, wake_at: float) -> None:
        """Forget, unwritten, the clip of the wake at `wake_at`."""
        if self._clips is not None:
            self._clips.drop(lambda at: at == wake_at)

    def _forget_wake_audio(self) -> None:
        """Drop the audio the detector kept, so that it leads no later wake's clip."""
        if isinstance(self._wake, KeepsDetections):
            self._wake.forget_audio()

    def _note_wake_end(self, outcome: WakeEnd) -> None:
        """Note how the microphone wake whose request is being handled ends, for its clip."""
        if self._mic_wake is not None:
            self._mic_wake.outcome = outcome

    def _end_clip(self, outcome: WakeEnd, wake_at: float | None = None) -> None:
        """End the clip of the wake at `wake_at` (None: every clip still open)."""
        if self._clips is not None:
            self._clips.end(outcome, wake_at)

    def _taken_as(self, origin: Origin, wake_at: float | None, beside: _PcBeside | None) -> Origin:
        """Return the origin a request is answered as: PC audio when PC audio said it too."""
        if origin is not Origin.OWNER_SPEECH:
            return origin
        if wake_at is not None and self._heard_on_pc(wake_at):
            log.info("the wake word was also in PC audio; treating the request as PC audio")
        elif beside is not None and beside.played:
            log.info("the speakers played this request; treating it as PC audio")
            if wake_at is not None:  # as a wake PC audio heard too, its clip is not kept
                self._drop_clip(wake_at)
        else:
            return origin
        self._reply_origin = Origin.PC_AUDIO
        return Origin.PC_AUDIO

    def _beside_pc(self, samples: NDArray[np.int16], wake_at: float | None) -> _PcBeside | None:
        """Say what PC audio did around a microphone request; None when it is not listened to.

        The request is compared with the PC audio kept when its capture ended (`echo_of`), or,
        for one not captured here, with what is kept now. A check that fails leaves the request
        as it was, says it did not run, and marks it as beside PC audio: it was not cleared.
        """
        echo = self._pc_echo
        if echo is None:
            return None
        now = self._clock()
        began = wake_at if wake_at is not None else now - samples.size / RATE
        since = began - OVERLAP_S
        pc_wake_at, captured_at = self._pc_wake_at, self._pc_captured_at
        overlap = self._pc_capture_at is not None or any(
            at is not None and at >= since for at in (echo.sound_at, pc_wake_at, captured_at)
        )
        gap = None if pc_wake_at is None else round(began - pc_wake_at, 2)
        try:
            found = echo_of(samples, echo.taken_for(samples))  # held no longer than this check
        except Exception:
            log.exception("the echo check failed; the request stays as heard, beside PC audio")
            return _PcBeside(overlap=True, wake_gap_s=gap, echo="not_run")
        log.info(
            "echo check: %s (peak %.1f, share %.2f, lag %.3f s); PC audio within %g s: %s",
            "echo" if found.echo else "none",
            found.peak,
            found.share,
            found.lag_s,
            OVERLAP_S,
            overlap,
        )
        return _PcBeside(overlap, gap, "echo" if found.echo else "none")

    def _answer(  # ruff: ignore[too-many-arguments] - the capture's timing and how it was heard
        self,
        samples: NDArray[np.int16],
        origin: Origin,
        *,
        wake_at: float | None = None,
        capture_s: float = 0.0,
        follow_up: bool = False,
        commands: Reach = Reach.NONE,
    ) -> None:
        """Transcribe one captured request and speak the agent's reply.

        A `follow_up` request (heard without the wake word) that cannot be made out is dropped
        without a word: it may not have been meant for Jarvis. `commands` is how far the way it
        was heard lets it take a plain command (`Hooks.commands`).
        """
        self._reply_origin = origin
        try:
            self._reply(
                samples,
                origin,
                wake_at=wake_at,
                capture_s=capture_s,
                follow_up=follow_up,
                commands=commands,
            )
        finally:
            self._reply_origin = None

    def _reply(  # ruff: ignore[too-many-arguments] - the capture's timing and how it was heard
        self,
        samples: NDArray[np.int16],
        origin: Origin,
        *,
        wake_at: float | None,
        capture_s: float,
        follow_up: bool = False,
        commands: Reach = Reach.NONE,
    ) -> None:
        beside = self._beside_pc(samples, wake_at) if origin is Origin.OWNER_SPEECH else None
        if (
            self._cfg.heard_cue
            and not follow_up
            and origin in {Origin.OWNER_SPEECH, Origin.PC_AUDIO}
        ):
            # Taken: a soft falling chime while the request is made out and answered, so the
            # owner is not left wondering whether it was heard. Speech waits for it to end. Not
            # in the follow-up window, where speech that cannot be made out is dropped without
            # a sound. A request heard in PC audio gets it too, and so does one the microphone
            # heard from PC audio's wake word (owner, 2026-12-02; before, neither did).
            self._chiming = threading.Thread(
                target=self._chime, args=("heard",), name="jarvis-chime", daemon=True
            )
            self._chiming.start()
        self.state = State.TRANSCRIBE  # after the chime starts: the move is written to the log
        log.debug("levels: %s", levels(samples).summary())
        started = heard_at = time.perf_counter()
        heard_mono = time.monotonic()
        self._speaker.take_first_audio()  # a greeting before the request is not its answer
        try:
            early = self._early.take(samples)
            text = self._transcribe(samples) if early is None else early
        except AudioError as exc:
            log.warning("transcription failed: %s", exc)
            if origin is Origin.OWNER_SPEECH and not follow_up:
                self._say("I couldn't make that out.")
                self._answered = True
            return
        stt_s = time.perf_counter() - started
        origin = self._taken_as(origin, wake_at, beside)
        from_owner = origin is Origin.OWNER_SPEECH
        recording = keep_for_debugging(samples) if from_owner else None
        if is_phantom(text) or (not text and not from_owner):
            log.info("ignored a phantom or empty transcript: %r", text)
            self._note_wake_end("no_request")
            return
        if not text:
            self._note_wake_end("no_request")
            if not follow_up:
                self._say("I didn't catch that.")
                self._answered = True
            return
        log.info("heard (%s): %r", origin.value, text)
        started = time.perf_counter()
        agent_s = self._think(
            text,
            origin,
            input_recording="" if recording is None else recording.name,
            pc_audio_at=wake_at if origin is Origin.PC_AUDIO else None,
            commands=commands,
            beside=beside,
        )
        if not (self._cancelled() or self._muted):
            self._note_wake_end("answered")
        # A reply that said nothing (the owner asked for quiet) opens no follow-up window.
        self._answered = (
            from_owner and not self._cancelled() and not self._muted and not self._said_nothing
        )
        first = self._first_words
        first_audio = self._speaker.take_first_audio()
        spoken_s = time.perf_counter() - started
        log.debug(
            "timing: capture %.2f s, transcription %.2f s, first words after %s, agent %.2f s, "
            "done speaking after %.2f s",
            capture_s,
            stt_s,
            "-" if first is None else f"{first - started:.2f} s",
            agent_s,
            spoken_s,
        )
        if from_owner:
            self._record_timing(
                (capture_s, stt_s, agent_s),
                heard_at=(heard_at, heard_mono),
                first=(first, first_audio),
                wake_at=wake_at,
                follow_up=follow_up,
                early=early is not None,
            )

    def _record_timing(  # ruff: ignore[too-many-arguments] - the request's timings, each its own
        self,
        seconds: tuple[float, float, float],
        *,
        heard_at: tuple[float, float],
        first: tuple[float | None, float | None],
        wake_at: float | None,
        follow_up: bool,
        early: bool = False,
    ) -> None:
        """Audit a spoken request's timing as numbers only (`voice_timing`).

        `seconds` are the capture, transcription and agent seconds; `heard_at` is when the
        capture ended, on `time.perf_counter` and on `time.monotonic` (the speaker's clock);
        `first` is when the first words were queued and when the first sound played, on each;
        `early` says the transcript was made at a pause before the end of speech.
        """
        if self._audit is None:
            return
        capture_s, stt_s, agent_s = seconds
        words_at, audio_at = first
        timing: dict[str, object] = {
            "capture_s": round(capture_s, 3),
            "stt_s": round(stt_s, 3),
            "agent_s": round(agent_s, 3),
            "spoken_s": round(time.perf_counter() - heard_at[0], 3),
            "follow_up": follow_up,
            "stt_early": early,  # the transcript was made at a pause, before the end of speech
        }
        if wake_at is not None and self._cue_at is not None:
            timing["wake_to_cue_ms"] = round((self._cue_at - wake_at) * 1000)
        if words_at is not None:
            timing["first_words_s"] = round(words_at - heard_at[0], 3)
        if audio_at is not None:
            timing["first_audio_s"] = round(audio_at - heard_at[1], 3)
        self._audit.record("voice_timing", **timing)

    def _working_timer(
        self, origin: Origin, *, scheduled: bool
    ) -> tuple[threading.Thread, threading.Event] | None:
        """Start saying what the request is doing if it takes long; None when it may not.

        A request that runs on its own, or was heard in PC audio, says nothing: the first is
        not one the owner just made, and the second may be anyone's words in a call. Returns
        the thread with the event that ends it.
        """
        with self._words_lock:
            self._progress, self._progress_at = [], 0.0
            self._progress_on = not (
                scheduled or origin is Origin.PC_AUDIO or self._cfg.working_line_s <= 0
            )
            if not self._progress_on:
                return None
        done = threading.Event()
        ladder = threading.Thread(
            target=self._progress_ladder, args=(done,), name="jarvis-working-line", daemon=True
        )
        ladder.start()
        return ladder, done

    def _think(  # ruff: ignore[too-many-arguments] - request text, provenance and recording
        self,
        text: str,
        origin: Origin,
        steered_by: Collection[str] = (),
        *,
        scheduled: bool = False,
        input_recording: str = "",
        pc_audio_at: float | None = None,
        commands: Reach = Reach.NONE,
        beside: _PcBeside | None = None,
    ) -> float:
        """Hand `text` to the agent and speak its reply; return the seconds the agent took.

        `steered_by` is what outside text could have steered it before, and `scheduled` says it
        is a job's (`Agent.handle`). `input_recording` names a microphone WAV already saved.
        `commands` is how far the way the words were heard lets them take a plain command.
        `beside` is what PC audio did around a microphone request (`Hooks.pc_overlap`).
        """
        self.state = State.THINK
        started = time.perf_counter()
        self._first_words = None
        self._said_nothing = False
        self._speaker.take_heard()
        playback_errors: list[AudioError] = []
        playback_s = 0.0

        def heard_reply() -> str | None:
            nonlocal playback_s
            began = time.perf_counter()
            try:
                self._speaker.wait()
            except AudioError as exc:
                playback_errors.append(exc)
            playback_s += time.perf_counter() - began
            heard = self._speaker.take_heard()
            # Cut short (spoken over, hushed, paused): only what was heard is kept (ADR 0008).
            cut = self._barged_request is not None or self._silent()
            return " ".join(heard) if cut else None

        self._work_label, self._work_topic, self._told = None, "", False
        self._watch_work()
        working = self._working_timer(origin, scheduled=scheduled)
        try:
            reply = self._agent.handle(
                text,
                Hooks(
                    recorded=self._work_event,
                    confirm=self._confirm,
                    confirm_key=None if self._keys is None else self._confirm_key,
                    waking=lambda: self._cue(WAKING),
                    still_waiting=lambda: self._cue(STILL_WAITING),
                    cancelled=self._cancelled_once_heard,
                    speak=self._utter,
                    play=self._play,
                    hushed=self._silent,
                    making_sound=self._making_sound,
                    hush=self._hush,
                    quiet=self._asked_quiet,
                    input_recording=input_recording,
                    finished=self._finished,
                    heard_reply=heard_reply,
                    pc_audio_at=pc_audio_at,
                    commands=commands,
                    started_slow=self._started_slow,
                    pc_overlap=None if beside is None else beside.overlap,
                    pc_wake_gap_s=None if beside is None else beside.wake_gap_s,
                    pc_echo="" if beside is None else beside.echo,
                ),
                origin,
                steered_by=steered_by,
                scheduled=scheduled,
            )
            if playback_errors:
                raise playback_errors[0]
            if scheduled:
                announce.publish(reply, announce.SCHEDULE)  # the request ran on its own: say so
            if not reply.strip() and self._first_words is None:
                self._said_nothing = True
            return time.perf_counter() - started - playback_s
        finally:
            with self._words_lock:
                self._progress_on = False
            if working is not None:
                ladder, done = working
                done.set()
                ladder.join()
            self._work_wake_at = 0.0
            self._end_speaking()

    def _take_due(self) -> list[tuple[Due, float]]:
        """Return the jobs whose time came, each with when it was taken (`clock`).

        While the owner dictates or a meeting runs, they are held and given once it is over; a
        repeating job that comes due again meanwhile is held once, at its latest time.
        """
        try:
            taken = self._due()
        except Exception:
            if not self._due_failed:
                log.exception("could not read the reminders and scheduled requests")
            self._due_failed = True
            taken = ()
        else:
            self._due_failed = False
        now = self._clock()
        for item in taken:
            self._held = [(held, at) for held, at in self._held if held.job.id != item.job.id]
            self._held.append((item, now))
        if not self._held or self._dictating() is True or self._meeting():
            return []
        held, self._held = self._held, []
        return held

    def _served_due(self) -> bool:
        """Serve each job whose time came, and each notice of the service; return whether any.

        A notice waits as a due job does: while the owner dictates, a meeting runs or a mode
        switch or an update holds the voice, it is kept and said once that is over.
        """
        self._held_notices.extend(self._take_notices())
        if not self._held_notices and not self._held and not self._schedule_ready():
            return False
        with modes.voice_request() as admitted:
            if not admitted:
                return False
            notices = self._ready_notices()
            for text in notices:
                self._serve(functools.partial(self._say_notice, text))
            due = self._take_due()
            for item, taken_at in due:
                self._serve(functools.partial(self._run_due, item, taken_at))
        if not due and not notices:
            return False
        self._mic.drain()
        self._wake.reset()
        return True

    def _note_activity(self) -> None:
        """Note that something other than idleness happened: a screen check in progress drops."""
        screens = self._screens
        if screens is not None:
            screens.activity += 1
            screens.active_at = self._clock()

    def _screen_locked(self, screens: _Screens) -> bool:
        """Whether the screen is locked, asked at most every few seconds (it starts a program).

        While the answer stays "locked" it is kept twice as long each time, up to a minute, so a
        watch waiting through a night at the lock screen starts the query about once a minute.
        """
        now = self._clock()
        if now - screens.locked_at >= screens.locked_for:
            was = screens.locked
            screens.locked, screens.locked_at = self._locked(), now
            stays = was and screens.locked
            screens.locked_for = (
                min(screens.locked_for * 2, SCREEN_LOCK_MAX_S) if stays else SCREEN_LOCK_CACHE_S
            )
        return screens.locked

    def _screen_quiet(self, screens: _Screens, *, grace: bool) -> bool:
        """Whether nothing else is going on; asked only when a line or a check is about to start.

        Jarvis is not speaking or paused, with `grace` nothing happened in the last few seconds,
        the owner is not dictating, no meeting runs and the screen is not locked (asked last: it
        is the dearest).
        """
        if self._speaker.busy or self._paused():
            return False
        if grace and self._clock() - screens.active_at < SCREEN_GRACE_S:
            return False
        if self._dictating() is not False or self._meeting():
            return False
        return not self._screen_locked(screens)

    def _screen_check(self, screens: _Screens) -> None:
        """Make the checks that are due (on the check's own thread) and keep what they say.

        A check is dropped as soon as the loop is no longer idle: something was heard, a request
        began or Jarvis speaks.
        """
        seen = screens.activity

        def busy() -> bool:
            return screens.activity != seen or self.state is not State.IDLE or self._speaker.busy

        try:
            lines = screens.watching.check_due(busy)
            written = screens.watching.written_lines
        except Exception:
            log.exception("a screen watch's check failed")
            return
        if len(written) != len(lines):
            written = lines  # each line said must have its written form beside it
        with screens.lock:
            screens.lines.extend(zip(lines, written, strict=True))

    def _served_watch(self) -> bool:
        """Say what the screen watches found, and start the next check when one is due.

        Asked between every two audio frames, so with nothing to say and nothing due it answers
        at once, without asking whether the owner dictates or the screen is locked. A check starts
        only while the loop is idle (not within a few seconds of anything else); a line is said
        between requests, as a reminder is. Returns whether something was said.
        """
        screens = self._screens
        if screens is None:
            return False
        with screens.lock:
            waiting = bool(screens.lines)
        running = screens.thread is not None and screens.thread.is_alive()
        if not waiting and (running or not screens.watching.ready()):
            return False
        if not self._screen_quiet(screens, grace=not waiting):
            return False
        if waiting:
            return self._said_watch(screens)
        screens.thread = threading.Thread(
            target=self._screen_check, args=(screens,), name="jarvis-screen-watch", daemon=True
        )
        screens.thread.start()
        return False

    def _said_watch(self, screens: _Screens) -> bool:
        """Say the lines the checks made; they stay for later when no request may start now."""
        with screens.lock:
            lines, screens.lines = screens.lines, []
        with modes.voice_request() as admitted:
            if not admitted:
                with screens.lock:
                    screens.lines[:0] = lines
                return False
            for said, written in lines:
                self._serve(functools.partial(self._announce, said, written))
        self._mic.drain()
        self._wake.reset()
        return True

    def _announce(self, line: str, written: str) -> None:
        """Say a line a screen watch made, after a chime: the one way a watch line is said.

        A text front end shows it too, `written` as it reads on a screen (`announce.WATCH`).
        """
        self._note_activity()
        self.state = State.SPEAK
        announce.publish(written, announce.WATCH)
        self._chime()
        self._say(line)

    def _finished(self, outcome: Outcome) -> None:
        self._outcome = outcome

    def _wanted(self, job: Job) -> bool:
        """Note a job taken to run as started, unless it was cancelled since (then False).

        A store that cannot say lets it run.
        """
        try:
            return self._begin(job)
        except Exception:
            log.exception("could not read whether job %d was cancelled", job.id)
            return True

    def _note_run(self, job: Job, outcome: Outcome) -> None:
        """Keep how a job's run went; a store that cannot be written never stops the loop."""
        try:
            self._ran(job, outcome)
        except Exception:
            log.exception("could not keep how job %d ran", job.id)

    def _ready_notices(self) -> list[str]:
        """Return the held notices that may be said now: none while dictating or in a meeting."""
        if not self._held_notices or self._dictating() is True or self._meeting():
            return []
        notices, self._held_notices = self._held_notices, []
        return notices

    def _take_notices(self) -> list[str]:
        """Return the service's own lines waiting to be said (none if they cannot be read)."""
        try:
            return [text for text in self._notices() if text.strip()]
        except Exception:
            log.exception("could not read the service's notices")
            return []

    def _say_notice(self, text: str) -> None:
        """Say a line of the service's own (the model server left down), as a reminder is said."""
        self.state = State.SPEAK
        announce.publish(text, announce.SERVICE)  # a text front end shows it too
        self._chime()
        self._say(text)

    def _run_due(self, due: Due, taken_at: float) -> None:
        """Say a due reminder, or carry out a due request as if it had just been asked.

        It is asked again by whoever asked for it: the owner, or PC audio for a request first
        heard there, with the outside text its request had seen counted as in the
        conversation, so what needed a yes then needs one now. One that came too late is not
        done but audited as missed, and a request so missed is said, so the owner knows it did
        not run: how late is counted now, as jobs served before it took time since it was taken
        at `taken_at`.
        """
        due = replace(due, late_s=due.late_s + self._clock() - taken_at)
        job = due.job
        if not self._wanted(job):
            log.info("job %d was cancelled after it came due: not done", job.id)
            return
        fields = {
            "id": job.id,
            "action": job.action,
            "late_s": round(due.late_s),
            "foreign": job.foreign,  # where it was asked for, so the audit shows why it asks
            "outside": list(job.outside),
        }
        if due.missed:
            log.info("job %d is %.0f s late: not done", job.id, due.late_s)
            if self._audit is not None:
                self._audit.record("schedule_missed", **fields)
            self._note_run(job, "missed")
            if job.action != "remind":  # a late reminder is past its use; a request is still owed
                self.state = State.SPEAK
                words = missed_words(job)
                announce.publish(words, announce.SCHEDULE)
                self._chime()
                self._say(words)
            return
        log.info("job %d is due (%s)", job.id, job.action)
        if self._audit is not None:
            self._audit.record("schedule_due", **fields)
        self._note_run(job, "started")  # kept first: a run Jarvis never finishes says so
        outcome: Outcome = "failed"
        try:
            if job.action == "remind":
                self.state = State.SPEAK
                words = reminder_words(due)
                announce.publish(words, announce.REMINDER)  # a text front end shows it too
                self._chime()
                self._say(words)
                # A stop (the service ending) drops what the speaker had not played.
                outcome = "stopped" if self._silent() or self._should_stop() else "completed"
                return
            origin = Origin.PC_AUDIO if job.foreign else Origin.OWNER_SPEECH
            self._outcome = None
            self._think(
                scheduled_request(job), origin, job.outside, scheduled=True, commands=Reach.NONE
            )
            outcome = self._outcome or ("stopped" if self._cancelled() else "completed")
        finally:
            self._note_run(job, outcome)

    def _watch_pc(self, should_stop: Callable[[], bool]) -> None:
        """Listen to PC audio for the wake word, restarting after a failure, until stopped."""
        while not should_stop():
            try:
                self._watch_sessions(should_stop)
            except Exception:
                log.exception("listening to PC audio failed; starting again")
                threading.Event().wait(self._pc_retry_s)
            else:
                return

    def _watch_sessions(self, should_stop: Callable[[], bool]) -> None:
        """Watch each PC-audio stream in turn; while paused, hold none open and look for none."""
        pc = self._pc
        assert pc is not None  # ruff: ignore[assert] - only started with a listener
        with contextlib.closing(pc.audio.sessions()) as sessions:
            while self._resumed(should_stop):
                session = next(sessions, None)
                if session is None:
                    return
                if self.state is State.CONFIRM:
                    # A stream that starts now (a call) may be what answers: its first frames are
                    # held back while its recorder is checked, so its start counts as PC speech.
                    log.info("a PC audio stream started while waiting for an answer")
                    self._pc_speech += 1
                # Both closed as the stream ends, so what `_heard` holds goes then, not later.
                with (
                    contextlib.closing(session),
                    contextlib.closing(self._heard(pc.hearing, session)) as frames,
                ):
                    if self._watch_session(pc, frames, should_stop):
                        return

    def _resumed(self, should_stop: Callable[[], bool]) -> bool:
        """Wait while Jarvis is paused; return False once it is stopping."""
        waiting = threading.Event()
        while self._paused() and not should_stop():
            waiting.wait(PAUSED_POLL_S)
        return not should_stop()

    def _heard(
        self, hearing: _Hearing | None, frames: Iterator[NDArray[np.int16]]
    ) -> Generator[NDArray[np.int16]]:
        """Pass on each PC frame, handing it to `hearing` and the echo check's ring too.

        Jarvis's own voice plays through the PC (all of it, when every output is listened to),
        so `hearing` hears nothing while it speaks, and with every output listened to the ring
        keeps silence then. A pause drops whatever both hold, and the end of the stream the
        recall. The ring and the copies taken from it outlive the stream by `RING_S` (`end`), so
        a microphone request that echoes a call's last words is still checked, and then go
        (`PcEcho.expire`, from `_listen`). A plain loop, so closing this leaves `frames` open.
        """
        paused = False
        echo = self._pc_echo
        try:
            for frame in frames:
                if self._paused():
                    if not paused:
                        if hearing is not None:
                            hearing.forget()
                        if echo is not None:
                            echo.forget()
                        paused = True
                else:
                    paused = False
                    busy = self._speaker.busy
                    if hearing is not None and hearing.wants and not busy:
                        hearing.feed(frame)
                    if echo is not None:
                        echo.feed(frame, quiet=busy and not self._cfg.pc_audio_apps)
                yield frame
        finally:
            if hearing is not None:
                # A listen that runs goes on with the next stream's frames.
                hearing.forget_recall()
            if echo is not None:
                echo.end()

    def _watch_session(
        self, pc: PcListener, frames: Iterator[NDArray[np.int16]], should_stop: Callable[[], bool]
    ) -> bool:
        """Capture PC-audio requests independently of the loop that answers them."""
        pc.wake.reset()
        blocked = False
        for frame in frames:
            if should_stop():
                return True
            if self._paused():
                return False  # the stream's recorders close; none is opened until resume
            state = self.state
            if self._pc_answer_window(pc, frame, state):
                blocked = True
                continue
            if blocked:
                pc.wake.reset()
                blocked = False
            if not pc.wake.heard(frame):
                continue
            wake_at = self._clock()
            self.note_pc_wake(wake_at)
            log.info("wake word in PC audio")
            mic = self._mic_wake
            if (
                state in {State.CAPTURE, State.TRANSCRIBE}
                and mic is not None
                and _same_wake(mic.at, wake_at)
            ):
                log.info("PC audio matched the wake word already captured by the microphone")
                continue
            if self._pc_capture_blocked(state):
                continue
            self._pc_capture_at = wake_at
            try:
                self._capture_pc(pc, frames, wake_at, barge=self._pc_can_interrupt(state))
            finally:
                self._pc_capture_at = None
                self._pc_captured_at = self._clock()
        return False

    def _pc_can_interrupt(self, state: State) -> bool:
        """Allow named app streams to interrupt a PC reply or announcement."""
        return (
            state is State.SPEAK
            and self._cfg.barge_in
            and bool(self._cfg.pc_audio_apps)
            and self._speaker.busy
            and self._speaker.interruptible
            and self.state is State.SPEAK
            and self._reply_origin is not Origin.OWNER_SPEECH
            and not self._asking_confirmation
        )

    def _pc_capture_blocked(self, state: State) -> bool:
        """Keep confirmation separate and exclude Jarvis's own playback in all-output mode."""
        return (
            self._asking_confirmation
            or state is State.CONFIRM
            or (not self._cfg.pc_audio_apps and state is not State.IDLE)
        )

    def _pc_answer_window(self, pc: PcListener, frame: NDArray[np.int16], state: State) -> bool:
        """Count PC speech that could be mistaken for the owner's answer or follow-up."""
        if state not in {State.CONFIRM, State.FOLLOW_UP}:
            return False
        if pc.vad.speech_probability(frame) >= self._cfg.vad_threshold:
            self._pc_speech += 1
        return True

    def _capture_pc(
        self,
        pc: PcListener,
        frames: Iterator[NDArray[np.int16]],
        wake_at: float,
        *,
        barge: bool = False,
        prompted: bool = False,
    ) -> None:
        """Take a request said in PC audio after its wake word, and queue it for the loop.

        While the loop is idle the chat is told PC audio's wake word was heard (`_note_pc`), and
        that nothing runs if no request came of it. The loop's own state is left alone: only its
        thread moves it.
        """
        chimes = not prompted and self._pc_wake_chimes(wake_at)
        shown = self._note_pc(State.CAPTURE)
        if chimes:  # its own thread, so no frame of the request is missed
            threading.Thread(target=self._chime, name="jarvis-chime", daemon=True).start()
        handed = False
        try:
            handed = self._take_pc_request(pc, frames, wake_at, barge=barge, prompted=prompted)
        finally:
            if shown and not handed:
                self._note_pc(State.IDLE)

    def _pc_wake_chimes(self, wake_at: float) -> bool:
        """Whether PC audio's wake word gets the wake chime, as at the microphone (2026-12-02).

        Never for a wake word the microphone is serving already, which chimed; otherwise as
        `_pc_may_chime` says.
        """
        mic = self._mic_wake
        if mic is not None and _same_wake(mic.at, wake_at):
            return False
        return self._pc_may_chime()

    def _pc_may_chime(self) -> bool:
        """Whether a cue for PC audio may play now, checked as the microphone's wake word is.

        Only while the loop is idle (a busy one plays the heard cue once it takes the request),
        Jarvis is not paused, the screen lets requests in, the owner is not dictating and no
        update holds requests out; and not while every PC output is listened to, where the cue
        itself would be captured as PC audio. A cue would otherwise tell whoever is talking
        through the PC that Jarvis heard its name where it takes nothing.
        """
        if self.state is not State.IDLE or not self._cfg.pc_audio_apps or self._paused():
            return False
        if self._locked() or self._dictating() is True:
            return False
        with modes.voice_request() as admitted:
            return admitted

    def _note_pc(self, state: State) -> bool:
        """Audit a move of PC audio's own capture while the loop is idle; whether it was."""
        if self._audit is None or self.state is not State.IDLE:
            return False
        self._audit.record("voice_state", state=state.value, origin=Origin.PC_AUDIO.value)
        return True

    def _take_pc_request(
        self,
        pc: PcListener,
        frames: Iterator[NDArray[np.int16]],
        wake_at: float,
        *,
        barge: bool,
        prompted: bool,
    ) -> bool:
        """`_capture_pc`'s work; whether the loop now has it (a request, or a greeting)."""
        threading.Thread(target=self._prewarm, name="jarvis-prewarm", daemon=True).start()
        capture = _PcCapture(self._pc_generation)
        tapped = self._pc_tap(pc, frames, capture)
        tap, lead = (tapped, 0) if prompted else _with_lead(pc.wake, tapped)
        wake_window_s = 0.0 if lead else self._cfg.no_speech_timeout_s
        heard = capture_utterance(
            tap, pc.vad, self._cfg, lead_frames=lead, wake_window_s=wake_window_s
        )
        if not capture.blocked:
            pc.wake.reset()
        if self._paused():
            log.info("dropped a PC audio request: Jarvis was paused meanwhile")
            return False
        if capture.generation != self._pc_generation:
            log.info("dropped a PC audio request: listening restarted meanwhile")
            return False
        if capture.blocked:
            return False
        if (
            heard.reason == NO_SPEECH
            and not prompted
            and self.state is State.IDLE
            and self._pc_heard.empty()
        ):
            log.info("a wake word in PC audio came alone: asking")
            self._prompt_pc(pc, frames, wake_at, capture.generation)
            return True
        if heard.samples is None or heard.speech_s < MIN_REQUEST_SPEECH_S:
            log.info("dropped a PC audio request: %s", _no_request(heard))
            if self._cfg.heard_cue and self._pc_may_chime():
                # As at the microphone: nothing was taken. Its own thread, so the watcher reads on.
                threading.Thread(
                    target=self._chime, args=("dropped",), name="jarvis-chime", daemon=True
                ).start()
            return False
        if barge and not self._pc_heard.full() and self._pc_can_interrupt(self.state):
            log.info("PC-audio request spoke over Jarvis")
            self.hush()
        return self._queue_pc(_PcRequest(heard.samples, wake_at, capture.generation))

    def _pc_tap(
        self, pc: PcListener, frames: Iterator[NDArray[np.int16]], capture: _PcCapture
    ) -> Iterator[NDArray[np.int16]]:
        """Feed a capture without missing PC speech in an answer window."""
        for frame in frames:
            state = self.state
            if (
                self._pc_answer_window(pc, frame, state)
                or self._pc_capture_blocked(state)
                or self._paused()
                or self._should_stop()
                or capture.generation != self._pc_generation
            ):
                capture.blocked = True
                return
            if pc.wake.heard(frame):
                self.note_pc_wake(self._clock())
            yield frame

    def _queue_pc(self, request: _PcRequest) -> bool:
        if request.generation != self._pc_generation:
            return False
        try:
            self._pc_heard.put_nowait(request)
            self._pc_queued_at = request.wake_at
        except queue.Full:
            log.warning("dropped a PC audio request: the request queue is full")
            return False
        return True

    def _prompt_pc(
        self, pc: PcListener, frames: Iterator[NDArray[np.int16]], wake_at: float, generation: int
    ) -> None:
        """Have the loop answer a bare wake word aloud, then take the request said after it."""
        answered = threading.Event()
        if not self._queue_pc(_PcRequest(None, wake_at, generation, answered=answered)):
            return
        # Keep monitoring the stream while the greeting waits its turn, in case the owner
        # starts a request that needs confirmation before the loop can greet the caller.
        until = time.monotonic() + PC_PROMPT_WAIT_S
        early: deque[NDArray[np.int16]] = deque(maxlen=math.ceil(PC_PROMPT_WAIT_S / FRAME_S))
        while not answered.is_set():
            if self._paused() or self._should_stop() or generation != self._pc_generation:
                answered.set()
                return
            if time.monotonic() >= until:
                answered.set()
                log.info("the PC audio greeting timed out while waiting for the loop")
                return
            frame = next(frames, None)
            if frame is None:
                answered.set()
                return
            if pc.wake.heard(frame):  # a microphone wake now is its echo (`_heard_on_pc`)
                self.note_pc_wake(self._clock())
            if answered.is_set():
                early.append(frame)
                break
            if not self._pc_answer_window(pc, frame, self.state) and self._cfg.pc_audio_apps:
                early.append(frame)
        if not self._locked() and generation == self._pc_generation:
            self._capture_pc(pc, itertools.chain(early, frames), wake_at, prompted=True)

    def _answer_pc(self, request: _PcRequest) -> None:
        answered = request.answered
        if request.samples is None:  # a bare wake word: ask, and the watcher takes what follows
            if answered is not None and answered.is_set():
                return
            self.state = State.SPEAK
            try:
                self._greet()
                self._speaker.wait()
            finally:
                self.state = State.IDLE
                if answered is not None:
                    answered.set()
            return
        self._answer(request.samples, Origin.PC_AUDIO, wake_at=request.wake_at, commands=Reach.ANY)

    def run(self, should_stop: Callable[[], bool] = lambda: False) -> None:
        """Listen for the wake word and handle requests until `should_stop` is true.

        A request that fails is apologised for and the loop carries on. A microphone whose
        capture ends on its own is reopened by `reopen` (the bar shows Jarvis unavailable
        meanwhile). `jarvis pause` lets the microphone go until `resume`: the request in flight
        ends, and listening starts afresh. A microphone that ends with no `reopen` raises
        AudioError (`_listen_until_stopped`).
        """
        self._should_stop = should_stop
        self._mark_idle()  # a process stopped mid-request left its last state in the audit log
        try:
            self._listen_until_stopped(should_stop)
        finally:
            self._mark_idle()

    def _listen_until_stopped(self, should_stop: Callable[[], bool]) -> None:
        """Run's loop: listen, and recover from a pause or a microphone that stopped.

        Raises:
            AudioError: the microphone's capture ended and the loop has no `reopen`.
        """
        log.info("listening for the wake word")
        if self._pc is not None:
            log.info("also listening to PC audio")
            threading.Thread(
                target=self._watch_pc, args=(should_stop,), name="jarvis-pc-listen", daemon=True
            ).start()
        while True:
            try:
                self._listen(should_stop)
            except MicPausedError:
                log.info("paused: the microphone is let go")
                self.state = State.IDLE
                self._wake.reset()
                self._until_resumed()
                self._discard_pc_requests("Jarvis was paused meanwhile")
                if should_stop():
                    return
                log.info("resumed: listening for the wake word")
                continue
            except AudioError as exc:
                if self._reopen is None:
                    raise
                if should_stop():
                    return
                log.warning("the microphone stopped (%s); opening it again", exc)
                self.state = State.NO_MIC
                self._wake.reset()
                reopened = self._reopen()
                self.state = State.IDLE
                if not reopened or should_stop():
                    return
                continue
            return

    def _slept(self) -> bool:
        """Whether the PC slept since the last frame; if so, start listening afresh."""
        asleep = self._asleep_s()
        slept, self._asleep = asleep - self._asleep, asleep
        if slept < SLEPT_S:
            return False
        log.info("back from sleep after %.0f s: listening afresh", slept)
        self._wake.reset()
        self._mic.drain()  # frames from before the sleep
        self._discard_pc_requests("the PC slept meanwhile")
        self._after_sleep()
        return True

    def _over_audio(self) -> bool:
        """Whether another program plays audio (or that is not known) and that shuts follow-ups."""
        return not self._cfg.follow_up_over_audio and self._media_playing() is not False

    def _using_voxtype(self) -> bool:
        """Whether speech may be the owner's dictation or a meeting's (or that is not known)."""
        return self._dictating() is not False or self._meeting()

    def _ignored_while_dictating(self, what: str) -> bool:
        """Whether the owner's dictation is running, so `what` was said into it, not to Jarvis.

        An answer that is not known counts as no: the wake word is then taken, so a Voxtype whose
        status cannot be read does not leave Jarvis deaf.
        """
        if self._dictating() is not True:
            return False
        self._note_dictation_ignored(what)
        return True

    def _note_dictation_ignored(self, what: str, reason: str = "dictating") -> None:
        log.info("%s was ignored: the owner is dictating", what)
        if self._audit is not None:
            self._audit.record("wake_ignored", reason=reason)

    def _ignored_while_locked(self, what: str) -> bool:
        if not self._locked():
            return False
        log.info("%s was ignored: the screen is locked (audio.listen_when_locked is off)", what)
        return True

    def _listen(self, should_stop: Callable[[], bool]) -> None:
        """Hear wake words and requests until stopping; `MicPausedError` once paused."""
        for frame in self._mic.frames():
            if should_stop():
                return
            if self._pc_echo is not None:  # others' audio goes once no check can need it (#86)
                self._pc_echo.expire()
            if self._slept():
                continue
            if self._wake.heard(frame):
                self._microphone_woke()
                continue
            if self._serve_queued_pc() or self._served_due() or self._served_watch():
                continue

    def _discard_pc_requests(self, reason: str) -> None:
        self._pc_generation += 1
        self._pc_wake_at = self._pc_queued_at = None
        if self._pc_echo is not None:  # paused or asleep: what it played is over
            self._pc_echo.forget()
        while True:
            try:
                self._pc_heard.get_nowait()
            except queue.Empty:
                return
            log.info("dropped a PC audio request: %s", reason)

    def _serve_queued_pc(self) -> bool:
        if self._pc_heard.empty():
            return False
        with modes.voice_request() as admitted:
            if not admitted:
                return False
            request = self._pc_heard.get_nowait()
            if request.generation != self._pc_generation:
                return True
            if self._ignored_while_locked("a PC-audio request"):
                if request.answered is not None:
                    request.answered.set()
                return True
            self._serve(functools.partial(self._answer_pc, request))
        self._mic.drain()
        return True

    def _direct_pc_wake(self, wake_at: float) -> bool:
        return _same_wake(self._pc_capture_at, wake_at) or (
            not self._pc_heard.empty() and _same_wake(self._pc_queued_at, wake_at)
        )

    def _microphone_woke(self) -> None:
        self._note_activity()  # a screen check under way gives way
        if self._ignored_while_locked("the wake word") or self._ignored_while_dictating(
            "the wake word"
        ):
            self._wake.reset()
            return
        wake_at = self._clock()
        if self._direct_pc_wake(wake_at):
            log.info("ignored a microphone wake while the PC-audio request was captured")
            self._wake.reset()
            return
        log.info("wake word")
        self._keep_clip(wake_at)
        self._serve_if_admitted(functools.partial(self.handle_wake, wake_at))
        self._end_clip("cut_off")  # a request not admitted never ran
        self._mic.drain()

    def _serve_if_admitted(self, request: Callable[[], None]) -> None:
        with modes.voice_request() as admitted:
            if admitted:
                self._serve(request)
