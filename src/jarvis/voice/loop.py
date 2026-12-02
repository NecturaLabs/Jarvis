"""The voice loop: IDLE -> CAPTURE -> TRANSCRIBE -> THINK -> SPEAK -> IDLE.

One thread owns the microphone and listens for the wake word while IDLE. While Jarvis works or
speaks, a watcher listens for it too (`audio.barge_in`): the owner saying it holds the speech and
the work while the request after it is heard; with one, the request in flight ends and the loop
answers the new one, and without, Jarvis goes on. A wake word that came alone is greeted aloud. A
sentence that would trigger the wake word by itself cannot be spoken over, and Jarvis's own voice
is drained from the capture once it is done. Every state has a timeout, and a request that fails is
apologised for without ending the loop.
"""

import functools
import logging
import threading
from typing import TYPE_CHECKING

from jarvis.audio import AudioError, MicPausedError
from jarvis.voice.constants import State
from jarvis.voice.screens import VoiceScreens

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)


class VoiceLoop(VoiceScreens):
    """Runs the listen-think-speak cycle until stopped."""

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
