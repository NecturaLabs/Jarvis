"""Reminders, scheduled requests, the service's own lines and chat songs, said between requests."""

import functools
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from jarvis.policy import Origin
from jarvis.shortcuts import Reach
from jarvis_host import announce, modes
from jarvis_host.schedule import (
    PAUSE_DUE_S,
    BusyError,
    missed_words,
    reminder_words,
    same_job,
    scheduled_request,
    unsure_words,
)
from jarvis_host.voice.constants import (
    State,
)
from jarvis_host.voice.pc import VoicePc

if TYPE_CHECKING:
    from jarvis.operations import Sound
    from jarvis_host.schedule import Due, Job, Outcome

log = logging.getLogger(__name__)


class VoiceDue(VoicePc):
    """Serves the reminders and scheduled requests whose time came, and the service's notices."""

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
            self._held = [
                (held, at)
                for held, at in self._held
                if held.job in self._cut_off or not same_job(held.job, item.job)
            ]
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
                self._serve(functools.partial(self._say_notice, text), "job")
            served = bool(notices)
            due = self._take_due()
            while due:
                if self._should_stop() or self._paused() or self._clock() < self._busy_until:
                    # Still to be done: after the pause, by the next service or in a while.
                    self._held = [*self._held, *due]
                    break
                item, taken_at = due.pop(0)
                self._serve(functools.partial(self._run_due, item, taken_at), "job")
                served = True
        if not served:
            return False
        self._mic.drain()
        self._wake.reset()
        return True

    def _served_songs(self) -> bool:
        """Play each song a chat window handed over, between requests; return whether any played.

        Asked between every two audio frames, so with none waiting it answers at once. A song
        waits while the owner dictates, a meeting runs or a mode switch or an update holds the
        voice, and is dropped once it waited too long (`SongQueue`). It plays through the loop's
        own way of playing (`_play`): a request's wake word held while it plays, `jarvisctl hush` or
        a pause ends it, and the follow-up window never opens after it.
        """
        songs = self._songs
        if songs is None or not songs.waiting or self._dictating() is True or self._meeting():
            return False
        played = False
        with modes.voice_request() as admitted:
            if not admitted:
                return False
            while (sound := songs.take()) is not None:
                self._serve(functools.partial(self._sing, sound), "job")
                played = True
        if played:
            self._mic.drain()
            self._wake.reset()
        return played

    def _sing(self, sound: Sound) -> None:
        """Play a song from the chat and wait for it to end (or be spoken over)."""
        self._note_activity()
        self.state = State.SPEAK
        self._play(sound)
        self._end_speaking()

    def _wanted(self, job: Job) -> bool | None:
        """Note a job taken to run as started, unless it may not run (`JobStore.begin`).

        None when the store cannot say either: it may have been cancelled. So for a request that
        a pause cut off, which is only told of.

        Raises:
            BusyError: another program holds the jobs file, so the job is still to be done.
        """
        if job in self._cut_off:
            self._cut_off.remove(job)
            self._note_run(job, "stopped")
            return None
        try:
            return self._begin(job)
        except BusyError:
            raise
        except Exception:
            log.exception("could not read whether job %d may run", job.id)
            return None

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
        """Do a job whose time came, or keep it for later while another program holds the file."""
        try:
            wanted = self._wanted(due.job)
        except BusyError:
            log.info("the jobs file is in use: job %d is tried again", due.job.id)
            self._busy_until = self._clock() + PAUSE_DUE_S
            self._held.append((due, taken_at))
        else:
            self._do_due(due, taken_at, wanted=wanted)

    def _do_due(self, due: Due, taken_at: float, *, wanted: bool | None) -> None:
        """Say a due reminder, or carry out a due request as if it had just been asked.

        It is asked again by whoever asked for it: the owner, or PC audio for a request first
        heard there, with the outside text its request had seen counted as in the
        conversation. One that came too late is not done but audited as missed, and that is said,
        so the owner knows, but not of a repeating reminder, as its next time comes. A job of which
        nobody knows whether it ran is said so, too. One that the end of the service cuts off stays
        "started", so that the next service tells of it, and a request that a pause cuts off is told
        of after the pause. How late is counted now, as jobs served
        before it took time since it was taken at `taken_at`.
        """
        due = replace(due, late_s=due.late_s + self._clock() - taken_at)
        job = due.job
        if wanted is False:
            log.info("job %d was cancelled or begun after it came due: not done", job.id)
            return
        fields = {
            "id": job.id,
            "action": job.action,
            "late_s": round(due.late_s),
            "foreign": job.foreign,  # where it was asked for, so the audit shows why it asks
            "outside": list(job.outside),
        }
        if due.missed or wanted is None:
            log.info("job %d is %.0f s late, or may have run: not done", job.id, due.late_s)
            if self._audit is not None:
                self._audit.record("schedule_missed", **fields)
            if wanted is not None:  # else `begin` noted it, or will
                self._note_run(job, "missed")
            if wanted is None or job.action != "remind" or job.repeat == "none":
                self.state = State.SPEAK
                unsure = wanted is None or job.action == "remind"
                words = unsure_words(job) if unsure else missed_words(job)
                kind = announce.REMINDER if job.action == "remind" else announce.SCHEDULE
                announce.publish(words, kind)
                self._chime()
                self._say(words)
            return
        log.info("job %d is due (%s)", job.id, job.action)
        if self._audit is not None:
            self._audit.record("schedule_due", **fields)
        self._note_run(job, "started")  # kept first: a run Jarvis never finishes says so
        outcome: Outcome = "failed"
        asked = job.action == "do"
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
            if outcome != "stopped" or not self._should_stop():
                if outcome == "stopped" and asked and self._paused():
                    self._cut_off.append(job)  # it stays "started" until it is told of
                    self._held.append((due, taken_at))
                else:
                    self._note_run(job, outcome)
