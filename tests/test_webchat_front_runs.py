"""Following a request that runs, for people who are signed in, on both servers (ADR 0055, 0070)."""

import json
import sqlite3
import ssl
import threading
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Self, cast

import httpx
import pytest
from front_files import Box, Workspaces
from front_program import needs_program, program
from front_sides import Side, post, serving
from waiting import settle, wait_until

from jarvis_host.webchat import front, runs
from jarvis_host.webchat.transport import ensure_self_signed_cert

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from jarvis_host.webchat.runs import Run
    from jarvis_host.webchat.sandbox import Sandbox

FOLLOW = "/api/run/follow"
REQUEST = "a" * 32


@dataclass
class _Worker(Box):
    """A sandbox whose request ends when the test says so. The test makes its events itself."""

    ends: threading.Event = field(default_factory=threading.Event)

    def reply(self, *_request: object, **_callbacks: object) -> str:
        assert self.ends.wait(20)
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
    run: Run
    worker: _Worker

    def page(self, after: int = 0, **more: object) -> _Page:
        return _Page(self.side, {"chat": self.run.chat, "after": after, **more})

    def sign_out(self) -> None:
        """End every session of the tester, as another browser or the owner may."""
        with closing(sqlite3.connect(self.side.store.file)) as db, db:
            db.execute(
                "DELETE FROM email_session WHERE principal IN "
                "(SELECT principal FROM email_account WHERE profile = ?)",
                (self.side.kept["tester profile"],),
            )


@pytest.fixture(params=["python", pytest.param("rust", marks=needs_program)])
def side(request: pytest.FixtureRequest, tmp_path: Path) -> Generator[Side]:
    with serving(tmp_path / "state", rust=request.param == "rust") as server:
        worker = _Worker(Workspaces(tmp_path / "files"))
        server.site.chat.sandbox = cast("Sandbox", worker)
        yield server
        worker.ends.set()


@pytest.fixture
def running(side: Side) -> _Running:
    with _Page(side, {"message": "Will it rain?", "request": REQUEST}, path="/api/send") as page:
        first = page.next()
    assert first is not None
    chat = side.site.chat
    run = chat.run_of(side.kept["tester profile"])
    assert run is not None
    side.handed_on.clear()
    return _Running(side, run, cast("_Worker", chat.sandbox))


def _todo(run: Run, words: str) -> None:
    run.emit("todos", todos=[{"content": words, "status": "pending"}])


def _words(events: list[dict[str, Any]]) -> list[str]:
    return [event["todos"][0]["content"] for event in events if event["type"] == "todos"]


def test_every_page_gets_all_of_a_run_until_it_is_over(running: _Running) -> None:
    run = running.run
    _todo(run, "Schirm ☂")
    with ExitStack() as opened:
        pages = [opened.enter_context(running.page()) for _ in range(5)]
        for page in pages:
            assert page.reply.status_code == HTTPStatus.OK
            assert page.reply.headers["Content-Type"] == "application/x-ndjson; charset=utf-8"
            assert page.reply.headers["Cache-Control"] == "no-store, no-transform"
            assert page.next() == {
                "type": "run",
                "chat": run.chat,
                "title": run.title,
                "started_at": run.started_at,
                "request": REQUEST,
                "message": "Will it rain?",
            }
            while (event := page.next()) is not None and event["type"] != "todos":
                pass
        run.emit("audio", seq=1, data="AAAA")
        _todo(run, "Later")
        for page in pages:
            assert page.next() == {"type": "audio", "seq": 1, "data": "AAAA"}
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
        _todo(running.run, str(number))
    seen = running.run.seq - 2
    with running.page() as first, running.page(seen, request=REQUEST) as page:
        assert first.next() is not None  # it shares the events of a run that is followed already
        event = page.next()
        assert event is not None
        assert event["type"] == "run"
        _todo(running.run, "new")
        assert _words([page.next() or {} for _ in range(3)]) == ["2", "3", "new"]


def test_events_that_left_the_memory_come_from_the_file(
    running: _Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runs, "MEMORY_BYTES", 600)
    for number in range(30):
        _todo(running.run, f"{number} {'x' * 50}")
    for _ in range(2):  # the second finds the events that the first asked for
        with running.page() as page:
            events = [page.next() or {} for _ in range(running.run.seq + 1)]
        assert [event["seq"] for event in events[1:]] == list(range(1, running.run.seq + 1))
        assert [words.split()[0] for words in _words(events)] == [str(n) for n in range(30)]


def test_a_page_whose_session_ended_gets_no_more(running: _Running) -> None:
    with running.page() as page, running.page() as other:
        assert page.next() is not None
        running.sign_out()
        settle(1.1)
        _todo(running.run, "last")
        _todo(running.run, "too late")
        for told in (page, other):
            assert "too late" not in _words(told.rest())
    assert running.run.going()


def test_a_session_that_ended_gets_no_more_of_what_it_missed(
    running: _Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runs, "MEMORY_BYTES", 600)  # so the page reads the file
    for number in range(48):
        _todo(running.run, f"{number} {'x' * 700 * 1024}")
    with running.page() as page:
        assert page.next() is not None
        settle(0.3)  # what the page does not take yet waits on the way to it
        running.sign_out()
        settle(1.1)
        assert len(page.rest()) < 48


