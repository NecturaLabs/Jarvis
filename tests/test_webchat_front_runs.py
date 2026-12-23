"""Following a request that runs, for people who are signed in, on both servers (ADR 0055, 0070)."""

import json
import queue
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Self, cast

import httpx
import pytest
from front_files import Box, Workspaces
from front_program import needs_program
from front_sides import TESTER, Side, identity, post, serving
from waiting import settle, wait_until

from jarvis.model import ModelCancelledError
from jarvis_host.webchat import runs
from jarvis_host.webchat.chat import ChatService

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from jarvis_host.webchat.engine import EngineSandbox

FOLLOW = "/api/run/follow"
REQUEST = "a" * 32


@dataclass
class _Worker(Box):
    """A sandbox whose request tells what the test puts in, and ends when the test says so."""

    ends: threading.Event = field(default_factory=threading.Event)
    rows: queue.Queue[str] = field(default_factory=queue.Queue[str])

    def reply(
        self,
        *_request: object,
        cancelled: Callable[[], bool],
        todos: Callable[[list[dict[str, str]]], None],
        **_callbacks: object,
    ) -> str:
        while not self.ends.is_set() or not self.rows.empty():
            if cancelled():
                raise ModelCancelledError
            with suppress(queue.Empty):
                todos([{"content": self.rows.get(timeout=0.01), "status": "pending"}])
        return "It will rain."


class _Page:
    """A page that follows a run: its answer, read event by event."""

    def __init__(self, side: Side, body: object, who: str = "tester", path: str = FOLLOW) -> None:
        head, _, words = post(path, body, who)(side).partition("\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.split("\r\n")[1:])
        self.client = httpx.Client(timeout=8, trust_env=False)
        url = f"http://127.0.0.1:{side.port}{path}"
        asked = self.client.build_request("POST", url, content=words.encode(), headers=headers)
        self.reply = self.client.send(asked, stream=True)
        self.lines = self.reply.iter_lines()

    def next(self) -> dict[str, Any] | None:
        """The next event but a ping, None once the answer has ended as it should."""
        for line in self.lines:
            if (event := json.loads(line)) != {"type": "ping"}:
                return event
        return None

    def rest(self) -> list[dict[str, Any]]:
        return list(iter(self.next, None))

    def leave(self) -> None:
        self.reply.close()
        self.client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_error: object) -> None:
        self.leave()


@dataclass
class _Running:
    """A server on which a request of the tester runs."""

    side: Side
    worker: _Worker
    run: dict[str, Any]  # what its page was told first

    def page(self, after: int = 0, **more: object) -> _Page:
        return _Page(self.side, {"chat": self.run["chat"], "after": after, **more})

    def tell(self, words: str) -> None:
        self.worker.rows.put(words)

    def goes_on(self) -> bool:
        return self.side.site.chat.holds(self.side.kept["tester profile"])

    def change_sessions(self, change: str, *given: str) -> None:
        """Change every session of the tester, as another browser or the owner may."""
        whose = "WHERE principal IN (SELECT principal FROM email_account WHERE profile = ?)"
        with closing(sqlite3.connect(self.side.store.file)) as db, db:
            db.execute(f"{change} {whose}", (*given, self.side.kept["tester profile"]))

    def sign_out(self) -> None:
        self.change_sessions("DELETE FROM email_session")


@pytest.fixture(params=["python", pytest.param("rust", marks=needs_program)])
def side(request: pytest.FixtureRequest, tmp_path: Path) -> Generator[Side]:
    worker = _Worker(Workspaces(tmp_path / "files"))
    sandbox = cast("EngineSandbox", worker)
    with serving(tmp_path / "state", rust=request.param == "rust", sandbox=sandbox) as server:
        yield server
        worker.ends.set()


@pytest.fixture
def running(side: Side) -> _Running:
    body = {"message": "Will it rain?", "request": REQUEST, "announce": True}
    with _Page(side, body, path="/api/send") as page:
        first = page.next()
    assert first is not None
    side.handed_on.clear()
    return _Running(side, cast("_Worker", side.site.chat.sandbox), first)


