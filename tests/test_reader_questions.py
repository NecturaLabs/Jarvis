"""What `jarvis-reader` answers the requests of the user of this PC: pages and a browser."""

from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from test_web_browser import FakeAgentBrowser
from test_web_browser import Page as Shown

from jarvis.config import FilesConfig
from jarvis.web.page import PageError, PageReader, hidden_parts, page_of
from jarvis_host.reader import __main__ as entry
from jarvis_host.reader import browsing, questions
from jarvis_host.reader.browsing import Browsing
from jarvis_host.reader.lookups import LookUps
from jarvis_host.reader.pages import Pages
from jarvis_host.reader.questions import hear_whole, say_whole
from jarvis_host.speechproc.wire import MAX_BYTES, GarbledError, Wire
from jarvis_host.web import inspection

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from pathlib import Path

    from jarvis.web.page import Body, Hidden, Page

OPEN: list[socket.socket] = []  # each test's own ends, closed after it
URL = "https://tides.example/table"
HTML = b"<html><head><title>Tides</title></head><body><p>High water is at noon today.</p></body>"
FIELD = {"e1": {"role": "textbox", "name": "Search"}, "e2": {"role": "link", "name": "More"}}


class _Pages(Pages):
    """Reads pages in this process."""

    @override
    def page(self, body: Body, stopped: Callable[[], bool]) -> Page:
        return page_of(body)

    @override
    def hidden(self, html: str, name_chars: int, stopped: Callable[[], bool]) -> Hidden:
        return hidden_parts(html, name_chars)


def _pair() -> tuple[Wire, socket.socket]:
    ours, theirs = socket.socketpair()
    OPEN.append(ours)
    return Wire(ours), theirs


def _wires() -> tuple[Wire, Wire]:
    ours, theirs = _pair()
    OPEN.append(theirs)
    return ours, Wire(theirs)


class _Asker:
    """The program's end: asks one thing, and talks on about it."""

    def __init__(self, ups: LookUps, question: dict[str, Any]) -> None:
        self.line, theirs = _pair()
        answer = entry.ANSWERS[question["what"]]
        self.answering = threading.Thread(
            target=answer, args=(ups, {"request": "1a2b3c4d", **question}, theirs), daemon=True
        )
        self.answering.start()

    def heard(self) -> tuple[dict[str, Any], bytes]:
        return hear_whole(self.line, 10)

    def told(self, **words: object) -> tuple[dict[str, Any], bytes]:
        say_whole(self.line, {"left": 90, **words})
        return self.heard()

    def leaves(self) -> None:
        self.line.close()
        self.answering.join(10)
        assert not self.answering.is_alive()


@pytest.fixture(name="agent")
def _agent(monkeypatch: pytest.MonkeyPatch) -> FakeAgentBrowser:
    agent = FakeAgentBrowser(Shown(URL, text="Built by scripts.", refs=dict(FIELD)))

    def runs(argv: Sequence[str], *, stopped: object = None, **more: Any) -> str:  # ruff: ignore[any-type] - as `FakeAgentBrowser`
        del stopped
        return agent(argv, **more)

    monkeypatch.setattr(browsing, "run_program", runs)
    return agent


@pytest.fixture(name="ups")
def _ups(tmp_path: Path) -> Generator[LookUps]:
    pages = _Pages()
    yield LookUps(pages, browsing=Browsing("/bin/agent-browser", tmp_path / "browser", pages))
    pages.close()
    while OPEN:
        OPEN.pop().close()


def _browser(ups: LookUps, preview: object = None) -> _Asker:
    return _Asker(ups, {"what": "browser", "idle": 60, "preview": preview})


@pytest.mark.usefixtures("ups")  # which closes what is open
def test_a_whole_message_is_told_in_pieces_and_a_wrong_one_is_none() -> None:
    ours, theirs = _wires()
    words, data = {"text": "ä" * MAX_BYTES}, bytes(MAX_BYTES + 5)
    says = threading.Thread(target=say_whole, args=(ours, words, data))
    says.start()
    assert hear_whole(theirs, 10) == (words, data)
    says.join()
    say_whole(ours, {"text": "half \ud83d"})
    assert hear_whole(theirs, 10)[0] == {"text": "half \ufffd"}
    for sizes, piece in (([1, -1], b""), ([2**40, 0], b""), ([1, 1], b"abc"), ("x", b"")):
        ours, theirs = _wires()
        ours.send({"sizes": sizes})
        ours.send({}, piece)
        with pytest.raises(GarbledError):
            hear_whole(theirs, 10)


