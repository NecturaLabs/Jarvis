"""Speaking: a reply's words and sounds, and the lines said while a request runs."""

import logging
import secrets
import threading
import time
from typing import TYPE_CHECKING

from jarvis.activity import research_topic, spoken_working, working_label
from jarvis.policy import Origin
from jarvis.sentences import split_sentences
from jarvis.voice.constants import (
    GREETINGS,
    PROGRESS_AGAIN_S,
    STILL_LINES,
    State,
)
from jarvis.voice.speakable import speakable
from jarvis.voice.watch import VoiceWatch

if TYPE_CHECKING:
    from jarvis.operations import Sound

log = logging.getLogger(__name__)


class VoiceSpeech(VoiceWatch):
    """Says the words and plays the sounds of a request, and the lines about its progress."""

    def _begin_speaking(self) -> None:
        chiming, self._chiming = self._chiming, None
        if chiming is not None:
            chiming.join()
        self.state = State.SPEAK
        self._watch()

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
        """Note that Jarvis said a line or was asked for quiet, so the working line is not said."""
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
        """Whether nothing was said in this request and it still accepts speech."""
        return (
            self._first_words is None
            and not self._told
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

    def hush(self) -> None:
        """Stop speaking now (`jarvis hush`, from another thread).

        The request in flight carries on but says nothing more; the next one speaks again. The
        songs a chat handed over and the loop has yet to play are dropped. The loop's state is left
        to the loop's own thread.
        """
        self._muted = True
        self._stop_songs()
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

    def _greet(self) -> None:
        """Answer a wake word that came alone, never with the same words twice running."""
        self._greeted = secrets.choice([line for line in GREETINGS if line != self._greeted])
        self._try_say(self._greeted)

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
