"""The chat window: typed requests, replies in Markdown, the owner's yes or no, commands and the
toolbar, and what Jarvis does, shown live at the chosen verbosity."""

import asyncio
import html
import io
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from itertools import pairwise
from typing import TYPE_CHECKING, override

import pytest
from PIL import Image
from rich.console import Console
from rich.segment import Segment
from rich.style import Style
from rich.table import Table
from rich.text import Text
from test_chat_project import GH_HANGS, checkout, gone
from test_pictures import claimed_png
from textual import events
from textual.color import Color as TextualColor
from textual.containers import VerticalScroll
from textual.widgets import Input, Markdown, OptionList, Static
from waiting import wait_until

from jarvis import modes
from jarvis.acpstore import FORGOTTEN
from jarvis.activity import Shown
from jarvis.agent import ContextUse, Hooks, Progress, Steer
from jarvis.announce import Announcement
from jarvis.askowner import Choice, Question, Questions, result_text
from jarvis.chat import app as chat_app
from jarvis.chat import commands
from jarvis.chat.app import NO_REPLY, SETTINGS, ChatApp, Services
from jarvis.chat.archive import ChatArchive
from jarvis.chat.base import Work  # ruff: ignore[typing-only-first-party-import] - Textual reads the frame's annotations
from jarvis.chat.clipboard import Clip, ClipboardError
from jarvis.chat.feed import HEARD_QUIET_S
from jarvis.chat.history import InputHistory
from jarvis.chat.project import Project, ProjectLine
from jarvis.chat.settings import SettingsPanel
from jarvis.chat.widgets import (
    ACCENT,
    CHEVRON,
    ELBOW,
    Chain,
    Entry,
    PictureView,
    PointerList,
    PromptArea,
    Reply,
    Request,
    todo_panel,
)
from jarvis.config import ChatConfig, ConfigError
from jarvis.memory import NOTED, STEERED, Conversation, Turn
from jarvis.operations import Lyric, Notice, OperationError, Sound
from jarvis.paths import (
    acp_sessions_dir,
    logs_dir,
    state_dir,
    transcripts_dir,
    voice_library_dir,
)
from jarvis.pictures import Picture, PictureCache
from jarvis.policy import Origin
from jarvis.sysinfo import Gpu, Stats
from jarvis.todos import Status, Todo, TodoList

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
    from pathlib import Path
    from typing import Any

    from textual.app import App
    from textual.pilot import Pilot
    from textual.widget import Widget

SESSION = "s1"


@dataclass
class FakeTail:
    entries: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    closed: bool = False

    def read(self) -> list[dict[str, object]]:
        out, self.entries = self.entries, []
        return out

    def close(self) -> None:
        self.closed = True


@dataclass
class Clock:
    """A clock the test moves on; starts well past any arming delay."""

    now: float = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class FakeSession:
    """An agent stand-in: `answer` handles each request."""

    answer: Callable[[str, Hooks], str] = lambda _text, _hooks: "Done."
    memory: Conversation = field(default_factory=lambda: Conversation(budget=1000))
    asked: list[str] = field(default_factory=list[str])
    spoken: list[bool] = field(default_factory=list[bool])
    noted: list[str] = field(default_factory=list[str])
    typed: list[str] = field(default_factory=list[str])
    steered: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])
    pictures: list[list[str]] = field(default_factory=list[list[str]])
    pasted: list[list[str]] = field(default_factory=list[list[str]])
    hooks: list[Hooks] = field(default_factory=list[Hooks])
    forgotten: int = 0
    compacted: list[bool] = field(default_factory=list[bool])
    use: ContextUse = field(
        default_factory=lambda: ContextUse(9100, 24576, 5100, 2400, 12000, 1, summarized=False)
    )

    def handle(
        self,
        text: str,
        hooks: Hooks,
        *,
        pictures: Sequence[Picture] = (),
        pasted: Sequence[str] = (),
        spoken: bool = False,
        noted: str = "",
        typed: str = "",
        steered_by: Collection[str] = (),
    ) -> str:
        self.typed.append(typed)
        self.steered.append(tuple(sorted(steered_by)))
        self.asked.append(text)
        self.spoken.append(spoken)
        self.noted.append(noted)
        self.pictures.append([p.name for p in pictures])
        self.pasted.append(list(pasted))
        self.hooks.append(hooks)
        return self.answer(text, hooks)

    rate: float | None = 50.4

    def last_rate(self) -> float | None:
        return self.rate

    def forget(self) -> None:
        self.forgotten += 1
        self.memory.clear()

    def compact(self, *, everything: bool = False) -> bool:
        self.compacted.append(everything)
        return True

    def context_use(self) -> ContextUse:
        return self.use

    thought: list[str] = field(default_factory=list[str])

    def set_thinking(self, section: ChatConfig) -> None:
        self.thought.append(section.thinking)

    systems: list[str] = field(default_factory=list[str])

    def set_system(self, prompt: str) -> None:
        self.systems.append(prompt)

    def resume(self, path: Path) -> bool:
        return self.memory.load(path)


def _stats() -> Stats:
    gib = 1024**3
    return Stats(12.0, 53.0, 33 * gib, 60 * gib, Gpu(41, 10 * gib, 20 * gib, 67.0))


def _plain(renderable: object) -> str:
    console = Console(width=200, record=True, color_system=None, file=io.StringIO())
    console.print(renderable)
    return console.export_text()


def _words(widget: Widget) -> str:
    if isinstance(widget, Reply):
        return widget.text
    if isinstance(widget, Chain):  # its lines, as far as the verbosity shows them
        return "".join(_words(line) for line in widget.children if line.display)
    if isinstance(widget, Static):
        return _plain(widget.content)
    return ""


def _transcript(app: ChatApp) -> list[Widget]:
    return list(app.query_one("#transcript").children)


def _shown(app: ChatApp) -> list[str]:
    return [_words(widget) for widget in _transcript(app) if widget.display]


def _has(app: ChatApp, words: str) -> bool:
    return any(words in line for line in _shown(app))


async def _until(pilot: Pilot[None], ready: Callable[[], bool]) -> None:
    for _ in range(500):
        if ready():
            return
        await pilot.pause(0.01)
    raise AssertionError("the window never got there")


def _input(app: App[None]) -> PromptArea:
    return app.query_one("#input", PromptArea)


async def _type(pilot: Pilot[None], text: str) -> None:
    _input(pilot.app).set_text(text)
    await pilot.pause(0.02)
    await pilot.press("enter")


def _run(test: Callable[[Pilot[None]], Awaitable[object]], app: ChatApp) -> None:
    async def body() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            await test(pilot)

    asyncio.run(body())


def _app(
    tail: FakeTail | None = None,
    session: FakeSession | None = None,
    *,
    unavailable: str = "",
    name: str = "Jarvis",
    settings: ChatConfig | None = None,
    services: Services | None = None,
    clock: Callable[[], float] = time.monotonic,
    window: type[ChatApp] = ChatApp,
) -> ChatApp:
    return window(
        tail or FakeTail(),
        session,
        unavailable=unavailable,
        name=name,
        settings=settings,
        services=services,
        session_id=SESSION,
        poll_s=0.01,
        clock=clock,
    )


# A request and its reply


def test_the_persona_name_does_not_set_the_textual_app_name() -> None:
    app = _app(name="Test Assistant")

    async def check(pilot: Pilot[None]) -> None:
        await pilot.pause()
        assert "Test Assistant" in _plain(app.query_one("#welcome", Static).content)
        assert app.name is None

    _run(check, app)


def test_a_typed_request_runs_and_its_reply_is_shown_once() -> None:
    tail = FakeTail()

    def answer(text: str, _hooks: Hooks) -> str:
        own: dict[str, object] = {"session": SESSION, "via": "chat"}
        tail.entries.append({"event": "request", "text": text, **own})
        tail.entries.append({"event": "reply", "text": "Paused it.", "seconds": 0.2, **own})
        return "Paused it."

    session = FakeSession(answer)
    app = _app(tail, session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: _has(app, "Paused it."))
        await pilot.pause(0.05)
        assert session.asked == ["pause"]
        assert sum(isinstance(w, Request) and w.text == "pause" for w in _transcript(app)) == 1
        assert sum(isinstance(w, Reply) for w in _transcript(app)) == 1

    _run(test, app)


def test_a_typed_request_shows_at_once() -> None:
    release = threading.Event()

    def answer(_text: str, _hooks: Hooks) -> str:
        release.wait(5)
        return ""

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "skip")
        await _until(pilot, lambda: _has(app, "skip"))
        release.set()

    _run(test, app)


def test_a_long_reply_is_shown_whole_as_markdown() -> None:
    reply = "# Moonveil\n\n" + " ".join(["A katana with a magic skill."] * 40) + "\n\n- one\n- two"
    app = _app(session=FakeSession(lambda _t, _h: reply))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "tell me about the moonveil")
        await _until(pilot, lambda: any(isinstance(w, Reply) for w in _transcript(app)))
        shown = next(w for w in _transcript(app) if isinstance(w, Reply))
        assert shown.text == reply
        assert shown.query_one(Markdown).source == reply

    _run(test, app)


CLAUDE_CODE_SAMPLE = """# Katanas

Some text.

## Where

- one
- two

### Steps

1. Go.
2. Look.

| Name | Kind |
|---|---|
| Moonveil | katana |

```python
print("hi")
```

> A quote.

Done."""


def test_a_reply_is_set_as_claude_code_sets_it() -> None:
    app = _app(session=FakeSession(lambda _t, _h: CLAUDE_CODE_SAMPLE))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "compare them")
        await _until(pilot, lambda: bool(app.query(".reply-note")))
        await pilot.pause(0.1)
        title, part, small = (
            app.query_one(kind) for kind in ("MarkdownH1", "MarkdownH2", "MarkdownH3")
        )
        assert {"bold", "italic", "underline"} <= set(str(title.styles.text_style).split())
        for heading in (part, small):
            assert set(str(heading.styles.text_style).split()) == {"bold"}
        paragraph = app.query("MarkdownParagraph").first()
        bullets = app.query_one("MarkdownBulletList")
        # One blank line under each heading and one above, never two.
        assert paragraph.region.y == title.region.bottom + 1
        assert part.region.y == paragraph.region.bottom + 1
        assert bullets.region.y == part.region.bottom + 1
        marks = [_plain(bullet.render()).rstrip() for bullet in app.query("MarkdownBullet")]
        assert marks == ["-", "-", "1.", "2."]  # dashes, and numbers with no space before them
        assert app.query("MarkdownBullet").first().styles.color.ansi == -1  # not dimmed
        fence = app.query_one("MarkdownFence")
        assert fence.styles.border_left[0] in {"", "none"}  # code sits in the text's column
        assert fence.region.x == paragraph.region.x
        quote = app.query_one("MarkdownBlockQuote")
        assert quote.styles.color.ansi == -1  # italic words in the text's colour, a dim bar
        assert "italic" in str(quote.styles.text_style)
        header = app.query_one("MarkdownTableContent > .header")
        assert "bold" not in str(header.styles.text_style)  # a plain header, as Claude Code's
        assert header.styles.color.ansi == -1
        reply = next(w for w in _transcript(app) if isinstance(w, Reply))
        note, mark = reply.query_one(".reply-note"), reply.query_one(".reply-mark")
        assert note.region.x == mark.region.x  # "✻ Worked for …" under the reply's dot

    _run(test, app)


def test_the_reply_grows_while_it_is_written_and_the_whole_one_replaces_it() -> None:
    release = threading.Event()

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.draft is not None
        hooks.draft("The first sentence.")
        release.wait(5)
        return "The first sentence. And the rest."

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "talk")
        await _until(pilot, lambda: bool(app.query(".reply.draft")))
        # Typed out a little at a time now (`chat.reply_text`), so it is waited for.
        await _until(
            pilot, lambda: app.query_one(".reply.draft", Reply).text == "The first sentence."
        )
        release.set()
        await _until(pilot, lambda: _has(app, "And the rest."))
        replies = [w for w in _transcript(app) if isinstance(w, Reply)]
        assert len(replies) == 1
        assert not replies[0].has_class("draft")

    _run(test, app)


def test_hush_drops_a_draft_that_was_not_the_reply() -> None:
    release = threading.Event()

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.draft is not None
        hooks.draft("Playing it now.")
        hooks.hush()
        release.wait(5)
        return ""

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "play")
        await pilot.pause(0.2)
        assert not app.query(".reply.draft")
        release.set()

    _run(test, app)


def test_voice_activity_shows_without_typing() -> None:
    tail = FakeTail(
        [
            {"event": "request", "text": "skip", "origin": "owner_speech"},
            {"event": "reply", "text": "Skipped.", "seconds": 0.4},
        ]
    )
    app = _app(tail)

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "by voice") and _has(app, "Skipped."))

    _run(test, app)


def test_pc_audio_says_who_spoke() -> None:
    tail = FakeTail([{"event": "request", "text": "skip", "origin": "pc_audio"}])
    app = _app(tail)

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "PC audio: skip"))

    _run(test, app)


def test_a_request_without_a_time_says_only_how_it_came() -> None:
    tail = FakeTail([{"event": "request", "text": "pause", "session": "other"}])
    app = _app(tail)

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "by voice"))
        line = next(_words(w) for w in _transcript(app) if isinstance(w, Request)).strip()
        assert line.endswith("by voice")

    _run(test, app)


@pytest.mark.parametrize("twelve_hour", [True, False])
def test_a_request_is_timed_as_the_line_after_its_reply_is(twelve_hour: bool) -> None:
    """The time of a request and the "done" time of its reply read in the same way."""
    app = _app(
        session=FakeSession(lambda _t, _h: "Paused."), services=Services(twelve_hour=twelve_hour)
    )

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: _has(app, "Paused."))
        reply = next(w for w in _transcript(app) if isinstance(w, Reply))
        await _until(pilot, lambda: bool(reply.query(".reply-note")))
        asked = next(_words(w) for w in _transcript(app) if isinstance(w, Request)).strip()
        done = _plain(reply.query_one(".reply-note", Static).content)
        clock = r"\d{1,2}:\d{2}" + (" [AP]M" if twelve_hour else "")
        assert re.search(rf"Today at {clock}$", asked), asked  # and no "typed" before it
        assert re.search(rf"done {clock}", done), done
        assert "typed" not in asked

    _run(test, app)


def test_words_that_join_or_wait_say_so_and_never_that_they_were_typed() -> None:
    release = threading.Event()

    def answer(_text: str, _hooks: Hooks) -> str:
        release.wait(5)
        return ""

    app = _app(session=FakeSession(answer), settings=ChatConfig(while_working="queue"))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "first")
        await _until(pilot, lambda: app.query_one("#working").display)
        await _type(pilot, "then this")
        await _until(pilot, lambda: _has(app, "queued"))
        asked = [_words(w).strip() for w in _transcript(app) if isinstance(w, Request)]
        assert asked[1].endswith("queued")
        assert not any("typed" in line for line in asked)
        release.set()

    _run(test, app)


def _requests(app: ChatApp) -> list[Request]:
    return [w for w in _transcript(app) if isinstance(w, Request)]


def test_words_typed_while_working_stay_grey_until_the_request_takes_them() -> None:
    release, taken = threading.Event(), threading.Event()
    seen: list[list[str | Steer]] = []

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.steer is not None
        release.wait(5)
        seen.append(list(hooks.steer()))
        taken.set()
        return ""

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "first")
        await _until(pilot, lambda: app.query_one("#working").display)
        await _type(pilot, "and this")
        await _until(pilot, lambda: len(_requests(app)) == 2)
        first, joined = _requests(app)
        assert joined.has_class("pending")
        assert not first.has_class("pending")
        assert joined.styles.color.ansi == 8  # the terminal's bright black
        release.set()
        await _until(pilot, taken.is_set)
        await _until(pilot, lambda: not joined.has_class("pending"))

    _run(test, app)
    assert seen == [["and this"]]


def test_a_queued_request_stays_grey_until_it_starts() -> None:
    release = threading.Event()
    started: list[str] = []

    def answer(text: str, _hooks: Hooks) -> str:
        started.append(text)
        if text == "first":
            release.wait(5)
        return ""

    app = _app(session=FakeSession(answer), settings=ChatConfig(while_working="queue"))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "first")
        await _until(pilot, lambda: app.query_one("#working").display)
        await _type(pilot, "second")
        await _until(pilot, lambda: len(_requests(app)) == 2)
        _first, queued = _requests(app)
        assert queued.has_class("pending")
        release.set()
        await _until(pilot, lambda: started == ["first", "second"])
        await _until(pilot, lambda: not queued.has_class("pending"))

    _run(test, app)


def test_a_request_from_pc_audio_names_it_once() -> None:
    tail = FakeTail([{"event": "request", "text": "skip", "origin": "pc_audio"}])
    app = _app(tail)

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "PC audio: skip"))
        line = next(_words(w) for w in _transcript(app) if isinstance(w, Request))
        assert line.count("PC audio") == 1

    _run(test, app)


def test_outside_text_is_shown_as_it_is() -> None:
    tail = FakeTail([{"event": "request", "text": "Night [b]Circuit[/b]", "origin": "x"}])
    app = _app(tail)

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "[b]Circuit[/b]"))

    _run(test, app)


def test_a_failed_request_is_shown_not_raised() -> None:
    def answer(_text: str, _hooks: Hooks) -> str:
        raise RuntimeError("boom")

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: _has(app, "went wrong"))

    _run(test, app)


def test_without_an_agent_the_window_and_typing_say_why() -> None:
    app = _app(unavailable="no Spotify client ID")

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "no Spotify client ID"))
        before = sum("no Spotify client ID" in line for line in _shown(app))
        await _type(pilot, "pause")
        await _until(pilot, lambda: sum("no Spotify" in s for s in _shown(app)) > before)

    _run(test, app)


def test_without_an_agent_the_input_says_typing_is_off() -> None:
    app = _app(unavailable="no model")

    async def test(pilot: Pilot[None]) -> None:
        await pilot.pause(0.05)
        assert "off" in str(_input(app).placeholder)

    _run(test, app)


# Verbosity and the working line

STEPS: list[dict[str, object]] = [
    {"event": "request", "text": "pause", "origin": "owner_speech"},
    {"event": "tool_call", "op": "spotify_pause", "verdict": "run"},
    {"event": "tool_result", "op": "spotify_pause", "ok": True, "text": "Paused."},
    {"event": "model_call", "seconds": 4.6},
    {"event": "reply", "text": "Paused it.", "seconds": 5.0},
]


def test_the_chat_shows_each_step_by_default() -> None:
    assert ChatConfig().verbosity == "steps"
    app = _app(FakeTail(list(STEPS)))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "Pause\n"))
        assert not _has(app, "4.6 s")

    _run(test, app)


def test_at_the_replies_level_only_requests_and_replies_show() -> None:
    app = _app(FakeTail(list(STEPS)), settings=ChatConfig(verbosity="replies"))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "Paused it."))
        await pilot.pause(0.05)
        assert not _has(app, "Pause\n")
        assert not _has(app, "4.6 s")

    _run(test, app)


class FakeAnnouncements:
    """The voice service's announcements as a test hands them out."""

    def __init__(self) -> None:
        super().__init__()
        self.items: queue.Queue[Announcement | None] = queue.Queue()
        self.opened = 0
        self.closed = threading.Event()

    def open(self) -> FakeAnnouncements:
        self.opened += 1
        return self

    def __iter__(self) -> Iterator[Announcement]:
        while (item := self.items.get()) is not None:
            yield item

    def close(self) -> None:
        self.closed.set()
        self.items.put(None)


def test_a_reminder_line_in_the_window_has_the_label_jarvis_only_once() -> None:
    feed = FakeAnnouncements()
    app = _app(services=Services(announcements=feed.open))

    async def test(pilot: Pilot[None]) -> None:
        feed.items.put(Announcement(1, 1.0, "reminder", "Reminder: take the bread out"))
        feed.items.put(Announcement(2, 2.0, "watch", "Reminder: check the build"))
        await _until(pilot, lambda: _has(app, "Jarvis: Reminder: check the build"))
        assert _has(app, "Jarvis: take the bread out")
        assert not _has(app, "Jarvis: Reminder: take the bread out")

    _run(test, app)


def test_an_announcement_of_the_voice_service_is_shown_as_a_line_while_the_window_is_open() -> None:
    feed = FakeAnnouncements()
    app = _app(services=Services(announcements=feed.open))

    async def test(pilot: Pilot[None]) -> None:
        feed.items.put(Announcement(1, 1.0, "reminder", "Reminder: take the bread out"))
        await _until(pilot, lambda: _has(app, "Jarvis: take the bread out"))

    _run(test, app)
    assert feed.closed.is_set()  # the window let go of the feed as it closed


def test_the_window_looks_again_for_the_voice_service_when_it_was_not_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("jarvis.chat.status.ANNOUNCEMENTS_RETRY_S", 0.01)
    first = FakeAnnouncements()
    feeds: list[FakeAnnouncements | None] = [None, first]
    app = _app(services=Services(announcements=lambda: feeds.pop(0) if feeds else None))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: not feeds)
        first.items.put(Announcement(1, 1.0, "watch", "A door opened"))
        await _until(pilot, lambda: _has(app, "Jarvis: A door opened"))

    _run(test, app)


def test_ctrl_o_shows_the_steps_then_everything_then_replies_again() -> None:
    saved: list[str] = []
    services = Services(save_settings=lambda chat: saved.append(chat.verbosity))
    app = _app(FakeTail(list(STEPS)), services=services, settings=ChatConfig(verbosity="replies"))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "Paused it."))
        await pilot.press("ctrl+o")
        await _until(pilot, lambda: _has(app, "Pause\n"))
        assert not _has(app, "4.6 s")
        await pilot.press("ctrl+o")
        await _until(pilot, lambda: _has(app, "4.6 s"))
        await pilot.press("ctrl+o")
        await _until(pilot, lambda: not _has(app, "4.6 s"))

    _run(test, app)
    assert saved == ["steps", "everything", "replies"]


def test_the_verbosity_command_sets_a_level() -> None:
    app = _app(FakeTail(list(STEPS)))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "Paused it."))
        await _type(pilot, "/verbosity steps")
        await _until(pilot, lambda: _has(app, "Pause\n"))

    _run(test, app)


