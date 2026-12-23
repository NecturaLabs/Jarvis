"""What a web request that did not end well leaves of the chat's links."""

from typing import TYPE_CHECKING, cast

import httpx
import pytest

from jarvis.config import ModelConfig
from jarvis.model import ModelError, StrataModel
from jarvis.pictures import Picture
from jarvis_host.web.ops import Found
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.web_state import WebTurn, snapshot_web_state
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.webchat.engine import EngineSandbox


_PAGE = "https://example.com/source"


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

    loaded = {"data": [{"id": "fixture", "status": {"value": "loaded"}}]}
    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1"),
        "fixture",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=loaded)),
    )
    site = ChatService(model, sandbox=cast("EngineSandbox", FakeSandbox()))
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