def _words(events: list[dict[str, Any]]) -> list[str]:
    return [event["todos"][0]["content"] for event in events if event["type"] == "todos"]


def _until(page: _Page, words: str) -> list[dict[str, Any]]:
    """Read a page's events up to the one that holds these words."""
    events: list[dict[str, Any]] = []
    while words not in _words(events[-1:]):
        event = page.next()
        assert event is not None, "the page ended"
        events.append(event)
    return events


def test_every_page_gets_all_of_a_run_until_it_is_over(running: _Running) -> None:
    run = running.run
    running.tell("Schirm ☂")
    with ExitStack() as opened:
        pages = [opened.enter_context(running.page()) for _ in range(5)]
        for page in pages:
            assert page.reply.status_code == HTTPStatus.OK
            assert page.reply.headers["Content-Type"] == "application/x-ndjson; charset=utf-8"
            assert page.reply.headers["Cache-Control"] == "no-store, no-transform"
            assert page.next() == {
                "type": "run",
                "chat": run["chat"],
                "title": run["title"],
                "started_at": run["started_at"],
                "request": REQUEST,
                "message": "Will it rain?",
            }
            _until(page, "Schirm ☂")
        running.tell("Later")
        running.worker.ends.set()
        ends = [page.rest() for page in pages]
    assert all(end == ends[0] for end in ends)
    assert _words(ends[0]) == ["Later"]
    assert ends[0][-1]["type"] == "done"
    assert ends[0][-1]["text"] == "It will rain."
    numbers = [event["seq"] for event in ends[0]]
    assert numbers == list(range(numbers[0], numbers[0] + len(numbers)))
    if running.side.front is not None:
        assert not running.side.handed_on


def test_a_page_goes_on_from_the_last_event_it_read(running: _Running) -> None:
    for number in range(4):
        running.tell(str(number))
    with running.page() as first:
        seen = next(event["seq"] for event in _until(first, "3") if _words([event]) == ["1"])
        with running.page(seen, request=REQUEST) as page:
            event = page.next()
            assert event is not None
            assert event["type"] == "run"
            running.tell("new")
            assert _words([page.next() or {} for _ in range(3)]) == ["2", "3", "new"]


def test_events_that_left_the_memory_come_from_the_file(running: _Running) -> None:
    for number in range(30):
        running.tell(f"{number} {'x' * (runs.MEMORY_BYTES // 20)}")
    running.tell("last")
    for _ in range(2):  # the second finds the events that the first asked for
        with running.page() as page:
            events = _until(page, "last")
        assert [event["seq"] for event in events[1:]] == list(range(1, len(events)))
        assert [words.split()[0] for words in _words(events)] == [*map(str, range(30)), "last"]


def test_a_page_whose_session_ended_gets_no_more(running: _Running) -> None:
    with running.page() as page, running.page() as other:
        assert page.next() is not None
        running.sign_out()
        settle(1.1)
        running.tell("last")
        running.tell("too late")
        for told in (page, other):
            assert "too late" not in _words(told.rest())
    assert running.goes_on()


def test_a_session_that_is_another_accounts_now_gets_no_more(running: _Running) -> None:
    with running.page() as page:
        assert page.next() is not None
        running.change_sessions(
            "UPDATE email_session SET principal = "
            "(SELECT principal FROM email_account WHERE profile = ?)",
            running.side.kept["owner profile"],
        )
        settle(1.1)
        running.tell("last")
        running.tell("too late")
        assert "too late" not in _words(page.rest())


def test_a_session_that_ended_gets_no_more_of_what_it_missed(running: _Running) -> None:
    for number in range(48):  # more than the memory holds, so the page reads the file
        running.tell(f"{number} {'x' * 700 * 1024}")
    assert wait_until(running.worker.rows.empty)
    with running.page() as page:
        assert page.next() is not None
        settle(0.3)  # what the page does not take yet waits on the way to it
        running.sign_out()
        settle(1.1)
        assert len(page.rest()) < 48


def _browser(side: Side, name: str) -> None:
    """Sign the tester in with another browser."""
    side.kept[name] = side.store.grant(identity(TESTER, "subject-of-tester")) or ""


