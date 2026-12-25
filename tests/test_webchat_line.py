"""What takes the model between requests: a chat's title, and summing a chat up (ADR 0055)."""

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast, override

import httpx
import pytest
from front_files import Box, Workspaces
from front_server import needs_program
from front_sides import Side, get, post, serving
from summed import Sums
from waiting import settle, wait_until
from web_site import TERMS_VERSION

from jarvis.config import ModelConfig
from jarvis.model import ModelCancelledError, StrataModel
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.usage import Spent

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from jarvis_host.webchat.engine import EngineSandbox

pytestmark = needs_program
TITLE_TOKENS = 40
CHAT = "c" * 32


@dataclass
class _Calls:
    """What the model was asked for between requests; it answers once `goes_on` is set."""

    calls: list[str] = field(default_factory=list[str])
    goes_on: threading.Event = field(default_factory=threading.Event)
    given_up: int = 0


@dataclass(frozen=True)
class _Model(StrataModel):
    """A model that names chats and sums them up when the test lets it."""

    asked: _Calls = field(default_factory=_Calls)

    @override
    def chat(
        self,
        *_args: object,
        max_tokens: int | None = None,
        cancelled: Callable[[], bool] | None = None,
        **_more: object,
    ) -> dict[str, Any]:
        what = "title" if max_tokens == TITLE_TOKENS else "summary"
        self.asked.calls.append(what)
        while not self.asked.goes_on.wait(0.01):
            if cancelled is not None and cancelled():
                self.asked.given_up += 1
                raise ModelCancelledError
        return {"content": "A better name" if what == "title" else "Checked summary."}


def _loaded(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"data": [{"id": "m", "status": {"value": "loaded"}}]})


@dataclass
class _Worker(Sums, Box):
    """A sandbox whose requests hold the model until the test ends each by its words."""

    ends: dict[str, threading.Event] = field(default_factory=dict[str, threading.Event])
    began: list[str] = field(default_factory=list[str])
    closing: bool = False  # the test is over: also a request that has not begun yet ends at once

    def reply(
        self, _state: object, _model: object, _history: object, words: str, **_more: object
    ) -> str:
        self.began.append(words)
        ends = self.ends.setdefault(words, threading.Event())
        assert wait_until(lambda: ends.is_set() or self.closing, 20)
        return f"Answer to {words}"

    def end(self, words: str) -> None:
        assert wait_until(lambda: words in self.began), self.began
        self.ends.setdefault(words, threading.Event()).set()


