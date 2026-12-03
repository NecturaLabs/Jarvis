"""The chat window's state and what every layer draws with: transcript, notes, footer, toolbar."""

import contextlib
import inspect
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, override

from rich.table import Table
from rich.text import Text
from textual import on
from textual.app import App
from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.widgets import Static

from jarvis import paths
from jarvis.activity import Shown, when_said, working_line
from jarvis.chat.commands import VERBOSITY
from jarvis.chat.reveal import Reveal
from jarvis.chat.services import Announcements, Services, Session, Tail
from jarvis.chat.settings import Pending, SettingsPanel
from jarvis.chat.widgets import (
    DOWN_ARROW,
    SEPARATOR,
    STAR,
    UP_ARROW,
    Chain,
    Entry,
    FooterItem,
    Note,
    PointerList,
    PromptArea,
    Request,
    TodoPanel,
    Working,
    fit_footer,
    footer_items,
    footer_line,
    status_text,
    toolbar,
    welcome,
    working_rows,
)
from jarvis.config import ChatConfig

if TYPE_CHECKING:
    from collections.abc import Callable

    from rich.console import RenderableType
    from textual.notifications import SeverityLevel
    from textual.timer import Timer
    from textual.widget import Widget

    from jarvis.askowner import Question
    from jarvis.chat.project import Project
    from jarvis.operations import Notice
    from jarvis.pictures import Picture
    from jarvis.sysinfo import Stats
    from jarvis.todos import Todo


POLL_S = 0.25


STATUS_S = 10.0


STATS_S = 2.0


TICK_S = 0.12


MAX_ENTRIES = 600  # transcript widgets kept; older ones are removed


SPINNER = "·✢✳✶✻✽✻✶✳✢"


MENU_HINTS = (
    "tab completes · enter runs · esc closes",
    "tab completes · enter runs",
    "tab · enter · esc",
)


FOOTER_MARGIN = 6  # the rows under the input: from its text column to the content's right edge


NOTICE_S = 5.0  # how long a notice stays in the footer's place, unless it says otherwise
NOTICE_STYLES: dict[SeverityLevel, str] = {"information": "", "warning": "yellow", "error": "red"}


@dataclass(slots=True)
class Work:
    """The request that runs now: what it says it does, its draft, and words waiting for it."""

    started: float
    label: str = "Thinking"
    tokens: str = ""  # what is written so far and how fast, while an answer is written
    rate: str = ""
    step: int = 0  # the model call the request is on, and the last action it did (`Progress`)
    last: str = ""
    stop: threading.Event = field(default_factory=threading.Event)
    draft: str = ""  # the reply as far as its draft shows it
    reveal: Reveal = field(default_factory=lambda: Reveal(time.monotonic))
    typing: bool = False  # frames of the draft run: words are left to show
    done: bool = False  # the request settled: its draft is gone, no frame draws one again
    # (words, source, the row showing them) typed or spoken meanwhile, not yet taken
    steering: list[tuple[str, str, Request]] = field(
        default_factory=list[tuple[str, str, "Request"]]
    )
    notices: list[Notice] = field(default_factory=list["Notice"])  # answers to its questions
    taking: bool = True  # the request still takes steering; once it ends, the words wait
    running: bool = True  # the agent still works on the conversation: it is not archived now
    began: bool = False  # its worker started: it archives at close, once the agent is done
    archive: bool = False  # it was asked to be archived meanwhile: once the agent is done

    def relabel(self, label: str) -> None:
        """Say what it does now, with no figures of an answer being written."""
        self.label, self.tokens, self.rate = label, "", ""


@dataclass(slots=True)
class Heard:
    """The voice's process (`voice_state`), seen in the audit log while it runs.

    The window cannot stop it, so its working line says what it does and how long, nothing more.
    """

    state: str  # the voice loop's state
    started: float
    seen: float  # when the log last said anything of it
    label: str = "Thinking"


class Transcript(VerticalScroll):
    """The scrolling list of entries; it says so when its size changes, so the window can follow."""

    class Resized(Message):
        """The transcript got more or fewer rows (the command menu opened, a row appeared)."""

    def on_resize(self) -> None:
        """Tell the window, which keeps the newest entry in view while following."""
        self.post_message(self.Resized())


