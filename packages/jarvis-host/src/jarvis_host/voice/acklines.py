"""The spoken acknowledgements' lines (#119), made ahead in the voice in use, and played.

With `audio.acknowledge = "spoken"`, Jarvis answers the wake word with a short line that names the
owner ("Yes, Sam?") in place of the wake chime, and says a short line ("Sure, on it.") once a
request it took is being worked on, in place of the heard cue. `Acknowledgements` makes every
line ahead, on a thread of its own, with the voice in use: at start and again once the voice or
the owner's name changed, so playing one costs no synthesis. The wake lines that name nobody are
made first and answer the wake word as soon as they are ready (a fraction of a second after a
start), while the rest are made. Until they are made, or when they cannot be, the sounds stand in,
as with `"sounds"`. `"off"` keeps only the wake chime.

A wake line plays at once, and what the microphone hears while it plays, and `LINE_TAIL_S` after,
is made silent before speech detection and transcription (`WakeLine.cut`).
"""

import logging
import math
import secrets
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from jarvis_host.voice.constants import FRAME_S

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Iterator

    from numpy.typing import NDArray

log = logging.getLogger(__name__)

# Each wake line with the owner's name, and as it is said with none. None holds the wake word.
WAKE_LINES = (
    ("Yes, {name}?", "Yes?"),
    ("Yeah, {name}?", "Yeah?"),
    ("I'm listening, {name}.", "I'm listening."),
    ("Go ahead, {name}.", "Go ahead."),
)
# What a line calls someone heard in PC audio with no name set for them (the owner, 2026-12-03).
FRIEND = "Friend"
TAKEN_LINES = ("Sure, on it.", "Alright.", "Okay, one moment.", "On it.")
LINE_TAIL_S = 0.25  # the microphone is cut this long after a wake line ends: its echo, the room

type Render = Callable[[str], tuple[bytes, int]]
type Play = Callable[[bytes, int, Callable[[], None] | None], None]


@dataclass(frozen=True, slots=True)
class Clip:
    """One line, made: its words and its sound (int16 mono PCM at `rate`)."""

    text: str
    pcm: bytes
    rate: int

    @property
    def seconds(self) -> float:
        """How long the line plays."""
        return len(self.pcm) / (2 * self.rate)


@dataclass(frozen=True, slots=True)
class _Made:
    """The lines made for one voice and name (`key`): every one, or the plain wake lines so far."""

    key: tuple[Hashable, str, str]
    named: tuple[Clip, ...]  # the wake lines with the owner's name; none without a name
    called: tuple[Clip, ...]  # the wake lines with the name PC audio's caller goes by
    plain: tuple[Clip, ...]  # the wake lines that name nobody
    taken: tuple[Clip, ...]
    complete: bool = True  # False while only `plain` is made