def test_the_working_line_says_what_the_request_is_doing() -> None:
    tail = FakeTail()
    release = threading.Event()

    def answer(_text: str, hooks: Hooks) -> str:
        hooks.waking()
        tail.entries.append({"event": "tool_call", "op": "web_search", "session": SESSION})
        release.wait(5)
        return ""

    app = _app(tail, FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        working = app.query_one("#working", Static)
        assert not working.display
        await _type(pilot, "search")
        await _until(pilot, lambda: "Searching the web" in _plain(working.content))
        assert "esc to interrupt" in _plain(working.content)
        release.set()
        await _until(pilot, lambda: not working.display)

    _run(test, app)


def test_the_working_line_says_how_far_a_long_answer_is() -> None:
    """Regression: a long think showed only "Thinking…", which looked like a stall."""
    release = threading.Event()

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.progress is not None
        hooks.progress(Progress("thinking", 1320, 20.0))
        release.wait(5)
        return ""

    app = _app(FakeTail(), FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        working = app.query_one("#working", Static)
        await _type(pilot, "build it")
        await _until(
            pilot,
            lambda: (
                "\N{DOWNWARDS ARROW} 1.3k tokens \N{MIDDLE DOT} 66 tok/s" in _plain(working.content)
            ),
        )
        release.set()
        await _until(pilot, lambda: not working.display)

    _run(test, app)


def test_the_working_line_keeps_the_step_and_the_last_action_while_the_work_changes() -> None:
    """Regression: a 331 s request's line stayed on one label with no sign of progress."""
    tail = FakeTail()
    release = threading.Event()
    shown = threading.Event()

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.progress is not None
        hooks.progress(Progress("thinking", 1320, 20.0, 9, "Created game.js."))
        shown.wait(5)
        tail.entries.append({"event": "tool_call", "op": "web_search", "session": SESSION})
        release.wait(5)
        return ""

    app = _app(tail, FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        working = app.query_one("#working", Static)
        await _type(pilot, "build it")
        second = f"{ELBOW}  step 9 \N{MIDDLE DOT} Created game.js"
        await _until(pilot, lambda: second in _plain(working.content))
        assert "Thinking\N{HORIZONTAL ELLIPSIS}" in _plain(working.content).splitlines()[0]
        shown.set()
        await _until(pilot, lambda: "Searching the web" in _plain(working.content))
        assert second in _plain(working.content).splitlines()[1]  # the last action stays
        release.set()
        await _until(pilot, lambda: not working.display)

    _run(test, app)


@pytest.mark.parametrize(
    ("width", "first", "second"),
    [
        (
            120,
            (
                "Thinking\N{HORIZONTAL ELLIPSIS} (47s | \N{DOWNWARDS ARROW} 1.8k tokens | "
                "153 tok/s | esc to interrupt)"
            ),
            "step 2 | Created notes/upgrade-notes.md",
        ),
        (  # the rate goes first
            60,
            (
                "Thinking\N{HORIZONTAL ELLIPSIS} (47s | \N{DOWNWARDS ARROW} 1.8k tokens | "
                "esc to interrupt)"
            ),
            "step 2 | Created notes/upgrade-notes.md",
        ),
        (  # then the tokens, then the last action
            44,
            "Thinking\N{HORIZONTAL ELLIPSIS} (47s | esc to interrupt)",
            "step 2",
        ),
    ],
)
def test_the_working_line_never_wraps_and_drops_whole_items(
    width: int, first: str, second: str
) -> None:
    release = threading.Event()
    clock = Clock()

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.progress is not None
        hooks.progress(Progress("thinking", 1836, 12.0, 2, "Created notes/upgrade-notes.md."))
        release.wait(5)
        return ""

    app = _app(session=FakeSession(answer), clock=clock)

    async def body() -> None:
        async with app.run_test(size=(width, 30)) as pilot:
            working = app.query_one("#working", Static)
            await _type(pilot, "build it")
            await _until(pilot, lambda: "step 2" in _plain(working.content))
            clock.now += 47
            await _until(pilot, lambda: "47s" in _plain(working.content))
            await pilot.pause(0.05)
            assert working.region.height == 2
            rows = [_row_of(app, working.region.y + n).strip() for n in (0, 1)]
            assert [row.replace(" \N{MIDDLE DOT} ", " | ") for row in rows] == [
                f"{rows[0][0]} {first}",
                f"{ELBOW}  {second}",
            ]
            release.set()

    asyncio.run(body())


def test_the_working_line_lights_the_verb_alone() -> None:
    release = threading.Event()

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.progress is not None
        hooks.progress(Progress("thinking", 1836, 12.0))
        release.wait(5)
        return ""

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        working = app.query_one("#working", Static)
        await _type(pilot, "build it")
        await _until(pilot, lambda: "tokens" in _plain(working.content))
        line = working.content
        assert isinstance(line, Text)
        lit = "".join(line.plain[s.start : s.end] for s in line.spans if str(s.style) == "cyan")
        assert lit.endswith("Thinking\N{HORIZONTAL ELLIPSIS}")
        assert "(" not in lit  # the facts are dim
        release.set()

    _run(test, app)


def test_a_stopped_request_shows_the_words_the_agent_gave_for_what_it_did() -> None:
    started = threading.Event()

    def answer(_text: str, hooks: Hooks) -> str:
        started.set()
        for _ in range(500):
            if hooks.cancelled():
                return "Stopped. Done so far: Created game.js."
            threading.Event().wait(0.01)
        return ""

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "build it")
        await _until(pilot, started.is_set)
        await pilot.press("escape")
        await _until(pilot, lambda: _has(app, "Done so far: Created game.js."))
        assert not _has(app, NO_REPLY)

    _run(test, app)


def test_esc_stops_the_request() -> None:
    seen: list[bool] = []
    started = threading.Event()

    def answer(_text: str, hooks: Hooks) -> str:
        started.set()
        for _ in range(500):
            if hooks.cancelled():
                seen.append(True)
                return ""
            threading.Event().wait(0.01)
        return ""

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "play everything")
        await _until(pilot, started.is_set)
        await pilot.press("escape")
        await _until(pilot, lambda: _has(app, "Stopped."))

    _run(test, app)
    assert seen == [True]


def test_a_request_that_ends_without_words_says_so() -> None:
    app = _app(session=FakeSession(lambda _text, _hooks: ""))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "hush")
        await _until(pilot, lambda: _has(app, NO_REPLY))
        assert not _has(app, "Stopped.")

    _run(test, app)


def test_words_typed_while_a_request_works_steer_it() -> None:
    steered: list[str | Steer] = []

    def answer(text: str, hooks: Hooks) -> str:
        if text == "pause":
            for _ in range(500):  # as the agent does before each model call
                if taken := hooks.steer():
                    steered.extend(taken)
                    break
                threading.Event().wait(0.01)
        return "Done."

    session = FakeSession(answer)
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: session.asked == ["pause"])
        await _type(pilot, "use high effort")
        await _until(pilot, lambda: bool(steered))
        await _until(pilot, lambda: _has(app, "steering"))

    _run(test, app)
    assert steered == ["use high effort"]
    assert session.asked == ["pause"]  # one request, steered


def test_words_the_request_ended_before_taking_run_next() -> None:
    release = threading.Event()

    def answer(text: str, _hooks: Hooks) -> str:
        if text == "pause":
            release.wait(5)
        return "Done."

    session = FakeSession(answer)
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: session.asked == ["pause"])
        await _type(pilot, "skip")
        await _until(pilot, lambda: _has(app, "steering"))
        release.set()
        await _until(pilot, lambda: len(session.asked) == 2)

    _run(test, app)
    assert session.asked == ["pause", "skip"]


def test_with_queue_set_words_typed_while_working_run_as_the_next_request() -> None:
    release = threading.Event()
    steered: list[list[str | Steer]] = []

    def answer(text: str, hooks: Hooks) -> str:
        if text == "pause":
            release.wait(5)
            steered.append(list(hooks.steer()))
        return "Done."

    session = FakeSession(answer)
    app = _app(session=session, settings=ChatConfig(while_working="queue"))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: session.asked == ["pause"])
        await _type(pilot, "skip")
        await _type(pilot, "louder")
        await _until(pilot, lambda: _has(app, "queued"))
        release.set()
        await _until(pilot, lambda: len(session.asked) == 3)

    _run(test, app)
    assert steered == [[]]
    assert session.asked == ["pause", "skip", "louder"]


# Typing


def test_up_and_down_bring_back_earlier_requests_across_sessions(tmp_path: Path) -> None:
    kept = tmp_path / "chat-history"
    first = _app(session=FakeSession(), services=Services(history=InputHistory(kept, 100)))

    async def type_two(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _type(pilot, "skip")

    _run(type_two, first)
    app = _app(session=FakeSession(), services=Services(history=InputHistory(kept, 100)))

    async def test(pilot: Pilot[None]) -> None:
        _input(app).set_text("draft")
        await pilot.press("up")
        assert _input(app).text == "skip"
        await pilot.press("up")
        assert _input(app).text == "pause"
        await pilot.press("down", "down")
        assert _input(app).text == "draft"

    _run(test, app)
    assert kept.stat().st_mode & 0o777 == 0o600


def test_shift_enter_and_a_backslash_start_new_lines() -> None:
    session = FakeSession()
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        _input(app).set_text("one")
        await pilot.press("shift+enter")
        await pilot.press("t", "w", "o", "backslash", "enter")
        await pilot.press("t", "h", "r", "e", "e")
        assert _input(app).text == "one\ntwo\nthree"
        await pilot.press("enter")
        await _until(pilot, lambda: session.asked == ["one\ntwo\nthree"])

    _run(test, app)


def test_a_slash_lists_matching_commands_and_tab_completes() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        menu = app.query_one("#menu", OptionList)
        _input(app).set_text("/cle")
        await _until(pilot, lambda: menu.display)
        assert menu.option_count == 1
        await pilot.press("tab")
        assert _input(app).text == "/clear"
        _input(app).set_text("/verb")
        await _until(pilot, lambda: menu.display)
        await pilot.press("tab")
        await _until(pilot, lambda: menu.option_count == 3)
        assert _input(app).text == "/verbosity "

    _run(test, app)


def _pointed(app: ChatApp, selector: str) -> str:
    """Return the option the list points at with the chevron, and check it is the only one."""
    listing = app.query_one(selector, OptionList)
    prompts = [_plain(listing.get_option_at_index(i).prompt) for i in range(listing.option_count)]
    pointed = [
        prompt
        for prompt in prompts
        if prompt.lstrip().startswith("\N{HEAVY RIGHT-POINTING ANGLE QUOTATION MARK ORNAMENT}")
    ]
    assert len(pointed) == 1
    return (
        pointed[0].strip().lstrip("\N{HEAVY RIGHT-POINTING ANGLE QUOTATION MARK ORNAMENT}").strip()
    )


def test_the_menu_points_at_the_highlighted_command_and_says_how_to_use_it() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        _input(app).set_text("/c")
        await _until(pilot, lambda: app.query_one("#menu").display)
        assert _pointed(app, "#menu").startswith("/clear")
        await pilot.press("down")
        assert _pointed(app, "#menu").startswith("/compact")
        assert "tab" in _plain(app.query_one("#hints", Static).content)
        await pilot.press("escape")
        assert "effort" in _plain(app.query_one("#hints", Static).content)

    _run(test, app)


def test_enter_runs_the_highlighted_command() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        _input(app).set_text("/hel")
        await _until(pilot, lambda: app.query_one("#menu").display)
        await pilot.press("enter")
        await _until(pilot, lambda: _has(app, "/compact"))

    _run(test, app)


def test_ctrl_c_clears_the_input_and_twice_leaves() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        _input(app).set_text("half a thought")
        await pilot.press("ctrl+c")
        assert not _input(app).text
        await pilot.press("ctrl+c")
        assert app.is_running
        await pilot.press("ctrl+c")
        await pilot.pause(0.05)

    _run(test, app)
    assert app.return_code is not None


# Commands


def test_help_lists_the_keys() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/help")
        await _until(pilot, lambda: _has(app, "/compact"))
        listed = "".join(_shown(app))
        assert "ctrl+o" in listed
        assert "show more or less of the work" in listed

    _run(test, app)


def test_clear_starts_a_new_conversation_and_keeps_the_welcome() -> None:
    session = FakeSession()
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: _has(app, "Done."))
        await _type(pilot, "/clear")
        await _until(pilot, lambda: session.forgotten == 1)
        await _until(pilot, lambda: not _has(app, "Done."))
        assert _has(app, "Welcome to")
        assert _has(app, "new conversation")

    _run(test, app)


def test_compact_summarizes_everything_but_the_latest() -> None:
    session = FakeSession()
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/compact")
        await _until(pilot, lambda: _has(app, "Compacted"))

    _run(test, app)
    assert session.compacted == [True]


def test_context_shows_how_full_the_window_is() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/context")
        await _until(pilot, lambda: _has(app, "9.1k/24.6k"))
        assert _has(app, "conversation")
        assert _has(app, "compacts past 12.0k")

    _run(test, app)


def test_status_shows_the_services_and_details() -> None:
    services = Services(status=lambda: "voice active", details=lambda: [("config", "/c.toml")])
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        status = app.query_one("#status", Static)
        await _until(pilot, lambda: "voice active" in _plain(status.content))
        await _type(pilot, "/status")
        await _until(pilot, lambda: _has(app, "/c.toml") and _has(app, "voice active"))

    _run(test, app)


def test_a_failing_status_says_so() -> None:
    def broken() -> str:
        raise OSError

    app = _app(services=Services(status=broken))

    async def test(pilot: Pilot[None]) -> None:
        status = app.query_one("#status", Static)
        await _until(pilot, lambda: "status unknown" in _plain(status.content))

    _run(test, app)


def test_copy_puts_the_last_reply_on_the_clipboard() -> None:
    app = _app(session=FakeSession(lambda _t, _h: "**Glass Harbor**"))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "what's playing")
        await _until(pilot, lambda: _has(app, "Glass Harbor"))
        await _type(pilot, "/copy")
        await _until(pilot, lambda: app.clipboard == "**Glass Harbor**")

    _run(test, app)


def test_export_saves_the_conversation_as_markdown(tmp_path: Path) -> None:
    session = FakeSession(lambda _t, _h: "Paused it.")
    app = _app(session=session, services=Services(export_dir=tmp_path))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: _has(app, "Paused it."))
        await _type(pilot, "/export")
        await _until(pilot, lambda: any(tmp_path.iterdir()))

    _run(test, app)
    (saved,) = tmp_path.iterdir()
    text = saved.read_text(encoding="utf-8")
    assert "**You:** pause" in text
    assert "Paused it." in text


def test_config_changes_a_setting_and_saves_it() -> None:
    saved: list[ChatConfig] = []
    app = _app(
        session=FakeSession(),
        services=Services(save_settings=saved.append),
        settings=ChatConfig(verbosity="replies"),
    )

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await pilot.press("right")  # on Verbosity: the next value
        await _until(pilot, lambda: bool(saved))
        await pilot.press("down", "enter")  # Toolbar is on or off: Enter turns it over
        await _until(pilot, lambda: len(saved) == 2)
        await pilot.press("escape")
        await _until(pilot, lambda: app.query_one("#prompt").display)

    _run(test, app)
    assert saved[0].verbosity == "steps"
    assert saved[1].toolbar is False


def test_config_lists_the_tools_and_moves_one_on() -> None:
    from jarvis.policy import OpClass  # ruff: ignore[import-outside-top-level] - only this test
    from jarvis.toolswitch import ToolSetting  # ruff: ignore[import-outside-top-level] - only this test

    tools = {
        "reddit_search": ToolSetting(
            "reddit_search", "Find Reddit threads", OpClass.SAFE, OpClass.SAFE, tuple(OpClass)
        ),
        "web_search": ToolSetting(
            "web_search", "Search the web", OpClass.SAFE, OpClass.SAFE, tuple(OpClass)
        ),
    }
    moved: list[str] = []

    def move(name: str, _by: int = 1) -> ToolSetting:
        moved.append(name)
        old = tools[name]
        tools[name] = ToolSetting(name, old.summary, old.following(), old.shipped, old.choices)
        return tools[name]

    services = Services(tools=lambda: list(tools.values()), next_tool_setting=move)
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await _open_tab(pilot, "Tools")
        await pilot.press("enter")  # reddit_search, first
        await _until(pilot, lambda: bool(moved))
        await _until(pilot, lambda: "off" in _settings_text(app).split("reddit_search")[1])
        await pilot.press("escape")
        await _until(pilot, lambda: app.query_one("#prompt").display)

    _run(test, app)
    assert moved == ["reddit_search"]
    assert tools["reddit_search"].state is OpClass.DENY


def test_config_changes_jarvis_settings_and_restarts_the_voice_service_once_on_close() -> None:
    from jarvis.chat.app import SharedSetting  # ruff: ignore[import-outside-top-level] - only this test

    values: dict[str, object] = {"audio.speech_speed": 1}
    applied: list[bool] = []

    def shared() -> list[SharedSetting]:
        speeds = (1, 2, 3)
        return [
            SharedSetting(
                "audio.speech_speed", "Speaking speed", speeds, values["audio.speech_speed"]
            )
        ]

    def change(key: str, value: object) -> None:
        values[key] = value

    services = Services(shared=shared, set_shared=change, apply=lambda: applied.append(True))
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await _open_tab(pilot, "Voice")
        assert "restarts when you close settings" not in _settings_text(app)  # nothing changed yet
        await pilot.press("right")  # Speaking speed
        await _until(pilot, lambda: values["audio.speech_speed"] == 2)
        await pilot.press("right")
        await _until(pilot, lambda: values["audio.speech_speed"] == 3)
        assert "restarts when you close settings" in _settings_text(app)
        assert applied == []  # nothing restarts while the panel is open
        await pilot.press("escape")
        await _until(pilot, lambda: applied == [True])

    _run(test, app)


BACK_TEN_MINUTES, BACK_AN_HOUR = 600, 3600


def _sectioned_services(values: dict[str, object]) -> Services:
    from jarvis.chat.app import SharedSetting  # ruff: ignore[import-outside-top-level] - only these tests

    def shared() -> list[SharedSetting]:
        return [
            SharedSetting(
                "audio.speech_speed", "Speaking speed", (1, 2, 3), values["speed"], "Voice"
            ),
            SharedSetting(
                "coding.back_after_s",
                "Leave coding mode after",
                (0, BACK_TEN_MINUTES, BACK_AN_HOUR),
                values["back"],
                "Mode",
                unit="seconds",
                zero="never",
            ),
        ]

    return Services(
        shared=shared,
        set_shared=lambda key, value: values.update({key.split(".")[-1][:4]: value}),
        apply=lambda: None,
        save_settings=lambda _c: None,
    )


def test_config_has_a_tab_for_each_section_and_a_search_across_them() -> None:
    values: dict[str, object] = {"speed": 1, "back": BACK_TEN_MINUTES}
    app = _app(session=FakeSession(), services=_sectioned_services(values))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        panel = app.query_one("#settings", SettingsPanel)
        assert [section.title for section in panel.sections] == ["Chat", "Mode", "Voice"]
        await pilot.press("tab")  # the next tab; Shift+Tab goes back
        assert panel.tab is not None
        assert panel.tab.title == "Mode"
        assert "10 min" in _settings_text(app)  # seconds are said as minutes
        await pilot.press("shift+tab", "shift+tab")  # round to the last
        assert panel.tab is not None
        assert panel.tab.title == "Voice"
        for letter in "speak":  # typing anywhere searches every section
            await pilot.press(letter)
        assert [row.name for row in panel.rows] == ["Speaking speed"]
        assert "1 found" in _settings_text(app)
        await pilot.press("escape")  # the first Esc clears the search, not the screen
        assert not panel.searched
        assert app.query_one("#settings").display
        await pilot.press("escape")
        await _until(pilot, lambda: app.query_one("#prompt").display)

    _run(test, app)


def test_config_keeps_its_section_tabs_on_the_keyboard() -> None:
    values: dict[str, object] = {"speed": 1, "back": BACK_TEN_MINUTES}
    app = _app(session=FakeSession(), services=_sectioned_services(values))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        panel = app.query_one("#settings", SettingsPanel)
        await pilot.press("up")  # from the first setting to the tab row
        await pilot.press("right")  # ← → switch tabs there, and change values in the list
        assert panel.tab is not None
        assert panel.tab.title == "Mode"
        assert values["back"] == BACK_TEN_MINUTES
        await pilot.press("down", "right")
        await _until(pilot, lambda: values["back"] == BACK_AN_HOUR)

    _run(test, app)


def test_enter_on_a_setting_with_many_values_opens_a_list_that_esc_leaves_alone() -> None:
    saved: list[ChatConfig] = []
    app = _app(session=FakeSession(), services=Services(save_settings=saved.append))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await pilot.press("down", "down", "down", "enter")  # Replies: concise, normal, verbose
        listed = app.query_one("#settings-list", OptionList)
        await _until(pilot, lambda: listed.option_count == 3)
        text = _settings_text(app)
        assert "concise" in text
        assert "normal" in text
        assert "(now)" in text  # the value in force is marked
        await pilot.press("down", "escape")
        await _until(pilot, lambda: listed.option_count > 3)
        assert saved == []  # Esc left it as it was, and kept the screen open
        await pilot.press("enter", "down", "down", "enter")
        await _until(pilot, lambda: bool(saved))
        assert listed.option_count > 3  # back in the list

    _run(test, app)
    assert saved[0].response_format == "verbose"


def test_every_setting_says_what_it_does_in_two_lines() -> None:
    from jarvis.cli import SHARED_SETTINGS  # ruff: ignore[import-outside-top-level] - only this test

    about = [s.about for s in SETTINGS] + [s.about for s in SHARED_SETTINGS]
    assert all(about)
    assert max(len(text) for text in about) <= 140  # two lines of the footer at 80 columns


SVG_CELL = 12.2  # the width of a cell in Textual's screenshot, in its units
_SVG_TEXT = re.compile(
    r'<text [^>]*?x="(?P<x>[\d.]+)"[^>]*?-line-(?P<row>\d+)\)">(?P<text>[^<]*)</text>'
)


def _row_of(app: ChatApp, y: int) -> str:
    """Return one screen row as it is drawn, a character per cell, read from a screenshot."""
    cells = [" "] * app.size.width
    for found in _SVG_TEXT.finditer(app.export_screenshot()):
        if int(found["row"]) == y:
            at = round(float(found["x"]) / SVG_CELL)
            for n, char in enumerate(html.unescape(found["text"]).replace("\xa0", " ")):
                if at + n < len(cells) and char != "\n":
                    cells[at + n] = char
    return "".join(cells)


def test_the_input_sits_between_two_rules_in_the_transcripts_columns() -> None:
    services = Services(status=lambda: "voice inactive", stats=_stats)

    async def check(size: tuple[int, int]) -> None:
        app = _app(session=FakeSession(), services=services)
        async with app.run_test(size=size) as pilot:
            status = app.query_one("#status", Static)
            toolbar = app.query_one("#toolbar", Static)
            await _until(pilot, lambda: "voice" in _plain(status.content))
            await _until(pilot, lambda: "CPU" in _plain(toolbar.content))
            await _type(pilot, "hello")
            await _until(pilot, lambda: bool(app.query(".reply-note")))
            _input(app).set_text("typed")
            await pilot.pause(0.05)
            width = size[0]
            prompt = app.query_one("#prompt").region
            top, line = _row_of(app, prompt.y), _row_of(app, prompt.y + 1)
            rule = " " + "\N{BOX DRAWINGS LIGHT HORIZONTAL}" * (width - 2) + " "
            assert top == rule, size
            assert _row_of(app, prompt.bottom - 1) == rule, size
            assert line.index(CHEVRON) == 1  # the transcript's mark column
            assert line.index("typed") == 3  # its text column
            assert line[0] == line[-1] == " "  # no side borders
            reply = app.query_one(".reply-line").region
            assert _row_of(app, reply.y)[1] != " "
            content_end = app.query_one(".request").region.right - 2  # its padding
            assert content_end == width - 3, size
            for name in ("#hints", "#toolbar"):
                assert app.query_one(name).region.x == 3, (size, name)
            assert status.region.right == content_end, size
            assert toolbar.region.right == content_end, size
            bar = _row_of(app, toolbar.region.y)
            assert bar[content_end - 1] == "k"  # the context ends where the content does
            assert not bar[content_end:].strip()
            foot = _row_of(app, status.region.y)
            assert foot[:content_end].endswith("voice inactive")

    async def body() -> None:
        for size in ((80, 24), (120, 40)):
            await check(size)

    asyncio.run(body())