class ChatBase(App[None]):
    """The window's state and drawing; the layers above add what it does (see `ChatApp`)."""

    def __init__(  # ruff: ignore[too-many-arguments] - collaborators and keyword-only settings
        self,
        tail: Tail,
        session: Session | None,
        *,
        unavailable: str = "",
        name: str = "Jarvis",
        settings: ChatConfig | None = None,
        services: Services | None = None,
        session_id: str = "",
        poll_s: float = POLL_S,
        status_s: float = STATUS_S,
        stats_s: float = STATS_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Show what `tail` reads and send typed requests to `session`.

        Without a session, typing says why (`unavailable`). `session_id` marks the audit events
        of this window's own agent, which the window shows as they happen instead. `clock` times
        the working line, the question's arming and the second Ctrl+C.
        """
        # The terminal's own colours from the start: Textual picks its NO_COLOR filter as the
        # window is made, and before the ANSI theme it took one that drew every word in black.
        super().__init__(ansi_color=True)
        self.theme = "ansi-dark"
        self._tail = tail
        self._session = session
        self._unavailable = unavailable
        self._persona_name = name
        self._settings = settings or ChatConfig()
        self._services = services or Services()
        self._chain: Chain | None = None  # the calls of one tool in a row, shown as one step
        self._pending: Pending | None = None  # a risky setting asked to be turned on, unconfirmed
        self._changed_jarvis = False  # a setting the voice service reads changed in /config
        # Requests typed while one ran, waiting their turn: words, pictures, pastes.
        # words, pictures, pastes, source, typed answer, the outside text a question was written
        # after, and the row showing them (None: none)
        self._queued: list[
            tuple[str, list[Picture], list[str], str, str, frozenset[str], Request | None]
        ] = []
        self._session_id = session_id
        self._poll_s = poll_s
        self._status_s = status_s
        self._stats_s = stats_s
        self._clock = clock
        self._lock = threading.Lock()
        self._work: Work | None = None
        self._heard: Heard | None = None  # a spoken request the log shows running
        self._closing = False
        self._announce_stop = threading.Event()
        self._announce_feed: Announcements | None = None
        self._ask: Question | None = None  # the model's question that is open
        self._ask_marked: set[int] = set()  # the options marked, when several may be
        self._ask_shown = float("-inf")  # when the picker last appeared: a key sooner is not for it
        self._ask_typing = False  # the picker's own input is open (Other)
        self._todo_items: tuple[Todo, ...] = ()
        self._window_thread = 0
        self._recall = 0  # how far back ↑ has gone; 0 is the line being written
        self._draft = ""
        self._draft_pastes: list[str] = []  # what was pasted into the draft, while ↑ is away
        self._ticker: Timer | None = None
        self._status = ""
        self._stats: Stats | None = None
        self._who: tuple[str, str] = ("", "")  # the mode Jarvis is in and its model's name
        self._project: Project | None = None
        self._effort = ""  # the effort the next request starts at, as last read ("" for unknown)
        self._identity_read: int = 0  # counts the footer's reads: an older read's result is dropped
        self._quit_armed = float("-inf")
        self._exchanges: list[tuple[str, str]] = []  # ("you", "pc" or "jarvis", words), for /export
        self._history = self._services.history
        self._stick = True  # follow new entries down until the owner scrolls up
        self._below = 0  # the entries that came while the owner read further up
        self._attached: dict[int, Picture] = {}  # by the number in their `[Image #N]` tag
        self._pastes: list[str] = []  # text pasted into the input since it was last empty
        self._picture_number = 0
        self._notice: tuple[str, SeverityLevel] | None = None  # said in the footer's place now
        self._notices = 0  # counts them: an older one's timer leaves a newer one be

    def _close_archive(self) -> None:
        """Archive the conversation, with the log's last events, as the window closes."""
        archive = self._services.archive
        try:
            if archive is not None:
                for entry in self._tail.read():
                    if self._session_id and entry.get("session") == self._session_id:
                        archive.record(entry)
                if self._session is not None:
                    archive.save(self._session.memory)
        finally:
            self._tail.close()

    @override
    def notify(
        self,
        message: str,
        *,
        title: str = "",
        severity: SeverityLevel = "information",
        timeout: float | None = None,
        markup: bool = True,
    ) -> None:
        """Say `message` in the footer's place for `timeout` seconds, as Claude Code does.

        Textual's toast would cover the input and the toolbar and draw on the terminal's black.
        The words are shown as they are, never as markup; a warning is yellow, an error red.
        """
        del title, markup
        self._notices += 1
        number = self._notices
        self._notice = (message, severity)
        self._tick()

        def done() -> None:
            if self._notices == number:
                self._notice = None
                self._tick()

        self.set_timer(NOTICE_S if timeout is None else timeout, done)

    def _input(self) -> PromptArea:
        return self.query_one("#input", PromptArea)

    def _welcome(self) -> RenderableType:
        lines = (
            [
                Text(f"Typed requests are off: {self._unavailable}", style="yellow"),
                Text("/help lists the commands and keys.", style="bright_black"),
            ]
            if self._unavailable
            else [
                Text(
                    "Ask anything, or tell me what to do. /help lists the commands and keys.",
                    style="bright_black",
                )
            ]
        )
        memory = self._session.memory if self._session is not None else None
        if memory is not None and (memory.turns or memory.summary):
            when = (
                when_said(
                    datetime.fromtimestamp(memory.saved_at, UTC),
                    twelve_hour=self._services.twelve_hour,
                )
                if memory.saved_at
                else "earlier"
            )
            count = len(memory.turns)
            lines.append(
                Text.assemble(
                    ("Continuing the conversation from ", "bright_black"),
                    (when, ""),
                    (f" · {count} turn{'' if count == 1 else 's'}", "bright_black"),
                    (" and a summary" if memory.summary else "", "bright_black"),
                    (" · /clear starts a new one", "bright_black"),
                )
            )
        return welcome(self._persona_name, lines)

    @staticmethod
    def _labelled(label: str, text: str) -> Table:
        grid = Table.grid(padding=(0, 1))
        grid.add_column(no_wrap=True)
        grid.add_column(ratio=1)
        grid.add_row(Text(f"{STAR} {label}", style="cyan"), Text(text, style="bright_black"))
        return grid

    def _mount(self, widget: Widget) -> None:
        """Add `widget` to the transcript; follow it down when the owner was at the bottom.

        Anything shown but a detail ends the chain of calls before it (`_chained`).
        """
        if not (isinstance(widget, Entry) and widget.shown.detail):
            self._chain = None
        transcript = self.query_one("#transcript", VerticalScroll)
        transcript.mount(widget)
        if self._stick:
            widget.call_after_refresh(self._follow_down)
        else:
            widget.call_after_refresh(lambda: self._count_below(widget))
        children = transcript.children
        excess = len(children) - MAX_ENTRIES
        if excess > 0:
            for old in list(children)[1 : excess + 1]:  # the welcome card stays first
                old.remove()

    def _follow_down(self) -> None:
        """Keep the newest entry in view while the owner has not scrolled up to read.

        It also runs from timers and after a refresh, so it does nothing once the window is gone.
        """
        with contextlib.suppress(NoMatches):
            transcript = self.query_one("#transcript", VerticalScroll)
            if self._stick and transcript.scroll_y < transcript.max_scroll_y:
                transcript.scroll_end(animate=False)

    @on(Transcript.Resized)
    def _transcript_resized(self) -> None:
        """The transcript shrank or grew: stay at the newest entry if that is where it was."""
        self.call_after_refresh(self._follow_down)

    def _scrolled(self, scroll_y: float) -> None:
        with contextlib.suppress(NoMatches):
            transcript = self.query_one("#transcript", VerticalScroll)
            self._stick = scroll_y >= transcript.max_scroll_y - 1
            if self._stick:
                self._below = 0
            self._draw_below()

    def _count_below(self, widget: Widget) -> None:
        """Count a row that came while scrolled up, if it shows at this verbosity."""
        level = widget.shown.level if isinstance(widget, Entry | Chain) else "replies"
        shows = VERBOSITY.index(self._settings.verbosity) >= VERBOSITY.index(level)
        if not self._stick and shows:
            self._below += 1
            with contextlib.suppress(NoMatches):
                self._draw_below()

    def _draw_below(self) -> None:
        below = self.query_one("#below", Static)
        below.update(f"{DOWN_ARROW} {self._below} new{SEPARATOR}end jumps down")
        below.display = self._below > 0 and not self._stick

    @on(PromptArea.Jump)
    def _jump_down(self) -> None:
        """End at the end of a line: go down to the newest entry and follow it again."""
        self._stick = True
        self._below = 0
        self.query_one("#transcript", VerticalScroll).scroll_end(animate=False)
        self._draw_below()

    def _note(self, body: RenderableType | str, kind: str = "note") -> None:
        if isinstance(body, str):
            self._mount(Entry(Shown("", kind, body, nested=kind in {"result", "detail"})))
        else:
            self._mount(Note(body))

    def _identity(self) -> list[FooterItem]:
        """Return the footer's items: the model, its effort, the project and the services."""
        mode, name = self._who
        model = name or (f"{mode} mode" if mode else "")
        project = self._project if mode == "coding" else None
        return footer_items(model, self._effort, project, self._status, paths.environment())

    def _draw_toolbar(self) -> None:
        use = self._session.context_use() if self._session is not None else None
        width = max(0, self.size.width - FOOTER_MARGIN)
        toolbar_line = toolbar("", self._stats, use, width, self._services.temperature_unit)
        self.query_one("#toolbar", Static).update(toolbar_line)

    def _from_worker(self, update: Callable[..., object], *args: object) -> None:
        """Run `update` on the window's thread, from a worker; nothing once the window is gone.

        A worker can finish while the window closes: its widgets may be gone by then. An `update`
        that returns an awaitable is awaited before the worker goes on.
        """

        async def run() -> None:
            with contextlib.suppress(NoMatches):
                result = update(*args)
                if inspect.isawaitable(result):
                    await result

        with contextlib.suppress(RuntimeError):  # the window has closed
            self.call_from_thread(run)

    def _on_window(self, update: Callable[..., object], *args: object) -> None:
        """Run `update` on the window's thread: at once when called from it, else from a worker."""
        if threading.get_ident() == self._window_thread:
            with contextlib.suppress(NoMatches):  # the window is closing
                update(*args)
        else:
            self._from_worker(update, *args)

    def _bottom(self) -> None:
        """Show the toolbar as its setting says, but not while the command menu is open.

        The newest entry stays in view.
        """
        toolbar = self.query_one("#toolbar")
        wanted = self._settings.toolbar and not self.query_one("#menu").display
        if toolbar.display != wanted:
            toolbar.display = wanted
            self.call_after_refresh(self._follow_down)
        self._draw_menu_more()

    def _draw_menu_more(self, _scroll_y: float = 0.0) -> None:
        """Say under the command menu how many of its rows are out of sight, above and below.

        Claude Code's menus count them the same way: "↓ 9 more".
        """
        with contextlib.suppress(NoMatches):  # a timer's or a scroll's call, as the window closes
            menu = self.query_one("#menu", PointerList)
            more = self.query_one("#menu-more", Static)
            rows = menu.scrollable_content_region.height
            above = round(menu.scroll_y)
            below = max(0, menu.option_count - above - rows)
            parts = [
                f"{UP_ARROW} {above} more" if above else "",
                f"{DOWN_ARROW} {below} more" if below else "",
            ]
            more.update(SEPARATOR.join(part for part in parts if part))
            wanted = bool(menu.display and rows and (above or below))
            if more.display != wanted:
                more.display = wanted
                self.call_after_refresh(self._follow_down)

    def _tick(self) -> None:
        """Redraw the working line, the hints and the footer.

        It also runs from a timer, so it does nothing once the window is being taken down.
        """
        with contextlib.suppress(NoMatches):
            self._draw_tick()

    def _draw_footer(self) -> None:
        hints = self.query_one("#hints", Static)
        status = self.query_one("#status", Static)
        width = max(0, self.size.width - FOOTER_MARGIN)
        keys = (
            ("",)  # a question gives its own keys
            if self._ask_visible()
            else self.query_one("#settings", SettingsPanel).hint
            if self.query_one("#settings").display
            else MENU_HINTS
            if self.query_one("#menu").display
            else None
        )
        if self._notice is not None:
            message, severity = self._notice
            notice, said = footer_line((message,), self._status, width)
            left, right = Text(notice, style=NOTICE_STYLES[severity]), status_text(said)
        elif keys is None:
            left, right = fit_footer(self._identity(), width)
        else:
            hint, said = footer_line(keys, self._status, width)
            left, right = Text(hint, style="bright_black"), status_text(said)
        hints.update(left)
        status.update(right)
        status.display = bool(right)

    def _draw_tick(self) -> None:
        self._bottom()
        self._draw_footer()
        work = self._work
        working = self.query_one("#working", Static)
        if work is None:
            self._draw_heard(working)
            return
        stopping = work.stop.is_set()
        asking = self._ask is not None and self._ask.wait
        verb = "Stopping" if stopping else "Waiting for your answer" if asking else work.label
        only = stopping or asking  # nothing else is known to say
        step, last = ("", "") if only else working_line(work.step, work.last)
        line = Working(
            SPINNER[int(self._clock() / TICK_S) % len(SPINNER)],
            verb,
            self._clock() - work.started,
            tokens="" if only else work.tokens,
            rate="" if only else work.rate,
            step=step,
            last=last,
            interrupt=not only,
        )
        working.update(working_rows(line, working.size.width or self.size.width))
        working.display = True

    def _draw_heard(self, working: Static) -> None:
        """Show what a spoken request is doing, when the window has no request of its own."""
        heard = self._heard
        if heard is None:
            working.display = False
            return
        line = Working(
            SPINNER[int(self._clock() / TICK_S) % len(SPINNER)],
            heard.label,
            self._clock() - heard.started,
            interrupt=False,  # esc stops the window's own request, never the voice's
        )
        working.update(working_rows(line, working.size.width or self.size.width))
        working.display = True

    def _draw_todos(self) -> None:
        with contextlib.suppress(NoMatches):  # a timer's or a resize's call, as the window closes
            self.query_one("#todos", TodoPanel).draw(
                self._todo_items,
                max(0, self.size.width - 4),
                self.size.height,
                room=not self.query_one("#settings").display,
            )

    @staticmethod
    def _tag(number: int) -> str:
        return f"[Image #{number}]"

    @staticmethod
    def _panel(title: str, body: RenderableType, footer: str = "") -> Table:
        grid = Table.grid()
        grid.add_column(width=2)
        grid.add_column()
        grid.add_row(Text(STAR, style="cyan"), Text(title, style="bold"))
        grid.add_row("", body)
        if footer:
            grid.add_row("", "")
            grid.add_row("", Text(footer, style="bright_black"))
        return grid

    def _archive_now(self) -> None:
        """Write the conversation into the archive as it is now, or once the agent is done.

        While the agent works on it (a request, a compaction), the memory may be changing: it
        is written once the agent is done (when the request settles), never mid-way.
        """
        with self._lock:
            work = self._work
            if work is not None and work.running:
                work.archive = True
                return
        archive = self._services.archive
        if archive is not None and self._session is not None:
            archive.save(self._session.memory)

    def _ran(self, work: Work | None, *, changed: bool = False) -> None:
        """Note, from the worker, that the agent is done with the conversation.

        `changed` says it changed (a request ended), so the archive writes it. When the window
        closed meanwhile, nothing on its thread runs any more, so it is archived from here.
        """
        if work is None:
            return
        with self._lock:
            work.running = False
            closing = self._closing
        archive = self._services.archive
        if changed and archive is not None:
            archive.touch()
        if closing:
            self._close_archive()

    def _busy(self) -> bool:
        with self._lock:
            return self._work is not None

    def _ask_visible(self) -> bool:
        return self._ask is not None and bool(self.query_one("#ask").display)

    def _sync_panels(self) -> None:
        """Show the one panel that owns the bottom: settings, else the picker, else the input."""
        settings = bool(self.query_one("#settings").display)
        ask = self._ask is not None and not settings
        self.query_one("#ask").display = ask
        self.query_one("#prompt").display = not (settings or ask)

    def _focus_main(self) -> None:
        """Put the focus where the keys belong: the picker, or the input."""
        if self._ask_visible():
            self.query_one("#ask-other" if self._ask_typing else "#ask-choices").focus()
        elif not self.query_one("#settings").display:
            self._input().focus()