class Acknowledgements:
    """The spoken acknowledgements, made ahead with the voice in use and played when asked."""

    def __init__(
        self,
        render: Render,
        play: Play,
        *,
        voice: Callable[[], Hashable],
        name: Callable[[], str],
        caller: Callable[[], str] = str,
    ) -> None:
        """Make lines with `render` (`Speaker.render`) and play them with `play` (`play_clip`).

        `voice` changes whenever the voice does (`Speaker.voice`, and the language it speaks);
        `name` is the owner's name, "" for none; `caller` what someone heard in PC audio is
        called (`audio.pc_audio_name`), "" for `FRIEND`. All are asked often: they must be cheap.
        """
        super().__init__()
        self._render, self._play = render, play
        self._voice, self._name, self._caller = voice, name, caller
        self._lock = threading.Lock()
        self._made: _Made | None = None
        self._making: threading.Thread | None = None
        self._failed: tuple[Hashable, str, str] | None = (
            None  # the voice and name nothing was made for
        )
        self._last_wake = -1  # the wake line said last, by its place in `WAKE_LINES`
        self._last_taken = -1

    def _key(self) -> tuple[Hashable, str, str] | None:
        """Return the voice and the names in use; None when any cannot be told."""
        try:
            return self._voice(), self._name().strip(), self._caller().strip() or FRIEND
        except Exception:
            log.exception("could not tell the voice or the owner's name; the sounds stand in")
            return None

    def refresh(self) -> bool:
        """Whether every line for the voice and name in use is ready.

        When they are not, they are made on a thread of their own, one at a time, unless making
        them failed before for this same voice and name. Nothing is made on the caller's thread.
        """
        made = self._current()
        return made is not None and made.complete

    def retry(self) -> None:
        """Make the lines after all where making them failed: what speaks them is there again."""
        with self._lock:
            failed, self._failed = self._failed, None
        if failed is not None:
            self.refresh()

    def _current(self) -> _Made | None:
        """Return the lines made for the voice and name in use, maybe only the plain wake lines.

        None: nothing is made for them yet. A make starts when not every line is ready.
        """
        key = self._key()
        if key is None:
            return None
        with self._lock:
            made = self._made if self._made is not None and self._made.key == key else None
            if made is not None and made.complete:
                return made
            if self._making is None and key != self._failed:
                self._making = threading.Thread(
                    target=self._make, args=(key,), name="jarvis-acknowledge", daemon=True
                )
                self._making.start()
            return made

    def wait_until_ready(self) -> bool:
        """Prepare the lines and wait for the render to finish. False if they are unavailable."""
        if self.refresh():
            return True
        with self._lock:
            making = self._making
        if making is not None:
            making.join()
        return self.refresh()

    def _make(self, key: tuple[Hashable, str, str] | None) -> None:
        """Make the lines for `key`, and again until they are for the voice and name in use."""
        while key is not None:
            started = time.perf_counter()
            try:
                made = self._made_for(key)
            except Exception:
                log.exception("the spoken acknowledgements could not be made; the sounds stand in")
                with self._lock:
                    self._failed, self._making = key, None
                return
            now = self._key()
            with self._lock:
                if now == key:
                    self._made, self._making = made, None
                    log.info(
                        "made the spoken acknowledgements in %.2f s",
                        time.perf_counter() - started,
                    )
                    return
            key = now
        with self._lock:
            self._making = None

    def _made_for(self, key: tuple[Hashable, str, str]) -> _Made:
        """Make every line for `key`; the plain wake lines first, used while the rest are made."""
        name, caller = key[1], key[2]
        plain = tuple(self._clip(plain) for _, plain in WAKE_LINES)
        with self._lock:
            if self._made is None or self._made.key != key:
                self._made = _Made(key, (), (), plain, (), complete=False)
        return _Made(
            key,
            named=tuple(self._clip(line.format(name=name)) for line, _ in WAKE_LINES)
            if name
            else (),
            called=tuple(self._clip(line.format(name=caller)) for line, _ in WAKE_LINES),
            plain=plain,
            taken=tuple(self._clip(line) for line in TAKEN_LINES),
        )

    def _clip(self, text: str) -> Clip:
        pcm, rate = self._render(text)
        if not pcm:
            msg = f"the voice made no sound for {text!r}"
            raise ValueError(msg)
        return Clip(text, pcm, rate)

    def name(self, *, owner: bool = True) -> str:
        """Return the owner's name ("" when none is set), or with `owner` off the caller's."""
        return self._name().strip() if owner else self._caller().strip() or FRIEND

    def wake_line(self, *, named: bool) -> Clip | None:
        """Return a wake line; None: not ready. Some lines name someone, not every one.

        `named`: the owner said the wake word, so a line may name them (when a name is set);
        otherwise PC audio did, and a line may name its caller (`FRIEND` with no name set).
        Never the same line twice running, with or without the name. While only the plain lines
        are made, one of them answers.
        """
        made = self._current()
        if made is None:
            return None
        with self._lock:
            # A kind of line other than the last, then with the name or without: some lines
            # say it and some do not, so it is not said every time.
            self._last_wake = _other(len(made.plain), self._last_wake)
            with_name = made.named if named else made.called
            if not with_name:
                return made.plain[self._last_wake]
            return secrets.choice((with_name[self._last_wake], made.plain[self._last_wake]))

    def taken_line(self) -> Clip | None:
        """Return a line for a request taken, never the last one again; None: not ready."""
        made = self._current()
        if made is None or not made.taken:
            return None
        with self._lock:
            self._last_taken = _other(len(made.taken), self._last_taken)
            return made.taken[self._last_taken]

    def play(self, clip: Clip, started: Callable[[], None] | None = None) -> None:
        """Play `clip` and return once it has played; `started` is called as its player starts."""
        self._play(clip.pcm, clip.rate, started)


def _other(count: int, last: int) -> int:
    """Return a place among `count` lines other than `last` (the only one when there is one)."""
    return secrets.choice([place for place in range(count) if place != last] or [0])


@dataclass(frozen=True, slots=True)
class WakeLine:
    """A wake line playing: what the microphone hears meanwhile is cut from the request."""

    seconds: float  # the line and the moment after it (`LINE_TAIL_S`)
    ended: threading.Event  # set once its player has ended

    def cut(self, frames: Iterator[NDArray[np.int16]]) -> Iterator[NDArray[np.int16]]:
        """Yield `frames` with the line's sound made silent.

        The frames for `seconds` are, and while the player still plays (it may start late, or
        play long), every frame and `LINE_TAIL_S` of them after it ended. A plain loop, so
        closing this leaves `frames` open.
        """
        left = math.ceil(self.seconds / FRAME_S)
        tail = math.ceil(LINE_TAIL_S / FRAME_S)
        for frame in frames:
            if not self.ended.is_set():
                left = max(left, tail + 1)
            if left > 0:
                left -= 1
                yield np.zeros_like(frame)
            else:
                yield frame
