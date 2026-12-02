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
from dataclasses import replace
from typing import TYPE_CHECKING

from jarvis import announce, modes
from jarvis.audio import (
    AudioError,
    MicPausedError,
)
from jarvis.policy import Origin
from jarvis.schedule import missed_words, reminder_words, scheduled_request
from jarvis.shortcuts import Reach
from jarvis.voice.constants import (
    SCREEN_GRACE_S,
    SCREEN_LOCK_CACHE_S,
    SCREEN_LOCK_MAX_S,
    State,
)
from jarvis.voice.pc import VoicePc

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.schedule import Due, Job, Outcome
    from jarvis.voice.parts import (
        ScreenChecks,
    )

log = logging.getLogger(__name__)


class VoiceLoop(VoicePc):
    """Runs the listen-think-speak cycle until stopped."""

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
        conversation. One that came too late is not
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
