"""The chat window (`jarvis chat`): talk to Jarvis in writing and watch what it does, live.

Typed requests go to the window's own agent; its replies are rendered as Markdown as they are
written. What other Jarvis processes do (`jarvis ask`, other windows) is read from the shared audit
log and shown too, and with `[channels] shared` on (ADR 0030) the voice service's spoken requests
and replies as well, PC audio's marked so; off, the voice's work is left out (`VOICE_VIA`).
How much of the work in between shows is the verbosity: by default only requests and replies,
with a working line that says what Jarvis is doing; `steps` adds each tool call and its result,
`everything` the model calls and other details.

A question the agent asks opens a yes-or-no choice above the input; anything but a chosen yes is a
no, as by voice. A picture is attached as Claude Code does it: Ctrl+V pastes a copied picture (or
text), a file dropped on the terminal or `/image` attaches that file, and each shows as an
`[Image #N]` tag in the input; deleting the tag leaves the picture out. The layout follows Claude
Code's terminal interface, and the colours are the terminal's own, so the window takes the Omarchy
theme. Everything lines up on two columns: the marks of the transcript, the input's border and the
working line on the first, and the words, the caret and the footer two cells in.
"""

import logging
import threading
from typing import TYPE_CHECKING, ClassVar, override

from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, OptionList, Static

from jarvis.chat.base import Transcript
from jarvis.chat.commands import VERBOSITY
from jarvis.chat.configrows import SETTINGS
from jarvis.chat.requests import NO_REPLY
from jarvis.chat.services import Services, SharedSetting
from jarvis.chat.settings import SettingsPanel
from jarvis.chat.slash import SHORTCUTS, ChatSlash
from jarvis.chat.widgets import CHEVRON, AskList, ChoiceList, PointerList, PromptArea, TodoPanel

if TYPE_CHECKING:
    from collections.abc import Callable

    from textual.app import ComposeResult

    from jarvis.askowner import Question
    from jarvis.operations import Notice
    from jarvis.todos import Todo

# What other modules import from here; the rest lives in the layer modules `ChatApp` stands on.
__all__ = ["NO_REPLY", "SETTINGS", "SHORTCUTS", "ChatApp", "Services", "SharedSetting"]

log = logging.getLogger(__name__)


ASK_TICK_S = 0.5  # how often a question's countdown is looked at and drawn
QUIT_WINDOW_S = 2.0  # a second Ctrl+C this soon after the first leaves
PLACEHOLDER = "Ask anything \N{MIDDLE DOT} / for commands"
PLACEHOLDER_OFF = "Typed requests are off (see above); / for commands"
IDENTITY_S = 30.0  # how often the footer reads the mode, the model and coding mode's project


