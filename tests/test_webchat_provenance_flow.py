"""Run follow-up web requests through fresh browser workers."""

import contextlib
import io
import json
import sys
from typing import TYPE_CHECKING, cast

import httpx
import pytest
from PIL import Image

from jarvis.config import ModelConfig
from jarvis.model import ModelError, StrataModel
from jarvis.pictures import Picture
from jarvis.web.page import Page, PageReader
from jarvis_host.media import watch
from jarvis_host.web.ops import Found
from jarvis_host.web.searxng import Hit, ImageHit, Searched, Searxng
from jarvis_host.webchat import sandbox, worker
from jarvis_host.webchat import worker as worker_module
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.web_state import WebTurn, restore_web_state, snapshot_web_state
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path


pytestmark = pytest.mark.usefixtures("model_turns_granted")


@pytest.fixture
def model_turns_granted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Grant each model call its turn at once, as the server does with nobody else waiting."""

    @contextlib.contextmanager
    def granted(_turns: object) -> Generator[None]:
        yield

    monkeypatch.setattr(worker_module.ModelTurns, "__call__", granted)


_PAGE = "https://example.com/source"
_PASTED = "https://example.com/typed?proof=do-not-store-this"


def _strata(*actions: tuple[str, dict[str, object]]) -> StrataModel:
    calls = list(actions)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture", "status": {"value": "loaded"}}]}
            )
        if calls:
            operation, args = calls.pop(0)
            call = {
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": operation, "arguments": json.dumps(args)},
            }
            delta: dict[str, object] = {"tool_calls": [call]}
            reason = "tool_calls"
        else:
            delta = {"content": "Done."}
            reason = "stop"
        if not json.loads(request.content).get("stream"):
            return httpx.Response(
                200, json={"choices": [{"message": delta, "finish_reason": reason}]}
            )
        chunk = {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        return httpx.Response(200, content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )


def _run_worker(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    web_turn: WebTurn,
    *actions: tuple[str, dict[str, object]],
    request: str = "Read the earlier source.",
    **more: object,
) -> None:
    model = _strata(*actions)
    stdin = {
        "model": model.config.model_dump(mode="json"),
        "key": "fixture",
        "words": request,
        "history": [
            {"role": "user", "content": "Earlier request."},
            {
                "role": "assistant",
                "content": f"An unrelated page mentioned {_PAGE}?invented=1.",
            },
        ],
        "shell": False,
        "web_state": web_turn.previous,
        "web": True,
        **more,
    }
    monkeypatch.setattr(worker, "StrataModel", lambda *_a, **_k: model)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(stdin)))
    monkeypatch.setattr(watch, "RELAY", None)  # main sets it for its process
    monkeypatch.setattr(worker, "shut_web", lambda _why: None)  # and shuts it for its commands
    worker.main()
    events = sandbox.WorkerEvents(lambda _text: None, None, web_turn)
    assert [events.accept(line.encode()) for line in capsys.readouterr().out.splitlines()][-1]


@pytest.mark.parametrize("web", [None, False, "yes", 1])
def test_a_worker_that_is_not_told_so_has_no_web(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], web: object
) -> None:
    left: list[object] = []
    monkeypatch.setattr(Searxng, "find", lambda *asked, **_k: left.append(asked))
    monkeypatch.setattr(PageReader, "read", lambda *asked, **_k: left.append(asked))
    turn = WebTurn()
    _run_worker(monkeypatch, capsys, turn, ("web_search", {"query": "herons"}), web=web)
    _run_worker(monkeypatch, capsys, turn, ("web_read", {"url": _PAGE}), web=web)
    assert not left


def test_a_fresh_worker_can_read_the_previous_turns_search_result_by_number(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reads: list[str] = []

    def read(_reader: PageReader, url: str, **_kwargs: object) -> Page:
        reads.append(url)
        return Page(url, "Fixture", "A real source for this test.")

    monkeypatch.setattr(
        Searxng, "find", lambda *_a, **_k: Searched([Hit("Fixture", _PAGE, "Summary")], [])
    )
    monkeypatch.setattr(PageReader, "read", read)
    first = WebTurn()
    _run_worker(monkeypatch, capsys, first, ("web_search", {"query": "Find the original."}))
    assert first.current is not None
    _run_worker(monkeypatch, capsys, WebTurn(first.current), ("web_read", {"result": 1}))
    _run_worker(monkeypatch, capsys, WebTurn(), ("web_read", {"url": _PAGE}))
    _run_worker(
        monkeypatch, capsys, WebTurn(first.current), ("web_read", {"url": f"{_PAGE}?invented=1"})
    )
    # The search reads its first result ahead (#163), in its own worker, which keeps no page for
    # the next turn's; the read by number reads it again, and each fresh worker reads the two
    # addresses no search in it returned.
    assert reads == [_PAGE, _PAGE, _PAGE, f"{_PAGE}?invented=1"]


def test_an_exact_link_typed_and_read_by_the_user_is_remembered_without_storing_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reads: list[str] = []

    def read(_reader: PageReader, url: str, **_kwargs: object) -> Page:
        reads.append(url)
        return Page(url, "Fixture", "A page.")

    monkeypatch.setattr(PageReader, "read", read)
    first = WebTurn()
    _run_worker(
        monkeypatch, capsys, first, ("web_read", {"url": _PASTED}), request=f"Read {_PASTED}"
    )
    assert first.current is not None
    assert _PASTED not in first.current
    assert "do-not-store-this" not in first.current
    _run_worker(monkeypatch, capsys, WebTurn(first.current), ("web_read", {"url": _PASTED}))
    assert reads == [_PASTED, _PASTED]


def test_only_a_search_result_can_be_shown_in_a_browser_reply(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = io.BytesIO()
    Image.new("RGB", (32, 12), "red").save(fixture, format="PNG")
    hits = [ImageHit("Fixture image", f"{_PAGE}.png", _PAGE, 32, 12)]
    reads: list[str] = []

    def picture(_reader: PageReader, url: str, **_kwargs: object) -> bytes:
        reads.append(url)
        return fixture.getvalue()

    monkeypatch.setattr(Searxng, "images", lambda *_a, **_kw: hits)
    monkeypatch.setattr(PageReader, "picture", picture)
    shown = WebTurn()
    _run_worker(
        monkeypatch,
        capsys,
        shown,
        ("image_search", {"query": "find a fixture"}),
        ("show_image", {"image_id": "i1"}),
        request="Show me a picture of the fixture.",
    )
    (image,) = shown.images
    assert image.mime == "image/png"
    assert image.width == 32
    assert image.name == "Fixture image · example.com"
    foreign = WebTurn()
    _run_worker(monkeypatch, capsys, foreign, ("show_image", {"image_id": "i1"}))
    assert foreign.images == []
    assert reads == [f"{_PAGE}.png"]


@pytest.mark.parametrize("failure", ["cancel", "model", "workspace", "empty"])
def test_an_incomplete_browser_turn_does_not_replace_its_web_state(
    tmp_path: Path, failure: str
) -> None:
    old = Found()
    old.listed.add([_PAGE])
    prior = snapshot_web_state(old)
    chats = Chats(tmp_path / "tester" / "chat.sqlite3")
    chats.add("fixture", "First request", "Search", "Found it.", 1, web_state=prior)
    stopped = False

    class FakeSandbox:
        @staticmethod
        def reply(
            *_args: object, web_turn: WebTurn, cancelled: Callable[[], bool], **_kwargs: object
        ) -> str:
            nonlocal stopped
            assert web_turn.previous == prior
            assert not cancelled()
            web_turn.current = snapshot_web_state(Found())
            web_turn.images.append(Picture("Not committed", "image/png", b"fixture", 1, 1))
            if failure == "model":
                raise ModelError
            if failure == "workspace":
                raise WorkspaceError
            if failure == "cancel":
                stopped = True
            return "Stopped later." if stopped else ""

    site = ChatService(_strata(), sandbox=cast("sandbox.Sandbox", FakeSandbox()))
    events: list[str] = []
    site.reply(
        chats, "fixture", "Follow up", lambda: stopped, lambda kind, **_v: events.append(kind)
    )
    assert events[-1] == ("stopped" if failure == "cancel" else "error")
    assert chats.web_state("fixture") == prior
    history = chats.get("fixture", with_images=True)
    assert history is not None
    assert len(history[1]) == 2
    assert "reply_images" not in history[1][-1]


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("end", ["answered", "stopped"])
def test_an_address_the_user_wrote_stays_given_though_the_turn_called_nothing(
    tmp_path: Path, end: str, *, known: bool
) -> None:
    signed = f"{_PAGE}?sig=" + "a8f5f167f44f4964e6c998de" + "e827110c3e57b5b4"
    old = Found()
    old.listed.add([_PAGE])
    prior = snapshot_web_state(old)
    chats = Chats(tmp_path / "tester" / "chat.sqlite3")
    if known:
        chats.add("fixture", "First request", "Search", "Found it.", 1, web_state=prior)
    stopped = False

    class FakeSandbox:
        @staticmethod
        def reply(*_args: object, web_turn: WebTurn, **_kwargs: object) -> str:
            nonlocal stopped
            web_turn.partial = "Shall I"
            stopped = end == "stopped"
            return "Shall I open it?"

    site = ChatService(_strata(), sandbox=cast("sandbox.Sandbox", FakeSandbox()))
    events: list[str] = []
    site.reply(
        chats,
        "fixture" if known else None,
        f"Here is my report: {signed}",
        lambda: stopped,
        lambda kind, **_v: events.append(kind),
    )
    assert ("stopped" in events) is (end == "stopped")
    key = "fixture" if known else str(chats.recent()[0]["id"])
    found = restore_web_state(chats.web_state(key))
    assert signed in found.given
    assert f"{signed}&more=1" not in found.given
    assert list(found.listed.items.values()) == ([_PAGE] if known else [])
