"""Whole requests of the page whose engine `jarvis-web` runs, beside those the Python server runs.

The page, the accounts, the sandboxes, the engine and its tools are the real ones. Only the model
server is a stand-in, with its answers in order.
"""

import json
import os
import signal
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Self

import httpx
import pytest
from front_program import needs_program
from front_sides import SITE, Side, post, serving
from test_webchat_turn_program import Strata, allows
from waiting import wait_until
from webchat_engine import called, engine_sandbox, require_tools, said

from jarvis import contract
from jarvis.agent.constants import MAINTENANCE
from jarvis_host.webchat import engine

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from pathlib import Path

    from jarvis_host.webchat.usage import Spent

pytestmark = needs_program
# What no two requests have in common.
CHANGES = {"id", "chat", "request", "sent", "timings", "seconds", "started_at", "at", "context"}
WORDS = "Write down when high water is."
SAID = contract.TEXTS["site_receipt"]
SITE_WORDS = "Make a site of the tides."
PAGE = "<!doctype html><title>Tides</title><p>High water at noon."


class _Page:
    """A page that sends a message and reads what comes of it."""

    def __init__(self, side: Side, words: str, request: str, more: dict[str, object]) -> None:
        body = {"message": words, "request": request, "announce": True, **more}
        head, _, text = post("/api/send", body, "owner")(side).partition("\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.split("\r\n")[1:])
        self.client = httpx.Client(timeout=60, trust_env=False)
        url = f"http://127.0.0.1:{side.port}/api/send"
        asked = self.client.build_request("POST", url, content=text.encode(), headers=headers)
        self.reply = self.client.send(asked, stream=True)
        self.lines = self.reply.iter_lines()
        self.events: list[dict[str, Any]] = []

        self.request = request

    @property
    def chat(self) -> str:
        """The chat it is in, once that is known."""
        return next(event["id"] for event in self.events if event["type"] == "started")

    def told(self) -> list[dict[str, Any]]:
        """What it heard, without how often it waited."""
        return [event for event in self.events if event["type"] != "queued"]

    def __iter__(self) -> Iterator[dict[str, Any]]:
        for line in self.lines:
            if (event := json.loads(line)) != {"type": "ping"}:
                self.events.append(event)
                yield event

    def until(self, name: str, **values: object) -> dict[str, Any]:
        for event in self:
            if event["type"] == name and values.items() <= event.items():
                return event
        pytest.fail(f"no {name} in {self.events}")

    def end(self) -> dict[str, Any]:
        """The event that ends its request."""
        for event in self:
            if event["type"] in {"done", "stopped", "error"}:
                return event
        pytest.fail(f"no end: {self.events}")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_error: object) -> None:
        self.reply.close()
        self.client.close()


class _Serves:
    """A server with the owner's page, a model and a workspace."""

    def __init__(self, side: Side, model: Strata, root: Path) -> None:
        self.side, self.model = side, model
        self.profile = side.kept["owner profile"]
        self.workspace = root / "workspaces" / self.profile
        self.kept = root / "state" / "profiles" / self.profile
        self.sent = 0
        self.spent: list[Spent] = []  # what each request counts against the account
        side.site.chat.on_spent = self._spends
        self.chat = ""  # of the last request that was asked to its end

    def page(self, words: str = WORDS, **more: object) -> _Page:
        self.sent += 1
        return _Page(self.side, words, f"{self.sent:032x}", more)

    def asks(self, words: str = WORDS, **more: object) -> dict[str, Any]:
        """Send a message, and return the event that ends it."""
        with self.page(words, **more) as page:
            ended = page.end()
            self.chat = page.chat if len(page.events) > 1 else ""
            return ended

    def posts(self, path: str, body: object) -> dict[str, Any]:
        reply = self.side.send(post(path, body, "owner", extra="Connection: close\r\n")(self.side))
        return json.loads(reply.partition(b"\r\n\r\n")[2])

    def gets(self, path: str, who: str = "") -> httpx.Response:
        head = post(path, "", who)(self.side).partition("\r\n\r\n")[0]
        headers = dict(line.split(": ", 1) for line in head.split("\r\n")[1:])
        del headers["Content-Length"]
        return httpx.get(f"http://127.0.0.1:{self.side.port}{path}", headers=headers)

    def _spends(self, profile: str, spent: Spent) -> None:
        assert profile == self.profile
        self.spent.append(spent)

    def audit(self) -> list[str]:
        file = self.kept / "state" / "jarvis" / "audit.jsonl"
        return [json.loads(line)["event"] for line in file.read_text().splitlines()]


@contextmanager
def _serving(root: Path, *, rust: bool) -> Generator[_Serves]:
    require_tools()
    with pytest.MonkeyPatch.context() as patch, Strata() as model:
        model.scope = allows("CHANGE")
        threading.Thread(target=model.serve_forever, daemon=True).start()
        sandbox = engine_sandbox(root, patch)
        runs: list[str] = []
        begins = engine.EngineSandbox.reply

        def python(*args: Any, **more: Any) -> str:  # ruff: ignore[any-type] - passed on
            runs.append("python")
            return begins(*args, **more)

        patch.setattr(engine.EngineSandbox, "reply", python)
        state = root / "state"
        with serving(state, rust=rust, model=model.model, sandbox=sandbox) as side:
            try:
                yield _Serves(side, model, root)
            finally:
                assert wait_until(lambda: not side.site.chat._title_worker)
        model.shutdown()
        assert bool(runs) is not rust, "the other language answered"