def test_the_placeholder_is_dim_and_short() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await pilot.pause(0.05)
        area = _input(app)
        assert str(area.placeholder) == "Ask anything \N{MIDDLE DOT} / for commands"
        drawn = area.render_line(0)
        words = next(segment for segment in drawn if "anything" in segment.text)
        assert words.style is not None
        assert words.style.color is not None
        assert words.style.color.number == 8  # the terminal's bright black

    _run(test, app)


def test_the_command_menu_opens_under_the_input_without_a_frame() -> None:
    entries: list[dict[str, object]] = [
        {"event": "reply", "text": f"A line of the transcript, number {n}.", "session": SESSION}
        for n in range(40)
    ]
    app = _app(FakeTail(entries), session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await pilot.pause(0.1)
        _input(app).set_text("/")
        await _until(pilot, lambda: app.query_one("#menu").display)
        await pilot.pause(0.05)
        menu, prompt = app.query_one("#menu"), app.query_one("#prompt")
        assert menu.region.y == prompt.region.bottom  # right under it
        assert (menu.region.x, menu.region.right) == (1, prompt.region.right - 2)
        assert menu.region.height == 8  # the most it takes
        assert menu.styles.border.top[0] in {"", "none"}
        row = _row_of(app, menu.region.y)
        assert row.index(CHEVRON) == 1
        assert row.index("/") == 3

    _run(test, app)


def test_the_menu_cuts_a_long_description_with_an_ellipsis_at_a_narrow_width() -> None:
    app = _app(session=FakeSession())

    async def body() -> None:
        async with app.run_test(size=(60, 24)) as pilot:
            _input(app).set_text("/")
            await _until(pilot, lambda: app.query_one("#menu").display)
            await pilot.pause(0.05)
            menu = app.query_one("#menu", PointerList)
            rows = [
                "".join(seg.text for seg in menu.render_line(y)) for y in range(menu.size.height)
            ]
            assert any(row.rstrip().endswith("…") for row in rows)
            assert all(len(row.rstrip()) <= menu.size.width for row in rows)

    asyncio.run(body())


def test_effort_shows_how_hard_the_model_thinks() -> None:
    app = _app(session=FakeSession(), settings=ChatConfig(thinking="low"))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/effort")
        await _until(pilot, lambda: _has(app, "Thinking effort: low"))
        assert _has(app, "up to high")  # how far the model may raise it itself

    _run(test, app)


def test_effort_sets_how_hard_the_model_thinks_from_the_next_request() -> None:
    saved: list[ChatConfig] = []
    session = FakeSession()
    app = _app(session=session, services=Services(save_settings=saved.append))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/effort medium")
        await _until(pilot, lambda: bool(saved))
        await _until(pilot, lambda: _has(app, "Thinking effort: medium"))

    _run(test, app)
    assert session.thought == ["medium"]
    assert saved[-1].thinking == "medium"


def test_effort_above_the_ceiling_raises_the_ceiling_too() -> None:
    saved: list[ChatConfig] = []
    settings = ChatConfig(thinking="none", thinking_max="low")
    app = _app(
        session=FakeSession(), settings=settings, services=Services(save_settings=saved.append)
    )

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/effort high")
        await _until(pilot, lambda: bool(saved))

    _run(test, app)
    assert (saved[-1].thinking, saved[-1].thinking_max) == ("high", "high")
    ChatConfig.model_validate(saved[-1].model_dump())  # still a valid section


def test_effort_refuses_a_level_it_does_not_know() -> None:
    session = FakeSession()
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/effort extreme")
        await _until(pilot, lambda: _has(app, "none, low, medium or high"))

    _run(test, app)
    assert session.thought == []


def test_model_shows_the_mode_and_each_modes_model() -> None:
    services = Services(
        model_report=lambda: ["mode: normal", "* normal: flash", "  coding: flash-coder"],
        switch_model=lambda _to, _say, _only_if: "",
    )
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/model")
        await _until(pilot, lambda: _has(app, "coding: flash-coder"))

    _run(test, app)


def test_a_command_meeting_a_settings_file_it_cannot_read_warns_and_the_chat_stays_open() -> None:
    # A chat left open across an update meets a file written for newer code (an unknown section).
    def unreadable() -> list[str]:
        msg = "config.toml: 1 validation error for Config\nowner\n  Extra inputs are not permitted"
        raise ConfigError(msg)

    services = Services(model_report=unreadable, switch_model=lambda _to, _say, _only_if: "")
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/model")
        await _until(pilot, lambda: _has(app, "reopen this chat"))
        await _type(pilot, "/help")
        await _until(pilot, lambda: _has(app, "/exit"))

    _run(test, app)


def test_the_model_menu_shows_each_models_name_and_use_whole_in_80_columns() -> None:
    longest = "Qwen3.8 Flash Next Coder 7"  # as long as a title gets (26)
    named = {"normal": "Qwen3.8 Flash Next", "coding": longest}
    services = Services(
        model_report=list,
        switch_model=lambda _to, _say, _only_if: "",
        model_choices=lambda: {mode: (named[mode], modes.PURPOSE[mode]) for mode in modes.MODES},
    )
    app = _app(session=FakeSession(), services=services)

    async def body() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press(*"/model", "space")
            menu = app.query_one("#menu", PointerList)
            await _until(pilot, lambda: menu.display and menu.option_count == 2)
            await pilot.pause(0.05)
            rows = [
                "".join(seg.text for seg in menu.render_line(y)) for y in range(menu.size.height)
            ]
            for mode in modes.MODES:
                use = f"{mode} \N{MIDDLE DOT} {modes.PURPOSE[mode]}"
                assert any(f"{named[mode]} " in row and use in row for row in rows), rows

    asyncio.run(body())


def test_model_switches_the_mode_and_says_what_is_loading() -> None:
    asked: list[str] = []

    def switch(to: str, say: Callable[[str], None], _only_if: Callable[[], bool]) -> str:
        asked.append(to)
        say("Switching to the coding model, Flash Coder. It takes about 20 seconds.")
        return "Now in coding mode: flash-coder, loaded in 21 s."

    services = Services(model_report=list, switch_model=switch)
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/model coding")
        await _until(pilot, lambda: _has(app, "Now in coding mode"))
        assert _has(app, "about 20 seconds")

    _run(test, app)
    assert asked == ["coding"]


def test_esc_stops_a_model_switch_that_has_not_begun() -> None:
    # The switch waits for the mode lock (a request in another process); Esc while it waits means
    # the owner no longer wants it, and it asks the chat again once it holds every lock.
    waiting = threading.Event()
    released = threading.Event()
    wanted: list[bool] = []

    def switch(_to: str, _say: Callable[[str], None], only_if: Callable[[], bool]) -> str:
        waiting.set()
        released.wait(5.0)
        wanted.append(only_if())
        return ""

    app = _app(session=FakeSession(), services=Services(model_report=list, switch_model=switch))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/model coding")
        await _until(pilot, waiting.is_set)
        await pilot.press("escape")
        released.set()
        await _until(pilot, lambda: _has(app, "Stopped."))

    _run(test, app)
    assert wanted == [False]


def test_model_refuses_a_mode_it_does_not_know() -> None:
    asked: list[str] = []
    services = Services(
        model_report=list, switch_model=lambda to, _say, _only_if: asked.append(to) or ""
    )
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/model turbo")
        await _until(pilot, lambda: _has(app, "it is normal or coding"))

    _run(test, app)
    assert asked == []


def test_a_voice_restart_that_fails_after_config_is_shown() -> None:
    from jarvis.chat.app import SharedSetting  # ruff: ignore[import-outside-top-level] - only this test

    def failed() -> None:
        raise RuntimeError(
            "the voice service did not restart, so it still runs on the old settings"
        )

    def shared() -> list[SharedSetting]:
        return [SharedSetting("audio.speech_speed", "Speaking speed", (1, 2), 1)]

    services = Services(shared=shared, set_shared=lambda _k, _v: None, apply=failed)
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await _open_tab(pilot, "Voice")
        await pilot.press("right", "escape")
        await _until(pilot, lambda: _has(app, "still runs on the old settings"))

    _run(test, app)


def _risky_services(values: dict[str, object]) -> Services:
    from jarvis.chat.app import SharedSetting  # ruff: ignore[import-outside-top-level] - only these tests

    def shared() -> list[SharedSetting]:
        return [
            SharedSetting(
                "audio.listen_to_pc",
                "Take requests from PC audio",
                (False, True),
                values["audio.listen_to_pc"],
                "Listening",
                "Hears requests in the PC's audio.",
                "Jarvis will take requests from voices in the PC's audio.",
            )
        ]

    def change(key: str, value: object) -> None:
        values[key] = value

    return Services(shared=shared, set_shared=change, apply=lambda: None)


def _settings_text(app: ChatApp) -> str:
    """Everything the settings screen says: the tabs, the search line, the list and the footer."""
    listed = app.query_one("#settings-list", OptionList)
    parts = [
        _plain(app.query_one(f"#settings-{name}", Static).content)
        for name in ("tabs", "search", "footer")
    ]
    return "\n".join(
        [parts[0], parts[1]]
        + [_plain(listed.get_option_at_index(i).prompt) for i in range(listed.option_count)]
        + [parts[2]]
    )


async def _open_tab(pilot: Pilot[None], title: str) -> None:
    """Press Tab until the settings screen shows the section `title`.

    Raises:
        AssertionError: the screen has no such section.
    """
    panel = pilot.app.query_one("#settings", SettingsPanel)
    for _ in range(len(panel.sections)):
        if panel.tab is not None and panel.tab.title == title:
            return
        await pilot.press("tab")
        await pilot.pause(0.02)
    raise AssertionError(f"no section {title}")


def test_a_risky_setting_is_turned_on_only_after_it_says_what_that_means() -> None:
    values: dict[str, object] = {"audio.listen_to_pc": False}
    app = _app(session=FakeSession(), services=_risky_services(values))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await _open_tab(pilot, "Listening")
        await pilot.press("enter")
        await _until(pilot, lambda: "Turn on?" in _settings_text(app))
        assert values["audio.listen_to_pc"] is False
        assert "take requests from voices" in _settings_text(app)
        await pilot.press("enter")
        await _until(pilot, lambda: values["audio.listen_to_pc"] is True)
        assert "⚠ on" in _settings_text(app)  # marked while it is on
        await pilot.press("enter")  # turning it off asks nothing
        await _until(pilot, lambda: values["audio.listen_to_pc"] is False)

    _run(test, app)


def test_esc_or_moving_away_leaves_a_risky_setting_off() -> None:
    values: dict[str, object] = {"audio.listen_to_pc": False}
    app = _app(session=FakeSession(), services=_risky_services(values))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await _open_tab(pilot, "Listening")
        await pilot.press("right")
        await _until(pilot, lambda: "Turn on?" in _settings_text(app))
        await pilot.press("escape")
        await _until(pilot, lambda: "Turn on?" not in _settings_text(app))
        assert app.query_one("#settings").display  # Esc took back the question, not the screen
        await pilot.press("enter")
        await _until(pilot, lambda: "Turn on?" in _settings_text(app))
        await pilot.press("up")
        await _until(pilot, lambda: "Turn on?" not in _settings_text(app))
        await pilot.press("down", "enter")
        await _until(pilot, lambda: "Turn on?" in _settings_text(app))

    _run(test, app)
    assert values["audio.listen_to_pc"] is False


def _persona_services(
    values: dict[str, object], *, refuse: str = "", changes: list[tuple[str, object]] | None = None
) -> Services:
    """The persona's text settings: `refuse` is what saving says, as the config's check does."""
    from jarvis.chat.app import SharedSetting  # ruff: ignore[import-outside-top-level] - only these tests

    def shared() -> list[SharedSetting]:
        return [
            SharedSetting(
                "persona.name",
                "Name",
                (),
                values["persona.name"],
                "Persona",
                "What it calls itself.",
            ),
            SharedSetting(
                "persona.address",
                "Form of address",
                (),
                values["persona.address"],
                "Persona",
                "How it addresses you.",
                zero="none",
            ),
        ]

    def change(key: str, value: object) -> None:
        if refuse:
            raise ConfigError(refuse)
        values[key] = value
        if changes is not None:
            changes.append((key, value))

    return Services(shared=shared, set_shared=change, apply=lambda: None)


async def _open_persona(pilot: Pilot[None], app: ChatApp) -> None:
    await _type(pilot, "/config")
    await _until(pilot, lambda: app.query_one("#settings").display)
    await _open_tab(pilot, "Persona")


def _editing(app: ChatApp) -> bool:
    return bool(app.query_one("#settings-edit").display)


def test_a_text_setting_is_edited_in_place_and_saved_on_enter() -> None:
    values: dict[str, object] = {"persona.name": "Jarvis", "persona.address": ""}
    app = _app(session=FakeSession(), services=_persona_services(values))

    async def test(pilot: Pilot[None]) -> None:
        await _open_persona(pilot, app)
        assert "Jarvis" in _settings_text(app)
        assert "none" in _settings_text(app)  # an empty form of address is said as none
        await pilot.press("enter")
        await _until(pilot, lambda: _editing(app))
        edit = app.query_one("#settings-edit", Input)
        assert edit.value == "Jarvis"  # the value in force, to change
        assert "Applies to the voice when you close settings" in _settings_text(app)
        for _ in "Jarvis":
            await pilot.press("backspace")
        await pilot.press(*"Friday")
        await pilot.press("enter")
        await _until(pilot, lambda: values["persona.name"] == "Friday")
        await _until(pilot, lambda: not _editing(app))
        assert "Friday" in _settings_text(app)
        assert "restarts when you close settings" in _settings_text(app)
        await pilot.press("down", "enter")  # the form of address starts empty
        await _until(pilot, lambda: _editing(app))
        assert not app.query_one("#settings-edit", Input).value
        await pilot.press(*"sir")
        await pilot.press("enter")
        await _until(pilot, lambda: values["persona.address"] == "sir")

    _run(test, app)


def test_esc_keeps_the_old_text_and_enter_on_the_same_text_saves_nothing() -> None:
    values: dict[str, object] = {"persona.name": "Jarvis", "persona.address": ""}
    changes: list[tuple[str, object]] = []
    app = _app(session=FakeSession(), services=_persona_services(values, changes=changes))

    async def test(pilot: Pilot[None]) -> None:
        await _open_persona(pilot, app)
        await pilot.press("enter")
        await _until(pilot, lambda: _editing(app))
        await pilot.press(*"xyz")
        await pilot.press("escape")  # leaves the edit, not the screen
        await _until(pilot, lambda: not _editing(app))
        assert app.query_one("#settings").display
        assert changes == []
        assert "Jarvis" in _settings_text(app)
        assert "xyz" not in _settings_text(app)
        await pilot.press("enter")
        await _until(pilot, lambda: _editing(app))
        await pilot.press("enter")  # unchanged: nothing to save
        await _until(pilot, lambda: not _editing(app))
        assert changes == []
        await pilot.press("escape")
        await _until(pilot, lambda: app.query_one("#prompt").display)

    _run(test, app)


def test_a_refused_text_says_why_on_the_row_and_keeps_the_edit_open_and_saves_nothing() -> None:
    values: dict[str, object] = {"persona.name": "Jarvis", "persona.address": ""}
    changes: list[tuple[str, object]] = []
    app = _app(
        session=FakeSession(),
        services=_persona_services(values, refuse="The name must not be empty.", changes=changes),
    )

    async def test(pilot: Pilot[None]) -> None:
        await _open_persona(pilot, app)
        await pilot.press("enter")
        await _until(pilot, lambda: _editing(app))
        for _ in "Jarvis":
            await pilot.press("backspace")
        await pilot.press("enter")
        await _until(pilot, lambda: "The name must not be empty." in _settings_text(app))
        assert _editing(app)  # still open, with what was typed, to correct
        assert changes == []
        assert values["persona.name"] == "Jarvis"
        assert "restarts when you close settings" not in _settings_text(app)  # nothing changed
        await pilot.press("x")  # typing clears the message
        await _until(pilot, lambda: "must not be empty" not in _settings_text(app))
        await pilot.press("escape")
        await _until(pilot, lambda: not _editing(app))
        assert "Jarvis" in _settings_text(app)
        assert "must not be empty" not in _settings_text(app)

    _run(test, app)


def test_typing_in_a_text_setting_never_searches_or_runs_a_key_of_the_screen() -> None:
    values: dict[str, object] = {"persona.name": "Jarvis", "persona.address": ""}
    app = _app(session=FakeSession(), services=_persona_services(values))

    async def test(pilot: Pilot[None]) -> None:
        await _open_persona(pilot, app)
        await pilot.press("enter")
        await _until(pilot, lambda: _editing(app))
        await pilot.press("a", "space", "b")  # a space and letters belong to the text
        panel = app.query_one("#settings", SettingsPanel)
        assert not panel.searched
        typed = app.query_one("#settings-edit", Input).value
        assert typed == "a b"  # typing replaced the selected text
        assert "esc keep the old value" in panel.hint[0]

    _run(test, app)


def test_config_shows_sections_and_what_each_setting_does_and_left_steps_back() -> None:
    saved: list[ChatConfig] = []
    app = _app(
        session=FakeSession(),
        services=Services(save_settings=saved.append),
        settings=ChatConfig(verbosity="replies"),
    )

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        text = _settings_text(app)
        assert "Chat" in text  # the first tab
        assert "How much of the work the transcript shows" in text  # said once, in the footer
        assert "Thinking effort" in text
        assert "Earlier requests keep" in text
        assert not app.query_one("#stage").display  # the screen takes the transcript's place
        await pilot.press("left")  # replies, back round to everything
        await _until(pilot, lambda: bool(saved))
        await pilot.press("escape")
        await _until(pilot, lambda: app.query_one("#stage").display)

    _run(test, app)
    assert saved[0].verbosity == "everything"


def test_config_switches_the_browser_tools_off_from_the_next_chat() -> None:
    saved: list[ChatConfig] = []
    app = _app(session=FakeSession(), services=Services(save_settings=saved.append))
    row = [setting.key for setting in SETTINGS].index("browser")

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        assert "Headless browser" in _settings_text(app)
        await pilot.press(*["down"] * row, "enter")  # on or off: Enter turns it over
        await _until(pilot, lambda: bool(saved))
        await pilot.press("escape")
        await _until(pilot, lambda: app.query_one("#prompt").display)

    _run(test, app)
    assert saved[0].browser is False
    assert not next(s for s in SETTINGS if s.key == "browser").live  # its tools are set at start


def test_thinking_effort_set_in_config_reaches_the_agent() -> None:
    session = FakeSession()
    app = _app(session=session, services=Services(save_settings=lambda _c: None))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await pilot.press("down", "down", "down", "down", "right")  # past Replies to Thinking
        await _until(pilot, lambda: bool(session.thought))

    _run(test, app)
    assert session.thought == ["low"]


def _write_call(mode: str, chars: int) -> list[dict[str, object]]:
    own: dict[str, object] = {"session": SESSION, "via": "chat"}
    args = {"content": {"sha256": "ab", "chars": chars}, "mode": mode, "path": "/x/game.js"}
    done = "Added to /x/game.js" if mode == "append" else "Created /x/game.js"
    return [
        {"event": "tool_call", "op": "write_file", "args": args, "verdict": "run", **own},
        {"event": "tool_result", "op": "write_file", "ok": True, "text": done, **own},
    ]


def _rows(app: ChatApp) -> list[str]:
    return [_words(w) for w in app.query(".entry") if w.display and _words(w).strip()]


def test_repeated_calls_of_one_tool_show_as_one_row_that_counts_them() -> None:
    entries = [*_write_call("create", 10), *[e for _ in range(3) for e in _write_call("append", 5)]]
    app = _app(FakeTail(entries), settings=ChatConfig(verbosity="steps"))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: any("4 calls" in row for row in _rows(app)))
        rows = _rows(app)
        assert sum("Write file" in row for row in rows) == 1
        assert sum("Added to /x/game.js" in row for row in rows) == 1  # the newest result
        assert not any("Created /x/game.js" in row for row in rows)

    _run(test, app)


def _read_calls(*urls: str, results: bool = True) -> list[dict[str, object]]:
    own: dict[str, object] = {"session": SESSION, "via": "chat"}
    entries: list[dict[str, object]] = []
    for url in urls:
        entries.append(
            {"event": "tool_call", "op": "web_read", "args": {"url": url}, "verdict": "run", **own}
        )
        if results:
            entries.append(
                {
                    "event": "tool_result",
                    "op": "web_read",
                    "ok": True,
                    "text": "Read 9 words",
                    **own,
                }
            )
    return entries


def test_a_steps_dot_is_grey_while_it_runs_green_when_done_red_when_it_failed() -> None:
    tail = FakeTail(_read_calls("https://example.org/a", results=False))
    app = _app(tail, settings=ChatConfig(verbosity="steps"))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: bool(app.query(Chain)))
        chain = app.query_one(Chain)
        assert chain.dot_style == "bright_black"  # called, no result yet
        tail.entries.extend(_read_calls("https://example.org/a")[1:])
        await _until(pilot, lambda: chain.dot_style == "green")
        chain.add_result(Shown("", "error", "not done: gone"))
        assert chain.dot_style == "red"  # the newest result is a failure

    _run(test, app)


def test_a_chained_step_reads_as_a_call_with_its_target_and_count() -> None:
    urls = ("https://example.org/textual/1.0", "https://example.org/textual/upgrade")
    app = _app(FakeTail(_read_calls(*urls)), settings=ChatConfig(verbosity="steps"))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: any("2 calls" in row for row in _rows(app)))
        rows = _rows(app)
        head = next(row for row in rows if "2 calls" in row)
        assert "Web read(example.org/textual/1.0, +1 more) \N{MIDDLE DOT} 2 calls" in head
        assert '"' not in head  # an address is not quoted
        assert any("Read 9 words \N{MIDDLE DOT} newest of 2" in row for row in rows)
        console = Console(width=120, file=io.StringIO(), color_system="standard")
        first = next(w for w in app.query(".entry") if "2 calls" in _words(w))
        assert isinstance(first, Static)
        assert isinstance(first.content, Table)
        segments = list(console.render(first.content))
        name = next(seg for seg in segments if "Web read" in seg.text)
        target = next(seg for seg in segments if "example.org" in seg.text)
        assert name.style is not None
        assert name.style.bold
        assert target.style is not None
        assert target.style.dim or target.style.color is not None  # dim, beside the bold name

    _run(test, app)


def test_every_call_of_a_chain_shows_with_every_detail() -> None:
    entries = [*_write_call("create", 10), *_write_call("append", 5)]
    app = _app(FakeTail(entries), settings=ChatConfig(verbosity="everything"))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: any("2 calls" in row for row in _rows(app)))
        assert any("Created /x/game.js" in row for row in _rows(app))

    _run(test, app)


def test_a_failure_ends_a_chain_and_stays_its_own_row() -> None:
    own: dict[str, object] = {"session": SESSION, "via": "chat"}
    failed = {"event": "tool_result", "op": "write_file", "ok": False, "text": "disk full", **own}
    entries = [
        *_write_call("create", 10),
        _write_call("append", 5)[0],
        failed,
        *_write_call("append", 5),
    ]
    app = _app(FakeTail(entries), settings=ChatConfig(verbosity="steps"))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: any("not done: disk full" in row for row in _rows(app)))
        await pilot.pause(0.05)
        rows = _rows(app)
        assert (
            sum("Write file" in row for row in rows) == 2
        )  # a chain ended by the failure, one after

    _run(test, app)