class ChatApp(ChatSlash):
    """Shows Jarvis's conversation and work, and takes typed requests, one at a time."""

    TITLE = "Jarvis"
    CSS = """
    Screen { layout: vertical; background: ansi_default; }
    VerticalScroll, OptionList {
        scrollbar-size-vertical: 1; scrollbar-background: ansi_default;
        scrollbar-background-hover: ansi_default; scrollbar-background-active: ansi_default;
        scrollbar-color: ansi_bright_black; scrollbar-color-hover: ansi_white;
        scrollbar-color-active: ansi_white;
    }
    #stage { width: 100%; height: 1fr; }
    #transcript {
        width: 100%; height: 1fr; padding: 0 0 0 1;
        scrollbar-gutter: stable;
    }
    #welcome { height: auto; margin: 1 0 0 0; }
    .entry { height: auto; }
    .chain { height: auto; }
    .entry.spaced { margin: 1 0 0 0; }
    .note { margin: 1 0 0 0; }
    .request { height: auto; margin: 1 0 0 0; padding: 0 2 0 0; }
    .request.pending { color: ansi_bright_black; }
    #below { dock: bottom; height: 1; padding: 0 1; color: ansi_bright_black; display: none; }
    .reply { height: auto; margin: 1 0 0 0; }
    .reply-mark { width: 2; color: ansi_default; text-style: bold; }
    .reply.draft .reply-mark { color: ansi_bright_black; }
    .reply-line { height: auto; }
    .reply-body { height: auto; width: 1fr; }
    .reply-note { height: auto; margin: 1 0 0 0; color: ansi_bright_black; }
    .reply Markdown { margin: 0; padding: 0; background: ansi_default; }
    .reply Markdown > *:first-child { margin-top: 0; }
    .reply Markdown > *:last-child { margin-bottom: 0; }
    .reply Markdown > MarkdownHeader:first-child { margin: 0 0 1 0; }
    .reply MarkdownH1, .reply MarkdownH2, .reply MarkdownH3,
    .reply MarkdownH4, .reply MarkdownH5, .reply MarkdownH6 {
        width: 1fr; margin: 1 0; content-align: left top;
        color: ansi_default; background: ansi_default; text-style: bold;
    }
    .reply MarkdownH1 { text-style: bold italic underline; }
    .reply MarkdownBlock > .code_inline { color: ansi_blue; }
    .reply MarkdownBullet { color: ansi_default; }
    .reply MarkdownFence { margin: 1 0; padding: 0; background: ansi_default; border: none; }
    .reply MarkdownFence > Label { padding: 0; }
    .reply MarkdownBlockQuote {
        margin: 1 0; padding: 0 0 0 1; background: ansi_default;
        border-left: wide ansi_bright_black; color: ansi_default; text-style: italic;
    }
    .reply MarkdownBlockQuote > MarkdownParagraph { margin: 0; }
    .reply MarkdownTable { width: auto; background: ansi_default; }
    .reply MarkdownTableContent { keyline: thin ansi_default; }
    .reply MarkdownTableContent > .header { color: ansi_default; text-style: none; }
    .reply MarkdownHorizontalRule { border-bottom: solid ansi_bright_black; }
    .picture { height: auto; margin: 1 0 0 2; }
    .picture-image { height: auto; }
    .picture-caption { height: auto; color: ansi_bright_black; }
    .level-steps, .level-everything { display: none; }
    Screen.-steps .level-steps { display: block; }
    Screen.-everything .level-steps, Screen.-everything .level-everything { display: block; }

    #working {
        height: auto; max-height: 2; margin: 1 1 0 1; color: ansi_cyan;
        text-wrap: nowrap; text-overflow: ellipsis;
    }
    #question, #settings, #ask {
        height: auto; margin: 1 1 0 1; padding: 0 1;
        border: round ansi_yellow; border-title-color: ansi_yellow;
    }
    #todos { height: auto; margin: 1 1 0 1; padding: 0 1; }
    #settings {
        height: 1fr; border: round ansi_bright_black; border-title-color: ansi_default;
        border-title-style: bold;
    }
    #settings-tabs { height: 1; }
    #settings-search { height: 1; margin: 1 0 0 0; }
    #settings-list {
        height: 1fr; margin: 1 0 0 0; border: none; padding: 0; background: ansi_default;
    }
    #settings-edit {
        height: 1; margin: 1 0 0 0; border: none; padding: 0; background: ansi_default;
        color: ansi_default;
    }
    #settings-edit:focus { border: none; background: ansi_default; }
    #settings-footer { height: auto; min-height: 4; max-height: 8; margin: 1 0 0 0; }
    #question-text, #ask-text { height: auto; margin: 0 0 1 0; }
    #choices, #ask-choices { height: auto; border: none; padding: 0; background: ansi_default; }
    #ask-other {
        height: 1; border: none; padding: 0; background: ansi_default; color: ansi_default;
    }
    #ask-other:focus { border: none; background: ansi_default; }
    .panel-hint { height: auto; margin: 1 0 0 0; color: ansi_bright_black; }
    #prompt {
        height: auto; margin: 1 1 0 1; padding: 0; border: none;
        border-top: solid ansi_bright_black; border-bottom: solid ansi_bright_black;
    }
    #caret { width: 2; padding: 0; color: ansi_bright_black; text-style: bold; }
    #prompt:focus-within #caret { color: ansi_cyan; }
    #prompt PromptArea {
        height: auto; max-height: 12; border: none; padding: 0; background: ansi_default;
    }
    #prompt PromptArea:focus { border: none; }
    #prompt PromptArea .text-area--placeholder { color: ansi_bright_black; }
    #pictures { height: auto; margin: 0 3; color: ansi_bright_black; }
    #menu {
        height: auto; max-height: 8; margin: 0 3 0 1; padding: 0; border: none;
        scrollbar-size-vertical: 0; background: ansi_default;
        text-wrap: nowrap; text-overflow: ellipsis;
    }
    #menu:focus { border: none; }
    OptionList > .option-list--option-highlighted,
    OptionList:focus > .option-list--option-highlighted {
        background: ansi_default; color: ansi_default; text-style: none;
    }
    OptionList > .option-list--option-hover { background: ansi_default; }
    #footer { height: 1; margin: 0 3; }
    #hints { width: 1fr; text-wrap: nowrap; text-overflow: ellipsis; }
    #status {
        width: auto; padding: 0 0 0 2;
        text-wrap: nowrap; text-overflow: ellipsis;
    }
    #toolbar { height: 1; margin: 0 3; text-wrap: nowrap; text-overflow: ellipsis; }
    """
    BINDINGS: ClassVar = [
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("ctrl+c", "interrupt", show=False, priority=True),
        Binding("escape", "escape", show=False, priority=True),
        Binding("ctrl+o", "verbosity", show=False, priority=True),
        Binding("ctrl+l", "redraw", show=False, priority=True),
        Binding("ctrl+t", "todos", show=False, priority=True),
    ]

    @override
    def compose(self) -> ComposeResult:
        """Lay out the transcript, the working line, the panels, the input and the footer."""
        with Vertical(id="stage"):
            yield Transcript(id="transcript")
            yield Static("", id="below", markup=False)  # what came below, while scrolled up
        yield Static("", id="working", markup=False)
        yield TodoPanel(id="todos")
        with Vertical(id="ask"):
            yield Static("", id="ask-text", markup=False)
            yield AskList(id="ask-choices")
            yield Input(placeholder="Type your answer, enter sends, esc goes back", id="ask-other")
            yield Static("", id="ask-hint", classes="panel-hint", markup=False)
        with Vertical(id="question"):
            yield Static("", id="question-text", markup=False)
            yield ChoiceList(id="choices")
            yield Static("1: yes · 2, n, esc or enter: no", classes="panel-hint")
        yield SettingsPanel(id="settings")
        with Horizontal(id="prompt"):
            yield Static(CHEVRON, id="caret")
            yield PromptArea(
                placeholder=PLACEHOLDER if self._session is not None else PLACEHOLDER_OFF,
                compact=True,
                highlight_cursor_line=False,
                id="input",
            )
        yield PointerList(id="menu")  # the commands, under the input while one is typed
        yield Static("", id="pictures", markup=False)
        # Under the input, as Claude Code's status rows: the PC's load and the context, then
        # the model and its effort (and the project, in coding mode) with Jarvis's state.
        yield Static("", id="toolbar", markup=False)
        with Horizontal(id="footer"):
            yield Static("", id="hints", markup=False)
            yield Static("", id="status", markup=False)

    def on_mount(self) -> None:
        """Open with the welcome card and the remembered conversation, then follow the log."""
        self._window_thread = threading.get_ident()
        for widget in (
            "#working",
            "#todos",
            "#ask",
            "#question",
            "#settings",
            "#menu",
            "#pictures",
        ):
            self.query_one(widget).display = False
        self.query_one("#ask-other").display = False
        self.query_one("#question").border_title = f"{self._name} asks"
        self.query_one("#ask-choices", AskList).on_number = self._ask_number
        self.query_one("#ask-choices", AskList).on_space = self._ask_space
        if self._services.todos is not None:
            self._services.todos.subscribe(lambda items: self._on_window(self._show_todos, items))
        if self._services.questions is not None:
            self._services.questions.attach(
                _AskView(self._on_window, self._open_ask, self._close_ask, self._deliver_notice)
            )
            self.set_interval(ASK_TICK_S, self._ask_tick)
        self.query_one("#settings").border_title = "Settings"
        self._apply_verbosity()
        self._follow_announcements()
        self.query_one("#toolbar").display = self._settings.toolbar
        transcript = self.query_one("#transcript", VerticalScroll)
        transcript.mount(Static(self._welcome(), id="welcome"))
        self.watch(transcript, "scroll_y", self._scrolled, init=False)
        self._show_remembered()
        self._input().focus()
        self.set_interval(self._poll_s, self._poll)
        self.set_interval(self._status_s, self._refresh_status)
        self.set_interval(self._stats_s, self._refresh_stats)
        self.set_interval(IDENTITY_S, self._refresh_identity)
        self._refresh_status()
        self._refresh_stats()
        self._refresh_identity()
        self._tick()

    def on_unmount(self) -> None:
        """Answer a waiting question with no, stop a request, archive and let go of the log.

        While the agent still works on a request, its worker archives the conversation once the
        agent is done with it (`_ran`), so the stopped request is in the archive too.
        """
        self._announce_stop.set()
        self._services.close_project()
        asks = self._services.questions
        if asks is not None:
            asks.reset()
            asks.attach(None)
        feed = self._announce_feed
        if feed is not None:
            feed.close()
        with self._lock:
            self._closing = True
            question, self._question = self._question, None
            work = self._work
            # A worker that never started will not archive: the window does, as with no request.
            running = work is not None and work.running and work.began
        if question is not None:
            question.answered.set()
        if work is not None:
            work.stop.set()
        if not running:
            self._close_archive()

    # The transcript

    # The footer, the toolbar and the working line

    # Typing

    def action_escape(self) -> None:
        """Esc: answer a question no, else close a panel or menu, else stop the request."""
        if self._question is not None:
            self._answer(yes=False)
            return
        if self._ask_visible():
            self._ask_escape()
            return
        if self.query_one("#settings").display and self._pending is not None:
            pending, self._pending = self._pending, None  # the risky setting stays off
            self._fill_settings(pending.key)
            return
        if self.query_one("#settings").display:
            if not self.query_one("#settings", SettingsPanel).escape():
                self._close_settings()
            return
        if self.query_one("#menu").display:
            self.query_one("#menu").display = False
            self._tick()
            return
        work = self._work
        if work is not None and not work.stop.is_set():
            work.stop.set()
            self._tick()

    def action_interrupt(self) -> None:
        """Ctrl+C: stop a request waiting on a question; else clear what is typed, or leave.

        On an empty input, a second press within a moment leaves.
        """
        work = self._work
        ask = self._ask
        if ask is not None and ask.wait and work is not None and not work.stop.is_set():
            work.stop.set()  # the waiting call sees it and withdraws the question
            self._tick()
            return
        prompt = self._input()
        if prompt.text:
            prompt.set_text("")
            return
        now = self._clock()
        if now - self._quit_armed <= QUIT_WINDOW_S:
            self.exit()
            return
        self._quit_armed = now
        self.notify("Press ctrl+c again to leave", timeout=QUIT_WINDOW_S)

    def action_verbosity(self) -> None:
        """Ctrl+O: show more of the work, then less again."""
        level = VERBOSITY[(VERBOSITY.index(self._settings.verbosity) + 1) % len(VERBOSITY)]
        self._set_verbosity(level)

    def action_redraw(self) -> None:
        """Ctrl+L: draw the whole window again."""
        self.refresh(layout=True)
        self.screen.refresh(layout=True)

    def action_todos(self) -> None:
        """Ctrl+T: fold the todo list to one line, or open it again."""
        if self.query_one("#todos", TodoPanel).toggle():
            self._draw_todos()

    def _show_todos(self, items: tuple[Todo, ...]) -> None:
        """The list changed: draw it again (hidden when empty; an empty list resets the fold)."""
        if not items:
            self.query_one("#todos", TodoPanel).folded = None
        self._todo_items = items
        self._draw_todos()
        self.call_after_refresh(self._follow_down)

    def on_prompt_area_submitted(self, event: PromptArea.Submitted) -> None:
        """Run a command or send a request."""
        choice = self._menu_choice()
        text = event.text.strip()
        if text and choice is None and not text.startswith("/") and self._busy():
            self._while_working(text)
            return
        pictures = self._sent_pictures(text)
        pasted = self._sent_pastes(text)
        if choice is not None and choice.strip() != text:
            self.action_complete()
            if not choice.endswith(" "):
                text = choice.strip()
            else:
                return  # a command that takes an argument: the menu now offers them
        self._input().set_text("")
        self.query_one("#menu").display = False
        self._tick()
        self._recall = 0
        if not text:
            return
        if self._history is not None:
            self._history.add(text, pasted)
        if text.startswith("/"):
            self._command(text)
            return
        self._request(text, pictures, pasted)

    def _while_working(self, text: str) -> None:
        """Steer the running request with the typed words, or queue them as the next request.

        Words that come with pictures or anything pasted into them are queued: a request of their
        own.
        """
        pictures = self._sent_pictures(text)
        pasted = self._sent_pastes(text)
        self._input().set_text("")
        if self._history is not None:
            self._history.add(text, pasted)
        self._join_or_queue(text, "typed", pictures, pasted)

    # Pictures

    # Commands

    # Settings

    # A request

    # A question

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Enter on a choice, a command in the menu, or a setting."""
        match event.option_list.id:
            case "choices":
                self._answer(yes=event.option.id == "yes")
            case "ask-choices":
                self._ask_select(event.option.id)
            case "menu":
                self.action_complete()
                self._input().focus()
            case _:
                pass

    # A question of the model's: a picker, with its answer sent to the model and nowhere else


class _AskView:
    """The window as `askowner.Questions` shows questions in it, from any thread.

    It is given the window's own methods, and each runs on the window's thread.
    """

    def __init__(
        self,
        on_window: Callable[..., None],
        shown: Callable[[Question], None],
        closed: Callable[[Question, str], None],
        delivered: Callable[[Notice], None],
    ) -> None:
        super().__init__()
        self._on_window = on_window
        self._shown = shown
        self._closed = closed
        self._delivered = delivered

    def open(self, question: Question) -> None:
        self._on_window(self._shown, question)

    def close(self, question: Question, note: str) -> None:
        self._on_window(self._closed, question, note)

    def deliver(self, notice: Notice) -> None:
        self._on_window(self._delivered, notice)
