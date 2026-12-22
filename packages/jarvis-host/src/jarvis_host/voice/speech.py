"""Speaking: a reply's words and sounds, and the lines said while a request runs."""

import logging
import secrets
import threading
import time
from typing import TYPE_CHECKING

from jarvis import logfiles
from jarvis.policy import Origin
from jarvis.sentences import split_sentences
from jarvis_host.activity import research_topic, spoken_working, working_label
from jarvis_host.speakable import speakable
from jarvis_host.voice.constants import (
    PROGRESS_AGAIN_S,
    STILL_LINES,
    TAKEN_LINE_S,
    THINKING_EVERY_S,
    THINKING_FIRST_S,
    State,
    greetings,
)
from jarvis_host.voice.watch import VoiceWatch

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.operations import Sound
    from jarvis_host.audio import Cue

log = logging.getLogger(__name__)


class VoiceSpeech(VoiceWatch):
    """Says the words and plays the sounds of a request, and the lines about its progress."""

    def _begin_speaking(self, *, wait: bool = True) -> threading.Thread | None:
        """Move to speaking; return the cue or line still playing, which the speech must follow.

        With `wait` it is waited for here and None is returned; without, the caller hands it to
        the speaker, which makes the speech meanwhile and plays it once the cue has ended.
        """
        with self._words_lock:
            chiming = self._playing_cue()
        if chiming is not None and wait:
            chiming.join()
            chiming = None
        self.state = State.SPEAK
        self._watch()
        return chiming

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

    def _note_answering(self) -> None:
        """Note that the model began writing the answer's words (the agent's `answering` hook)."""
        with self._words_lock:
            self._answering = True

    def _note_told(self) -> None:
        """Note that Jarvis said a line or was asked for quiet, so the working line is not said."""
        with self._words_lock:
            self._told = True

    def _work_event(self, entry: dict[str, object]) -> None:
        """Keep what the request is doing, for the working line (the agent's `recorded` hook)."""
        if entry.get("event") == "model_error":
            self._play_failed()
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

    def _progress_ladder(
        self,
        done: threading.Event,
        *,
        lines: bool = True,
        thinking: bool = False,
        taken: Callable[[], None] | None = None,
    ) -> None:
        """Say the working lines, and play the thinking sound, while quiet, until `done` is set.

        Each line is due its gap after the request began or the last line said, whichever is
        later, so a line said when a slow operation started puts the next one back. The model's
        own line (`say_progress`) takes a fixed line's place: the next one is due the gap after
        that. `lines` says the working lines are on. With `thinking`, a soft sound plays from
        `THINKING_FIRST_S` and each `THINKING_EVERY_S` after while the request has said nothing
        and nothing plays; it waits on the same event as the lines, so it uses no time between
        its sounds. `taken` says the line for a request taken, once, at `TAKEN_LINE_S`
        (`_say_taken`).
        """
        began = time.monotonic()
        gaps = (self._cfg.working_line_s, *PROGRESS_AGAIN_S) if lines else ()
        fired = 0  # the fixed lines that fell due, said or not
        sound_at = began + THINKING_FIRST_S if thinking else None
        taken_at = began + TAKEN_LINE_S if taken is not None else None

        def next_gap() -> float | None:  # the model's own lines take fixed lines' places
            due_line = fired + self._narrated
            return gaps[due_line] if due_line < len(gaps) else None

        while True:
            gap = next_gap()
            if gap is None and sound_at is None and taken_at is None:
                return
            line_at = None if gap is None else max(began, self._progress_at) + gap
            due = min(at for at in (line_at, sound_at, taken_at) if at is not None)
            if done.wait(max(0.0, due - time.monotonic())):
                return
            gap = next_gap()  # a line of the model's may have come meanwhile
            now = time.monotonic()
            if taken is not None and taken_at is not None and now >= taken_at:
                taken_at = None
                taken()
                if sound_at is not None:  # no thinking sound straight after the line
                    sound_at = max(sound_at, time.monotonic() + THINKING_EVERY_S)
            elif gap is not None and now >= max(began, self._progress_at) + gap:
                self._say_working()
                began = time.monotonic()
                fired += 1
            elif sound_at is not None and now >= sound_at:
                if self._still_quiet():
                    self._chime("thinking")
                sound_at = time.monotonic() + THINKING_EVERY_S

    def _utter(self, text: str) -> None:
        """Queue part of a reply while the agent works on (the agent's `speak` hook).

        A cue or line still playing is not waited for here: the speaker makes the words
        meanwhile and plays them once it has ended.
        """
        words = speakable(text)
        if not words or self._silent():
            return
        self._note_first_words()
        self._said(f"{self._saying} {text.strip()}".strip())
        chiming = self._begin_speaking(wait=False)
        after = None if chiming is None else chiming.join
        for sentence in split_sentences(words):
            # An earlier piece may yield no audio, so every piece must follow the cue.
            self._speaker.queue(sentence, track_reply=True, after=after)
        if self._silent():  # spoken over or hushed while these were being queued
            self._speaker.hush()

    def _play(self, sound: Sound) -> None:
        """Queue a sound an operation made (a song) after the reply's words (the `play` hook).

        It plays like speech: spoken over with the wake word, ended by `jarvisctl hush`, and not
        played at all while paused or after a hush.
        """
        if self._silent():
            return
        self._note_first_words()
        self._begin_speaking()
        self._speaker.queue_sound(sound.pcm, sound.rate, sound.lyrics, sound.times)
        if self._silent():  # spoken over or hushed while it was being queued
            self._speaker.hush()

    def _said(self, text: str) -> None:
        """Log the reply's words as far as they were passed to the speaker (`saying`).

        The chat window types them out while they play, so a spoken reply shows as it is said,
        not only once it has played; the reply event that follows replaces them. "" drops them.
        """
        self._saying = text
        if self._audit is not None:
            self._audit.record("saying", text=text)

    def _hush(self) -> None:
        """Drop the reply's words not heard yet (the agent's `hush` hook)."""
        if self._saying:
            self._said("")
        self._speaker.hush()
        if self.state is State.SPEAK:
            self.state = State.THINK

    def _asked_quiet(self) -> None:
        """Note that the owner asked for silence (the agent's `quiet` hook): no follow-up."""
        self._note_told()
        self._said_nothing = True

    def hush(self) -> None:
        """Stop speaking now (`jarvisctl hush`, from another thread).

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
            log.exception("could not say a line of %d characters", len(text))

    def _cue(self, text: str) -> None:
        """Say a line while the agent works, then let the loop carry on thinking."""
        self._note_told()
        self._try_say(text)
        if self.state is State.SPEAK:
            self._watch_work()

    def _greet(self, *, owner: bool = True) -> None:
        """Answer a wake word that came alone, never with the same words twice running.

        Some greetings say a name: the owner's (when one is set), or with `owner` off, the name
        PC audio's caller goes by.
        """
        acks = self._acks
        lines = greetings(acks.name(owner=owner) if acks is not None else "")
        self._greeted = secrets.choice([line for line in lines if line != self._greeted])
        self._try_say(self._greeted)

    def _working_timer(
        self, origin: Origin, *, scheduled: bool, taken: Callable[[], None] | None = None
    ) -> tuple[threading.Thread, threading.Event] | None:
        """Start saying what the request is doing if it takes long; None when it may not.

        A request that runs on its own, or was heard in PC audio, says nothing: the first is
        not one the owner just made, and the second may be anyone's words in a call. The same
        two never hear the thinking sound (`audio.thinking_sound`), nor does a request while every
        PC output is listened to, where the sound would be captured as PC audio. `taken` says
        the line for a request taken (`_progress_ladder`), again only for the owner's own.
        Returns the thread with the event that ends it.
        """
        own = not (scheduled or origin is Origin.PC_AUDIO)
        thinking = own and self._cfg.thinking_sound and not self._hears_every_output()
        taken = taken if own else None
        with self._words_lock:
            self._progress, self._progress_at, self._narrated = [], 0.0, 0
            self._progress_on = own and self._cfg.working_line_s > 0
            if not self._progress_on and not thinking and taken is None:
                return None
        done = threading.Event()
        ladder = threading.Thread(
            target=logfiles.carrying(self._progress_ladder),
            args=(done,),
            kwargs={"lines": self._progress_on, "thinking": thinking, "taken": taken},
            name="jarvis-working-line",
            daemon=True,
        )
        ladder.start()
        return ladder, done

    def _hears_every_output(self) -> bool:
        """Whether PC audio is listened to on every output, so a sound Jarvis plays is captured."""
        return self._pc is not None and not self._cfg.pc_audio_apps

    def _arm_failed(self, origin: Origin, *, scheduled: bool = False) -> None:
        """Say whether this request's failure plays the failed cue: the owner's own, not PC audio.

        It is off with `audio.acknowledge = "off"`, as the other cues of a request are.
        """
        self._failed_cue = (
            self._cfg.acknowledge != "off" and origin is Origin.OWNER_SPEECH and not scheduled
        )
        self._failed_cued = False

    def _play_failed(self) -> None:
        """Play the failed cue, once, before the apology for a request that failed.

        On its own thread, after the cue before it, so the agent is not held; the speech that
        follows waits for it (`_begin_speaking`).
        """
        if not self._failed_cue or self._failed_cued or self._silent():
            return
        self._failed_cued = True
        self._queue_chime("failed")

    def _queue_chime(self, kind: Cue) -> None:
        """Play a cue after any cue or acknowledgement already playing."""
        with self._words_lock:
            before = self._playing_cue()
            self._chiming = threading.Thread(
                target=self._chime_after, args=(kind, before), name="jarvis-chime", daemon=True
            )
            self._chiming.start()

    def _chime_after(self, kind: Cue, before: threading.Thread | None) -> None:
        if before is not None:
            before.join()
        self._chime(kind)