def test_format_sets_how_replies_are_written_from_the_next_request() -> None:
    saved: list[ChatConfig] = []
    session = FakeSession()
    services = Services(
        save_settings=saved.append, system_prompt=lambda chat: f"prompt {chat.response_format}"
    )
    app = _app(session=session, services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/format")
        await _until(pilot, lambda: _has(app, "Replies: concise"))
        await _type(pilot, "/format verbose")
        await _until(pilot, lambda: bool(saved))
        await _type(pilot, "/format rambling")
        await _until(pilot, lambda: _has(app, "concise, normal or verbose"))

    _run(test, app)
    assert session.systems == ["prompt verbose"]
    assert saved[-1].response_format == "verbose"


def test_a_risky_setting_with_several_values_asks_before_leaving_off() -> None:
    from jarvis.chat.app import SharedSetting  # ruff: ignore[import-outside-top-level] - only this test

    values: dict[str, object] = {"audio.recall": 0}

    def shared() -> list[SharedSetting]:
        return [
            SharedSetting(
                "audio.recall",
                "Recall",
                (0, 10, 30),
                values["audio.recall"],
                "Listening",
                "",
                "Jarvis will keep audio.",
            )
        ]

    def change(key: str, value: object) -> None:
        values[key] = value

    services = Services(shared=shared, set_shared=change, apply=lambda: None)
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await _open_tab(pilot, "Listening")
        await pilot.press("right")
        await _until(pilot, lambda: "Turn on?" in _settings_text(app))
        assert values["audio.recall"] == 0
        await pilot.press("enter")  # Enter takes the value it asked about
        await _until(pilot, lambda: values["audio.recall"] == 10)
        await pilot.press("right")  # from one on value to another: no question
        await _until(pilot, lambda: values["audio.recall"] == 30)

    _run(test, app)


def _drawn(widget: Widget) -> str:
    """What a widget draws, line by line, as the terminal shows it (what is clipped is missing)."""
    from textual.geometry import Region  # ruff: ignore[import-outside-top-level] - only these tests

    lines = widget.render_lines(Region(0, 0, widget.size.width, widget.size.height))
    return "\n".join(strip.text for strip in lines)


def _squeezed(text: str) -> str:
    return "".join(text.split())


def _full_services(
    values: dict[str, object], moves: list[tuple[str, int]] | None = None
) -> Services:
    """Every tab: Jarvis's own settings at their defaults, two tools."""
    from jarvis.chat.app import SharedSetting  # ruff: ignore[import-outside-top-level] - only these tests
    from jarvis.cli import SHARED_SETTINGS  # ruff: ignore[import-outside-top-level] - only these tests
    from jarvis.config import Config  # ruff: ignore[import-outside-top-level] - only these tests
    from jarvis.policy import OpClass  # ruff: ignore[import-outside-top-level] - only these tests
    from jarvis.toolswitch import (  # ruff: ignore[import-outside-top-level] - only these tests
        ToolSetting,
        tool_settings,
    )

    cfg = Config()
    real = max(tool_settings(cfg, []), key=lambda tool: len(tool.summary))  # the longest summary
    tools = {
        "web_search": ToolSetting(
            "web_search", real.summary, OpClass.SAFE, OpClass.SAFE, tuple(OpClass)
        ),
        "write_file": ToolSetting(
            "write_file", "Write a file", OpClass.SAFE, OpClass.SAFE, tuple(OpClass)
        ),
    }

    def shared() -> list[SharedSetting]:
        out: list[SharedSetting] = []
        for item in SHARED_SETTINGS:
            key = f"{item.section}.{item.key}"
            found: object = cfg
            for part in item.section.split("."):
                found = getattr(found, part)
            default = getattr(found, item.key)
            out.append(
                SharedSetting(
                    key,
                    item.label,
                    item.values,
                    values.get(key, default),
                    item.heading,
                    item.about,
                    item.risky,
                    item.unit,
                    item.zero,
                )
            )
        return out

    def move(name: str, by: int = 1) -> ToolSetting:
        if moves is not None:
            moves.append((name, by))
        old = tools[name]
        now = old.following() if by > 0 else old.preceding()
        tools[name] = ToolSetting(name, old.summary, now, old.shipped, old.choices)
        return tools[name]

    return Services(
        shared=shared,
        set_shared=lambda key, value: values.update({key: value}),
        apply=lambda: None,
        save_settings=lambda _c: None,
        tools=lambda: list(tools.values()),
        next_tool_setting=move,
    )


def test_a_space_typed_into_the_search_is_part_of_the_search() -> None:
    saved: list[ChatConfig] = []
    app = _app(session=FakeSession(), services=Services(save_settings=saved.append))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        panel = app.query_one("#settings", SettingsPanel)
        await pilot.press(*"headless", "space", *"browser")
        await pilot.pause(0.05)
        assert saved == []  # the space did not turn the highlighted setting over
        assert panel.searched == "headless browser"
        assert [row.name for row in panel.rows] == ["Headless browser"]
        await pilot.press("escape", "down", "space")  # with nothing searched, space still changes
        await _until(pilot, lambda: bool(saved))

    _run(test, app)
    assert saved[0].toolbar is False


async def _in_size(
    size: tuple[int, int],
    services: Services,
    test: Callable[[ChatApp, Pilot[None], tuple[int, int]], Awaitable[None]],
) -> None:
    app = _app(session=FakeSession(), services=services)
    async with app.run_test(size=size) as pilot:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await pilot.pause(0.05)
        await test(app, pilot, size)


def test_a_narrow_window_still_shows_the_active_tab_and_the_whole_danger_prompt() -> None:
    async def body() -> None:
        for size in ((40, 24), (44, 24), (50, 24)):

            async def check(app: ChatApp, pilot: Pilot[None], size: tuple[int, int]) -> None:
                tabs = app.query_one("#settings-tabs", Static)
                for title in ("Listening", "Tools"):
                    await _open_tab(pilot, title)
                    await pilot.pause(0.02)
                    assert title in _drawn(tabs), (size, title)  # the active tab is in view
                await _open_tab(pilot, "Listening")
                await pilot.press("enter")
                await _until(pilot, lambda: "Turn on?" in _settings_text(app))
                await pilot.pause(0.05)
                shown = _squeezed(_drawn(app.query_one("#settings-footer", Static)))
                assert "esc:keepitoff" in shown, size  # the key hint is not cut
                assert "enteror→again:turniton" in shown, size

            await _in_size(size, _full_services({}), check)

    asyncio.run(body())


def _holds(app: ChatApp, about: str, size: tuple[int, int]) -> None:
    """The footer shows the restart note whole and last, then the about text or the start of it."""
    footer = app.query_one("#settings-footer", Static)
    shown = _squeezed(_drawn(footer))
    assert shown.endswith("whenyouclosesettings."), size  # never cut
    assert "Applies" in shown, size
    assert footer.region.height <= 8, size
    if size[0] >= 60:
        assert _squeezed(about) in shown, size  # room for all of it
    else:
        assert _squeezed(about)[:20] in shown, size  # trimmed with an ellipsis, not the note


def test_the_footer_grows_to_hold_the_longest_setting_with_the_restart_note() -> None:
    async def body() -> None:
        for size in ((40, 24), (44, 24), (60, 24), (80, 24)):

            async def check(app: ChatApp, pilot: Pilot[None], size: tuple[int, int]) -> None:
                from jarvis.cli import SHARED_SETTINGS  # ruff: ignore[import-outside-top-level] - only this test

                await _open_tab(pilot, "Voice")
                await pilot.press("right")  # a change that waits for the restart
                await _open_tab(pilot, "Mode")
                longest = max((s.about for s in SHARED_SETTINGS if s.heading == "Mode"), key=len)
                panel = app.query_one("#settings", SettingsPanel)
                for _ in range(len(panel.rows)):
                    if panel.row is not None and panel.row.about == longest:
                        break
                    await pilot.press("down")
                await pilot.pause(0.05)
                _holds(app, longest, size)
                await _open_tab(pilot, "Tools")
                await pilot.pause(0.05)
                assert panel.row is not None
                assert len(panel.row.about) > 100  # the real longest summary and the suffix
                _holds(app, panel.row.about, size)

            await _in_size(size, _full_services({}), check)

    asyncio.run(body())


def test_config_fits_the_smallest_usual_window() -> None:
    async def body() -> None:
        async def check(app: ChatApp, pilot: Pilot[None], _size: tuple[int, int]) -> None:
            panel = app.query_one("#settings", SettingsPanel)
            assert panel.region.bottom <= app.size.height
            tabs = _drawn(app.query_one("#settings-tabs", Static))
            for title in ("Chat", "Mode", "Voice", "Listening", "Persona", "Tools"):
                assert title in tabs
            assert "How much of the work" in _drawn(app.query_one("#settings-footer", Static))
            await pilot.press("end")  # the list scrolls, and the footer stays
            await pilot.pause(0.05)
            assert panel.row is not None
            assert panel.row.name in _drawn(app.query_one("#settings-list", OptionList))
            assert panel.row.about.split(";")[0][:20] in _drawn(
                app.query_one("#settings-footer", Static)
            )
            assert app.query_one("#settings-footer").region.bottom <= panel.region.bottom

        await _in_size((80, 24), _full_services({}), check)

    asyncio.run(body())


def test_a_value_picked_from_the_list_for_a_risky_setting_asks_and_enter_confirms() -> None:
    values: dict[str, object] = {"audio.pc_audio_recall_s": 0}  # off: the shipped value is 10
    app = _app(session=FakeSession(), services=_full_services(values))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await _open_tab(pilot, "Listening")
        await pilot.press("down", "enter")  # Recall PC audio: the list of values
        await pilot.press("down", "enter")  # pick the second
        await _until(pilot, lambda: "Turn on?" in _settings_text(app))
        assert values["audio.pc_audio_recall_s"] == 0
        footer = _drawn(app.query_one("#settings-footer", Static))
        assert "enter again" in footer
        assert "→" not in footer  # → would step to another value, not confirm this one
        await pilot.press("enter")
        await _until(pilot, lambda: values.get("audio.pc_audio_recall_s") == 10)
        await pilot.press("enter", "down", "enter")  # from one on value to another: no question
        await _until(pilot, lambda: values.get("audio.pc_audio_recall_s") == 30)
        assert "Turn on?" not in _settings_text(app)

    _run(test, app)


def test_left_moves_a_tool_back_as_right_moves_it_on_and_both_go_round() -> None:
    moves: list[tuple[str, int]] = []
    app = _app(session=FakeSession(), services=_full_services({}, moves))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await _open_tab(pilot, "Tools")
        await pilot.press("right")
        await _until(pilot, lambda: len(moves) == 1)
        assert "off" in _settings_text(app).split("web_search")[1].split("write_file")[0]
        await pilot.press("left")
        await _until(pilot, lambda: len(moves) == 2)
        assert "on" in _settings_text(app).split("web_search")[1].split("write_file")[0]
        await pilot.press("down", "left")  # on is the first: back goes round to off
        await _until(pilot, lambda: len(moves) == 3)
        assert "off" in _settings_text(app).split("write_file")[1]

    _run(test, app)
    assert moves == [("web_search", 1), ("web_search", -1), ("write_file", -1)]


def test_switching_tab_leaves_a_risky_setting_off() -> None:
    values: dict[str, object] = {}
    app = _app(session=FakeSession(), services=_full_services(values))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await _open_tab(pilot, "Listening")
        await pilot.press("enter")
        await _until(pilot, lambda: "Turn on?" in _settings_text(app))
        await pilot.press("tab", "shift+tab")
        await pilot.pause(0.05)
        assert "Turn on?" not in _settings_text(app)
        await pilot.press("escape", "enter")  # nothing was turned on behind the question
        assert values.get("audio.listen_to_pc") is not True

    _run(test, app)


def test_typing_backspace_and_tab_change_nothing_while_the_list_of_values_is_open() -> None:
    saved: list[ChatConfig] = []
    app = _app(session=FakeSession(), services=Services(save_settings=saved.append))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        panel = app.query_one("#settings", SettingsPanel)
        await pilot.press("down", "down", "down", "enter")
        listed = app.query_one("#settings-list", OptionList)
        await _until(pilot, lambda: listed.option_count == 3)
        await pilot.press("x", "backspace", "tab", "shift+tab")
        await pilot.pause(0.05)
        assert not panel.searched
        assert panel.tab is not None
        assert panel.tab.title == "Chat"
        assert listed.option_count == 3  # still the list of values
        assert saved == []

    _run(test, app)


def test_a_risky_setting_is_turned_on_only_to_the_value_it_asked_about() -> None:
    from jarvis.chat.app import SharedSetting  # ruff: ignore[import-outside-top-level] - only this test

    values: dict[str, object] = {"audio.recall": 0}

    def shared() -> list[SharedSetting]:
        return [
            SharedSetting(
                "audio.recall",
                "Recall",
                (0, 10, 30, 60),
                values["audio.recall"],
                "Listening",
                "",
                "Jarvis will keep audio.",
            )
        ]

    def change(key: str, value: object) -> None:
        values[key] = value

    services = Services(shared=shared, set_shared=change, apply=lambda: None)
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await _open_tab(pilot, "Listening")
        await pilot.press("right")
        await _until(pilot, lambda: "set 10" in _settings_text(app))
        await pilot.press("left")  # another value: asked about again, not turned on
        await _until(pilot, lambda: "set 60" in _settings_text(app))
        assert values["audio.recall"] == 0
        assert "Turn on?" in _settings_text(app)
        await pilot.press("left")
        await _until(pilot, lambda: values["audio.recall"] == 60)

    _run(test, app)


def test_an_unknown_command_says_so() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/nonsense")
        await _until(pilot, lambda: _has(app, "No command /nonsense"))

    _run(test, app)


# Opening, the toolbar and the name


def test_an_earlier_conversation_is_shown_when_the_window_opens() -> None:
    memory = Conversation(budget=1000)
    memory.add(Turn("my cat is called Miso", "A fine name.", "", "", 1.0))
    app = _app(session=FakeSession(memory=memory))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "my cat is called Miso"))
        assert _has(app, "A fine name.")
        assert _has(app, "Continuing the conversation")

    _run(test, app)


def test_a_remembered_turn_that_ended_in_silence_shows_no_empty_reply(tmp_path: Path) -> None:
    """Regression: a `stay_quiet` turn came back as a bullet with nothing after it."""
    memory = Conversation(budget=1000)
    memory.add(Turn("be quiet now", "", "stay quiet -> ok", "", 1.0))
    app = _app(session=FakeSession(memory=memory), services=Services(export_dir=tmp_path))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "be quiet now"))
        await pilot.pause(0.05)
        assert not [w for w in _transcript(app) if isinstance(w, Reply)]
        await _type(pilot, "/export")
        await _until(pilot, lambda: any(tmp_path.iterdir()))

    _run(test, app)
    (saved,) = tmp_path.iterdir()
    assert saved.read_text(encoding="utf-8").strip().endswith("**You:** be quiet now")


def test_a_spoken_request_answered_in_silence_shows_no_empty_reply() -> None:
    """Regression: the voice's `stay_quiet` reply was drawn as a bullet with nothing after it."""
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(show_voice=True))

    async def test(pilot: Pilot[None]) -> None:
        spoken: dict[str, object] = {"via": "voice", "ts": "2026-11-21T10:00:00+00:00"}
        tail.entries.append({"event": "request", "text": "be quiet now", **spoken})
        tail.entries.append({"event": "reply", "text": "", "seconds": 0.4, **spoken})
        await _until(pilot, lambda: _has(app, "be quiet now") and not tail.entries)
        await pilot.pause(0.05)
        assert not [w for w in _transcript(app) if isinstance(w, Reply)]

    _run(test, app)


VOICE = {"via": "voice", "ts": "2026-11-21T10:00:00+00:00"}  # the voice's events carry no session


def _moved(state: str, **more: object) -> dict[str, object]:
    return {"event": "voice_state", "state": state, **more, **VOICE}


def test_the_working_line_follows_the_whole_spoken_process() -> None:
    """The owner saw nothing for seconds while the voice worked: each step shows as it happens."""
    clock = Clock()
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(show_voice=True), clock=clock)

    async def test(pilot: Pilot[None]) -> None:
        working = app.query_one("#working", Static)

        def says(words: str) -> bool:
            return working.display and words in _plain(working.content)

        tail.entries.append(_moved("capture"))
        await _until(pilot, lambda: says("Heard the wake word"))
        assert "esc to interrupt" not in _plain(working.content)  # esc stops the window's own
        clock.now += 3
        tail.entries.append(_moved("transcribe", origin="owner_speech"))
        await _until(pilot, lambda: says("Making out what was said"))
        assert "3s" in _plain(working.content)  # timed from the wake word
        tail.entries.append(_moved("think", origin="owner_speech"))
        tail.entries.append({"event": "request", "text": "what's the weather", **VOICE})
        await _until(pilot, lambda: says("Thinking"))
        tail.entries.append({"event": "tool_call", "op": "weather", **VOICE})
        await _until(pilot, lambda: says("Checking the weather"))
        tail.entries.append(_moved("speak", origin="owner_speech"))
        tail.entries.append({"event": "reply", "text": "Sunny.", "seconds": 2.0, **VOICE})
        await _until(pilot, lambda: says("Speaking"))
        tail.entries.append(_moved("follow-up"))
        await _until(pilot, lambda: says("Listening for a follow-up"))
        tail.entries.append(_moved("idle"))
        await _until(pilot, lambda: not working.display)

    _run(test, app)


def test_a_wake_word_with_no_request_ends_its_working_line() -> None:
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(show_voice=True))

    async def test(pilot: Pilot[None]) -> None:
        working = app.query_one("#working", Static)
        tail.entries.append(_moved("capture"))
        await _until(pilot, lambda: working.display)
        tail.entries.append(_moved("idle"))  # nothing was said, or it could not be made out
        await _until(pilot, lambda: not working.display)

    _run(test, app)


def test_words_heard_in_pc_audio_say_so_on_the_working_line() -> None:
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(show_voice=True))

    async def test(pilot: Pilot[None]) -> None:
        working = app.query_one("#working", Static)
        tail.entries.append(_moved("capture", origin="pc_audio"))
        await _until(pilot, lambda: "wake word in PC audio" in _plain(working.content))
        tail.entries.append(_moved("transcribe", origin="pc_audio"))
        await _until(pilot, lambda: "Making out what PC audio said" in _plain(working.content))

    _run(test, app)


def test_a_tool_call_outside_thinking_does_not_relabel_the_working_line() -> None:
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(show_voice=True))

    async def test(pilot: Pilot[None]) -> None:
        working = app.query_one("#working", Static)
        tail.entries.append(_moved("speak"))
        tail.entries.append({"event": "tool_call", "op": "weather", **VOICE})
        await _until(pilot, lambda: not tail.entries)
        await pilot.pause(0.3)
        assert "Speaking" in _plain(working.content)

    _run(test, app)


def test_a_voice_that_went_quiet_stops_showing_work() -> None:
    clock = Clock()
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(show_voice=True), clock=clock)

    async def test(pilot: Pilot[None]) -> None:
        working = app.query_one("#working", Static)
        tail.entries.append(_moved("think"))
        await _until(pilot, lambda: working.display)
        clock.now += HEARD_QUIET_S + 1  # the voice's process is gone
        await _until(pilot, lambda: not working.display)

    _run(test, app)


def test_the_voices_process_shows_no_working_line_when_the_voice_is_not_shown() -> None:
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(show_voice=False))

    async def test(pilot: Pilot[None]) -> None:
        working = app.query_one("#working", Static)
        tail.entries.append(_moved("capture"))
        await _until(pilot, lambda: not tail.entries)
        await pilot.pause(0.3)
        assert not working.display

    _run(test, app)


def test_the_toolbar_shows_the_pcs_load_and_the_context() -> None:
    gib = 1024**3

    def stats() -> Stats:
        return Stats(12.0, 53.0, 33 * gib, 60 * gib, Gpu(41, 10 * gib, 20 * gib, 67.0))

    app = _app(session=FakeSession(), services=Services(stats=stats))

    async def test(pilot: Pilot[None]) -> None:
        bar = app.query_one("#toolbar", Static)
        await _until(pilot, lambda: "GPU 41% 67\N{DEGREE SIGN}" in _plain(bar.content))
        line = _plain(bar.content)
        assert "CPU 12% 53\N{DEGREE SIGN}" in line
        assert "VRAM 10.0/20.0G" in line
        assert "9.1k/24.6k" in line

    _run(test, app)


def test_the_transcript_and_the_input_share_the_window_width() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await pilot.pause(0.05)
        transcript = app.query_one("#transcript")
        prompt = app.query_one("#prompt")
        assert transcript.region.width == app.size.width
        assert transcript.scrollable_content_region.right == prompt.region.right

    _run(test, app)


def test_the_footer_hint_fits_a_narrow_window_whole() -> None:
    services = Services(status=lambda: "voice on · model loaded")
    app = _app(session=FakeSession(), services=services)

    async def body() -> None:
        async with app.run_test(size=(80, 30)) as pilot:
            hints = app.query_one("#hints", Static)
            status = app.query_one("#status", Static)
            await _until(pilot, lambda: "voice on" in _plain(status.content))
            await pilot.pause(0.05)
            assert len(_plain(hints.content).strip()) <= hints.size.width
            assert "effort" in _plain(hints.content)

    asyncio.run(body())


def test_the_window_draws_nothing_on_the_terminals_black() -> None:
    """Omarchy's terminals set colour 0 (black) to the background, so a band on it never shows."""
    assert "ansi_black" not in ChatApp.CSS


def test_the_toolbar_can_be_turned_off() -> None:
    app = _app(session=FakeSession(), settings=ChatConfig(toolbar=False))

    async def test(pilot: Pilot[None]) -> None:
        await pilot.pause(0.05)
        assert not app.query_one("#toolbar").display

    _run(test, app)


def test_the_window_uses_the_assistants_name() -> None:
    app = _app(session=FakeSession(), name="Friday")

    async def test(pilot: Pilot[None]) -> None:
        await pilot.pause(0.05)
        assert _has(app, "Welcome to Friday")

    _run(test, app)


def test_timers_that_come_while_the_window_closes_do_nothing() -> None:
    tail = FakeTail()
    app = _app(tail, session=FakeSession(), settings=ChatConfig(toolbar=False))

    async def test(pilot: Pilot[None]) -> None:
        await pilot.pause(0.05)
        tail.entries.append({"event": "reply", "text": "Paused.", "session": "other"})
        await app.screen.remove_children()  # as when the window is taken down
        # The timers' own calls:
        app._tick()  # the timer callback, run by hand
        app._poll()  # the poll callback, run by hand
        app._refresh_stats()  # the stats callback, run by hand

    _run(test, app)


def test_steps_carry_their_level_as_a_class() -> None:
    app = _app(FakeTail(list(STEPS)), settings=ChatConfig(verbosity="everything"))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "4.6 s"))
        levels = {w.shown.level for w in _transcript(app) if isinstance(w, Entry | Chain)}
        assert levels == {"steps", "everything"}

    _run(test, app)


# Pictures: Ctrl+V, a pasted or dropped path, and /image


def _png(width: int = 40, height: int = 20) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(buffer, "PNG")
    return buffer.getvalue()


def _clipboard(clip: Clip | Exception) -> Callable[[], Clip]:
    def read() -> Clip:
        if isinstance(clip, Exception):
            raise clip
        return clip

    return read


def _picture_app(
    session: FakeSession,
    *,
    paste: Callable[[], Clip] | None = None,
    screenshots: tuple[Path, ...] = (),
) -> ChatApp:
    return _app(
        session=session, services=Services(pictures=True, paste=paste, screenshots=screenshots)
    )


def _attached(app: ChatApp) -> str:
    return _plain(app.query_one("#pictures", Static).content)