def test_a_page_that_takes_events_slowly_gets_no_more_of_what_waits_in_memory(
    running: _Running,
) -> None:
    for number in range(5):  # one is on its way in the program, and what the system takes
        _todo(running.run, f"number {number} {'x' * 700 * 1024}")
    with running.page() as page:
        assert page.next() is not None
        settle(0.3)
        running.sign_out()
        settle(1.1)
        assert not any(words.startswith("number 4") for words in _words(page.rest()))


def test_a_session_that_is_another_accounts_now_gets_no_more(running: _Running) -> None:
    with running.page() as page:
        assert page.next() is not None
        with closing(sqlite3.connect(running.side.store.file)) as db, db:
            db.execute(
                "UPDATE email_session SET principal = (SELECT principal FROM email_account "
                "WHERE profile = ?) WHERE principal IN "
                "(SELECT principal FROM email_account WHERE profile = ?)",
                (running.side.kept["owner profile"], running.side.kept["tester profile"]),
            )
        settle(1.1)
        _todo(running.run, "last")
        _todo(running.run, "too late")
        assert "too late" not in _words(page.rest())


def test_nobody_else_follows_a_run(running: _Running) -> None:
    body = {"chat": running.run.chat, "after": 0}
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
    assert wait_until(lambda: not running.run.going())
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


@needs_program
def test_pages_cost_the_python_server_one_thread_for_a_run(tmp_path: Path) -> None:
    with serving(tmp_path / "state", rust=True) as server, ExitStack() as opened:
        worker = _Worker(Workspaces(tmp_path / "files"))
        server.site.chat.sandbox = cast("Sandbox", worker)
        opened.callback(worker.ends.set)
        send = {"message": "Will it rain?", "request": REQUEST}
        with _Page(server, send, path="/api/send") as page:
            assert page.next() is not None
        run = server.site.chat.run_of(server.kept["tester profile"])
        assert run is not None
        running = _Running(server, run, worker)

        def leaves(before: int) -> bool:
            _todo(run, "anyone there?")
            return wait_until(lambda: threading.active_count() <= before, 0.2)

        assert wait_until(lambda: leaves(threading.active_count() - 1), 3)  # the sender's
        before = threading.active_count()
        pages = [opened.enter_context(running.page()) for _ in range(12)]
        assert all(page.next() is not None for page in pages)
        assert threading.active_count() <= before + 1
        for page in pages:
            page.leave()
        assert wait_until(lambda: leaves(before))


@needs_program
def test_pages_that_come_and_go_leave_no_threads_behind(tmp_path: Path) -> None:
    with serving(tmp_path / "state", rust=True) as server, ExitStack() as opened:
        worker = _Worker(Workspaces(tmp_path / "files"))
        server.site.chat.sandbox = cast("Sandbox", worker)
        opened.callback(worker.ends.set)
        send = {"message": "Will it rain?", "request": REQUEST}
        with _Page(server, send, path="/api/send") as page:
            assert page.next() is not None
        run = server.site.chat.run_of(server.kept["tester profile"])
        assert run is not None
        running, before, most = _Running(server, run, worker), threading.active_count(), 0
        for _ in range(40):  # nothing happens in the run meanwhile
            with running.page() as page:
                assert page.next() is not None
            most = max(most, threading.active_count())
        assert most <= before + 4


@needs_program
def test_there_are_only_so_many_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(front, "MAX_CONNECTIONS", 3)
    cert, key = ensure_self_signed_cert(tmp_path / "tls", ("chat.example.test",))
    with serving(tmp_path / "state", rust=False) as server, ExitStack() as opened:
        worker = _Worker(Workspaces(tmp_path / "files"))
        server.site.chat.sandbox = cast("Sandbox", worker)
        opened.callback(worker.ends.set)
        send = {"message": "Will it rain?", "request": REQUEST}
        with _Page(server, send, path="/api/send") as page:
            assert page.next() is not None
        run = server.site.chat.run_of(server.kept["tester profile"])
        assert run is not None
        secure = opened.enter_context(front.serve_https(program(), 0, server.site, cert, key))
        threading.Thread(target=secure.serve_forever, daemon=True).start()
        head, _, words = post(FOLLOW, {"chat": run.chat}, "tester")(server).partition("\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.split("\r\n")[1:])
        trusted = ssl.create_default_context(cafile=cert)
        trusted.check_hostname = False
        client = opened.enter_context(httpx.Client(http2=True, verify=trusted, trust_env=False))
        url = f"https://127.0.0.1:{secure.port}{FOLLOW}"

        def follow() -> None:
            asked = client.build_request("POST", url, content=words.encode(), headers=headers)
            page = client.send(asked, stream=True)
            opened.callback(page.close)
            assert page.http_version == "HTTP/2"
            assert next(page.iter_lines()).startswith('{"type": "run"')

        for _ in range(3):
            follow()
        before = threading.active_count()
        follow()  # the Python server answers it, on threads of its own
        assert threading.active_count() > before