@pytest.fixture(params=["python", "rust"])
def server(request: pytest.FixtureRequest, tmp_path: Path) -> Generator[_Serves]:
    with _serving(tmp_path, rust=request.param == "rust") as serves:
        yield serves


def _plain(value: object) -> Any:  # ruff: ignore[any-type] - as it was
    if isinstance(value, dict):
        return {name: _plain(item) for name, item in value.items() if name not in CHANGES}
    return [_plain(item) for item in value] if isinstance(value, list | tuple) else value


def _in_both(tmp_path: Path, scenario: Callable[[_Serves], Any]) -> None:
    """Do the same on both servers, and hold what pages see and what is kept to each other."""
    seen = []
    for name in ("python", "rust"):
        (tmp_path / name).mkdir()
        with _serving(tmp_path / name, rust=name == "rust") as serves:
            told = scenario(serves)
            assert not serves.model.missing
            assert all(spent.prompt for spent in serves.spent)
            seen.append({"told": _plain(told), "audit": serves.audit(), "spent": serves.spent})
    assert seen[1] == seen[0]


def _todo(status: str) -> dict[str, Any]:
    return called("todo_write", todos=[{"content": "Write it", "status": status}])


def _runs(command: str) -> dict[str, Any]:
    return called("run_command", command=command)


def test_a_page_sees_the_same_of_a_request_that_works(tmp_path: Path) -> None:
    def works(serves: _Serves) -> object:
        serves.model.answers = [
            _todo("in_progress"),
            _runs("echo noon > tides.txt && cat tides.txt"),
            _todo("completed"),
            said("It is in tides.txt."),
            said("High water"),  # the name of the chat
            said("At noon, as the file says."),
        ]
        with serves.page() as page:
            done = page.end()
        assert done["text"] == "It is in tides.txt."
        assert (serves.workspace / "tides.txt").read_text() == "noon\n"
        assert wait_until(lambda: len(serves.model.answers) == 1)
        again = serves.asks("When was it?", chat=page.chat)
        assert again["text"] == "At noon, as the file says."
        # The next request knows what the one before it did.
        assert b"cat tides.txt" in serves.model.asked[-1]
        return page.told(), again

    _in_both(tmp_path, works)


def _online(serves: _Serves) -> dict[str, Any]:
    """Have a request make a site, and return the event that ends it."""
    (serves.workspace / "tides").mkdir(parents=True, exist_ok=True)
    (serves.workspace / "tides" / "index.html").write_text(PAGE)
    serves.model.scope = allows("CHANGE", site="build")
    serves.model.answers = [
        called("browser_preview", path="tides/index.html"),
        called("site_manage", action="build", path="tides", title="Tides"),
        said("Your site is ready."),
        called("site_completion", complete=True) | {"content": None},
        said("Tides"),
    ]
    return serves.asks(SITE_WORDS)


def test_a_site_is_online_once_its_request_is_done(tmp_path: Path) -> None:
    def makes(serves: _Serves) -> object:
        done = _online(serves)
        text, _, receipt = done["text"].rpartition("\n\n")
        assert text.endswith("Your site is ready.")
        site = done["site"]
        assert receipt == f"[Open site]({SITE}{site['url']}) · private · revision 1"
        assert serves.gets(site["url"], "owner").text == PAGE
        assert serves.gets(site["url"]).status_code == 404
        assert wait_until(lambda: not serves.model.answers)

        def changes(words: str, **given: object) -> dict[str, Any]:
            key = site["url"].split("/")[2]
            scope = {"public_request": words} if given["action"] == "public" else {}
            serves.model.scope = allows("CHANGE", site=given["action"], **scope)
            serves.model.answers = [
                called("site_manage", "s", id=key, **given),
                said("Done."),
                called("site_completion", complete=True) | {"content": None},
            ]
            done = serves.asks(words, chat=serves.chat)
            serves.model.answers.clear()
            return done

        public = changes("Publish the site Tides for everybody.", action="public")
        assert public["site"] == site | {"visibility": "public", "revision": 2}
        assert serves.gets(site["url"]).text == PAGE
        stopped = changes("Take the site Tides offline.", action="stop")
        assert "site" not in stopped
        assert stopped["text"].endswith("Done.\n\n" + SAID["stopped"])
        assert serves.gets(site["url"]).status_code == 404
        return [public["site"]["revision"], stopped["text"]]

    _in_both(tmp_path, makes)


