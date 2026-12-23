"""Whole requests of the page whose engine `jarvis-web` runs, beside those the Python server runs.

The page, the accounts, the sandboxes, the engine and its tools are the real ones. Only the model
server is a stand-in, with its answers in order.
"""

import json
import os
import signal
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, suppress
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any, Self, override

import httpx
import pytest
from front_program import needs_program
from front_sides import SITE, Side, post, serving
from test_webchat_turn_program import Strata, allows
from waiting import wait_until
from webchat_engine import Videos, called, engine_sandbox, said

from jarvis import contract
from jarvis.agent.constants import MAINTENANCE
from jarvis_host.personaprompt import browser_audience
from jarvis_host.webchat import front, turn_front
from jarvis_host.webchat.turn_front import FrontTurn
from jarvis_host.webchat.usage import Spent

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from pathlib import Path

    from jarvis_host.webchat.videos import VideoHost

pytestmark = needs_program
# What no two requests have in common.
CHANGES = {"id", "chat", "request", "sent", "timings", "seconds", "started_at", "at", "context"}
WORDS = "Write down when high water is."
SAID = contract.TEXTS["site_receipt"]
SITE_WORDS = "Make a site of the tides."
PAGE = "<!doctype html><title>Tides</title><p>High water at noon."


class _Page:
    """A page that sends a message and reads what comes of it."""

    def __init__(
        self, side: Side, who: str, words: str, request: str, more: dict[str, object]
    ) -> None:
        body = {"message": words, "request": request, "announce": True, **more}
        head, _, text = post("/api/send", body, who)(side).partition("\r\n\r\n")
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
    """A server with the page of `who`, a model and a workspace."""

    def __init__(self, side: Side, model: Strata, root: Path, who: str) -> None:
        self.side, self.model, self.who = side, model, who
        self.profile = side.kept[f"{who} profile"]
        self.workspace = root / "workspaces" / self.profile
        self.kept = root / "state" / "profiles" / self.profile
        self.sent = 0
        self.spent: list[Spent] = []  # what each request counts against the account
        side.site.chat.on_spent = self._spends
        self.chat = ""  # of the last request that was asked to its end

    def page(self, words: str = WORDS, **more: object) -> _Page:
        self.sent += 1
        return _Page(self.side, self.who, words, f"{self.sent:032x}", more)

    def asks(self, words: str = WORDS, **more: object) -> dict[str, Any]:
        """Send a message, and return the event that ends it."""
        with self.page(words, **more) as page:
            ended = page.end()
            self.chat = page.chat if len(page.events) > 1 else ""
            return ended

    def posts(self, path: str, body: object) -> dict[str, Any]:
        reply = self.side.send(post(path, body, self.who, extra="Connection: close\r\n")(self.side))
        return json.loads(reply.partition(b"\r\n\r\n")[2])

    def gets(self, path: str, who: str = "") -> httpx.Response:
        head = post(path, "", who)(self.side).partition("\r\n\r\n")[0]
        headers = dict(line.split(": ", 1) for line in head.split("\r\n")[1:])
        del headers["Content-Length"]
        return httpx.get(f"http://127.0.0.1:{self.side.port}{path}", headers=headers)

    def keeps(self, request: str) -> bool:
        """Whether the reply of a request is in its chat, also of one that a restart cut."""
        find = "SELECT 1 FROM turn_link WHERE request = ?"
        with closing(sqlite3.connect(self.kept / "chat.sqlite3")) as db:
            with suppress(sqlite3.OperationalError):  # no reply was ever kept
                return db.execute(find, [request]).fetchone() is not None
            return False

    def _spends(self, profile: str, spent: Spent) -> None:
        assert profile == self.profile
        self.spent.append(spent)

    def audit(self) -> list[str]:
        file = self.kept / "state" / "jarvis" / "audit.jsonl"
        return [json.loads(line)["event"] for line in file.read_text().splitlines()]


def _names_chats() -> bool:
    return any(thread.name == "jarvis-web-titles" for thread in threading.enumerate())