def test_a_page_whose_session_ends_before_its_run_begins_gets_nothing(side: Side) -> None:
    chat, profile = "c" * 32, side.kept["tester profile"]
    _browser(side, "phone")

    def queue(words: str) -> None:
        with _Page(side, {"chat": chat, "message": words}, "phone", "/api/queue/add") as page:
            assert page.reply.status_code == HTTPStatus.OK

    follow = {"chat": chat, "after": 0}
    with ThreadPoolExecutor(1) as pool:
        with side.site.chat.workspace_change(profile):  # nothing of the account starts meanwhile
            queue("Will it rain?")
            asked = pool.submit(_Page, side, follow)
            settle(0.3)
            with _Page(side, {}, path="/auth/logout") as page:
                assert page.reply.status_code == HTTPStatus.NO_CONTENT
        queue("And later?")
        with _Page(side, follow, "phone") as other:
            assert (other.next() or {})["type"] == "run"
        with asked.result(8) as page:
            assert page.reply.status_code == HTTPStatus.UNAUTHORIZED
            assert "run" not in json.loads(page.reply.read())


@pytest.mark.parametrize("side", ["python"], indirect=True)
def test_a_page_whose_session_ends_as_its_request_begins_gets_nothing(
    side: Side, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`runs/feed.rs` has the same rule for the program."""
    begins = side.site.chat.start_run

    def ends(_self: object, *given: Any, **more: Any) -> runs.Run:  # ruff: ignore[any-type] - as it is
        run = begins(*given, **more)
        run.emit("todos", todos=[{"content": "already there", "status": "pending"}])
        _Running(side, cast("_Worker", side.site.chat.sandbox), {}).sign_out()
        return run

    monkeypatch.setattr(ChatService, "start_run", ends)
    body = {"message": "Will it rain?", "request": REQUEST, "announce": True}
    with _Page(side, body, path="/api/send") as page:
        assert page.rest() == []


def test_nobody_else_follows_a_run(running: _Running) -> None:
    body = {"chat": running.run["chat"], "after": 0}
    none = [{"type": "error", "error": runs.NO_RUN}]
    with _Page(running.side, body, "owner") as page:
        assert page.rest() == none
    with running.page(request="b" * 32) as page:
        assert page.rest() == none
    for who, status in (("", 401), ("second", 403)):
        with _Page(running.side, body, who) as page:
            assert page.reply.status_code == status


def test_a_request_that_is_over_says_how_it_ended(running: _Running) -> None:
    running.worker.ends.set()
    assert wait_until(lambda: not running.goes_on())
    with running.page(request=REQUEST) as page:
        (event,) = page.rest()
    assert event["type"] == "done"
    assert event["text"] == "It will rain."
    with running.page() as page:
        assert page.rest() == [{"type": "error", "error": runs.NO_RUN}]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"chat": "x"},
        {"chat": "a" * 32, "after": -1},
        {"chat": "a" * 32, "after": 1.0},
        {"chat": "a" * 32, "after": True},
        {"chat": "a" * 32, "after": None},
        {"chat": "a" * 32, "request": None},
        {"chat": "a" * 32, "request": "x"},
        {"chat": ["a" * 32]},
    ],
)
def test_what_names_no_run_is_refused(side: Side, body: dict[str, object]) -> None:
    with _Page(side, body) as page:
        assert page.reply.status_code == HTTPStatus.BAD_REQUEST
        assert json.loads(page.reply.read()) == {"error": "Invalid request."}


@pytest.mark.parametrize("side", [pytest.param("rust", marks=needs_program)], indirect=True)
def test_pages_cost_the_python_server_no_thread(running: _Running) -> None:
    running.tell("at work")  # and so its own threads are there
    with running.page() as page:
        _until(page, "at work")
    before = threading.active_count()
    with ExitStack() as opened:
        for _ in range(12):
            assert opened.enter_context(running.page()).next() is not None
        for _ in range(20):  # nothing happens in the run while these come and go
            with running.page() as page:
                assert page.next() is not None
        assert wait_until(lambda: threading.active_count() <= before)  # with twelve still open