def test_ctrl_v_attaches_a_copied_picture_as_a_tag_like_claude_code() -> None:
    session = FakeSession()
    app = _picture_app(session, paste=_clipboard(Clip(image=_png(), mime="image/png")))

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: "[Image #1]" in _input(app).text)
        assert "pasted picture" in _attached(app)
        assert "40x20" in _attached(app)
        await pilot.press("w", "h", "a", "t", "?")
        await pilot.press("enter")
        await _until(pilot, lambda: session.pictures != [])
        assert session.asked == ["[Image #1] what?"]
        assert session.pictures == [["pasted picture"]]
        await _until(pilot, lambda: not app.query_one("#pictures").display)

    _run(test, app)


def test_a_picture_claiming_a_huge_size_is_refused_with_a_note() -> None:
    huge = Clip(image=claimed_png(20000, 20000), mime="image/png")
    app = _picture_app(FakeSession(), paste=_clipboard(huge))

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: _has(app, "too large"))
        assert app.is_running

    _run(test, app)


def test_a_picture_that_fails_to_load_unexpectedly_leaves_the_window_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_data: bytes, _name: str) -> Picture:
        raise RuntimeError("decoder bug")

    monkeypatch.setattr("jarvis.chat.prompt.prepare", broken)
    app = _picture_app(FakeSession(), paste=_clipboard(Clip(image=_png(), mime="image/png")))

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: _has(app, "couldn't be read"))
        assert app.is_running

    _run(test, app)


def test_a_request_with_a_picture_sent_while_another_works_is_queued_with_it() -> None:
    release = threading.Event()

    def answer(text: str, _hooks: Hooks) -> str:
        if text == "pause":
            release.wait(5)
        return "Done."

    session = FakeSession(answer)
    app = _picture_app(session, paste=_clipboard(Clip(image=_png(), mime="image/png")))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: session.asked == ["pause"])
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: "[Image #1]" in _input(app).text)
        await pilot.press("w", "h", "a", "t", "?")
        await pilot.press("enter")
        await _until(pilot, lambda: _has(app, "queued"))
        release.set()
        await _until(pilot, lambda: len(session.asked) == 2)

    _run(test, app)
    assert session.asked == ["pause", "[Image #1] what?"]
    assert session.pictures == [[], ["pasted picture"]]


def test_ctrl_v_pastes_copied_text_where_the_cursor_is() -> None:
    session = FakeSession()
    app = _picture_app(session, paste=_clipboard(Clip(text="the blue one")))

    async def test(pilot: Pilot[None]) -> None:
        _input(app).set_text("play ")
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: _input(app).text == "play the blue one")

    _run(test, app)


def test_ctrl_v_of_a_copied_picture_file_attaches_the_file(tmp_path: Path) -> None:
    shot = tmp_path / "Shot.png"
    shot.write_bytes(_png())
    session = FakeSession()
    app = _picture_app(session, paste=_clipboard(Clip(text=f"file://{shot}")))

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: "[Image #1]" in _input(app).text)
        assert "Shot.png" in _attached(app)

    _run(test, app)


def test_ctrl_v_says_when_nothing_is_copied_or_the_clipboard_fails() -> None:
    reads = iter([Clip(), ClipboardError("Pasting a picture needs wl-paste")])

    def read() -> Clip:
        value = next(reads)
        if isinstance(value, Exception):
            raise value
        return value

    app = _picture_app(FakeSession(), paste=read)

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: _has(app, "Nothing is copied"))
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: _has(app, "needs wl-paste"))
        assert not _input(app).text

    _run(test, app)


def test_a_picture_is_not_attached_while_the_picture_reader_is_off() -> None:
    paste = _clipboard(Clip(image=_png(), mime="image/png"))
    app = _app(session=FakeSession(), services=Services(paste=paste))

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: _has(app, "picture reader is off"))
        assert "[Image" not in _input(app).text

    _run(test, app)


def test_a_dropped_picture_file_is_attached_and_other_pastes_stay_text(tmp_path: Path) -> None:
    shot = tmp_path / "drop me.png"
    shot.write_bytes(_png())
    session = FakeSession()
    app = _picture_app(session)

    async def test(pilot: Pilot[None]) -> None:
        _input(app).post_message(events.Paste(f"'{shot}'"))
        await _until(pilot, lambda: "[Image #1]" in _input(app).text)
        assert "drop me.png" in _attached(app)
        _input(app).post_message(events.Paste(" and the notes"))
        await _until(pilot, lambda: _input(app).text.endswith(" and the notes"))
        assert "[Image #2]" not in _input(app).text

    _run(test, app)


def test_deleting_the_tag_leaves_the_picture_out() -> None:
    session = FakeSession()
    app = _picture_app(session, paste=_clipboard(Clip(image=_png(), mime="image/png")))

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: "[Image #1]" in _input(app).text)
        _input(app).set_text("never mind")
        await pilot.pause(0.02)
        assert not app.query_one("#pictures").display
        await pilot.press("enter")
        await _until(pilot, lambda: session.pictures != [])
        assert session.pictures == [[]]

    _run(test, app)


def test_slash_image_attaches_a_file_or_the_newest_screenshot(tmp_path: Path) -> None:
    named = tmp_path / "Diagram.PNG"
    named.write_bytes(_png(8, 8))
    shots = tmp_path / "Screenshots"
    shots.mkdir()
    (shots / "screenshot-1.png").write_bytes(_png(16, 9))
    session = FakeSession()
    app = _picture_app(session, screenshots=(shots,))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, f"/image {named}")
        await _until(pilot, lambda: "[Image #1]" in _input(app).text)
        assert "Diagram.PNG" in _attached(app)
        await _type(pilot, "/image")
        await _until(pilot, lambda: "[Image #2]" in _input(app).text)
        assert "screenshot-1.png" in _attached(app)
        await _type(pilot, f"/image {tmp_path / 'gone.png'}")
        await _until(pilot, lambda: _has(app, "no file"))

    _run(test, app)


def test_slash_image_without_a_screenshot_says_where_it_looked(tmp_path: Path) -> None:
    app = _picture_app(FakeSession(), screenshots=(tmp_path,))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/image")
        await _until(pilot, lambda: _has(app, "No screenshot"))
        assert _has(app, str(tmp_path))

    _run(test, app)


def _cached(tmp_path: Path, width: int = 400, height: int = 200) -> tuple[PictureCache, Path]:
    cache = PictureCache(tmp_path / "chat-pictures")
    picture = Picture("panda", "image/png", _png(width, height), width, height)
    return cache, cache.keep(picture)


def test_a_picture_jarvis_shows_appears_with_its_caption(tmp_path: Path) -> None:
    cache, path = _cached(tmp_path)
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(shown=cache))
    own = {"session": SESSION, "via": "chat"}

    async def test(pilot: Pilot[None]) -> None:
        tail.entries.append(
            {
                "event": "tool_result",
                "op": "show_image",
                "ok": True,
                "text": "Shown",
                "picture": str(path),
                "caption": "Red panda · zoo.example",
                **own,
            }
        )
        await _until(pilot, lambda: bool(app.query(".picture-caption")))  # mounted after the view
        view = app.query_one(PictureView)
        assert view.path == path
        assert "Red panda · zoo.example" in _plain(
            view.query_one(".picture-caption", Static).content
        )

    _run(test, app)


def test_a_tall_picture_is_kept_to_a_few_rows(tmp_path: Path) -> None:
    _, path = _cached(tmp_path, 200, 2000)

    assert PictureView.cells(path) <= 6
    assert PictureView.cells(_cached(tmp_path, 2000, 200)[1]) == 64


def test_a_picture_from_outside_the_chat_folder_or_another_session_is_not_shown(
    tmp_path: Path,
) -> None:
    cache, path = _cached(tmp_path)
    stray = tmp_path / "elsewhere.png"
    stray.write_bytes(_png())
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(shown=cache))

    async def test(pilot: Pilot[None]) -> None:
        base = {"event": "tool_result", "op": "show_image", "ok": True, "text": "Shown"}
        tail.entries.append({**base, "picture": str(stray), "session": SESSION})
        tail.entries.append({**base, "picture": str(path), "session": "someone-else"})
        tail.entries.append({**base, "picture": str(path), "session": SESSION, "via": "chat"})
        await _until(pilot, lambda: bool(app.query(PictureView)))
        await pilot.pause(0.05)
        assert [view.path for view in app.query(PictureView)] == [path]

    _run(test, app)


def test_under_a_reply_it_says_how_long_it_worked_when_it_was_done_and_how_fast() -> None:
    session = FakeSession(lambda _t, _h: "Paused.")
    app = _app(session=session, clock=Clock())

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: any(isinstance(w, Reply) for w in _transcript(app)))
        reply = next(w for w in _transcript(app) if isinstance(w, Reply))
        await _until(pilot, lambda: bool(reply.query(".reply-note")))
        note = _plain(reply.query_one(".reply-note", Static).content)
        assert "Worked for 1s · done " in note
        assert note.rstrip().endswith("· 50 TPS")

    _run(test, app)


def test_a_spoken_reply_from_the_log_gets_the_same_line() -> None:
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(twelve_hour=False))

    async def test(pilot: Pilot[None]) -> None:
        tail.entries.append(
            {
                "event": "reply",
                "text": "Paused.",
                "seconds": 281.2,
                "ts": "2026-11-21T17:37:00+00:00",
            }
        )
        await _until(pilot, lambda: any(isinstance(w, Reply) for w in _transcript(app)))
        reply = next(w for w in _transcript(app) if isinstance(w, Reply))
        await _until(pilot, lambda: bool(reply.query(".reply-note")))
        note = _plain(reply.query_one(".reply-note", Static).content)
        assert "Worked for 4m 41s · done " in note

    _run(test, app)


def test_the_command_menu_covers_nothing_and_takes_the_toolbars_place() -> None:
    app = _app(session=FakeSession(), services=Services(stats=_stats))

    async def test(pilot: Pilot[None]) -> None:
        def layout() -> tuple[object, ...]:
            return (
                app.query_one("#transcript").region,
                app.query_one("#prompt").region,
                app.query_one("#footer").display,
                app.query_one("#toolbar").display,
            )

        await pilot.pause(0.05)
        before = layout()
        for typed in ("/", "/c", "/co", "/con", "/e", "/"):
            _input(app).set_text(typed)
            await pilot.pause(0.05)
            menu = app.query_one("#menu").region
            transcript = app.query_one("#transcript").region
            prompt = app.query_one("#prompt").region
            assert not transcript.overlaps(menu), typed
            assert transcript.bottom <= prompt.y, typed
            assert prompt.bottom == menu.y, typed
            assert app.query_one("#footer").display, typed
            assert not app.query_one("#toolbar").display, typed
        await pilot.press("escape")
        await pilot.pause(0.05)
        assert layout() == before

    _run(test, app)


def test_the_menu_marks_the_typed_letters_and_lights_the_whole_chosen_row() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        _input(app).set_text("/co")
        await _until(pilot, lambda: app.query_one("#menu").display)
        await pilot.pause(0.05)
        menu = app.query_one("#menu", PointerList)
        rows = [menu.get_option_at_index(i).prompt for i in range(menu.option_count)]
        assert all(isinstance(row, Text) for row in rows)
        chosen, other = rows[0], rows[1]
        assert isinstance(chosen, Text)
        assert isinstance(other, Text)
        assert chosen.plain.lstrip().startswith(f"{CHEVRON} /compact")

        def bold_at(row: Text, place: int) -> bool:
            return any(
                span.start <= place < span.end and "bold" in str(span.style) for span in row.spans
            )

        for row in (chosen, other):
            start = row.plain.index("/co")
            assert all(bold_at(row, start + offset) for offset in range(3)), row.plain
        assert not bold_at(other, other.plain.index("/co") + 3)  # the letters not typed are not
        end = len(chosen.plain.rstrip())  # the chosen row is lit to its end, description too
        assert any(ACCENT in str(span.style) and span.end >= end for span in chosen.spans)

    _run(test, app)


def test_the_menu_keeps_its_columns_and_one_line_a_command_on_a_narrow_window() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await pilot.resize_terminal(60, 30)
        _input(app).set_text("/")
        await _until(pilot, lambda: app.query_one("#menu").display)
        await pilot.pause(0.05)
        menu = app.query_one("#menu", PointerList)

        def about_column(name: str) -> int:
            line = next(
                _plain(menu.get_option_at_index(index).prompt)
                for index in range(menu.option_count)
                if name in _plain(menu.get_option_at_index(index).prompt)
            )
            after = line.index(name) + len(name)
            return after + len(line[after:]) - len(line[after:].lstrip())

        everything = about_column("/exit")
        assert menu.option_count == len(commands.COMMANDS)
        assert menu.virtual_size.height == menu.option_count  # no command wraps
        _input(app).set_text("/ex")
        await pilot.pause(0.05)
        assert about_column("/exit") == everything

    _run(test, app)


def test_the_transcript_stays_at_its_newest_line_when_the_menu_opens() -> None:
    """Regression: the test asserted before the window had laid out and followed the shrink."""
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        transcript = app.query_one("#transcript", VerticalScroll)
        for number in range(60):
            transcript.mount(Static(f"line {number}"))
        # Laid out and following: it overflows, and it is at its newest line.
        await _until(
            pilot, lambda: transcript.max_scroll_y > 0 and transcript.is_vertical_scroll_end
        )
        height = transcript.size.height
        _input(app).set_text("/")
        await _until(pilot, lambda: app.query_one("#menu").display)
        await _until(pilot, lambda: transcript.size.height < height)  # the menu took its rows
        await _until(pilot, lambda: transcript.is_vertical_scroll_end)  # and it followed

    _run(test, app)


def _replies(count: int, start: int = 0) -> list[dict[str, object]]:
    return [
        {"event": "reply", "text": f"Reply number {n}.", "session": "other"}
        for n in range(start, start + count)
    ]


def test_scrolled_up_a_row_counts_what_came_below_and_goes_when_following_again() -> None:
    tail = FakeTail(_replies(40))
    app = _app(tail, session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        transcript = app.query_one("#transcript", VerticalScroll)
        below = app.query_one("#below", Static)
        await _until(
            pilot, lambda: transcript.max_scroll_y > 0 and transcript.is_vertical_scroll_end
        )
        assert not below.display  # following: nothing is below
        transcript.scroll_home(animate=False)
        await pilot.pause(0.1)
        tail.entries.extend(_replies(3, 100))
        await _until(pilot, lambda: below.display)
        await _until(pilot, lambda: "\N{DOWNWARDS ARROW} 3 new" in _plain(below.content))
        assert "end jumps down" in _plain(below.content)
        assert below.region.bottom == app.query_one("#stage").region.bottom  # docked at its foot
        transcript.scroll_end(animate=False)
        await _until(pilot, lambda: not below.display)

    _run(test, app)


def test_the_count_below_leaves_out_what_the_verbosity_hides() -> None:
    tail = FakeTail(_replies(40))
    app = _app(tail, session=FakeSession(), settings=ChatConfig(verbosity="replies"))

    async def test(pilot: Pilot[None]) -> None:
        transcript = app.query_one("#transcript", VerticalScroll)
        below = app.query_one("#below", Static)
        await _until(
            pilot, lambda: transcript.max_scroll_y > 0 and transcript.is_vertical_scroll_end
        )
        transcript.scroll_home(animate=False)
        await pilot.pause(0.1)
        tail.entries.extend(_write_call("create", 10))  # a step and its result: hidden
        tail.entries.extend(_replies(1, 100))
        await _until(pilot, lambda: below.display)
        await pilot.pause(0.2)
        assert "\N{DOWNWARDS ARROW} 1 new" in _plain(below.content)

    _run(test, app)


def test_end_jumps_down_when_scrolled_up_and_the_count_starts_again() -> None:
    tail = FakeTail(_replies(40))
    app = _app(tail, session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        transcript = app.query_one("#transcript", VerticalScroll)
        below = app.query_one("#below", Static)
        await _until(
            pilot, lambda: transcript.max_scroll_y > 0 and transcript.is_vertical_scroll_end
        )
        transcript.scroll_home(animate=False)
        await pilot.pause(0.1)
        tail.entries.extend(_replies(2, 100))
        await _until(pilot, lambda: below.display)
        await pilot.press("end")
        await _until(pilot, lambda: transcript.is_vertical_scroll_end and not below.display)
        transcript.scroll_home(animate=False)
        await pilot.pause(0.1)
        tail.entries.extend(_replies(1, 200))
        await _until(pilot, lambda: "\N{DOWNWARDS ARROW} 1 new" in _plain(below.content))

    _run(test, app)


def test_end_still_moves_the_cursor_inside_a_line() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        area = _input(app)
        area.set_text("hello there")
        area.move_cursor((0, 0))
        await pilot.press("end")
        assert area.cursor_location == (0, 11)

    _run(test, app)


def test_slash_exit_leaves() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/exit")
        await pilot.pause(0.1)
        assert not app.is_running

    _run(test, app)


# What was pasted, and what a question shows (issue #30, A6 and P5)

LONG_PASTE = "Copied from a page: " + "the kettle needs descaling every month or so. " * 6


def test_a_paste_still_in_the_request_goes_with_it() -> None:
    session = FakeSession()
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        _input(app).post_message(events.Paste(LONG_PASTE))
        await _until(pilot, lambda: _input(app).text == LONG_PASTE)
        _input(app).insert_text(" sum it up")
        await pilot.press("enter")
        await _until(pilot, lambda: session.pasted != [])
        assert session.asked == [f"{LONG_PASTE} sum it up"]
        assert session.pasted == [[LONG_PASTE.strip()]]
        await _type(pilot, "pause")
        await _until(pilot, lambda: len(session.pasted) == 2)
        assert session.pasted[1] == []

    _run(test, app)


def test_ctrl_v_text_counts_as_pasted_too() -> None:
    session = FakeSession()
    app = _app(session=session, services=Services(paste=_clipboard(Clip(text=LONG_PASTE))))

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("ctrl+v")
        await _until(pilot, lambda: _input(app).text == LONG_PASTE)
        await pilot.press("enter")
        await _until(pilot, lambda: session.pasted != [])
        assert session.pasted == [[LONG_PASTE.strip()]]

    _run(test, app)


def test_a_cleared_box_forgets_what_was_pasted() -> None:
    session = FakeSession()
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        _input(app).post_message(events.Paste(LONG_PASTE))
        await _until(pilot, lambda: _input(app).text == LONG_PASTE)
        _input(app).set_text("")
        await pilot.pause(0.02)
        typed = "play something calm for the evening, " * 8
        assert len(typed) > 200
        await _type(pilot, typed)
        await _until(pilot, lambda: session.pasted != [])
        assert session.pasted == [[]]

    _run(test, app)


# The review of #30: a recalled paste, several short pastes, and a name in a question


@dataclass
class ScriptedModel:
    """A model that answers from a list, for a real agent behind the window."""

    replies: list[dict[str, Any]]

    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], **_kw: object
    ) -> dict[str, Any]:
        del messages, tools
        return self.replies.pop(0)

    @staticmethod
    def is_loaded() -> bool:
        return True


def test_a_long_paste_brought_back_with_up_still_counts_as_pasted(tmp_path: Path) -> None:
    kept = tmp_path / "chat-history"
    session = FakeSession()
    app = _app(session=session, services=Services(history=InputHistory(kept, 100)))

    async def test(pilot: Pilot[None]) -> None:
        _input(app).post_message(events.Paste(LONG_PASTE))
        await _until(pilot, lambda: _input(app).text == LONG_PASTE)
        await pilot.press("enter")
        await _until(pilot, lambda: len(session.pasted) == 1)
        await _type(pilot, "pause")
        await _until(pilot, lambda: len(session.pasted) == 2)
        _input(app).insert_text("draft")
        await pilot.press("up", "up")
        assert _input(app).text == LONG_PASTE.strip()
        await pilot.press("down", "down")
        assert _input(app).text == "draft"
        _input(app).set_text("")
        await pilot.pause(0.02)
        await pilot.press("up", "up", "enter")
        await _until(pilot, lambda: len(session.pasted) == 3)
        assert session.pasted[2] == [LONG_PASTE.strip()]

    _run(test, app)
    later = FakeSession()
    again = _app(session=later, services=Services(history=InputHistory(kept, 100)))

    async def next_session(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _input(again).has_focus)
        await pilot.press("up")  # the newest: the paste, sent again above
        await _until(pilot, lambda: _input(again).text == LONG_PASTE.strip())
        await pilot.press("enter")
        await _until(pilot, lambda: later.pasted != [])
        assert later.asked == [LONG_PASTE.strip()]
        assert later.pasted == [[LONG_PASTE.strip()]]

    _run(next_session, again)


def test_a_draft_keeps_its_paste_when_up_and_down_pass_over_it() -> None:
    session = FakeSession()
    app = _app(session=session, services=Services(history=InputHistory(None, 100)))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: len(session.pasted) == 1)
        _input(app).post_message(events.Paste(LONG_PASTE))
        await _until(pilot, lambda: _input(app).text == LONG_PASTE)
        await pilot.press("up")
        assert _input(app).text == "pause"
        await pilot.press("down")
        assert _input(app).text == LONG_PASTE
        await pilot.press("enter")
        await _until(pilot, lambda: len(session.pasted) == 2)
        assert session.pasted[1] == [LONG_PASTE.strip()]

    _run(test, app)


def test_the_same_paste_twice_is_passed_on_twice() -> None:
    session = FakeSession()
    app = _app(session=session)
    piece = LONG_PASTE[:150]

    async def test(pilot: Pilot[None]) -> None:
        _input(app).post_message(events.Paste(piece))
        await _until(pilot, lambda: _input(app).text == piece)
        _input(app).post_message(events.Paste(piece))
        await _until(pilot, lambda: _input(app).text == piece * 2)
        await pilot.press("enter")
        await _until(pilot, lambda: session.pasted != [])
        assert session.pasted == [[piece.strip(), piece.strip()]]

    _run(test, app)


# The archive: /resume, /rename and /forget


def test_resume_lists_earlier_conversations_and_continues_one(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "archive", keep=10)
    earlier = Conversation(budget=1000)
    archive.record({"event": "request", "text": "my cat is called Miso"})
    earlier.add(Turn("my cat is called Miso", "A fine name.", "", "", 1.0))
    archive.save(earlier)
    archive.start()
    session = FakeSession()
    app = _app(session=session, services=Services(archive=archive))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/resume")
        await _until(pilot, lambda: _has(app, "Earlier conversations"))
        assert _has(app, "my cat is called Miso")
        await _type(pilot, "/resume 1")
        await _until(pilot, lambda: _has(app, "Continuing my cat is called Miso"))
        assert _has(app, "A fine name.")
        await _type(pilot, "/rename Pets")
        await _until(pilot, lambda: _has(app, "Named this conversation Pets"))

    _run(test, app)
    assert [t.request for t in session.memory.turns] == ["my cat is called Miso"]
    assert [a.name for a in archive.listed()] == ["Pets"]


def test_forget_all_deletes_the_archive(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "archive", keep=10)
    memory = Conversation(budget=1000)
    archive.record({"event": "request", "text": "hello"})
    memory.add(Turn("hello", "Hi.", "", "", 1.0))
    archive.save(memory)
    archive.start()
    app = _app(session=FakeSession(), services=Services(archive=archive))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget")
        await _until(pilot, lambda: _has(app, "/forget all deletes"))
        assert archive.listed()
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "Deleted 1 archived conversation"))

    _run(test, app)
    assert archive.listed() == []