@contextmanager
def _serving(
    root: Path,
    *,
    who: str = "owner",
    videos: VideoHost | None = None,
    before: Side | None = None,
) -> Generator[_Serves]:
    with pytest.MonkeyPatch.context() as patch, Strata() as model:
        model.scope = allows("CHANGE")
        threading.Thread(target=model.serve_forever, daemon=True).start()
        sandbox = engine_sandbox(root)
        sandbox = replace(sandbox, setup=replace(sandbox.setup, videos=videos))
        patch.setattr(turn_front, "SCOPED", False)  # no systemd in a test
        patch.delattr(type(sandbox), "reply")  # only the program answers here
        state = root / "state"
        with serving(state, rust=True, model=model.model, sandbox=sandbox, before=before) as side:
            try:
                yield _Serves(side, model, root, who)
            finally:
                assert wait_until(lambda: not _names_chats())
        model.shutdown()


@pytest.fixture
def server(tmp_path: Path) -> Generator[_Serves]:
    with _serving(tmp_path) as serves:
        yield serves


def _kinds(events: list[dict[str, Any]]) -> list[str]:
    """What kinds of events a page heard, each once for as long as no other came."""
    kinds = [event.get("kind") or event["type"] for event in events]
    return [kind for kind, before in zip(kinds, ["", *kinds], strict=False) if kind != before]


# What a page hears of a call.
RAN = ("tool", "tool_done", "tool_detail")


def _todo(status: str) -> dict[str, Any]:
    return called("todo_write", todos=[{"content": "Write it", "status": status}])


def _runs(command: str) -> dict[str, Any]:
    return called("run_command", command=command)


def test_a_page_sees_how_a_request_works(server: _Serves) -> None:
    server.model.answers = [
        _todo("in_progress"),
        _runs("echo noon > tides.txt && cat tides.txt"),
        _todo("completed"),
        said("It is in tides.txt."),
        said("High water"),  # the name of the chat
        said("At noon, as the file says."),
    ]
    with server.page() as page:
        done = page.end()
    assert done["text"] == "It is in tides.txt."
    assert (server.workspace / "tides.txt").read_text() == "noon\n"
    assert wait_until(lambda: len(server.model.answers) == 1)
    again = server.asks("When was it?", chat=page.chat)
    assert again["text"] == "At noon, as the file says."
    # The next request knows what the one before it did.
    assert b"cat tides.txt" in server.model.asked[-1]
    assert _kinds(page.told()) == [
        *("run", "started", "thought", "context", "todos", "thought"),
        *(*RAN, "thought", "todos", "text", "done"),
    ]
    assert server.audit() == [
        *("request", "model_call", "tool_outcome"),  # the list of tasks
        *("model_call", "tool_call", "tool_outcome"),
        *("model_call", "tool_outcome", "model_call", "reply"),
        *("request", "model_call", "reply"),
    ]
    assert all(spent.prompt for spent in server.spent)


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


def _changed(
    serves: _Serves, site: dict[str, Any], words: str, *before: dict[str, Any], **given: object
) -> dict[str, Any]:
    """Have a request change the site after the calls `before`, and return its last event."""
    scope = {"public_request": words} if given["action"] == "public" else {}
    serves.model.scope = allows("CHANGE", site=given["action"], **scope)
    serves.model.answers = [
        *before,
        called("site_manage", "s", id=site["url"].split("/")[2], **given),
        said("Done."),
        called("site_completion", complete=True) | {"content": None},
    ]
    done = serves.asks(words, chat=serves.chat)
    serves.model.answers.clear()
    return done


def test_a_site_is_online_once_its_request_is_done(server: _Serves) -> None:
    done = _online(server)
    text, _, receipt = done["text"].rpartition("\n\n")
    assert text.endswith("Your site is ready.")
    site = done["site"]
    assert receipt == f"[Open site]({SITE}{site['url']}) · private · revision 1"
    assert server.gets(site["url"], "owner").text == PAGE
    assert server.gets(site["url"]).status_code == 404
    assert wait_until(lambda: not server.model.answers)

    public = _changed(server, site, "Publish the site Tides for everybody.", action="public")
    assert public["site"] == site | {"visibility": "public", "revision": 2}
    assert server.gets(site["url"]).text == PAGE
    stopped = _changed(server, site, "Take the site Tides offline.", action="stop")
    assert "site" not in stopped
    assert stopped["text"].endswith("Done.\n\n" + SAID["stopped"])
    assert server.gets(site["url"]).status_code == 404
    acts = ("model_call", "tool_call", "tool_result", "tool_outcome")
    changed = ("request", *acts, "model_call", "reply")
    assert server.audit() == ["request", *acts, *acts, "model_call", "reply", *changed, *changed]


