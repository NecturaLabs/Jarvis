"""Spoken acknowledgements (#119): the layer of `VoiceLoop` that plays them, or the cues instead.

With `audio.acknowledge = "spoken"` and the lines made (`acklines.Acknowledgements`), the wake word
gets a line that names the owner in place of the wake chime, and a request taken gets a short line
in place of the heard cue; until the lines are made, or with `"sounds"`, the cues play. `"off"`
keeps only the wake chime. A wake line plays at once: what the microphone hears while it plays,
and `LINE_TAIL_S` after, is made silent before speech detection and transcription, and the wait
for the request grows by as much. The wake word said over Jarvis's own speech keeps the chime. The
line for a request taken is said on the waiting ladder's thread (`VoiceSpeech._progress_ladder`),
`TAKEN_LINE_S` into the agent's work, and only while nothing was said, nothing plays and the model
has not begun writing the answer, so a quick answer is never held back for it; an answer whose
words come while the line plays is made meanwhile and follows it. PC audio gets a wake line that
names nobody (whoever spoke is not known) and no line when its request is taken; a scheduled
request gets neither.
"""

import logging
import threading
import time
from typing import TYPE_CHECKING

from jarvis_host.voice.acklines import LINE_TAIL_S, WakeLine
from jarvis_host.voice.speakable import speakable
from jarvis_host.voice.speech import VoiceSpeech

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.voice.acklines import Clip

log = logging.getLogger(__name__)


class VoiceAcknowledge(VoiceSpeech):
    """Plays the acknowledgements: spoken lines, or the cues that stand in for them."""

    def _speaks(self) -> bool:
        """Whether acknowledgements are spoken now: on, and the lines are made for this voice."""
        acks = self._acks
        return self._cfg.acknowledge == "spoken" and acks is not None and acks.refresh()

    def _cues_on(self) -> bool:
        """Whether the cues besides the wake chime may play (`audio.acknowledge` is not off)."""
        return self._cfg.acknowledge != "off"

    def _refresh_acknowledgements(self) -> None:
        """Have the lines made again if the voice or the name changed, off the wake word's path."""
        if self._cfg.acknowledge == "spoken" and self._acks is not None:
            self._acks.refresh()

    def _wake_clip(self, *, named: bool) -> Clip | None:
        acks = self._acks
        if acks is None or self._cfg.acknowledge != "spoken":
            return None
        return acks.wake_line(named=named)

    def _start_wake_ack(self, wake_at: float) -> WakeLine | None:
        """Start the wake word's acknowledgement on its own thread; return the line, if spoken.

        A spoken line may name the owner, or PC audio's caller when PC audio said it too. None:
        the wake chime plays instead (sounds, off, or the lines are not made yet).
        """
        clip = self._wake_clip(named=not self._heard_on_pc(wake_at))
        if clip is None:
            self._chiming = threading.Thread(
                target=self._listening_chime, name="jarvis-chime", daemon=True
            )
            self._chiming.start()
            return None
        line = WakeLine(clip.seconds + LINE_TAIL_S, threading.Event())
        self._chiming = threading.Thread(
            target=self._play_ack,
            args=(clip, line.ended, self._cue_started),
            name="jarvis-chime",
            daemon=True,
        )
        self._chiming.start()
        return line

    def _cue_started(self) -> None:
        self._cue_at = self._clock()

    def _pc_wake_ack(self) -> None:
        """Acknowledge PC audio's wake word: a line that may name its caller, or the wake chime."""
        clip = self._wake_clip(named=False)
        if clip is None:
            self._chime()
        else:
            self._play_ack(clip)

    def _play_ack(
        self,
        clip: Clip,
        ended: threading.Event | None = None,
        started: Callable[[], None] | None = None,
    ) -> None:
        acks = self._acks
        try:
            if acks is not None:
                acks.play(clip, started)
        except Exception:
            log.exception("could not play the spoken acknowledgement")
        finally:
            if ended is not None:
                ended.set()

    def _say_taken(self) -> None:
        """Say the line for a request taken, unless words are on their way or anything plays.

        Words are on their way once the model has begun writing the answer's, even before a
        piece of it is whole (`_note_answering`): the answer itself then tells the owner.

        Called on the waiting ladder's thread; it returns once the line has played. The answer's
        words wait for it (`_begin_speaking`), as they wait for a cue.
        """
        acks = self._acks
        if acks is None:
            return
        with self._words_lock:
            chiming = self._chiming
            if (
                self._answering
                or self._progress
                or not self._still_quiet()
                or (chiming is not None and chiming.is_alive())
            ):
                return
            clip = acks.taken_line()
            if clip is None:
                return
            playing = threading.Thread(
                target=self._play_ack, args=(clip,), name="jarvis-chime", daemon=True
            )
            self._chiming = playing
            playing.start()
        playing.join()

    def say_progress(self, text: str) -> bool:
        """Say `text`, the model's own line about the work in hand (#120); whether it was queued.

        Only while a request that may say working lines runs (`audio.working_line_s`), its
        answer has not started, the owner did not ask for quiet and it is not hushed. It takes a
        working line's place: the next fixed one waits the gap after it that follows its own
        (`_progress_ladder`), and the line for a request taken is not said after it. Playback
        follows any cue or line still playing, while the agent carries on with its work.
        """
        line = speakable(text)
        if not line:
            return False
        with self._words_lock:
            if (
                not self._progress_on
                or self._first_words is not None
                or self._told
                or self._silent()
            ):
                return False
            chiming = self._playing_cue()
            self._progress.append(line)
            self._narrated += 1
            self._progress_at = time.monotonic()
            self._speaker.queue(line, after=None if chiming is None else chiming.join)
            if self._silent():  # spoken over or hushed while it was being queued
                self._speaker.hush()
        return True