def test_forget_all_deletes_the_kept_t3_code_sessions_too(tmp_path: Path) -> None:
    kept = acp_sessions_dir()
    kept.mkdir(parents=True)
    (kept / "jarvis-0123456789ab.json").write_text("{}", encoding="utf-8")
    (kept / "jarvis-0123456789ab.chat.memory.json").write_text("{}", encoding="utf-8")
    archive = ChatArchive(tmp_path / "archive", keep=10)
    archive.start()
    app = _app(session=FakeSession(), services=Services(archive=archive))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "Deleted 1 archived conversation"))

    _run(test, app)
    assert [p.name for p in kept.iterdir()] == [FORGOTTEN]  # no session, only when it forgot


def test_forget_all_with_the_archive_off_still_deletes_the_kept_t3_code_sessions() -> None:
    kept = acp_sessions_dir()
    kept.mkdir(parents=True)
    (kept / "jarvis-0123456789ab.json").write_text("{}", encoding="utf-8")
    (kept / "jarvis-0123456789ab.chat.memory.json").write_text("{}", encoding="utf-8")
    session = FakeSession()
    session.memory.add(Turn("forget me", "Gone.", "", "", 1.0))
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "Deleted 1 kept T3 Code session"))
        assert _has(app, "The archive is off")

    _run(test, app)
    assert [p.name for p in kept.iterdir()] == [FORGOTTEN]  # no session, only when it forgot
    assert session.memory.turns == []


def test_forget_all_deletes_the_session_transcripts() -> None:
    folder = transcripts_dir()
    folder.mkdir(parents=True)
    (folder / "20261130-090000-aaaaaa.jsonl").write_text("{}\n", encoding="utf-8")
    session = FakeSession()
    session.memory.add(Turn("forget me", "Gone.", "", "", 1.0))
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "Deleted 1 session transcript"))

    _run(test, app)
    assert list(folder.glob("*.jsonl")) == []


def test_forget_all_deletes_the_voice_library() -> None:
    day = voice_library_dir() / "2026-12-01"
    day.mkdir(parents=True)
    for name in ("request-1.wav", "request-1.json", "request-2.wav", "request-2.json"):
        (day / name).write_bytes(b"x")
    session = FakeSession()
    session.memory.add(Turn("forget me", "Gone.", "", "", 1.0))
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "Deleted 2 voice library recordings"))

    _run(test, app)
    assert not voice_library_dir().exists()


def test_forget_all_deletes_the_diagnostic_logs() -> None:
    day = logs_dir() / "2026-12-01"
    day.mkdir(parents=True)
    for name in ("10-00-00-run.jsonl", "10-00-00-chat.jsonl"):
        (day / name).write_text('{"msg": "x"}\n', encoding="utf-8")
    session = FakeSession()
    session.memory.add(Turn("forget me", "Gone.", "", "", 1.0))
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "Deleted 2 log files"))

    _run(test, app)
    assert not logs_dir().exists()


def test_forget_all_deletes_the_conversations_set_aside_earlier() -> None:
    state = state_dir()
    state.mkdir(parents=True)
    gone = [
        state / "conversation.json.bad-20261101T000000Z",
        state / "conversation.json.unreadable-20261101T000000",
        state / "chat-conversation.json.bad-20261101T000000Z",
    ]
    notes = state / "notes.json.bad-20261101T000000Z"  # not a conversation: it stays
    for path in (*gone, notes):
        path.write_text("{", encoding="utf-8")
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "No T3 Code sessions were kept"))

    _run(test, app)
    assert not [path for path in gone if path.exists()]
    assert notes.exists()


def test_forget_all_says_when_a_set_aside_conversation_cannot_be_deleted() -> None:
    stuck = state_dir() / "conversation.json.bad-20261101T000000Z"
    stuck.mkdir(parents=True)  # a folder: it cannot be unlinked
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "set aside earlier could not be deleted"))
        assert _has(app, "No T3 Code sessions were kept")

    _run(test, app)


def test_forget_all_with_the_archive_off_and_nothing_kept_says_so() -> None:
    session = FakeSession()
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "No T3 Code sessions were kept"))

    _run(test, app)


def test_forget_all_with_the_archive_off_that_cannot_delete_forgets_nothing() -> None:
    kept = acp_sessions_dir()
    (kept / "jarvis-0123456789ab.json").mkdir(parents=True)  # a folder: it cannot be unlinked
    session = FakeSession()
    session.memory.add(Turn("keep me", "Kept.", "", "", 1.0))
    app = _app(session=session)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "nothing was forgotten"))

    _run(test, app)
    assert len(session.memory.turns) == 1


def test_forget_all_that_fails_after_deleting_some_says_what_was_deleted(tmp_path: Path) -> None:
    kept = acp_sessions_dir()
    kept.mkdir(parents=True)
    (kept / "jarvis-0123456789ab.json").write_text("{}", encoding="utf-8")
    archive = ChatArchive(tmp_path / "archive", keep=10)
    memory = Conversation(budget=1000)
    archive.record({"event": "request", "text": "hello"})
    memory.add(Turn("hello", "Hi.", "", "", 1.0))
    archive.save(memory)
    archive.start()
    (tmp_path / "archive" / "zzz.json").mkdir(parents=True)  # a folder: it cannot be unlinked
    session = FakeSession()
    session.memory.add(Turn("keep me", "Kept.", "", "", 1.0))
    app = _app(session=session, services=Services(archive=archive))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "deleted so far"))
        assert _has(app, "1 kept T3 Code session and 1 archived conversation")
        assert _has(app, "This conversation was not forgotten")

    _run(test, app)
    assert len(session.memory.turns) == 1


def test_forget_without_all_says_what_it_does_even_with_the_archive_off() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget")
        await _until(pilot, lambda: _has(app, "/forget all deletes"))
        assert _has(app, "archive is off")

    _run(test, app)


def test_forget_all_that_cannot_delete_the_t3_code_sessions_forgets_nothing(tmp_path: Path) -> None:
    kept = acp_sessions_dir()
    (kept / "jarvis-0123456789ab.json").mkdir(parents=True)  # a folder: it cannot be unlinked
    archive = ChatArchive(tmp_path / "archive", keep=10)
    memory = Conversation(budget=1000)
    archive.record({"event": "request", "text": "hello"})
    memory.add(Turn("hello", "Hi.", "", "", 1.0))
    archive.save(memory)
    archive.start()
    app = _app(session=FakeSession(), services=Services(archive=archive))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "nothing was forgotten"))

    _run(test, app)
    assert archive.listed()  # the chat's archive is left whole


def test_forget_all_also_forgets_this_conversation_so_none_of_it_is_archived_again(
    tmp_path: Path,
) -> None:
    archive = ChatArchive(tmp_path / "archive", keep=10)
    tail = FakeTail()
    session = FakeSession()

    def answer(text: str, _hooks: Hooks) -> str:
        tail.entries.append({"event": "request", "text": text, "session": SESSION})
        session.memory.add(Turn(text, "Noted.", "", "", 1.0))
        return "Noted."

    session.answer = answer
    app = _app(tail, session, services=Services(archive=archive))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "my locker code is 4711")
        await _until(pilot, lambda: bool(archive.listed()))
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "Deleted 1 archived conversation"))
        assert not _has(app, "my locker code is 4711")
        await _type(pilot, "/clear")
        await _until(pilot, lambda: _has(app, "Started a new conversation"))

    _run(test, app)
    assert session.memory.turns == []
    assert archive.listed() == []


def test_forget_all_waits_for_a_request_to_finish(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "archive", keep=10)
    memory = Conversation(budget=1000)
    archive.record({"event": "request", "text": "hello"})
    memory.add(Turn("hello", "Hi.", "", "", 1.0))
    archive.save(memory)
    archive.start()
    release = threading.Event()

    def answer(_text: str, _hooks: Hooks) -> str:
        release.wait(5)
        return "Done."

    session = FakeSession(answer)
    app = _app(session=session, services=Services(archive=archive))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "work on it")
        await _until(pilot, lambda: bool(session.asked))
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "Wait for the request to finish"))
        release.set()

    _run(test, app)
    assert [a.name for a in archive.listed()] == ["hello"]


class _WatchedArchive(ChatArchive):
    """An archive that notes whether each save came while the agent still worked."""

    def __init__(self, folder: Path, working: threading.Event) -> None:
        super().__init__(folder, keep=10)
        self.working = working
        self.saved_while_working: list[bool] = []

    @override
    def save(self, memory: Conversation) -> None:
        self.saved_while_working.append(self.working.is_set())
        super().save(memory)


def test_a_rename_during_a_request_is_saved_once_it_settles(tmp_path: Path) -> None:
    working, release = threading.Event(), threading.Event()
    archive = _WatchedArchive(tmp_path / "archive", working)
    session = FakeSession()

    def answer(text: str, _hooks: Hooks) -> str:
        working.set()
        release.wait(5)
        session.memory.add(Turn(text, "Done.", "", "", 1.0))
        working.clear()
        return "Done."

    session.answer = answer
    app = _app(session=session, services=Services(archive=archive))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "plan the trip")
        await _until(pilot, working.is_set)
        await _type(pilot, "/rename Trip")
        await _until(pilot, lambda: _has(app, "Named this conversation Trip"))
        release.set()
        await _until(pilot, lambda: bool(archive.listed()))

    _run(test, app)
    assert True not in archive.saved_while_working
    (kept,) = archive.listed()
    assert kept.name == "Trip"


def test_closing_during_a_request_archives_it_once_the_agent_has_finished(tmp_path: Path) -> None:
    working = threading.Event()
    archive = _WatchedArchive(tmp_path / "archive", working)
    session = FakeSession()

    def answer(text: str, hooks: Hooks) -> str:
        working.set()
        wait_until(hooks.cancelled, 5.0)
        session.memory.add(Turn(text, "(The owner stopped the request here.)", "", "", 1.0))
        working.clear()
        return ""

    session.answer = answer
    app = _app(session=session, services=Services(archive=archive))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "write the report")
        await _until(pilot, working.is_set)

    _run(test, app)  # the window closes while the request runs
    assert True not in archive.saved_while_working
    (kept,) = archive.listed()
    restored = Conversation(budget=1000)
    assert restored.load(tmp_path / "archive" / f"{kept.id}.memory.json")
    assert [t.request for t in restored.turns] == ["write the report"]


def test_a_finished_request_is_archived_with_the_windows_own_log(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "archive", keep=10)
    tail = FakeTail()
    session = FakeSession()

    def answer(text: str, _hooks: Hooks) -> str:
        own: dict[str, object] = {"session": SESSION, "via": "chat"}
        tail.entries.append({"event": "request", "text": text, **own})
        session.memory.add(Turn(text, "Paused it.", "", "", 1.0))
        return "Paused it."

    session.answer = answer
    app = _app(tail, session, services=Services(archive=archive))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "pause")
        await _until(pilot, lambda: bool(archive.listed()))

    _run(test, app)
    (kept,) = archive.listed()
    assert kept.name == "pause"


def test_forget_all_that_cannot_delete_says_so_and_forgets_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = ChatArchive(tmp_path / "archive", keep=10)
    session = FakeSession()
    session.memory.add(Turn("keep me", "Kept.", "", "", 1.0))
    app = _app(FakeTail(), session, services=Services(archive=archive))

    def refuse() -> int:
        raise PermissionError

    monkeypatch.setattr(archive, "forget", refuse)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/forget all")
        await _until(pilot, lambda: _has(app, "Couldn't delete the archive"))

    _run(test, app)
    assert len(session.memory.turns) == 1


# The todo list


def _todo(*pairs: tuple[str, str]) -> tuple[Todo, ...]:
    return tuple(Todo(content, Status(status)) for content, status in pairs)


def _run_at(
    test: Callable[[Pilot[None]], Awaitable[object]], app: ChatApp, size: tuple[int, int]
) -> None:
    async def body() -> None:
        async with app.run_test(size=size) as pilot:
            await test(pilot)

    asyncio.run(body())


def _todos_text(app: ChatApp) -> str:
    return _plain(app.query_one("#todos", Static).content)


THREE = _todo(
    ("Read the file", "completed"), ("Write the fix", "in_progress"), ("Run tests", "pending")
)


def test_the_todo_panel_is_hidden_until_there_is_a_list_and_shows_each_state() -> None:
    todos = TodoList()
    app = _app(session=FakeSession(), services=Services(todos=todos))

    async def test(pilot: Pilot[None]) -> None:
        assert not app.query_one("#todos").display
        todos.replace(THREE)
        await _until(pilot, lambda: app.query_one("#todos").display)
        text = _todos_text(app)
        assert "Tasks" in text
        assert "2 of 3" not in text
        assert "1 of 3 done" in text
        assert "\N{CHECK MARK} Read the file" in text
        assert "\N{BLACK RIGHT-POINTING TRIANGLE} Write the fix" in text
        assert "\N{BALLOT BOX} Run tests" in text
        todos.replace(())
        await _until(pilot, lambda: not app.query_one("#todos").display)

    _run(test, app)


def test_a_finished_task_is_dim_and_struck_the_one_in_progress_is_lit() -> None:
    panel = todo_panel(THREE, 80, 8)

    styles = {panel.plain[span.start : span.end]: str(span.style) for span in panel.spans}
    assert "strike" in styles["Read the file"]
    assert "bright_black" in styles["Read the file"]
    assert ACCENT in styles["Write the fix"]
    assert "strike" not in styles.get("Run tests", "")


def test_a_long_list_is_cut_to_the_window_and_counts_the_rest() -> None:
    items = _todo(*[(f"Task {n}", "completed" if n < 3 else "pending") for n in range(15)])

    text = todo_panel(items, 80, 5).plain

    assert text.count("\N{BALLOT BOX}") + text.count("\N{CHECK MARK}") == 5
    assert "Task 2" in text  # the last one done is shown, with what comes next
    assert "Task 3" in text
    assert "and 10 more" in text


def test_the_panel_folds_to_one_line_when_every_task_is_done() -> None:
    todos = TodoList()
    app = _app(session=FakeSession(), services=Services(todos=todos))

    async def test(pilot: Pilot[None]) -> None:
        todos.replace(_todo(("One", "completed"), ("Two", "completed")))
        await _until(pilot, lambda: app.query_one("#todos").display)
        text = _todos_text(app)
        assert "2 of 2 done" in text
        assert "\n" not in text.strip()
        assert "Tasks" not in text

    _run(test, app)


def test_a_short_window_shows_the_open_list_as_one_line_naming_the_current_task() -> None:
    todos = TodoList()
    app = _app(session=FakeSession(), services=Services(todos=todos))

    async def test(pilot: Pilot[None]) -> None:
        todos.replace(THREE)
        await _until(pilot, lambda: app.query_one("#todos").display)
        text = _todos_text(app)
        assert "1 of 3 done" in text
        assert "\N{BLACK RIGHT-POINTING TRIANGLE} Write the fix" in text
        assert "ctrl+t" in text
        assert "Run tests" not in text
        assert "\n" not in text.strip()

    _run_at(test, app, (80, 24))


def test_ctrl_t_folds_an_open_list_and_opens_a_folded_one() -> None:
    todos = TodoList()
    app = _app(session=FakeSession(), services=Services(todos=todos))

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("ctrl+t")  # nothing to fold yet: nothing happens
        assert not app.query_one("#todos").display
        todos.replace(THREE)
        await _until(pilot, lambda: "Run tests" in _todos_text(app))
        await pilot.press("ctrl+t")
        assert "Run tests" not in _todos_text(app)
        assert app.query_one("#todos").display
        await pilot.press("ctrl+t")
        assert "Run tests" in _todos_text(app)

    _run(test, app)


def test_ctrl_t_opens_the_list_in_a_short_window_and_the_choice_outlives_an_update() -> None:
    todos = TodoList()
    app = _app(session=FakeSession(), services=Services(todos=todos))

    async def test(pilot: Pilot[None]) -> None:
        todos.replace(THREE)
        await _until(pilot, lambda: app.query_one("#todos").display)
        assert "Run tests" not in _todos_text(app)
        await pilot.press("ctrl+t")
        assert "Run tests" in _todos_text(app)
        todos.replace(
            _todo(
                ("Read the file", "completed"),
                ("Write the fix", "completed"),
                ("Run tests", "in_progress"),
            )
        )
        await _until(
            pilot, lambda: "Run tests" in _todos_text(app) and "3 of" not in _todos_text(app)
        )
        assert "Tasks" in _todos_text(app)

    _run_at(test, app, (80, 24))


@dataclass
class _SessionWithTodos(FakeSession):
    """A session whose new conversation empties the list, as the agent's registry reset does."""

    todos: TodoList = field(default_factory=TodoList)

    @override
    def forget(self) -> None:
        super().forget()
        self.todos.clear()


def test_the_list_stays_through_compact_and_clear_empties_it() -> None:
    todos = TodoList()
    session = _SessionWithTodos(todos=todos)
    app = _app(session=session, services=Services(todos=todos))

    async def test(pilot: Pilot[None]) -> None:
        todos.replace(THREE)
        await _until(pilot, lambda: app.query_one("#todos").display)
        await _type(pilot, "/compact")
        await _until(pilot, lambda: session.compacted == [True])
        await pilot.pause(0.1)
        assert app.query_one("#todos").display
        assert todos.items == THREE
        await pilot.press("ctrl+t")  # the owner's fold goes with the conversation
        await _type(pilot, "/clear")
        await _until(pilot, lambda: not app.query_one("#todos").display)
        assert session.forgotten == 1

    _run(test, app)


def test_the_panel_gives_way_to_the_settings_and_comes_back() -> None:
    todos = TodoList()
    app = _app(session=FakeSession(), services=Services(todos=todos))

    async def test(pilot: Pilot[None]) -> None:
        todos.replace(THREE)
        await _until(pilot, lambda: app.query_one("#todos").display)
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        assert not app.query_one("#todos").display
        await pilot.press("escape")
        await _until(pilot, lambda: app.query_one("#prompt").display)
        assert app.query_one("#todos").display

    _run(test, app)


def test_ctrl_t_is_a_listed_shortcut() -> None:
    assert ("ctrl+t", "fold or open the todo list") in chat_app.SHORTCUTS


# A question of the model's


OPTS = (Choice("Alpha", "the first"), Choice("Bravo", "the second"), Choice("Charlie", "the third"))


@dataclass
class Scene:
    """A request whose model asks the owner a question, and what the window did about it."""

    questions: Questions
    session: FakeSession
    clock: Clock
    app: ChatApp
    asked: list[Question] = field(default_factory=list[Question])
    notices: list[Notice] = field(default_factory=list[Notice])
    results: list[str] = field(default_factory=list[str])
    finish: threading.Event = field(default_factory=threading.Event)


def _scene(
    *,
    wait: bool = False,
    multi: bool = False,
    options: tuple[Choice, ...] = OPTS,
    recommended: int = 1,
    timeout_s: float = 300.0,
    todos: TodoList | None = None,
    settings: ChatConfig | None = None,
    header: str = "Pick",
    outside: tuple[str, ...] = (),
    take: bool = True,
) -> Scene:
    clock = Clock()
    questions = Questions(timeout_s, clock)
    scene: Scene | None = None

    def answer(text: str, hooks: Hooks) -> str:
        assert scene is not None
        if text.startswith("sort"):
            question = questions.ask(
                header=header,
                text="Which one?",
                options=options,
                multi=multi,
                recommended=recommended,
                wait=wait,
                outside=frozenset(outside),
            )
            scene.asked.append(question)
            if wait:
                questions.wait(question, hooks.cancelled)
                scene.results.append(result_text(question))
                return "Went on."
            scene.finish.wait(5)  # the request carries on until the test lets it end
            if take:  # else the request ends with the notice still waiting (`_finish`)
                scene.notices.extend(hooks.notices())
            return "Carried on."
        return "Answered."

    session = FakeSession(answer)
    app = _app(
        session=session,
        services=Services(questions=questions, todos=todos),
        clock=clock,
        settings=settings,
    )
    scene = Scene(questions, session, clock, app)
    return scene


def _ask_rows(app: ChatApp) -> list[str]:
    listing = app.query_one("#ask-choices", OptionList)
    return [_plain(listing.get_option_at_index(i).prompt) for i in range(listing.option_count)]


def _ask_title(app: ChatApp) -> str:
    """Return the picker's title as drawn, in plain words."""
    title = app.query_one(
        "#ask"
    )._border_title  # the stored title; the public getter turns it back into markup
    assert title is not None
    return title.plain


async def _open_question(pilot: Pilot[None], scene: Scene) -> None:
    await _type(pilot, "sort it out")
    await _until(pilot, lambda: scene.app.query_one("#ask").display)
    scene.clock.now += (
        1  # past the moment a key pressed as it appeared would be meant for the input
    )


def test_the_picker_lists_the_recommended_option_first_and_adds_other() -> None:
    scene = _scene()

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        app = scene.app
        assert "Which one?" in _plain(app.query_one("#ask-text", Static).content)
        assert _ask_title(app) == "Jarvis asks: Pick"
        rows = _ask_rows(app)
        assert [row.strip().lstrip(CHEVRON).strip().split("  ")[0] for row in rows] == [
            "1. Bravo (Recommended)",
            "2. Alpha",
            "3. Charlie",
            "4. Other (type an answer)",
        ]
        assert "the second" in rows[0]
        assert not app.query_one("#prompt").display
        scene.finish.set()

    _run(test, scene.app)


def test_a_number_picks_that_row_and_the_running_request_takes_the_pick_as_a_note() -> None:
    scene = _scene()

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        await pilot.press("2")  # the second row is Alpha
        await _until(pilot, lambda: not scene.app.query_one("#ask").display)
        assert scene.app.query_one("#prompt").display
        assert _has(scene.app, "You answered Pick: Alpha")
        scene.finish.set()
        await _until(pilot, lambda: bool(scene.notices))

    _run(test, scene.app)
    (notice,) = scene.notices
    assert notice.text == 'Your question "Pick" was answered. The owner picked "Alpha".'
    assert scene.session.asked == ["sort it out"]  # one request: the answer joined it


def test_down_and_enter_pick_and_enter_at_first_takes_the_recommended_option() -> None:
    for keys, label in ((("enter",), "Bravo"), (("down", "down", "enter"), "Charlie")):
        scene = _scene()

        async def test(
            pilot: Pilot[None], keys: tuple[str, ...] = keys, scene: Scene = scene
        ) -> None:
            await _open_question(pilot, scene)
            assert _pointed(scene.app, "#ask-choices").startswith("1. Bravo")
            await pilot.press(*keys)
            await _until(pilot, lambda: scene.questions.current is None)
            scene.finish.set()
            await _until(pilot, lambda: bool(scene.notices))

        _run(test, scene.app)
        assert f'The owner picked "{label}".' in scene.notices[0].text


def test_a_key_pressed_as_the_picker_appears_is_not_a_pick() -> None:
    scene = _scene()

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: scene.app.query_one("#ask").display)
        await pilot.press("1")  # no time has passed: it was meant for the input
        await pilot.pause(0.05)
        assert scene.questions.current is not None
        scene.clock.now += 1
        await pilot.press("1")
        await _until(pilot, lambda: scene.questions.current is None)
        scene.finish.set()

    _run(test, scene.app)