def test_each_change_of_a_site_is_made_as_it_was_asked(server: _Serves) -> None:
    site = _online(server)["site"]
    assert wait_until(lambda: not server.model.answers)

    def shows(who: str = "") -> str | int:
        page = server.gets(site["url"], who)
        return page.text if page.status_code == 200 else page.status_code

    (server.workspace / "tides" / "index.html").write_text("Low water at six.")
    assert shows("owner") == PAGE
    looks = called("browser_preview", path="tides/index.html")
    built = _changed(server, site, "Update the site Tides.", looks, action="build", path="tides")
    assert built["site"] == site | {"revision": 2}
    assert shows("owner") == "Low water at six."
    _changed(server, site, "Publish the site Tides for everybody.", action="public")
    assert shows() == "Low water at six."
    private = _changed(server, site, "Hide the site Tides from the others.", action="private")
    assert private["site"] == site | {"revision": 4}
    assert (shows(), shows("owner")) == (404, "Low water at six.")
    back = _changed(server, site, "Put the last Tides back online.", action="rollback")
    assert back["site"] == site | {"revision": 5}
    assert shows("owner") == PAGE


def test_a_site_gets_another_name_and_comes_back_for_as_long_as_was_asked(server: _Serves) -> None:
    site = _online(server)["site"]
    assert wait_until(lambda: not server.model.answers)
    title = "High water"
    named = _changed(
        server, site, "Rename the site Tides to High water.", action="rename", title=title
    )
    assert named["site"] == site | {"revision": 2}

    with closing(sqlite3.connect(server.side.site.root / "sites.sqlite3")) as db, db:
        db.execute("UPDATE site SET expires = ?", (time.time() - 60,))
    assert server.gets(site["url"], "owner").status_code == 404
    began = time.time()
    again = _changed(
        server, site, "Put High water online for a day.", action="resume", ttl_hours=24
    )
    assert again["text"].endswith(f"[Open site]({SITE}{site['url']}) · private · revision 3")
    assert server.gets(site["url"], "owner").text == PAGE
    (row,) = server.gets("/api/sites", "owner").json()["sites"]
    assert (row["title"], row["revision"], row["live"]) == (title, 3, True)
    assert 23.9 * 3600 <= row["expires_at"] - began <= 24.1 * 3600


def _asks_of_a_site(
    serves: _Serves, words: str, action: str, key: str, reply: str, *, label: str = "CHANGE"
) -> dict[str, Any]:
    """Have the model change a site after words that only point at one; return the last event."""
    scope = {"public_request": words} if action == "public" else {}
    meant = {"site_meant": "unnamed", "site_words": "it"}
    serves.model.scope = allows(label, site=action, **meant, **scope)
    serves.model.answers = [
        called("site_manage", "l", action="list"),
        called("site_manage", "s", action=action, id=key),
        said(reply),
        called("site_completion", complete=True) | {"content": None},
    ]
    done = serves.asks(words, chat=serves.chat)
    serves.model.answers.clear()
    return done


def test_a_chat_goes_on_with_the_site_it_made(server: _Serves) -> None:
    """The words need not name it again, and mean no other of the account's sites."""

    first = _online(server)
    assert first["text"].startswith("Your site is ready.")  # one page with nothing left to try
    site = first["site"]["url"].split("/")[2]
    assert wait_until(lambda: not server.model.answers)
    (server.workspace / "boats").mkdir()
    (server.workspace / "boats" / "index.html").write_text(PAGE)
    other = server.posts("/api/sites/create", {"path": "boats", "title": "Boats"})["site"]["id"]
    asks = partial(_asks_of_a_site, server)
    asked = asks("Make it public.", "public", other, "Which one?")
    assert asked["text"] == "Sites made no change.\n\nWhich one?"
    before = len(server.model.asked)
    public = asks("Make it public.", "public", site, "Done.")
    # A look at the sites is no work that would end the request it asked about.
    assert any(b"answers_question" in said for said in server.model.asked[before:])
    assert (public["site"]["visibility"], public["site"]["revision"]) == ("public", 2)
    stopped = asks("Take it offline.", "stop", site, "Done.", label="COMMAND")
    assert stopped["text"].endswith(SAID["stopped"])
    gone = asks("Make it public.", "public", site, "Which one?")
    assert "site" not in gone
    unsure = "Sites made no change. Final verification is incomplete."
    assert gone["text"] == f"Which one?\n\n{unsure}"