@dataclass
class _Line:
    side: Side
    model: _Calls
    worker: _Worker
    pages: list[threading.Thread] = field(default_factory=list[threading.Thread])

    def ask(self, path: str, body: object, who: str = "tester") -> httpx.Response:
        head, _, words = post(path, body, who)(self.side).partition("\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.split("\r\n")[1:])
        url = f"http://127.0.0.1:{self.side.port}{path}"
        return httpx.post(url, content=words.encode(), headers=headers, timeout=20)

    def send(self, words: str, who: str = "tester") -> threading.Thread:
        """Send a message, and return once it runs or waits."""
        before = self.held()
        body = {"message": words, "request": f"{len(self.side.kept):032x}"}
        page = threading.Thread(target=self.ask, args=("/api/send", body, who), daemon=True)
        page.start()
        self.pages.append(page)
        assert wait_until(lambda: self.held() > before)
        return page

    def held(self) -> int:
        """How many requests run or wait."""
        line = self.side.line()
        return line["running"] + line["waiting"]

    def chats(self, who: str = "tester") -> list[dict[str, Any]]:
        url = f"http://127.0.0.1:{self.side.port}/api/chats"
        head = get("/api/chats", who)(self.side).split("\r\n\r\n")[0]
        headers = dict(line.split(": ", 1) for line in head.split("\r\n")[1:])
        return httpx.get(url, headers=headers, timeout=20).json()


@pytest.fixture
def line(tmp_path: Path) -> Generator[_Line]:
    config = ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias")
    model = _Model(config, "k", transport=httpx.MockTransport(_loaded))
    with serving(tmp_path / "state", model=model) as side:
        worker = _Worker(Workspaces(tmp_path / "files"))
        side.site.chat.sandbox = cast("EngineSandbox", worker)
        side.site.terms().accept(side.kept["owner profile"], TERMS_VERSION)
        line = _Line(side, model.asked, worker)
        yield line
        model.asked.goes_on.set()
        worker.closing = True
        for page in line.pages:
            page.join(10)


def test_a_title_is_made_only_when_nobody_waits_for_the_model(line: _Line) -> None:
    line.model.goes_on.set()
    line.send("first")
    line.send("second", "owner")
    line.worker.end("first")
    assert wait_until(lambda: "second" in line.worker.began)
    assert line.chats()[0]["title_pending"] is True
    settle(0.2)
    assert line.model.calls == []
    line.worker.end("second")
    assert wait_until(lambda: line.chats()[0]["title"] == "A better name")
    assert wait_until(lambda: line.chats("owner")[0]["title"] == "A better name")
    assert line.model.calls == ["title", "title"]


def test_a_title_gives_way_to_a_message_and_is_tried_once_more(line: _Line) -> None:
    line.send("first")
    line.worker.end("first")
    assert wait_until(lambda: line.model.calls == ["title"])
    began = time.monotonic()
    line.send("second", "owner")
    assert wait_until(lambda: "second" in line.worker.began)
    assert time.monotonic() - began < 2
    assert line.model.given_up == 1
    assert line.chats()[0]["title"] == "first"
    line.model.goes_on.set()
    line.worker.end("second")
    assert wait_until(lambda: line.chats()[0]["title"] == "A better name")
    assert line.model.calls[:2] == ["title", "title"]


def test_a_title_ends_with_the_session_that_asked(line: _Line) -> None:
    line.send("first")
    line.worker.end("first")
    assert wait_until(lambda: line.model.calls == ["title"])
    assert line.ask("/auth/logout", {}).status_code == 204
    assert wait_until(lambda: line.model.given_up == 1)
    file = line.side.site.root / "profiles" / line.side.kept["tester profile"] / "chat.sqlite3"

    def kept(what: str) -> list[tuple[object]]:
        with closing(sqlite3.connect(file)) as db:
            return db.execute(what).fetchall()

    assert wait_until(lambda: not kept("SELECT chat FROM chat_title_job"))
    assert kept("SELECT title FROM chat") == [("first",)]


def _long_chat(line: _Line) -> None:
    folder = line.side.site.root / "profiles" / line.side.kept["tester profile"]
    history = Chats(folder / "chat.sqlite3")
    history.add(CHAT, "Title", "Early " * 800, "Response", 1)
    history.add(CHAT, "Title", "Latest", "Still here", 2)


def test_summing_up_waits_in_the_line_and_keeps_its_account_busy(line: _Line) -> None:
    _long_chat(line)
    line.model.goes_on.set()
    line.send("theirs", "owner")
    with ThreadPoolExecutor(1) as pages:
        summing = pages.submit(line.ask, "/api/chats/compact", {"chat": CHAT})
        assert wait_until(lambda: line.held() == 2)
        again = line.ask("/api/chats/compact", {"chat": CHAT})
        assert again.status_code == 409
        assert again.json()["error"] == "Wait for the current reply to finish before compacting."
        assert line.ask("/api/chats/delete", {"chat": CHAT}).status_code == 409
        settle(0.2)
        assert line.model.calls == []
        line.worker.end("theirs")
        done = summing.result(20)
    assert done.status_code == 200
    assert done.json()["compacted"] is True
    assert line.model.calls[0] == "summary"
    assert not line.held()


def test_summing_up_ends_when_someone_stops_it_in_the_line(line: _Line) -> None:
    _long_chat(line)
    line.send("theirs", "owner")
    with ThreadPoolExecutor(1) as pages:
        summing = pages.submit(line.ask, "/api/chats/compact", {"chat": CHAT})
        assert wait_until(lambda: line.held() == 2)
        assert line.ask("/api/stop", {"chat": CHAT}).json() == {"stopped": True}
        done = summing.result(20)
    assert (done.status_code, done.json()) == (409, {"error": "Compaction was cancelled."})
    assert line.model.calls == []


def test_summing_up_is_refused_while_a_reply_is_made(line: _Line) -> None:
    _long_chat(line)
    line.send("mine")
    busy = line.ask("/api/chats/compact", {"chat": CHAT})
    assert busy.status_code == 409
    assert busy.json()["error"] == "Wait for the current reply to finish before compacting."


def test_summing_up_is_refused_past_the_accounts_limit(line: _Line) -> None:
    _long_chat(line)
    profile = line.side.kept["tester profile"]
    line.side.site.usage_store().record(profile, Spent(prompt=10_000_000))
    refused = line.ask("/api/chats/compact", {"chat": CHAT})
    assert (refused.status_code, refused.json()["limit"]) == (429, True)
    assert line.model.calls == []