def test_an_answer_typed_under_other_is_sent_and_esc_goes_back_to_the_list() -> None:
    scene = _scene()

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        await pilot.press("4")  # Other
        await _until(pilot, lambda: scene.app.query_one("#ask-other").display)
        assert not scene.app.query_one("#ask-choices").display
        await pilot.press("escape")  # back to the list, the question stays open
        await _until(pilot, lambda: scene.app.query_one("#ask-choices").display)
        assert scene.questions.current is not None
        await pilot.press("4")
        await _until(pilot, lambda: scene.app.query_one("#ask-other").display)
        await pilot.press(*"Delta <b>", "enter")
        await _until(pilot, lambda: scene.questions.current is None)
        scene.finish.set()
        await _until(pilot, lambda: bool(scene.notices))

    _run(test, scene.app)
    assert scene.notices[0].text == (
        'Your question "Pick" was answered. '
        'The owner answered in their own words: "Delta &lt;b&gt;".'
    )


def test_several_options_are_marked_then_sent_with_done() -> None:
    scene = _scene(multi=True)

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        rows = _ask_rows(scene.app)
        assert "1. [ ] Bravo (Recommended)" in rows[0]
        assert rows[-1].strip().endswith("Done")
        await pilot.press("1")  # Bravo
        await pilot.press("down", "space")  # Alpha, marked with the space bar
        assert "[x] Bravo" in _ask_rows(scene.app)[0]
        assert "[x] Alpha" in _ask_rows(scene.app)[1]
        assert scene.questions.current is not None  # nothing is sent yet
        await pilot.press("1")  # marks come off again
        assert "[ ] Bravo" in _ask_rows(scene.app)[0]
        await pilot.press("1", "down", "down", "down", "enter")  # from Alpha down to Done
        await _until(pilot, lambda: scene.questions.current is None)
        scene.finish.set()
        await _until(pilot, lambda: bool(scene.notices))

    _run(test, scene.app)
    assert 'The owner picked "Alpha" and "Bravo".' in scene.notices[0].text


def test_done_with_nothing_marked_sends_nothing() -> None:
    scene = _scene(multi=True)

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        await pilot.press("down", "down", "down", "down", "enter")
        await pilot.pause(0.05)
        assert scene.questions.current is not None
        scene.finish.set()

    _run(test, scene.app)


def test_what_the_model_wrote_is_shown_as_it_is_written() -> None:
    options = (Choice("[red]Alpha[/red]", "[bold]first[/bold]"), Choice("Bravo", "x"))
    scene = _scene(options=options, recommended=0, header="[b]Pick")

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        rows = _ask_rows(scene.app)
        assert "[red]Alpha[/red] (Recommended)" in rows[0]
        assert "[bold]first[/bold]" in rows[0]
        assert _ask_title(scene.app) == "Jarvis asks: [b]Pick"
        await pilot.press("1")
        await _until(pilot, lambda: _has(scene.app, "You answered [b]Pick: [red]Alpha[/red]"))
        scene.finish.set()

    _run(test, scene.app)


def test_esc_closes_the_question_and_the_model_goes_on_with_its_own_pick() -> None:
    scene = _scene()

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        await pilot.press("escape")
        await _until(pilot, lambda: not scene.app.query_one("#ask").display)
        assert _has(scene.app, "Closed Pick without an answer: going on with Bravo.")
        scene.finish.set()
        await _until(pilot, lambda: bool(scene.notices))
        assert not scene.app.query_one("#working").display or "Stopping" not in _plain(
            scene.app.query_one("#working", Static).content
        )

    _run(test, scene.app)
    assert scene.notices[0].kind == "closed"
    assert "the recommended option (Bravo)" in scene.notices[0].text


def test_an_answer_after_the_request_ended_starts_one_with_the_pick_as_a_note() -> None:
    scene = _scene()
    scene.finish.set()  # the request ends as soon as it has asked

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: _has(scene.app, "Carried on."))
        assert scene.app.query_one("#ask").display  # the question outlives the request
        scene.clock.now += 1
        await pilot.press("3")
        await _until(pilot, lambda: len(scene.session.asked) == 2)
        await _until(pilot, lambda: _has(scene.app, "Answered."))

    _run(test, scene.app)
    assert (
        scene.session.asked[1] == 'Your question "Pick" was answered. The owner picked "Charlie".'
    )
    assert scene.session.noted == ["", "answer"]


def test_an_answer_to_a_question_written_after_outside_text_starts_a_request_marked() -> None:
    scene = _scene(outside=("web",))
    scene.finish.set()  # the request ends as soon as it has asked

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: _has(scene.app, "Carried on."))
        scene.clock.now += 1
        await pilot.press("3")
        await _until(pilot, lambda: len(scene.session.asked) == 2)
        await _until(pilot, lambda: _has(scene.app, "Answered."))

    _run(test, scene.app)
    assert scene.session.noted == ["", "answer"]
    assert scene.session.steered == [(), ("web",)]


def test_an_answer_to_a_question_written_without_outside_text_starts_a_clean_request() -> None:
    scene = _scene()
    scene.finish.set()

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: _has(scene.app, "Carried on."))
        scene.clock.now += 1
        await pilot.press("3")
        await _until(pilot, lambda: len(scene.session.asked) == 2)
        await _until(pilot, lambda: _has(scene.app, "Answered."))

    _run(test, scene.app)
    assert scene.session.steered == [(), ()]


def test_an_answer_the_request_ended_before_taking_still_starts_one_that_holds_the_mark() -> None:
    scene = _scene(outside=("web",), take=False)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: scene.asked != [])
        scene.clock.now += 1
        await pilot.press("3")  # the request still runs: the notice waits for it to take it
        await _until(pilot, lambda: scene.questions.current is None)
        scene.finish.set()
        await _until(pilot, lambda: len(scene.session.asked) == 2)
        await _until(pilot, lambda: _has(scene.app, "Answered."))

    _run(test, scene.app)
    assert scene.session.noted == ["", "answer"]
    assert scene.session.steered == [(), ("web",)]


def test_an_answer_that_joins_the_running_request_carries_the_questions_mark() -> None:
    scene = _scene(outside=("web",))

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        scene.clock.now += 1
        await pilot.press("3")
        await _until(pilot, lambda: scene.questions.current is None)
        scene.finish.set()
        await _until(pilot, lambda: bool(scene.notices))

    _run(test, scene.app)
    assert scene.notices[0].outside == frozenset({"web"})


def test_without_an_answer_the_question_closes_at_the_timeout_and_the_request_is_told() -> None:
    scene = _scene(timeout_s=300.0)

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        await _until(
            pilot,
            lambda: (
                "answer within 4:59" in _plain(scene.app.query_one("#ask-hint", Static).content)
            ),
        )
        scene.clock.now += 60
        await _until(
            pilot,
            lambda: (
                "answer within 3:59" in _plain(scene.app.query_one("#ask-hint", Static).content)
            ),
        )
        scene.clock.now += 300
        await _until(pilot, lambda: not scene.app.query_one("#ask").display)
        assert _has(scene.app, "No answer to Pick: going on with Bravo.")
        assert scene.app.query_one("#prompt").display
        scene.finish.set()
        await _until(pilot, lambda: bool(scene.notices))

    _run(test, scene.app)
    (notice,) = scene.notices
    assert notice.kind == "timed_out"
    assert notice.origin is Origin.TOOL_STATUS
    assert "No answer came after 5 minutes." in notice.text


def test_a_waiting_question_pauses_the_request_until_the_pick() -> None:
    scene = _scene(wait=True)

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        line = _plain(scene.app.query_one("#working", Static).content)
        assert "Waiting for your answer" in line
        await pilot.press("1")
        await _until(pilot, lambda: bool(scene.results))
        await _until(pilot, lambda: _has(scene.app, "Went on."))

    _run(test, scene.app)
    assert scene.results == ['The owner picked "Bravo".']


def test_a_waiting_question_goes_on_after_the_timeout() -> None:
    scene = _scene(wait=True, timeout_s=300.0)

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        scene.clock.now += 301
        await _until(pilot, lambda: bool(scene.results))
        await _until(pilot, lambda: _has(scene.app, "Went on."))

    _run(test, scene.app)
    assert scene.results[0].startswith("No answer came after 5 minutes.")


def test_with_no_timeout_a_question_waits_for_the_owner() -> None:
    scene = _scene(timeout_s=0.0)

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        scene.clock.now += 10**6
        await pilot.pause(0.7)  # the window's clock ticks a few times
        assert scene.app.query_one("#ask").display
        assert "answer within" not in _plain(scene.app.query_one("#ask-hint", Static).content)
        scene.finish.set()

    _run(test, scene.app)


def test_stopping_the_request_withdraws_a_waiting_question() -> None:
    scene = _scene(wait=True)

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        scene.app.action_escape()  # the first Esc closes the picker, as the owner asked
        await _until(pilot, lambda: scene.questions.current is None)
        await _until(pilot, lambda: bool(scene.results))

    _run(test, scene.app)
    assert scene.results[0].startswith("The owner closed the question without answering.")


def test_a_new_conversation_takes_the_picker_down_without_telling_the_model() -> None:
    scene = _scene()
    scene.finish.set()

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: _has(scene.app, "Carried on."))
        assert scene.app.query_one("#ask").display
        scene.questions.reset()  # what the agent's `forget` does through the registry
        assert not scene.app.query_one("#ask").display
        assert scene.app.query_one("#prompt").display
        await pilot.pause(0.1)
        assert not _has(scene.app, "You answered")
        assert not _has(scene.app, "No answer")

    _run(test, scene.app)
    assert scene.notices == []
    assert scene.session.asked == ["sort it out"]


# A question of the model's, and a question about an action


# The question timeout in /config


def test_the_timeout_is_a_setting_the_next_question_takes() -> None:
    clock = Clock()
    questions = Questions(300.0, clock)
    saved: list[ChatConfig] = []
    app = _app(
        session=FakeSession(),
        services=Services(questions=questions, save_settings=saved.append),
        clock=clock,
    )
    row = [setting.key for setting in SETTINGS].index("ask_timeout_s")
    setting = SETTINGS[row]

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "/config")
        await _until(pilot, lambda: app.query_one("#settings").display)
        await pilot.press(*["down"] * row)
        text = _settings_text(app)
        assert "Question timeout" in text
        assert "5 min" in text
        await pilot.press("right")  # 300 s to 900 s
        await _until(pilot, lambda: bool(saved))

    _run(test, app)
    assert setting.live
    assert saved[0].ask_timeout_s == pytest.approx(900.0)
    assert questions.timeout_s == pytest.approx(900.0)


@pytest.mark.parametrize("header", ["[/", "[$accent]x", "[b]Pick"])
def test_a_header_that_looks_like_markup_neither_breaks_nor_locks_the_window(header: str) -> None:
    scene = _scene(header=header)

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        assert _ask_title(scene.app) == f"Jarvis asks: {header}"
        assert not scene.app.query_one("#prompt").display
        await pilot.press("1")
        await _until(pilot, lambda: scene.questions.current is None)
        assert scene.app.query_one("#prompt").display
        assert not scene.app.query_one("#ask").display
        scene.finish.set()

    _run(test, scene.app)


def test_an_earlier_conversation_shows_a_note_as_a_note_and_never_as_the_owners_request() -> None:
    note = f'{NOTED} Your question "Pick" was answered. The owner picked "Alpha".'
    memory = Conversation(budget=1000)
    memory.add(Turn(f"sort it out\n{note}", "Went with Alpha.", "", "", 1.0))
    memory.add(Turn(f"{NOTED} No answer came after 5 minutes.", "Went on.", "", "", 2.0))
    memory.add(Turn(f"find it\n{STEERED} the blue one", "Found.", "", "", 3.0))
    app = _app(session=FakeSession(memory=memory))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: _has(app, "Went on."))
        asked = [w.text for w in _transcript(app) if isinstance(w, Request)]
        assert asked == ["sort it out", "find it", "the blue one"]
        assert not any(NOTED in line or "(Jarvis's note" in line for line in _shown(app))
        assert _has(app, 'Your question "Pick" was answered. The owner picked "Alpha".')
        assert _has(app, "No answer came after 5 minutes.")
        assert [who for who, _words in app._exchanges if who == "you"] == [
            "you"
        ] * 3  # what /export would write

    _run(test, app)


def test_ctrl_c_stops_a_request_waiting_on_a_question_that_never_times_out() -> None:
    scene = _scene(wait=True, timeout_s=0.0)

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        await pilot.press("ctrl+c")
        await _until(pilot, lambda: scene.questions.current is None)
        await _until(pilot, lambda: bool(scene.results))
        await _until(pilot, lambda: not scene.app.query_one("#ask").display)
        assert scene.app.query_one("#prompt").display

    _run(test, scene.app)
    assert scene.results == ["The question was withdrawn before the owner answered."]


def test_ctrl_c_with_a_question_that_does_not_wait_only_clears_the_input() -> None:
    scene = _scene()

    async def test(pilot: Pilot[None]) -> None:
        await _open_question(pilot, scene)
        await pilot.press("ctrl+c")
        await pilot.pause(0.1)
        assert scene.questions.current is not None  # the request goes on
        scene.finish.set()

    _run(test, scene.app)


def test_an_answer_that_finds_the_window_taken_waits_its_turn_and_is_not_dropped() -> None:
    scene = _scene()
    scene.finish.set()
    real_start = scene.app._start  # the window's own gate, made to lose a race
    lost = [False]

    def start(label: str, *, warn: bool = True) -> bool:
        if not lost[0] and scene.session.asked == ["sort it out"]:
            lost[0] = True  # another request took the window between the choice and the start
            return False
        return real_start(label, warn=warn)

    scene.app._start = start  # as above

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: _has(scene.app, "Carried on."))
        scene.clock.now += 1
        await pilot.press("3")
        await _until(pilot, lambda: lost[0])
        await pilot.pause(0.05)
        assert len(scene.session.asked) == 1  # not started, and not shown as a warning
        assert not _has(scene.app, "still working")
        scene.app._next_queued()  # what the end of the other request does
        await _until(pilot, lambda: len(scene.session.asked) == 2)

    _run(test, scene.app)
    assert (
        scene.session.asked[1] == 'Your question "Pick" was answered. The owner picked "Charlie".'
    )


def test_a_typed_answer_that_starts_a_request_is_the_owners_text() -> None:
    scene = _scene()
    scene.finish.set()

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: _has(scene.app, "Carried on."))
        scene.clock.now += 1
        await pilot.press("4")
        await _until(pilot, lambda: scene.app.query_one("#ask-other").display)
        await pilot.press(*"Delta", "enter")
        await _until(pilot, lambda: len(scene.session.asked) == 2)

    _run(test, scene.app)
    assert scene.session.noted == ["", "answer"]
    assert scene.session.typed == ["", "Delta"]


def test_a_typed_answer_to_a_marked_question_keeps_the_mark_and_stays_the_owners_text() -> None:
    scene = _scene(outside=("web",))
    scene.finish.set()

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: _has(scene.app, "Carried on."))
        scene.clock.now += 1
        await pilot.press("4")
        await _until(pilot, lambda: scene.app.query_one("#ask-other").display)
        await pilot.press(*"Delta", "enter")
        await _until(pilot, lambda: len(scene.session.asked) == 2)

    _run(test, scene.app)
    assert scene.session.noted == ["", "answer"]
    assert scene.session.typed == ["", "Delta"]
    assert scene.session.steered == [(), ("web",)]


@pytest.mark.parametrize("how", ["timed_out", "closed"])
def test_a_marked_question_that_ends_unanswered_starts_a_request_that_holds_the_mark(
    how: str,
) -> None:
    scene = _scene(outside=("web",))
    scene.finish.set()

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: _has(scene.app, "Carried on."))
        if how == "closed":
            scene.clock.now += 1
            await pilot.press("escape")
        else:
            scene.clock.now += 301
        await _until(pilot, lambda: len(scene.session.asked) == 2)

    _run(test, scene.app)
    assert scene.session.noted == ["", how]
    assert scene.session.steered == [(), ("web",)]


def test_a_question_written_after_reading_outside_text_says_so() -> None:
    scene = _scene()
    scene.finish.set()

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sort it out")
        await _until(pilot, lambda: scene.app.query_one("#ask").display)
        assert "outside text" not in _plain(scene.app.query_one("#ask-text", Static).content)
        scene.clock.now += 1
        await pilot.press("1")
        await _until(pilot, lambda: scene.questions.current is None)

    _run(test, scene.app)

    flagged = _scene()
    flagged.finish.set()

    async def test_flagged(pilot: Pilot[None]) -> None:
        question = flagged.questions.ask(
            header="Pick",
            text="Which one?",
            options=OPTS,
            multi=False,
            recommended=1,
            wait=False,
            outside=frozenset({"web"}),
        )
        await _until(pilot, lambda: flagged.app.query_one("#ask").display)
        assert "Written after reading outside text." in _plain(
            flagged.app.query_one("#ask-text", Static).content
        )
        flagged.questions.dismiss(question)

    _run(test_flagged, flagged.app)


def test_the_footer_names_the_model_and_effort_and_the_coding_project() -> None:
    project = Project("jarvis", ci="pass", tests=8407)
    services = Services(
        model_choices=lambda: {"coding": ("Qwen3.8 Flash Next Coder", "code")},
        mode=lambda: "coding",
        project=lambda: project,
    )
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: "jarvis" in _plain(app.query_one("#hints", Static).content))
        hints = _plain(app.query_one("#hints", Static).content)
        assert hints.startswith("Qwen3.8 Flash Next Coder · effort ")
        assert "CI ✓ passing · 8,407 tests" in hints

    _run(test, app)


def test_the_project_line_is_coding_modes_alone() -> None:
    asked: list[str] = []

    def project() -> Project:
        asked.append("project")
        return Project("jarvis")

    services = Services(mode=lambda: "normal", project=project)
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _identity_read(pilot, app)
        assert "normal mode" in _plain(app.query_one("#hints", Static).content)
        assert "jarvis" not in _plain(app.query_one("#hints", Static).content)
        assert asked == []

    _run(test, app)


def test_the_footer_keeps_the_model_and_effort_while_a_request_runs() -> None:
    """Regression: the model and its effort vanished from the footer while a request ran."""
    release = threading.Event()

    def answer(_text: str, _hooks: Hooks) -> str:
        release.wait(5)
        return "Done."

    services = Services(
        model_choices=lambda: {"normal": ("Flash", "everyday")}, mode=lambda: "normal"
    )
    app = _app(session=FakeSession(answer), services=services)

    async def test(pilot: Pilot[None]) -> None:
        hints = app.query_one("#hints", Static)
        await _until(pilot, lambda: "Flash" in _plain(hints.content))
        await _type(pilot, "think about it")
        await _until(pilot, lambda: app.query_one("#working").display)
        assert "Flash \N{MIDDLE DOT} effort none" in _plain(hints.content)
        release.set()
        await _until(pilot, lambda: not app.query_one("#working").display)

    _run(test, app)


def test_the_footer_shows_the_effort_the_current_mode_starts_at() -> None:
    """Regression: the footer showed the chat's own effort in coding mode, whose effort differs."""
    asked: list[tuple[str, str]] = []

    def effort(mode: str, chat: ChatConfig) -> str:
        asked.append((mode, chat.thinking))
        return "high" if mode == "coding" else chat.thinking

    services = Services(mode=lambda: "coding", effort=effort)
    app = _app(session=FakeSession(), settings=ChatConfig(thinking="low"), services=services)

    async def test(pilot: Pilot[None]) -> None:
        hints = app.query_one("#hints", Static)
        await _until(pilot, lambda: "effort high" in _plain(hints.content))
        assert "effort low" not in _plain(hints.content)

    _run(test, app)
    assert asked[0] == ("coding", "low")


def test_a_new_effort_shows_in_the_footer_at_once() -> None:
    services = Services(mode=lambda: "normal", effort=lambda _mode, chat: chat.thinking)
    app = _app(session=FakeSession(), settings=ChatConfig(thinking="low"), services=services)

    async def test(pilot: Pilot[None]) -> None:
        hints = app.query_one("#hints", Static)
        await _until(pilot, lambda: "effort low" in _plain(hints.content))
        await _type(pilot, "/effort medium")
        # Well inside the half minute between the footer's own reads.
        await _until(pilot, lambda: "effort medium" in _plain(hints.content))

    _run(test, app)


def test_a_mode_switch_shows_in_the_footer_at_once_and_drops_the_project() -> None:
    mode = ["coding"]

    def switch(to: str, _say: Callable[[str], None], _only_if: Callable[[], bool]) -> str:
        mode[0] = to
        return f"Now in {to} mode."

    services = Services(
        model_report=list,
        switch_model=switch,
        model_choices=lambda: {"normal": ("Flash", "everyday"), "coding": ("Coder", "code")},
        mode=lambda: mode[0],
        project=lambda: Project("jarvis"),
        effort=lambda m, _chat: "high" if m == "coding" else "none",
    )
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        hints = app.query_one("#hints", Static)
        await _until(pilot, lambda: "jarvis" in _plain(hints.content))
        assert "Coder \N{MIDDLE DOT} effort high" in _plain(hints.content)
        await _type(pilot, "/model normal")
        await _until(pilot, lambda: "Flash" in _plain(hints.content))
        assert "effort none" in _plain(hints.content)
        assert "jarvis" not in _plain(hints.content)

    _run(test, app)


def test_a_footer_read_overtaken_by_a_newer_one_shows_nothing() -> None:
    """A slow read begun before a switch must not put the old mode back once it ends."""
    first = threading.Event()
    calls: list[str] = []

    def mode() -> str:
        calls.append("mode")
        if len(calls) == 1:
            first.wait(5)  # the read begun at start, still running when the mode changes
            return "coding"
        return "normal"

    services = Services(
        mode=mode,
        model_choices=lambda: {"normal": ("Flash", "everyday"), "coding": ("Coder", "code")},
        project=lambda: Project("jarvis"),
    )
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        hints = app.query_one("#hints", Static)
        await _until(pilot, lambda: len(calls) == 1)
        await _type(pilot, "/effort low")  # a new effort reads the footer again at once
        await _until(pilot, lambda: "Flash" in _plain(hints.content))
        first.set()
        await _identity_read(pilot, app)
        assert "Flash" in _plain(hints.content)
        assert "Coder" not in _plain(hints.content)
        assert "jarvis" not in _plain(hints.content)

    _run(test, app)


async def _identity_read(pilot: Pilot[None], app: ChatApp) -> None:
    """Wait until the footer's mode, model, project and service state have been read, and shown."""
    await _until(
        pilot,
        lambda: all(w.is_finished for w in app.workers if w.group in {"identity", "status"}),
    )
    await pilot.pause(0.05)


def test_the_project_line_can_be_turned_off() -> None:
    asked: list[str] = []

    def project() -> Project:
        asked.append("project")
        return Project("jarvis")

    services = Services(mode=lambda: "coding", project=project)
    app = _app(session=FakeSession(), settings=ChatConfig(project_line=False), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _identity_read(pilot, app)
        hints = _plain(app.query_one("#hints", Static).content)
        assert "coding mode" in hints
        assert "jarvis" not in hints
        assert asked == []

    _run(test, app)


def test_the_project_line_is_on_unless_turned_off() -> None:
    assert ChatConfig().project_line
    assert not ChatConfig.model_validate({"project_line": False}).project_line


def test_a_project_that_cannot_be_read_never_blanks_the_model() -> None:
    def project() -> Project:
        raise OSError

    services = Services(
        model_choices=lambda: {"coding": ("Coder", "code")},
        mode=lambda: "coding",
        project=project,
    )
    app = _app(session=FakeSession(), services=services)

    async def test(pilot: Pilot[None]) -> None:
        await _identity_read(pilot, app)
        assert "Coder" in _plain(app.query_one("#hints", Static).content)

    _run(test, app)


def test_a_model_name_that_cannot_be_read_again_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_app, "IDENTITY_S", 0.05)  # the timer reads again soon
    reads: list[int] = []

    def choices() -> dict[str, tuple[str, str]]:
        reads.append(1)
        if len(reads) > 1:
            raise ConfigError("the config is being written")
        return {"normal": ("Flash", "everyday")}

    app = _app(
        session=FakeSession(), services=Services(model_choices=choices, mode=lambda: "normal")
    )

    async def test(pilot: Pilot[None]) -> None:
        hints = app.query_one("#hints", Static)
        await _until(pilot, lambda: "Flash" in _plain(hints.content))
        await _until(pilot, lambda: len(reads) > 1)
        await _identity_read(pilot, app)
        assert "Flash" in _plain(hints.content)

    _run(test, app)