def test_a_page_that_was_fetched_gets_its_words(ups: LookUps) -> None:
    asked = {"what": "page", "url": URL, "kind": "text/html", "content_type": "text/html"}
    asker = _Asker(ups, asked)
    say_whole(asker.line, {}, HTML)
    page = asker.heard()[0]["page"]
    assert (page["url"], page["title"]) == (URL, "Tides")
    assert "High water is at noon today." in page["text"]
    asker = _Asker(ups, asked)
    say_whole(asker.line, {}, b"<html><body></body></html>")
    unread = asker.heard()[0]["unread"]
    assert (unread["kind"], unread["status"]) == ("no_text", 0)


@pytest.mark.parametrize("why", ["", "no"])
def test_a_page_the_program_cannot_fetch_asks_before_each_redirect(
    monkeypatch: pytest.MonkeyPatch, ups: LookUps, why: str
) -> None:
    def picture(_self: PageReader, url: str, *, refuse: Callable[[str], bool]) -> bytes:
        if refuse("https://gulls.example/"):
            raise PageError("refused earlier")
        return url.encode()

    monkeypatch.setattr(PageReader, "picture", picture)
    asker = _Asker(ups, {"what": "fetch", "url": URL, "picture": True})
    assert asker.line.receive(10)[0] == {"reaches": ["https://gulls.example/"]}
    asker.line.send({"why": [why]})
    assert asker.heard() == (({"why": "refused earlier"}, b"") if why else ({}, URL.encode()))


def test_a_page_is_read_in_a_browser_that_is_gone_after_it(
    ups: LookUps, agent: FakeAgentBrowser, tmp_path: Path
) -> None:
    said, _ = _Asker(ups, {"what": "browse", "url": URL, "left": 90}).heard()
    assert said["page"]["text"] == "Built by scripts."
    assert agent.calls[-1][0][-1] == "close"
    assert not list((tmp_path / "browser").iterdir())
    agent.calls.clear()
    # With no time left in the request nothing is started.
    said, _ = _Asker(ups, {"what": "browse", "url": URL, "left": 5}).heard()
    assert "no time left" in said["unread"]["words"]
    assert not agent.calls


def test_a_browser_stays_open_for_its_talk(
    ups: LookUps, agent: FakeAgentBrowser, tmp_path: Path
) -> None:
    asker = _browser(ups)
    assert asker.heard()[0] == {"address": ""}
    assert asker.told(do="view")[0] == {"view": None}
    view = asker.told(do="open", url=URL)[0]["view"]
    assert (view["url"], view["text"]) == (URL, "Built by scripts.")
    assert ["e1", "textbox", "Search"] in view["elements"]
    assert asker.told(do="input_type", ref="e1")[0] == {"type": ""}
    expect = ["e1", "textbox", "Search"]
    typed = {"expect": expect, "page": URL, "text": "low water", "submit": True}
    assert "view" in asker.told(do="fill", **typed, password=False)[0]
    assert ["fill", "@e1", "--", "low water"] in agent.calls[-1][1]
    failed = asker.told(do="fill", **typed, password=True)[0]
    assert failed["kind"] == "failed"
    assert asker.told(do="click", expect=["e9", "button", "x"], page=URL, goes_to=None)[0] == {
        "failed": "the page changed since; look at it again before acting",
        "kind": "failed",
    }
    said, data = asker.told(do="screenshot", part=1)
    assert (said["urls"], data) == ([URL, URL], agent.shot)
    agent.fail = "wait"
    clicked = asker.told(do="click", expect=expect, page=URL, goes_to=None)[0]
    assert clicked["kind"] == "uncertain"
    asker.leaves()
    assert agent.calls[-1][0][-1] == "close"
    assert not list((tmp_path / "browser").iterdir())


def test_a_browser_does_nothing_once_its_request_has_no_time(
    ups: LookUps, agent: FakeAgentBrowser
) -> None:
    asker = _browser(ups)
    asker.heard()
    assert "no time left" in asker.told(do="open", url=URL, left=20)[0]["failed"]
    assert not agent.calls
    assert "view" in asker.told(do="open", url=URL, left=60)[0]
    asker.leaves()


@pytest.mark.parametrize(("path", "is_there"), [("built/site", True), ("other", False)])
def test_a_preview_serves_only_what_may_be_written(
    ups: LookUps, agent: FakeAgentBrowser, tmp_path: Path, path: str, *, is_there: bool
) -> None:
    for name in ("built/site", "other", "work"):
        (tmp_path / name).mkdir(parents=True)
        (tmp_path / name / "index.html").write_bytes(HTML)
    files = FilesConfig(write_roots=["~/built"], workspace=str(tmp_path / "work"))
    asker = _browser(
        ups,
        {
            "path": str(tmp_path / path),
            "files": files.model_dump(mode="json"),
            "sandbox": False,
            "home": str(tmp_path),
            "protected": [],
            "workspace": False,
            "whole": False,
            "root": str(tmp_path / "preview"),
        },
    )
    said, _ = asker.heard()
    if is_there:
        assert said["address"].startswith("http://127.0.0.1:")
        assert "view" in asker.told(do="open", url=said["address"])[0]
        assert "only the project" in asker.told(do="open", url=URL)[0]["failed"]
        asker.leaves()
        assert agent.calls[-1][0][-1] == "close"
    else:
        assert said["kind"] == "refused"