def test_a_site_waits_for_words_that_nobody_read(server: _Serves) -> None:
    (server.workspace / "tides").mkdir(parents=True)
    (server.workspace / "tides" / "index.html").write_text(PAGE)
    asked = threading.Event()
    adds = threading.Event()

    def comes(count: int) -> None:
        if count == 5:  # the check of the site, after the reply
            asked.set()
            adds.wait(20)

    server.model.scope = allows("CHANGE", site="build")
    server.model.answers = [
        called("browser_preview", path="tides/index.html"),
        called("site_manage", action="build", path="tides", title="Tides"),
        said("Your site is ready."),
        called("site_completion", complete=True) | {"content": None},
    ]
    with pytest.MonkeyPatch.context() as patch, server.page(SITE_WORDS) as page:
        patch.setattr(server.model, "comes", comes)
        started = page.until("started")
        assert asked.wait(20)
        added = server.posts("/api/steer", {"chat": started["id"], "message": "Not yet."})
        assert added["steered"], added
        adds.set()
        done = page.end()
    assert done["text"].endswith(SAID["waiting"])
    assert not server.gets("/api/sites", "owner").json()["sites"]


def test_a_site_that_changed_meanwhile_is_left_as_it_is(server: _Serves) -> None:
    site = _online(server)["site"]
    assert wait_until(lambda: not server.model.answers)
    key = site["url"].split("/")[2]
    renames = {"id": key, "title": "High water", "revision": site["revision"]}
    renamed: list[dict[str, Any]] = []

    def comes(_count: int) -> None:
        if len(server.model.answers) == 1:  # the change is staged
            renamed.append(server.posts("/api/sites/update", renames))

    server.model.scope = allows("CHANGE", site="stop")
    server.model.answers = [
        called("site_manage", "s", id=key, action="stop"),
        said("It is offline."),
    ]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(server.model, "comes", comes)
        done = server.asks("Take the site Tides offline.", chat=server.chat)
    assert renamed[0]["site"]["title"] == "High water"
    assert "This site changed." in done["text"]
    assert "site" not in done
    assert server.gets(site["url"], "owner").text == PAGE


def test_words_that_are_added_are_read(tmp_path: Path) -> None:
    def adds(serves: _Serves) -> object:
        serves.model.answers = [
            _runs("sleep 1.5; echo noon"),
            said("At noon, in feet."),
            said("Tides"),
        ]
        with serves.page() as page:
            started = page.until("started")
            page.until("step", kind="tool")
            assert serves.posts("/api/steer", {"chat": started["id"], "message": "In feet."})
            done = page.end()
        assert done["steered"] == 1
        assert b"In feet." in serves.model.asked[-2] + serves.model.asked[-1]
        chat = serves.gets(f"/api/chat?chat={page.chat}", "owner")
        assert "In feet." in chat.text
        return page.told()

    _in_both(tmp_path, adds)


def test_a_stop_ends_what_runs_and_the_next_request_knows(server: _Serves) -> None:
    server.model.answers = [_runs("echo begun > begun.txt; sleep 30; echo over > over.txt")]
    with server.page() as page:
        page.until("step", kind="tool")
        assert wait_until((server.workspace / "begun.txt").exists)
        began = time.monotonic()
        server.posts("/api/stop", {"request": page.request})
        assert page.end() == {
            "type": "stopped",
            "saved": True,
            "seq": page.events[-1]["seq"],
        }
    assert time.monotonic() - began < 10
    assert not (server.workspace / "over.txt").exists()
    server.model.answers = [said("I was stopped at begun.txt.")]
    assert wait_until(lambda: not server.side.site.chat.holds(server.profile))
    assert server.asks("How far were you?", chat=page.chat)["text"]
    assert b"begun.txt" in server.model.asked[-1]


@pytest.mark.parametrize(
    ("step", "told"),
    [
        # Nobody knows how far it came, whatever the model says.
        ("a command", "I couldn't confirm whether the action went through."),
        ("an answer", "It is done once."),
    ],
)
def test_a_request_goes_on_when_the_program_ends(tmp_path: Path, step: str, told: str) -> None:
    with _serving(tmp_path, rust=True) as server:
        front = server.side.front
        assert front is not None
        waits = threading.Event()

        def comes(count: int) -> None:
            if count == 3 and step == "an answer":
                waits.set()
                time.sleep(1)

        first = "echo once >> done.txt"
        slow = first + ("; sleep 30" if step == "a command" else "")
        server.model.answers = [_runs(slow), *(said("It is done once.") for _ in range(4))]
        with pytest.MonkeyPatch.context() as patch, server.page() as page:
            patch.setattr(server.model, "comes", comes)
            page.until("step", kind="tool")
            assert wait_until((server.workspace / "done.txt").exists)
            if step == "an answer":
                assert waits.wait(20)
            os.kill(front.pid, signal.SIGKILL)
        assert wait_until(lambda: not server.side.site.chat.holds(server.profile), 30)
        chat = server.gets(f"/api/chat?chat={page.chat}", "owner")
        assert chat.status_code == 200, chat.text
        assert (server.workspace / "done.txt").read_text() == "once\n"
        assert told in chat.json()["messages"][1]["content"]


def test_without_an_engine_a_page_hears_of_maintenance(server: _Serves) -> None:
    chat = server.side.site.chat
    assert chat.sandbox is not None
    chat.sandbox = replace(chat.sandbox, program=server.workspace / "nothing")
    assert server.asks()["error"] == MAINTENANCE
    assert not server.model.asked