@pytest.mark.usefixtures("git")  # a real repository is read
def test_closing_the_window_does_not_wait_for_the_project_line(
    tmp_path: Path, stub_program: Callable[..., Path]
) -> None:
    gh = stub_program("gh", script=GH_HANGS)
    checkout(tmp_path, "https://github.com/owner/repo.git")
    line = ProjectLine(tmp_path)
    services = Services(mode=lambda: "coding", project=line.read, close_project=line.close)
    app = _app(session=FakeSession(), services=services)
    child = gh.with_name("gh.child")  # the file the stub notes its own child's number in

    def asked() -> bool:
        return child.exists() and bool(child.read_text(encoding="utf-8").strip())

    async def body() -> float:
        async with app.run_test() as pilot:
            await _until(pilot, asked)
            return time.monotonic()

    began = asyncio.run(body())  # it waits for its worker threads before it returns

    assert time.monotonic() - began < 5
    assert gone(int(child.read_text(encoding="utf-8")))


CODER = "Qwen3.8 Flash Next Coder"
SERVICES_WELL = "voice active \N{MIDDLE DOT} model loaded"
SERVICES_DOWN = "voice inactive \N{MIDDLE DOT} model server not running"


def _footer(width: int, status: str, ci: str = "pass") -> tuple[str, str]:
    """Return coding mode's footer, left and right, in a window `width` cells wide."""
    services = Services(
        status=lambda: status,
        model_choices=lambda: {"coding": (CODER, "code")},
        mode=lambda: "coding",
        project=lambda: Project("jarvis", ci=ci, tests=8407),
    )
    app = _app(session=FakeSession(), settings=ChatConfig(thinking="medium"), services=services)
    said: list[str] = []

    async def body() -> None:
        async with app.run_test(size=(width, 30)) as pilot:
            await _identity_read(pilot, app)
            hints, right = app.query_one("#hints", Static), app.query_one("#status", Static)
            await _until(pilot, lambda: "CI" in _plain(hints.content))
            for widget in (hints, right):
                words = _plain(widget.content).strip()
                assert len(words) <= widget.content_region.width, words  # nothing is cut
                said.append(words.replace(" \N{MIDDLE DOT} ", " | "))

    asyncio.run(body())
    return said[0], said[1]


@pytest.mark.parametrize(
    ("width", "left", "right"),
    [
        (
            120,
            f"{CODER} | effort medium | jarvis | CI \N{CHECK MARK} passing | 8,407 tests | live",
            "voice active | model loaded",
        ),
        (
            100,
            f"{CODER} | medium | jarvis | CI \N{CHECK MARK} | 8,407 tests",
            "voice active | model loaded",
        ),
        (80, f"{CODER} | effort medium | jarvis | CI \N{CHECK MARK}", "voice active"),
        (60, f"{CODER} | medium | jarvis | CI \N{CHECK MARK}", ""),
    ],
)
def test_a_narrower_footer_shortens_then_drops_the_least_important(
    width: int, left: str, right: str
) -> None:
    assert _footer(width, SERVICES_WELL) == (left, right)


@pytest.mark.parametrize(
    ("width", "left", "right"),
    [
        (
            120,
            f"{CODER} | medium | jarvis | CI \N{BALLOT X} | 8,407 tests | live",
            "voice inactive | model server not running",
        ),
        (80, f"{CODER} | CI \N{BALLOT X}", "voice inactive | model server not running"),
        (60, "CI \N{BALLOT X}", "voice inactive | model server not running"),
    ],
)
def test_what_is_not_healthy_stays_longest(width: int, left: str, right: str) -> None:
    assert _footer(width, SERVICES_DOWN, ci="fail") == (left, right)


def _colour_of(widget: Widget, words: str) -> str:
    """Return the colour `words` are drawn in on the widget's text, "" for the terminal's own."""
    assert isinstance(widget, Static)
    content = widget.content
    assert isinstance(content, Text)
    at = content.plain.index(words)
    styles = [str(s.style) for s in content.spans if s.start <= at < s.end]
    colours = [w for style in styles for w in style.split() if w not in {"bold", "dim", "default"}]
    return colours[-1] if colours else ""


@pytest.mark.parametrize(
    ("status", "ci", "colours"),
    [
        (
            SERVICES_WELL,
            "pass",
            {
                CODER: "",
                "effort": "bright_black",
                "medium": "bright_black",
                "jarvis": "bright_black",
                "passing": "bright_black",
                "voice active": "bright_black",
                "model loaded": "bright_black",
            },
        ),
        (
            SERVICES_DOWN,
            "fail",
            {
                CODER: "",
                "failing": "red",
                "model server": "red",
                "voice inactive": "yellow",
                "CI": "bright_black",
            },
        ),
        (
            "voice active \N{MIDDLE DOT} model loading",
            "running",
            {"running": "yellow", "model loading": "yellow", "voice active": "bright_black"},
        ),
    ],
    ids=["well", "down", "busy"],
)
def test_only_trouble_is_coloured(status: str, ci: str, colours: dict[str, str]) -> None:
    services = Services(
        status=lambda: status,
        model_choices=lambda: {"coding": (CODER, "code")},
        mode=lambda: "coding",
        project=lambda: Project("jarvis", ci=ci, tests=8407),
    )
    app = _app(session=FakeSession(), settings=ChatConfig(thinking="medium"), services=services)

    async def body() -> None:
        async with app.run_test(size=(160, 30)) as pilot:
            await _identity_read(pilot, app)
            right = app.query_one("#status", Static)
            await _until(pilot, lambda: "voice" in _plain(right.content))
            hints = app.query_one("#hints", Static)
            for words, colour in colours.items():
                where = hints if words in _plain(hints.content) else right
                assert _colour_of(where, words) == colour, words

    asyncio.run(body())


def test_a_question_mark_is_typed_like_any_other_character() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("?")
        assert _input(app).text == "?"
        assert not app.query("#shortcuts")

    _run(test, app)


# A song the chat renders is played by the voice service (#109)

SONG = Sound(b"\x01\x00" * 2400, 24000, (Lyric(0.0, 0.05, "Twin-"), Lyric(0.05, 0.1, "kle")))


def test_a_song_is_handed_to_the_voice_service_and_its_words_show_in_the_chat() -> None:
    handed: list[tuple[Sound, int | None]] = []

    def sing(sound: Sound, stops: int | None) -> int:
        handed.append((sound, stops))
        return 4

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.play is not None
        hooks.play(SONG)
        hooks.play(SONG)  # the next verse of the same request
        return "Sung."

    app = _app(session=FakeSession(answer), services=Services(sing=sing))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sing")
        await _until(pilot, lambda: _has(app, "Sung."))
        # The first verse carries no count; the next carries what the service answered.
        assert handed == [(SONG, None), (SONG, 4)]
        assert sum("Singing: Twin- kle" in line for line in _shown(app)) == 2

    _run(test, app)


def test_a_song_the_voice_service_refuses_shows_no_words_and_the_error_reaches_the_agent() -> None:
    told: list[str] = []

    def sing(_sound: Sound, _stops: int | None) -> int:
        msg = "the voice service is not running"
        raise OperationError(msg)

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.play is not None
        try:
            hooks.play(SONG)
        except OperationError as exc:
            told.append(str(exc))
        return "No song."

    app = _app(session=FakeSession(answer), services=Services(sing=sing))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sing")
        await _until(pilot, lambda: _has(app, "No song."))
        assert told == ["the voice service is not running"]
        assert not _has(app, "Singing:")

    _run(test, app)


def test_the_first_verse_carries_the_count_read_when_the_request_began() -> None:
    handed: list[int | None] = []

    def sing(_sound: Sound, stops: int | None) -> int:
        handed.append(stops)
        return 5

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.play is not None
        hooks.play(SONG)
        hooks.play(SONG)
        return "Sung."

    app = _app(session=FakeSession(answer), services=Services(sing=sing, sing_stops=lambda: 3))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sing")
        await _until(pilot, lambda: _has(app, "Sung."))
        assert handed == [3, 5]  # a hush while the first verse was rendered is not missed

    _run(test, app)


def test_each_request_starts_its_own_count_of_stops() -> None:
    seen: list[int | None] = []

    def sing(_sound: Sound, stops: int | None) -> int:
        seen.append(stops)
        return 7

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.play is not None
        hooks.play(SONG)
        return "Sung."

    app = _app(session=FakeSession(answer), services=Services(sing=sing))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sing")
        await _until(pilot, lambda: _has(app, "Sung."))
        await _type(pilot, "again")
        await _until(pilot, lambda: sum("Sung." in line for line in _shown(app)) == 2)
        assert seen == [None, None]

    _run(test, app)


def test_without_a_way_to_hand_a_song_over_the_chat_has_no_sound_to_play_one_on() -> None:
    plays: list[object] = []

    def answer(_text: str, hooks: Hooks) -> str:
        plays.append(hooks.play)
        return "Done."

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "sing")
        await _until(pilot, lambda: _has(app, "Done."))
        assert plays == [None]  # the agent then tells the model nothing can be played

    _run(test, app)


# How the window reads (the design audit of 2026-12-03)


def test_no_color_leaves_the_words_in_the_terminals_own_colour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NO_COLOR once drew every word in black on black: Textual chose its filter too early."""
    monkeypatch.setenv("NO_COLOR", "1")
    app = _app(session=FakeSession())
    segments = [Segment("words", Style(color="bright_black")), Segment("more", Style(bold=True))]
    for line_filter in app.get_line_filters():
        segments = line_filter.apply(segments, TextualColor(0, 0, 0))
    for segment in segments:
        assert segment.style is not None
        assert segment.style.color is None or segment.style.color.is_default
        assert segment.style.bgcolor is None or segment.style.bgcolor.is_default
    assert segments[1].style is not None
    assert segments[1].style.bold  # what is not a colour stays


def test_a_steps_result_stays_hidden_with_its_step_when_only_replies_show() -> None:
    app = _app(
        FakeTail(_read_calls("https://example.org/a")), settings=ChatConfig(verbosity="steps")
    )

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: any("Read 9 words" in row for row in _rows(app)))
        await pilot.press("ctrl+o", "ctrl+o")  # steps, everything, replies
        await _until(pilot, lambda: not app.screen.has_class("-steps", "-everything"))
        await pilot.pause(0.05)
        assert _rows(app) == []

    _run(test, app)


def test_a_failed_call_turns_its_steps_dot_red_and_says_why_under_its_elbow() -> None:
    own: dict[str, object] = {"session": SESSION, "via": "chat"}
    failed = {"event": "tool_result", "op": "write_file", "ok": False, "text": "disk full", **own}
    app = _app(
        FakeTail([_write_call("create", 10)[0], failed]), settings=ChatConfig(verbosity="steps")
    )

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: any("not done: disk full" in row for row in _rows(app)))
        assert app.query_one(Chain).dot_style == "red"
        row = next(row for row in _rows(app) if "not done: disk full" in row)
        assert row.lstrip().startswith(ELBOW)  # under its step, as a result is

    _run(test, app)


LONG_RESULT = " ".join(f"word{n}" for n in range(55))  # 4 rows at 120 columns, under the cap


def test_a_long_result_shows_its_start_and_how_much_more_until_everything_shows() -> None:
    own: dict[str, object] = {"session": SESSION, "via": "chat"}
    entries = [
        {"event": "tool_call", "op": "web_read", "args": {"url": "https://a.example"}, **own},
        {"event": "tool_result", "op": "web_read", "ok": True, "text": LONG_RESULT, **own},
    ]
    app = _app(FakeTail(entries), settings=ChatConfig(verbosity="steps"))

    def result() -> Widget:
        return next(w for w in app.query(".entry") if w.display and "word0" in _words(w))

    async def test(pilot: Pilot[None]) -> None:
        await _until(pilot, lambda: any("word0" in row for row in _rows(app)))
        await pilot.pause(0.05)
        drawn = _drawn(result())
        assert "word0" in drawn
        assert "word54" not in drawn
        assert re.search(r"\+\d+ lines \(ctrl\+o to expand\)", drawn)
        assert result().size.height == 3  # two rows of it and the line that says how much more
        await pilot.press("ctrl+o")  # everything
        await _until(pilot, lambda: "word54" in _drawn(result()))
        assert "ctrl+o to expand" not in _drawn(result())

    _run(test, app)


def test_the_command_menu_says_how_many_commands_are_out_of_sight() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        _input(app).set_text("/")
        await _until(pilot, lambda: app.query_one("#menu").display)
        hidden = len(commands.suggest("/")) - 8
        more = app.query_one("#menu-more", Static)
        await _until(
            pilot, lambda: _plain(more.content).strip() == f"\N{DOWNWARDS ARROW} {hidden} more"
        )
        for _ in range(9):
            await pilot.press("down")
        await _until(pilot, lambda: "\N{UPWARDS ARROW} 2 more" in _plain(more.content))
        assert f"\N{DOWNWARDS ARROW} {hidden - 2} more" in _plain(more.content)
        _input(app).set_text("/cl")
        await _until(pilot, lambda: not more.display)  # every match in sight
        await pilot.press("escape")
        await _until(pilot, lambda: not app.query_one("#menu").display)
        assert not more.display

    _run(test, app)


def test_a_passing_notice_shows_in_the_footer_not_over_the_input() -> None:
    app = _app(session=FakeSession())

    async def test(pilot: Pilot[None]) -> None:
        await pilot.press("ctrl+c")  # nothing typed: a second press would leave
        await _until(
            pilot, lambda: "again to leave" in _plain(app.query_one("#hints", Static).content)
        )
        assert not app.query("Toast")

    _run(test, app)


def test_the_todo_list_lines_up_with_the_transcripts_marks_and_words() -> None:
    todos = TodoList()
    app = _app(session=FakeSession(), services=Services(todos=todos))

    async def test(pilot: Pilot[None]) -> None:
        todos.replace(THREE)
        await _until(pilot, lambda: app.query_one("#todos").display)
        await pilot.pause(0.05)
        caret = app.query_one("#caret").region.x
        assert app.query_one("#todos").content_region.x == caret  # its marks on the first column

    _run_at(test, app, (120, 40))


def test_with_typed_requests_off_the_welcome_does_not_invite_typing() -> None:
    app = _app(unavailable="the model server is not running")

    async def test(pilot: Pilot[None]) -> None:
        await pilot.pause(0.05)
        welcome = _plain(app.query_one("#welcome", Static).content)
        assert "Typed requests are off: the model server is not running" in welcome
        assert "Ask anything" not in welcome

    _run(test, app)


def test_a_request_that_failed_says_so_once() -> None:
    def answer(_text: str, _hooks: Hooks) -> str:
        raise RuntimeError

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "hello")
        await _until(pilot, lambda: _has(app, "Something went wrong"))
        await _until(pilot, lambda: not app.query_one("#working").display)  # it has ended
        await pilot.pause(0.05)
        assert not _has(app, NO_REPLY)

    _run(test, app)


# A reply as it is written (`chat.reply_text`)

STREAMED = "The owls in the garden sleep by day, and they hunt mice and beetles at night."


class FramedApp(ChatApp):
    """The window, counting the frames that draw a reply being written."""

    frames = 0

    @override
    async def _type_frame(self, work: Work) -> None:
        type(self).frames += 1
        await super()._type_frame(work)


def _streaming(release: threading.Event, pieces: int = 8) -> Callable[[str, Hooks], str]:
    """An answer written in `pieces`, each passed on as the model would, held until `release`."""

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.preview is not None
        size = -(-len(STREAMED) // pieces)
        for end in range(size, len(STREAMED) + size, size):
            hooks.preview(STREAMED[:end])
            threading.Event().wait(0.02)
        release.wait(5)
        return STREAMED

    return answer


def _draft_texts(app: ChatApp, seen: list[str]) -> bool:
    """Note what the draft shows now; True once it shows the whole reply."""
    drafts = list(app.query(".reply.draft").results(Reply))
    if drafts and (not seen or seen[-1] != drafts[0].text):
        seen.append(drafts[0].text)
    return bool(drafts) and drafts[0].text == STREAMED


def test_a_reply_is_typed_out_in_order_as_it_is_written_and_shown_whole_once() -> None:
    release = threading.Event()
    app = _app(session=FakeSession(_streaming(release)))

    async def test(pilot: Pilot[None]) -> None:
        seen: list[str] = []
        await _type(pilot, "owls")
        await _until(pilot, lambda: _draft_texts(app, seen))
        assert len(seen) > 2  # more than once a piece: typed out
        assert all(later.startswith(earlier) for earlier, later in pairwise(seen))
        release.set()
        await _until(pilot, lambda: not app.query(".reply.draft") and _has(app, STREAMED))
        assert sum(isinstance(w, Reply) for w in _transcript(app)) == 1

    _run(test, app)


def test_instant_reply_text_shows_each_piece_whole_as_it_arrives() -> None:
    release = threading.Event()
    gave: list[str] = []

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.preview is not None
        hooks.preview("The owls in the garden")
        gave.append("first")
        release.wait(5)
        return STREAMED

    app = _app(session=FakeSession(answer), settings=ChatConfig(reply_text="instant"))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "owls")
        await _until(pilot, lambda: bool(app.query(".reply.draft")))
        assert app.query_one(".reply.draft", Reply).text == "The owls in the garden"
        release.set()
        await _until(pilot, lambda: _has(app, STREAMED))

    _run(test, app)


def test_the_rest_of_a_reply_still_being_typed_shows_at_once_when_it_ends() -> None:
    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.preview is not None
        hooks.preview(STREAMED)  # all of it at once: far ahead of the typing
        return STREAMED

    app = _app(session=FakeSession(answer))

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "owls")
        await _until(pilot, lambda: _has(app, STREAMED))
        await pilot.pause(0.2)
        assert not app.query(".reply.draft")  # no frame brought a draft back
        assert sum(isinstance(w, Reply) for w in _transcript(app)) == 1

    _run(test, app)


def test_a_stop_while_a_reply_is_typed_out_leaves_no_draft_and_no_frames() -> None:
    release = threading.Event()

    def answer(_text: str, hooks: Hooks) -> str:
        assert hooks.preview is not None
        hooks.preview(STREAMED)
        while not hooks.cancelled():
            threading.Event().wait(0.01)
        release.set()
        return ""

    FramedApp.frames = 0
    app = _app(session=FakeSession(answer), window=FramedApp)

    async def test(pilot: Pilot[None]) -> None:
        await _type(pilot, "owls")
        await _until(pilot, lambda: bool(app.query(".reply.draft")))
        await pilot.press("escape")
        await _until(pilot, lambda: _has(app, "Stopped."))
        assert not app.query(".reply.draft")
        frames = FramedApp.frames
        await pilot.pause(0.3)
        assert FramedApp.frames == frames  # nothing left to draw: no frames while idle

    _run(test, app)


def test_a_reply_being_typed_out_goes_on_whole_through_a_resize() -> None:
    release = threading.Event()
    app = _app(session=FakeSession(_streaming(release)))

    async def test(pilot: Pilot[None]) -> None:
        seen: list[str] = []
        await _type(pilot, "owls")
        await _until(pilot, lambda: bool(app.query(".reply.draft")))
        await pilot.resize_terminal(60, 30)
        await _until(pilot, lambda: _draft_texts(app, seen))
        assert all(later.startswith(earlier) for earlier, later in pairwise(seen))
        release.set()
        await _until(pilot, lambda: _has(app, STREAMED))

    _run(test, app)


def test_frames_run_only_while_words_are_left_to_show() -> None:
    release = threading.Event()
    FramedApp.frames = 0
    app = _app(session=FakeSession(_streaming(release)), window=FramedApp)

    async def test(pilot: Pilot[None]) -> None:
        seen: list[str] = []
        await _type(pilot, "owls")
        await _until(pilot, lambda: _draft_texts(app, seen))
        await pilot.pause(0.1)
        frames = FramedApp.frames
        await pilot.pause(0.3)  # the model still works, but everything written is shown
        assert FramedApp.frames == frames
        release.set()
        await _until(pilot, lambda: _has(app, STREAMED))

    _run(test, app)


def test_a_spoken_reply_shows_how_fast_the_model_wrote_it() -> None:
    """The owner saw no TPS under a reply the voice gave (2026-12-03): typed ones had it."""
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(show_voice=True))

    async def test(pilot: Pilot[None]) -> None:
        tail.entries.append({"event": "request", "text": "what's the weather", **VOICE})
        reply: dict[str, object] = {
            "event": "reply",
            "text": "Sunny.",
            "seconds": 2.0,
            "rate": 41.6,
            **VOICE,
        }
        tail.entries.append(reply)
        await _until(pilot, lambda: any(isinstance(w, Reply) for w in _transcript(app)))
        shown = next(w for w in _transcript(app) if isinstance(w, Reply))
        await _until(pilot, lambda: bool(shown.query(".reply-note")))
        note = _plain(shown.query_one(".reply-note", Static).content)
        assert note.rstrip().endswith("· 42 TPS · spoken")

    _run(test, app)


def test_a_spoken_reply_is_written_out_while_the_voice_says_it() -> None:
    """The window showed only "Speaking" until the reply had played: its words show as said."""
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(show_voice=True))

    def replies() -> list[Reply]:
        return [w for w in _transcript(app) if isinstance(w, Reply)]

    async def test(pilot: Pilot[None]) -> None:
        tail.entries.append(_moved("speak", origin="owner_speech"))
        tail.entries.append({"event": "saying", "text": "Sunny.", **VOICE})
        tail.entries.append({"event": "saying", "text": "Sunny. Warm later.", **VOICE})
        await _until(pilot, lambda: [r.text for r in replies()] == ["Sunny. Warm later."])
        assert replies()[0].has_class("saying")
        tail.entries.append(
            {"event": "reply", "text": "Sunny. Warm later.", "seconds": 2.0, **VOICE}
        )
        await _until(pilot, lambda: not any(r.has_class("saying") for r in replies()))
        assert [r.text for r in replies()] == ["Sunny. Warm later."]  # the reply, once

    _run(test, app)


def test_words_the_voice_took_back_or_a_request_that_ended_leave_no_spoken_draft() -> None:
    tail = FakeTail()
    app = _app(tail, FakeSession(), services=Services(show_voice=True))

    def spoken() -> list[str]:
        return [w.text for w in _transcript(app) if isinstance(w, Reply) and w.has_class("saying")]

    async def test(pilot: Pilot[None]) -> None:
        tail.entries.append({"event": "saying", "text": "Let me check.", **VOICE})
        await _until(pilot, lambda: spoken() == ["Let me check."])
        tail.entries.append({"event": "saying", "text": "", **VOICE})  # hushed: a call came
        await _until(pilot, lambda: not spoken())
        tail.entries.append({"event": "saying", "text": "Done.", **VOICE})
        await _until(pilot, lambda: spoken() == ["Done."])
        tail.entries.append(_moved("idle"))  # ended with no reply logged
        await _until(pilot, lambda: not spoken())

    _run(test, app)