@pytest.mark.parametrize("whole", [True, False])
def test_a_whole_workspace_is_a_page_only_where_there_is_nothing_else(
    ups: LookUps,
    agent: FakeAgentBrowser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    whole: bool,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "index.html").write_bytes(HTML)
    asker = _browser(
        ups,
        {
            "path": str(work),
            "files": FilesConfig(workspace=str(work)).model_dump(mode="json"),
            "sandbox": False,
            "home": str(tmp_path),
            "protected": [],
            "workspace": True,
            "whole": whole,
            "root": str(tmp_path / "preview"),
        },
    )
    said, _ = asker.heard()
    if not whole:
        assert "failed" in said
        return
    page = said["address"]
    assert "view" in asker.told(do="open", url=page)[0]
    answer = agent.result_of

    def measured(command: list[str]) -> dict[str, Any]:
        told = {
            inspection.OBSERVE: {"result": {"status": 200, "y": 40}},
            "console": {"messages": [{"type": "warning", "text": "slow"}]},
            "errors": {"errors": []},
        }
        return told.get(command[-1]) or answer(command)

    monkeypatch.setattr(agent, "result_of", measured)
    seen = asker.told(do="observe")[0]
    assert (seen["state"]["y"], seen["state"]["errors"]) == (40, ["slow"])
    assert isinstance(seen["build"], str)
    wheel = [["mouse", "wheel", "40", "0"]]
    assert "view" in asker.told(do="act", commands=wheel, page=page)[0]
    assert wheel[0] in agent.commands()
    moved = asker.told(do="act", commands=wheel, page=page + "other")[0]
    assert moved["failed"] == "Open the preview again before acting."
    asker.leaves()


def test_a_fault_is_logged_without_its_words(
    monkeypatch: pytest.MonkeyPatch, ups: LookUps, caplog: pytest.LogCaptureFixture
) -> None:
    def breaks(*_: object) -> None:
        raise RuntimeError("words of a page")

    monkeypatch.setattr(questions, "hear_whole", breaks)
    asker = _Asker(ups, {"what": "page", "url": URL, "kind": "", "content_type": ""})
    asker.answering.join(10)
    assert "RuntimeError at test_reader_questions.py:" in caplog.text
    assert "words of a page" not in caplog.text


@pytest.mark.parametrize("what", ["look_up", "page"])
def test_several_threads_may_ask_at_once_whether_the_program_left(what: str) -> None:
    line, theirs = _pair()
    found, faults = list[bool](), list[Exception]()

    def asks(stopped: Callable[[], bool]) -> dict[str, Any]:
        def often() -> None:
            try:
                found.extend([stopped() for _ in range(3000)])
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - for the test's own thread
                faults.append(exc)

        for _ in range(2):  # while the program waits, and once it left
            threads = [threading.Thread(target=often) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            line.close()
        return {}

    ups = SimpleNamespace(look_up=lambda *about: asks(about[-1]))
    if what == "look_up":
        question = {"name": "web_read", "args": {}, "judged": False, "profile": "p"}
        answer = entry.look_up
    else:
        question = {}

        def looks(_ups: LookUps, _question: dict[str, Any], talk: Any) -> None:  # ruff: ignore[any-type] - the module's own class
            asks(talk.stopped)

        answer = questions.answers(looks)
    answer(cast("Any", ups), {"request": "1a2b3c4d", **question}, theirs)

    assert not faults
    assert found == [False] * 12_000 + [True] * 12_000


def test_a_stop_ends_a_browser_at_once(ups: LookUps, monkeypatch: pytest.MonkeyPatch) -> None:
    waits = threading.Event()

    def runs(
        argv: Sequence[str], *, stopped: Callable[[], bool] = lambda: False, **_: object
    ) -> str:
        if argv[-1] != "close":
            waits.set()
            while not stopped():
                time.sleep(0.01)
        return "[]"

    monkeypatch.setattr(browsing, "run_program", runs)
    asker = _browser(ups)
    asker.heard()
    say_whole(asker.line, {"do": "open", "url": URL, "left": 90})
    assert waits.wait(10)
    asker.leaves()
