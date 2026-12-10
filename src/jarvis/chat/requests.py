"""How the chat window runs requests: worker, draft, steering, the queue, handed-over words."""

from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING

from textual.css.query import NoMatches

from jarvis.activity import full_text, progress_parts, when_said
from jarvis.agent import Hooks, Progress
from jarvis.chat.asking import ChatAsking
from jarvis.chat.base import TICK_S, Work
from jarvis.chat.feed import joined
from jarvis.chat.reveal import FRAME_S
from jarvis.chat.widgets import STAR, Reply, Request, worked_line
from jarvis.handoff import HandoffError, State

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from jarvis.operations import Notice, Sound
    from jarvis.pictures import Picture


NOTES = frozenset({"answer", "timed_out", "closed"})  # the sources of a request begun by a note


STILL_WORKING = "I'm still working on the last request; esc stops it."


NO_REPLY = "The request ended without a reply."


def _how(source: str) -> str:
    """Return how words came, "" for typed, which is the way they usually do."""
    return "" if source == "typed" else source


class ChatRequests(ChatAsking):
    """Runs one request at a time, takes words typed or spoken meanwhile, and starts the next."""

    def _join_or_queue(
        self, text: str, source: str, pictures: Sequence[Picture] = (), pasted: Sequence[str] = ()
    ) -> bool:
        """Join the running request with `text` or queue it, and show it; return True on joining.

        `source` is how the words came ("typed", "spoken"), shown under them.
        """
        now = when_said(datetime.now(UTC), twelve_hour=self._services.twelve_hour)
        row = Request(text, "")
        row.add_class("pending")  # grey until the request takes the words
        with self._lock:
            work = self._work
            if (
                self._settings.while_working == "steer"
                and work is not None
                and work.taking
                and not pictures
                and not pasted
            ):
                work.steering.append((text, source, row))
                steer = True
            else:
                self._queued.append(
                    (text, list(pictures), list(pasted), source, "", frozenset(), row)
                )
                steer = False
        row.set_note(joined(_how(source), now, "steering" if steer else "queued"))
        self._mount(row)
        self._exchanges.append(("you", text))
        return steer

    def take_handoff(self, text: str) -> State:
        """Take the owner's spoken words the voice service handed over; return what was done.

        Called from the hand-off socket's thread. The words are the owner's own: they join the
        running request or start a new one, marked as spoken, like typed ones; typing and speaking
        never pause the work in progress.

        Raises:
            HandoffError: the chat cannot take requests, or the window is closing.
        """
        try:
            return self.call_from_thread(self._handed_over, text)
        except RuntimeError as exc:  # the window is not running (any more)
            msg = "the chat window is closing"
            raise HandoffError(msg) from exc

    def _handed_over(self, text: str) -> State:
        if self._session is None:
            msg = f"the chat cannot take requests: {self._unavailable}"
            raise HandoffError(msg)
        if self._busy():
            return State.STEERED if self._join_or_queue(text, "spoken") else State.QUEUED
        self._request(text, source="spoken")
        return State.STARTED

    def _take_steering(self, work: Work) -> list[str]:
        with self._lock:
            taken, work.steering = work.steering, []
        for _text, _source, row in taken:
            self._on_window(row.remove_class, "pending")
        return [text for text, _source, _row in taken]

    def _take_notices(self, work: Work) -> list[Notice]:
        with self._lock:
            taken, work.notices = work.notices, []
        return taken

    def _next_queued(self) -> None:
        """Start the next queued request, if any, once the window is idle."""
        with self._lock:
            if self._work is not None or not self._queued:
                return
            item = self._queued.pop(0)
        text, pictures, pasted, source, typed, outside, row = item
        if not self._request(
            text,
            pictures,
            pasted,
            shown=True,
            source=source,
            warn=False,
            typed=typed,
            outside=outside,
        ):
            with self._lock:  # another request took the window first: this one waits its turn
                self._queued.insert(0, item)
        elif row is not None:
            self._on_window(row.remove_class, "pending")

    def _start(self, label: str, *, warn: bool = True) -> bool:
        with self._lock:
            if self._work is not None:
                busy = True
            else:
                busy = False
                self._work = Work(self._clock(), label)
        if busy:
            if warn:
                self._note(STILL_WORKING, "warn")
            return False
        self._ticker = self.set_interval(TICK_S, self._tick)
        self._tick()
        return True

    def _finish(self, work: Work | None) -> None:
        with self._lock:
            if work is not None:
                work.taking = False
                # Words the request ended before taking run next, ahead of the queue.
                self._queued[:0] = [
                    (text, [], [], source, "", frozenset(), row)
                    for text, source, row in work.steering
                ] + [
                    (notice.text, [], [], notice.kind, notice.words, notice.outside, None)
                    for notice in work.notices
                ]
                work.steering = []
                work.notices = []
            if self._work is work:
                self._work = None
        self._from_worker(self._idle)
        self._from_worker(self._next_queued)

    def _request(  # ruff: ignore[too-many-parameters] - a request's words and where they came from
        self,
        text: str,
        pictures: Sequence[Picture] = (),
        pasted: Sequence[str] = (),
        *,
        shown: bool = False,
        source: str = "typed",
        warn: bool = True,
        typed: str = "",
        outside: frozenset[str] = frozenset(),
    ) -> bool:
        """Start a request; return False when another one holds the window (nothing was started)."""
        if self._session is None:
            self._note(f"Typed requests are off: {self._unavailable}", "warn")
            return True
        if not self._start("Thinking", warn=warn):
            return False
        work = self._work
        if work is None:
            return True
        if not shown:  # a queued request was shown when it was typed
            now = when_said(datetime.now(UTC), twelve_hour=self._services.twelve_hour)
            count = len(pictures)
            shared = "" if not count else "a picture" if count == 1 else f"{count} pictures"
            self._mount(Request(text, joined(_how(source), now, shared)))
            self._exchanges.append(("you", text))
        self.run_worker(
            lambda: self._handle(
                text,
                work,
                pictures,
                pasted,
                spoken=source == "spoken",
                noted=source if source in NOTES else "",
                typed=typed,
                outside=outside,
            ),
            thread=True,
            group="request",
        )
        return True

    def _handle(  # ruff: ignore[too-many-parameters] - a request's words and where they came from
        self,
        text: str,
        work: Work,
        pictures: Sequence[Picture] = (),
        pasted: Sequence[str] = (),
        *,
        spoken: bool = False,
        noted: str = "",
        typed: str = "",
        outside: frozenset[str] = frozenset(),
    ) -> None:
        session = self._session
        work.began = True
        hooks = Hooks(
            waking=lambda: self._relabel(work, "Waking the model; the first answer takes longer"),
            still_waiting=lambda: self._relabel(work, "Still loading the model"),
            cancelled=lambda: self._closing or work.stop.is_set(),
            draft=lambda text: self._take_draft(work, text),
            preview=lambda text: self._take_draft(work, text),
            hush=lambda: self._from_worker(self._drop_draft, work),
            steer=lambda: self._take_steering(work),
            notices=lambda: self._take_notices(work),
            condensed=lambda note: self._from_worker(self._note, note),
            progress=lambda p: self._progress(work, p),
            play=self._song_hook(),
        )
        reply = ""
        rate: float | None = None
        failed = False
        try:
            if session is not None:
                reply = session.handle(
                    text,
                    hooks,
                    pictures=pictures,
                    pasted=pasted,
                    spoken=spoken,
                    noted=noted,
                    typed=typed,
                    steered_by=outside,
                )
                rate = session.last_rate()
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - shown in the window, never raised
            failed = True
            self._from_worker(self._note, f"Something went wrong: {type(exc).__name__}", "error")
        finally:
            self._ran(work, changed=True)
            seconds = self._clock() - work.started
            stopped = work.stop.is_set() and not self._closing
            self._from_worker(
                partial(self._settle, stopped=stopped, failed=failed, rate=rate),
                work,
                full_text(reply),
                seconds,
            )
            self._finish(work)

    def _song_hook(self) -> Callable[[Sound], None] | None:
        """Return what plays a song for one request: the voice service does, the chat shows it.

        None without a voice service to hand it to. The count of stops its last answer gave is
        kept for the request's next verse, so one the owner stopped is refused it.
        """
        sing = self._services.sing
        if sing is None:
            return None
        stops: list[int | None] = [
            None if self._services.sing_stops is None else self._services.sing_stops()
        ]

        def play(sound: Sound) -> None:
            stops[0] = sing(sound, stops[0])
            self._from_worker(self._note, f"Singing: {sound.words}")

        return play

    def _take_draft(self, work: Work, text: str) -> None:
        """Take the reply as far as it is written, from the worker; start its frames if idle."""
        with self._lock:
            work.reveal.take(full_text(text))
            start = work.reveal.pending and not work.typing and not work.done
            work.typing = work.typing or start
        if start:
            self._from_worker(self._type_frame, work)

    async def _type_frame(self, work: Work) -> None:
        """Draw one frame of the reply being written; another follows only while words are left.

        So the animation costs nothing while the model thinks or the window is idle.
        """
        with self._lock:
            if work.done:
                work.typing = False
                return
            work.reveal.animated = self._settings.reply_text == "animated"
            text = work.reveal.frame()
            more = work.reveal.pending
            work.typing = more
        await self._show_draft(work, text)
        if more:
            self.set_timer(FRAME_S, partial(self._type_frame, work))

    async def _show_draft(self, work: Work, text: str) -> None:
        work.draft = text
        try:
            draft = self.query_one(".reply.draft", Reply)
        except NoMatches:
            if text:
                self._mount(Reply(text, draft=True))
            return
        await draft.write(text)
        if self._stick:
            self.call_after_refresh(self._follow_down)

    def _drop_draft(self, work: Work) -> None:
        with self._lock:
            work.reveal.clear()
        work.draft = ""
        for draft in self.query(".reply.draft"):
            draft.remove()

    async def _settle(  # ruff: ignore[too-many-parameters] - the request and how it ended
        self,
        work: Work,
        reply: str,
        seconds: float,
        *,
        stopped: bool,
        failed: bool = False,
        rate: float | None = None,
    ) -> None:
        # The draft is gone before the whole reply is mounted, so the two never show together:
        # what was still to be typed out shows at once, with the rest of the reply.
        with self._lock:
            work.done = True
            work.reveal.flush()
        work.draft = ""
        await self.query(".reply.draft").remove()
        done = datetime.now().astimezone()
        line = worked_line(
            seconds, done, rate, twelve_hour=self._services.twelve_hour, stopped=stopped
        )
        note = f"{STAR} {line}"
        if reply:
            self._mount(Reply(reply, note))
            self._exchanges.append(("jarvis", reply))
        elif stopped:
            self._note("Stopped.")
        elif not failed:  # a failure already said what became of it
            self._note(NO_REPLY)  # a request never ends with nothing on the screen
        self._archive_now()
        self._draw_toolbar()

    def _idle(self) -> None:
        if self._ticker is not None:
            self._ticker.stop()
            self._ticker = None
        self._tick()

    @staticmethod
    def _relabel(work: Work, label: str) -> None:
        work.relabel(label)

    @staticmethod
    def _progress(work: Work, progress: Progress) -> None:
        doing = progress_parts(progress.doing, progress.tokens, progress.rate)
        work.label, work.tokens, work.rate = doing.verb, doing.tokens, doing.rate
        work.step, work.last = progress.step, progress.last

    def _deliver_notice(self, notice: Notice) -> None:
        """Hand the model what became of its question: join the request that runs, or start one."""
        with self._lock:
            work = self._work
            if work is not None and work.taking:
                work.notices.append(notice)
                return
            # Idle or ending: it runs next, ahead of the queue, and is never dropped.
            self._queued.insert(
                0, (notice.text, [], [], notice.kind, notice.words, notice.outside, None)
            )
        self._next_queued()
