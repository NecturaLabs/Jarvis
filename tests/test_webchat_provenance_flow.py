"""What a web request that did not end well leaves of the chat's links."""

from typing import TYPE_CHECKING, cast

import httpx
import pytest
from looked_up import number

from jarvis.config import ModelConfig
from jarvis.model import ModelError, StrataModel
from jarvis.pictures import Picture
from jarvis_host.web.ops import Found
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.web_state import WebTurn, restore_web_state, snapshot_web_state
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.webchat.engine import EngineSandbox


_PAGE = "https://example.com/source"


def _strata() -> StrataModel:
    loaded = {"data": [{"id": "fixture", "status": {"value": "loaded"}}]}
    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1"),
        "fixture",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=loaded)),
    )


@pytest.mark.parametrize("failure", ["cancel", "model", "workspace", "empty"])
def test_an_incomplete_browser_turn_does_not_replace_its_web_state(
    tmp_path: Path, failure: str
) -> None:
    old = Found()
    number(old.listed, _PAGE)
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

    site = ChatService(_strata(), sandbox=cast("EngineSandbox", FakeSandbox()))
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
    number(old.listed, _PAGE)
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

    site = ChatService(_strata(), sandbox=cast("EngineSandbox", FakeSandbox()))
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