def test_a_chat_that_made_something_since_opens_no_older_site(server: _Serves) -> None:
    site = _online(server)["site"]["url"].split("/")[2]
    assert wait_until(lambda: not server.model.answers)
    server.model.scope = allows("CHANGE")
    server.model.answers = [called("write_file", path="notes.md", content="T"), said("Saved.")]
    server.asks("Save a note.", chat=server.chat)
    assert (server.workspace / "notes.md").is_file()
    asked = _asks_of_a_site(server, "Make it public.", "public", site, "Which one?")
    assert "site" not in asked
    assert asked["text"] == "Sites made no change.\n\nWhich one?"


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


def test_words_that_are_added_are_read(server: _Serves) -> None:
    server.model.answers = [
        _runs("sleep 1.5; echo noon"),
        said("At noon, in feet."),
        said("Tides"),
    ]
    with server.page() as page:
        started = page.until("started")
        page.until("step", kind="tool")
        assert server.posts("/api/steer", {"chat": started["id"], "message": "In feet."})
        done = page.end()
    assert done["steered"] == 1
    assert b"In feet." in server.model.asked[-2] + server.model.asked[-1]
    chat = server.gets(f"/api/chat?chat={page.chat}", "owner")
    assert "In feet." in chat.text
    assert _kinds(page.told()) == [
        *("run", "started", "thought", "context", *RAN),
        *("steered", "text", "done"),
    ]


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
    with _serving(tmp_path) as server:
        running = server.side.front
        assert running is not None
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
            os.kill(running.pid, signal.SIGKILL)
        assert wait_until(lambda: server.keeps(page.request), 30)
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


