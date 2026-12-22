"""The screen watches: their checks, run while the loop is idle, and the lines they make."""

import functools
import logging
import threading
from typing import TYPE_CHECKING

from jarvis_host import announce, modes
from jarvis_host.voice.constants import (
    SCREEN_GRACE_S,
    SCREEN_LOCK_CACHE_S,
    SCREEN_LOCK_MAX_S,
    State,
)
from jarvis_host.voice.due import VoiceDue

if TYPE_CHECKING:
    from jarvis_host.voice.parts import (
        ScreenChecks,
    )

log = logging.getLogger(__name__)


class VoiceScreens(VoiceDue):
    """Runs the screen watches' checks while idle and says what they found between requests."""

    def _screen_locked(self, screens: ScreenChecks) -> bool:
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

    def _screen_quiet(self, screens: ScreenChecks, *, grace: bool) -> bool:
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

    def _screen_check(self, screens: ScreenChecks) -> None:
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

    def _said_watch(self, screens: ScreenChecks) -> bool:
        """Say the lines the checks made; they stay for later when no request may start now."""
        with screens.lock:
            lines, screens.lines = screens.lines, []
        with modes.voice_request() as admitted:
            if not admitted:
                with screens.lock:
                    screens.lines[:0] = lines
                return False
            for said, written in lines:
                self._serve(functools.partial(self._announce, said, written), "job")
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
