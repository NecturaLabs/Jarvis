"""Serving requests: one at a time, then the one spoken over it or the follow-up that comes next."""

import functools
import logging
import time
from typing import TYPE_CHECKING

from jarvis import logfiles
from jarvis.logline import event, ms_since
from jarvis.policy import Origin
from jarvis.shortcuts import Reach
from jarvis_host import modes, stratalog
from jarvis_host.audio import (
    AudioError,
    MicPausedError,
)
from jarvis_host.voice.constants import (
    SORRY_INTERNAL,
    State,
)
from jarvis_host.voice.steer import VoiceSteer

if TYPE_CHECKING:
    from collections.abc import Callable


log = logging.getLogger(__name__)


class VoiceServe(VoiceSteer):
    """Runs a request, then each one the owner spoke over it or followed it with."""

    def _serve(self, request: Callable[[], None] | None, source: str = "mic") -> None:
        """Run one request, then each one the owner starts by speaking over Jarvis or follows on.

        `source` says in the logs where the first came from: the microphone, PC audio or a job.

        A failure is logged and apologised for, and the loop carries on; one that came from a
        lost microphone or speaker is not apologised for.
        """
        while request is not None:
            self._answered = False
            self._muted = False
            self._failed_cue = False  # armed by the request itself, if it is the owner's own
            self._note_activity()
            with logfiles.request_labels(channel="voice", source=source):
                self._serve_one(request)
            request, source = self._next_request(), "mic"
        self._end_clip("cut_off")  # a wake whose request was dropped
        self._close_recording()  # an activation whose request was dropped
        self._refresh_acknowledgements()  # a voice or name the request changed
        stratalog.move_when_full()

    def _serve_one(self, request: Callable[[], None]) -> None:
        """Run one request to its end, whatever that is, and log it."""
        began = time.perf_counter()
        failure: Exception | None = None
        try:
            request()
        except MicPausedError as exc:
            failure = exc
            log.info("the request ended: Jarvis was paused")
        except AudioError as exc:  # the microphone or speaker is gone: an apology helps nobody
            failure = exc
            log.warning("the request ended: %s", exc)
        except Exception as exc:
            failure = exc
            log.exception("the request failed")
            if not self._cancelled():
                self._play_failed()  # the failed cue, then the apology
                self._try_say(SORRY_INTERNAL)
        finally:
            self.state = State.IDLE
            self._note_activity()
        paused = isinstance(failure, MicPausedError) or self._cancelled()
        event(
            log,
            "voice.request.ended",
            "A spoken request ended",
            outcome="stopped" if paused else "failed" if failure is not None else "ok",
            answered=self._answered,
            error=failure,
            duration_ms=ms_since(began),
        )

    def _next_request(self) -> Callable[[], None] | None:
        """Return the request that follows the last one: spoken over it, or in the follow-up."""
        self._answer_late_steers()  # words it ended before taking are a request of their own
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
            or self._mic_muted()  # nothing would be heard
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

    def _serve_if_admitted(self, request: Callable[[], None]) -> None:
        with modes.voice_request() as admitted:
            if admitted:
                self._serve(request)