def test_without_the_program_nothing_is_answered_and_what_was_cut_waits_for_it(
    server: _Serves, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(front, "CRASHES", 1)
    assert server.side.front is not None
    server.model.answers = [_runs("echo begun > begun.txt; sleep 30")]
    with server.page() as page:
        page.until("step", kind="tool")
        assert wait_until((server.workspace / "begun.txt").exists)
        os.kill(server.side.front.pid, signal.SIGKILL)
    assert wait_until(lambda: server.side.site.chat.keeper is None)
    asked = len(server.model.asked)
    assert server.asks("When was it?")["error"] == MAINTENANCE
    assert len(server.model.asked) == asked
    # It goes on once the program runs again.
    kept = server.side.site.root / "runs" / server.profile

    def waiting() -> list[str]:
        return [file.stem.split(".")[1] for file in kept.glob("*.json")]

    # The file of a request goes just after its page heard the end.
    assert wait_until(lambda: waiting() == [page.request]), waiting()
    assert not server.keeps(page.request)


@pytest.mark.parametrize("by", ["request", "chat"])
def test_what_was_cut_can_be_stopped_while_the_program_is_away(tmp_path: Path, by: str) -> None:
    with _serving(tmp_path) as server, pytest.MonkeyPatch.context() as patch:
        patch.setattr(front, "CRASHES", 1)
        assert server.side.front is not None
        server.model.answers = [_runs("echo begun > begun.txt; sleep 30")]
        with server.page() as page:
            page.until("step", kind="tool")
            assert wait_until((server.workspace / "begun.txt").exists)
            os.kill(server.side.front.pid, signal.SIGKILL)
        assert wait_until(lambda: server.side.site.chat.keeper is None)
        named = {"request": page.request} if by == "request" else {"chat": page.chat}
        assert server.posts("/api/stop", {"chat": "f" * 32}) == {"stopped": False}
        assert server.posts("/api/stop", named) == {"stopped": True}
        kept = server.side.site.root / "runs" / server.profile
        assert not list(kept.glob("*.stop")), "it is no stop of a message that may still come"
    with _serving(tmp_path, before=server.side) as again:
        # The next program does not go on with it, and its chat says so.
        assert wait_until(lambda: not list(kept.iterdir())), list(kept.iterdir())
        assert again.keeps(page.request)
        assert not again.model.asked
        chat = again.gets(f"/api/chat?chat={page.chat}", "owner").json()
        assert chat["messages"][1]["stopped"] is True


# Nobody has such a host, and no server is asked for one.
SENDS = "curl -sS --max-time 20 https://harbour.invalid/x"
REFUSES = called("verdict", "v", verdict=next(iter(contract.filters()))) | {"content": None}


def _judged(serves: _Serves) -> int:
    """How often the model was asked whether that command may reach its host."""
    return sum(b"that contacts harbour.invalid" in asked for asked in serves.model.asked)


def test_an_account_has_its_own_files_filter_and_limits(tmp_path: Path) -> None:
    with _serving(tmp_path, who="tester") as server:
        side = server.side
        owners = server.workspace.with_name(side.kept["owner profile"])
        owners.mkdir(parents=True)
        (owners / "ledger.txt").write_text("the owner's own")
        server.workspace.mkdir()
        (server.workspace / "tides.txt").write_text("noon")
        others = f"{owners}/ledger.txt {server.kept.with_name(owners.name)}"
        (server.workspace / "where.txt").write_text(others)
        server.model.answers = [
            _runs("ls; for one in $(cat where.txt); do ls -R $one 2>/dev/null || echo no; done"),
            _runs(SENDS),
            REFUSES,
            REFUSES,
            said("It is noon."),
            said("Tides"),
        ]
        with server.page("Read my tides, and look at the harbour.") as page:
            assert page.end()["text"].endswith("It is noon.")
        assert _judged(server) == 2
        assert wait_until(lambda: not server.model.answers)
        asked = b"".join(server.model.asked).decode()
        assert "tides.txt" in asked
        assert "no\\nno" in asked
        assert browser_audience(owner=False) in asked
        assert browser_audience(owner=True) not in asked
        assert [file.name for file in owners.iterdir()] == ["ledger.txt"]
        assert not list(server.kept.with_name(owners.name).iterdir())
        # What it used is its own, and so is the end of it.
        usage = side.site.usage_store()
        usage.record(server.profile, Spent(10**9, 0, 0), channel="web")
        refused = server.asks("And tomorrow?")
        assert "limit" in refused["error"]
        assert len(server.model.asked) == asked.count('"model":')
        assert _kinds(page.told()) == [
            *("run", "started", "thought", "context", *RAN, "thought", *RAN),
            *("text", "done"),
        ]


@pytest.mark.parametrize("when", ["it begins", "it goes on"])
def test_only_who_is_the_owner_when_the_engine_begins_has_the_owners_web(
    tmp_path: Path, when: str
) -> None:
    with _serving(tmp_path) as server, pytest.MonkeyPatch.context() as patch:
        running = server.side.front
        assert running is not None
        waits = threading.Event()

        def ends() -> None:
            with closing(sqlite3.connect(server.side.store.file)) as db, db:
                assert db.execute("UPDATE email_access SET owner = 0 WHERE owner").rowcount == 1

        def comes(count: int) -> None:
            if count == 3 and when == "it goes on":
                waits.set()
                time.sleep(1)

        tells = FrontTurn.server

        def tell(*args: Any) -> dict[str, object]:  # ruff: ignore[any-type] - passed on
            if when == "it begins":
                ends()  # the worker was told already whose request it is
            return tells(*args)

        patch.setattr(FrontTurn, "server", tell)
        patch.setattr(server.model, "comes", comes)
        first = [_runs("echo noon"), said("Nobody hears this.")] if when == "it goes on" else []
        server.model.answers = [*first, _runs(SENDS), REFUSES, REFUSES, said("It is noon.")]
        server.model.answers.append(said("Tides"))
        with server.page("Look at the harbour.") as page:
            if when == "it goes on":
                assert waits.wait(20)
                ends()
                os.kill(running.pid, signal.SIGKILL)
            else:
                assert page.end()["text"].endswith("It is noon.")
        assert wait_until(lambda: server.keeps(page.request), 30)
        assert _judged(server) == 2


def test_a_video_is_watched_and_its_pictures_are_seen(tmp_path: Path) -> None:
    with _serving(tmp_path, who="tester", videos=Videos()) as server:
        server.side.site.chat.vision = True
        server.workspace.mkdir(parents=True)
        (server.workspace / "harbour.mp4").write_bytes(b"\0")
        server.model.answers = [
            called("watch_video", source="/workspace/harbour.mp4", start=5),
            called("verdict", "v", verdict="allow") | {"content": None},
            said("It is full at noon."),
            said("Harbour"),
        ]
        with server.page("When is the harbour full in harbour.mp4?") as page:
            assert page.end()["text"] == "It is full at noon."
        assert wait_until(lambda: not server.model.answers)
        assert server.side.site.chat.sandbox is not None
        videos = server.side.site.chat.sandbox.setup.videos
        assert isinstance(videos, Videos)
        assert [(call["source"], call["start"]) for call in videos.asked] == [
            ("/workspace/harbour.mp4", 5)
        ]
        assert videos.places == [server.workspace]
        seen = next(asked for asked in server.model.asked if b"The harbour is full" in asked)
        assert b"data:image/" in seen
        assert _kinds(page.told()) == [
            *("run", "started", "thought", "context", *RAN, "text", "done"),
        ]


def test_a_stop_ends_the_video_that_is_watched(tmp_path: Path) -> None:
    class Long(Videos):
        begun = threading.Event()
        ended = threading.Event()

        @override
        def answer(self, asked: object, workspace: Path, cancelled: Callable[[], bool]) -> Any:
            self.begun.set()
            if wait_until(cancelled, 20):
                self.ended.set()
            return super().answer(asked, workspace, cancelled)

    videos = Long()
    with _serving(tmp_path, videos=videos) as server:
        server.model.answers = [called("watch_video", source="https://a.example/tides")]
        with server.page("Watch https://a.example/tides for me.") as page:
            page.until("started")
            assert videos.begun.wait(20)
            server.posts("/api/stop", {"request": page.request})
            assert page.end()["type"] == "stopped"
        assert videos.ended.wait(5)


@pytest.mark.parametrize(
    ("was", "says"),
    [
        ("ready", contract.TEXTS["site_check"]["incomplete"]),
        # From here on nobody knows how it ended.
        ("claimed", SAID["unconfirmed"]),
        ("made", SAID["unconfirmed"]),
    ],
)
def test_a_change_of_a_site_that_a_restart_cut_is_not_made_again(
    tmp_path: Path, was: str, says: str
) -> None:
    """Whoever began the change is gone before it said how that went, and the reply says so."""
    with _serving(tmp_path) as server, pytest.MonkeyPatch.context() as patch:
        site = _online(server)["site"]
        assert wait_until(lambda: not server.model.answers)
        running, key = server.side.front, site["url"].split("/")[2]
        assert running is not None
        waits = threading.Event()

        def comes(_count: int) -> None:
            if len(server.model.answers) == 3 and not waits.is_set():  # the change is staged
                waits.set()
                time.sleep(1)

        patch.setattr(server.model, "comes", comes)
        server.model.scope = allows("CHANGE", site="stop")
        server.model.answers = [
            called("site_manage", "s", id=key, action="stop"),
            *(said("It is offline.") for _ in range(3)),
        ]
        with server.page("Take the site Tides offline.", chat=server.chat) as page:
            page.until("started")
            assert waits.wait(20)
            if was == "made":
                stops = {"id": key, "revision": site["revision"]}
                assert server.posts("/api/sites/delete", stops) == {"deleted": True}
            with closing(sqlite3.connect(server.side.site.root / "sites.sqlite3")) as db, db:
                claims = "UPDATE site_turn SET claimed = ? WHERE run = ?"
                assert db.execute(claims, [was != "ready", page.request]).rowcount == 1
            os.kill(running.pid, signal.SIGKILL)
        assert wait_until(lambda: server.keeps(page.request), 30)
        told = server.gets(f"/api/chat?chat={server.chat}", "owner").json()["messages"][-1]
        assert told["content"].endswith("It is offline.\n\n" + says)
        rows = server.gets("/api/sites", "owner").json()["sites"]
        assert [row["revision"] for row in rows] == ([] if was == "made" else [site["revision"]])
        assert server.gets(site["url"], "owner").status_code == (404 if was == "made" else 200)


def _makes_a_site(server: _Serves, comes: Callable[[], None]) -> pytest.MonkeyPatch:
    """Have the next request make a site. `comes` is called as it is asked whether all is done."""
    (server.workspace / "tides").mkdir(parents=True)
    (server.workspace / "tides" / "index.html").write_text(PAGE)
    server.model.scope = allows("CHANGE", site="build")
    server.model.answers = [
        called("browser_preview", path="tides/index.html"),
        called("site_manage", action="build", path="tides", title="Tides"),
        said("Your site is ready."),
        called("site_completion", complete=True) | {"content": None},
        said("Tides"),
    ]
    patch = pytest.MonkeyPatch()
    patch.setattr(server.model, "comes", lambda count: comes() if count == 5 else None)
    return patch


def _memory(server: _Serves) -> dict[str, Any]:
    """What the next request is told of the last one."""
    with closing(sqlite3.connect(server.kept / "chat.sqlite3")) as db:
        last = "SELECT snapshot FROM turn_memory ORDER BY turn DESC"
        return json.loads(db.execute(last).fetchone()[0])


def test_a_reply_stays_when_nobody_knows_how_its_site_ended(tmp_path: Path) -> None:
    with _serving(tmp_path) as server:

        def breaks() -> None:
            with closing(sqlite3.connect(server.side.site.root / "sites.sqlite3")) as db, db:
                db.execute("DROP TABLE site_turn")

        patch = _makes_a_site(server, breaks)
        with server.page(SITE_WORDS) as page:
            done = page.end()
        patch.undo()
        assert done["type"] == "done", done
        assert done["text"].endswith("Your site is ready.\n\n" + SAID["unconfirmed"])
        # The next request knows what this one did and where its text came from.
        assert "unfinished" not in _memory(server)
        assert wait_until(lambda: not server.model.answers)


def test_no_site_is_made_for_a_request_that_nobody_follows(tmp_path: Path) -> None:
    with _serving(tmp_path) as server:
        keepers: list[Any] = []
        follows = FrontTurn.reply

        def reply(turn: FrontTurn, *args: Any, **more: Any) -> str:  # ruff: ignore[any-type] - passed on
            keepers.append(turn.front)
            return follows(turn, *args, **more)

        sites = sqlite3.connect(server.side.site.root / "sites.sqlite3", check_same_thread=False)

        def holds() -> None:
            sites.execute("BEGIN IMMEDIATE")  # the change waits for this
            threading.Thread(target=leaves).start()

        def leaves() -> None:
            time.sleep(1.5)  # by now the reply is done
            keepers[0].say("over", timings=None, failed="KeyError")
            time.sleep(0.5)
            sites.rollback()

        patch = _makes_a_site(server, holds)
        patch.setattr(FrontTurn, "reply", reply)
        with closing(sites), server.page(SITE_WORDS) as page:
            page.until("started")
            assert wait_until(lambda: not server.side.site.chat.holds(server.profile), 30)
        patch.undo()
        assert not server.gets("/api/sites", "owner").json()["sites"]


def test_a_stop_after_a_site_was_made_does_not_hide_it(tmp_path: Path) -> None:
    with _serving(tmp_path) as server, pytest.MonkeyPatch.context() as patch:
        ends = FrontTurn.reply

        def reply(turn: FrontTurn, *args: Any, **more: Any) -> str:  # ruff: ignore[any-type] - passed on
            told = ends(turn, *args, **more)
            server.posts("/api/stop", {"request": page.request})
            assert wait_until(more["cancelled"])
            return told

        patch.setattr(FrontTurn, "reply", reply)
        made = _makes_a_site(server, lambda: None)
        with server.page(SITE_WORDS) as page:
            assert page.end()["type"] == "stopped"
        made.undo()
        server.model.answers.clear()
        site = server.gets("/api/sites", "owner").json()["sites"][0]
        chat = server.gets(f"/api/chat?chat={page.chat}", "owner").json()["messages"][-1]
        assert chat["content"].endswith(f"[Open site]({SITE}{site['url']}) · private · revision 1")
        assert site["url"] in _memory(server)["reply"]
