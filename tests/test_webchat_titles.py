"""First-turn titles, their queue, and manual overrides."""

import json
import threading
import time
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import httpx
import pytest

from jarvis.config import ModelConfig
from jarvis.model import ModelStatus, StrataModel
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.titles import chat_title, infer_title, provisional_title

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _wait_for(predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 4
    while not predicate():
        if time.monotonic() >= deadline:
            pytest.fail("The background title did not settle.")
        time.sleep(0.01)


def _response(text: str, *, stream: bool) -> httpx.Response:
    if stream:
        result = {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(result)}\n\ndata: [DONE]\n\n")
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


def test_the_title_uses_the_first_exchange_after_done(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "local" / "chat.sqlite3")
    events: list[tuple[str, dict[str, object]]] = []
    title_requests: list[dict[str, object]] = []
    ordering: list[str] = []
    checked = threading.Event()

    def incoming(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "model"}]})
        body = json.loads(request.content)
        if body["max_tokens"] == 40:
            # The title waits until the pending mark was read: a quick title cleared it first.
            assert checked.wait(5)
            ordering.append("model title")
            title_requests.append(body)
            return _response("Title: PostgreSQL Backups", stream=False)
        return _response("Use pg_dump to make a PostgreSQL backup.", stream=True)

    service = ChatService(
        StrataModel(
            ModelConfig(base_url="http://127.0.0.1:9999/v1"),
            "fixture",
            transport=httpx.MockTransport(incoming),
        )
    )

    def send(kind: str, **data: object) -> None:
        events.append((kind, data))
        if kind == "done":
            ordering.append("done")

    with service.claim("local", "first", threading.Event()):
        service.reply(chats, None, "How can I protect my database?", lambda: False, send)
        assert ordering == ["done"]
        assert chats.recent()[0]["title_pending"] is True
        checked.set()

    _wait_for(lambda: chats.recent()[0]["title"] == "PostgreSQL Backups")
    assert ordering == ["done", "model title"]
    assert "title_pending" not in chats.recent()[0]
    assert events[-1][1]["title_pending"] is True
    assert len(title_requests) == 1
    payload = title_requests[0]
    assert "tools" not in payload
    assert payload["reasoning_effort"] == "none"
    messages = cast("list[dict[str, str]]", payload["messages"])
    assert json.loads(messages[1]["content"]) == {
        "request": "How can I protect my database?",
        "reply": "Use pg_dump to make a PostgreSQL backup.",
    }

    chat = cast("str", chats.recent()[0]["id"])
    with service.claim("local", "second", threading.Event()):
        service.reply(chats, chat, "What about restores?", lambda: False, send)
    assert len(title_requests) == 1
    assert chats.recent()[0]["title"] == "PostgreSQL Backups"


def test_sign_out_stops_a_title_after_the_reply_has_finished(tmp_path: Path) -> None:
    class Model:
        @staticmethod
        def probe() -> ModelStatus:
            return ModelStatus(reachable=True, state="loaded", latency_ms=0)

        @staticmethod
        def chat(
            *_args: object,
            max_tokens: int,
            cancelled: Callable[[], bool] | None = None,
            **_kwargs: object,
        ) -> dict[str, str]:
            if max_tokens != 40:
                return {"content": "The answer"}
            title_started.set()
            assert cancelled is not None
            _wait_for(cancelled)
            return {"content": "Do not save this title"}

    chats = Chats(tmp_path / "local" / "chat.sqlite3")
    service = ChatService(cast("StrataModel", Model()))
    title_started = threading.Event()
    stop = threading.Event()
    with service.claim("local", "first", stop, session="this browser"):
        service.reply(chats, None, "First words", lambda: False, lambda *_a, **_k: None)
    assert title_started.wait(2)
    service.stop_session("local", "another browser")
    assert not stop.is_set()
    service.stop_session("local", "this browser")
    assert stop.is_set()
    _wait_for(lambda: "title_pending" not in chats.recent()[0])
    assert chats.recent()[0]["title"] == "First words"


def test_a_manual_title_wins_even_if_it_is_identical_to_the_fallback(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "local" / "chat.sqlite3")
    other = Chats(tmp_path / "other" / "chat.sqlite3")
    key = uuid4().hex
    until = time.time_ns() + 10**10
    chats.add(key, "First words", "hello", "hello", 1, title_until=until)
    assert chats.wants_title(key, until)
    assert chats.recent()[0]["title_pending"] is True
    assert not other.rename(key, "Not mine")
    assert chats.rename(key, "First words")
    chats.finish_title(key, until, "Overwritten")
    assert chats.recent() == [{"id": key, "title": "First words"}]
    assert not chats.wants_title(key, until)


def test_a_failed_or_expired_title_keeps_the_fallback(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "profile" / "chat.sqlite3")
    key = uuid4().hex
    until = time.time_ns() + 10**10
    chats.add(key, "First words", "hello", "hello", 1, title_until=until)
    chats.finish_title(key, until, None)
    assert chats.recent() == [{"id": key, "title": "First words"}]
    expired = uuid4().hex
    deadline = time.time_ns() - 1
    chats.add(expired, "Keep", "hello", "hello", 2, title_until=deadline)
    chats.finish_title(expired, deadline, "Late")
    assert chats.recent()[0] == {"id": expired, "title": "Keep"}


def test_titles_are_bounded_and_plain_text() -> None:
    assert chat_title("  תכנון\n backup\u202e  ") == "תכנון backup"
    for bad in (None, "", "\u202e", "a" * 73, "\ud800"):
        with pytest.raises(ValueError, match="A chat title must contain"):
            chat_title(bad)
    assert provisional_title("x" * 80) == "x" * 72
    assert provisional_title("Use ghp_" + "x" * 30) == "New chat"


class _TitleModel:
    """A model that answers every title request with the same line."""

    def __init__(self, line: str) -> None:
        self.line = line

    def chat(self, *_args: object, **_kwargs: object) -> dict[str, object]:
        return {"content": self.line}


def _inferred(request: str, line: str) -> str | None:
    model = cast("StrataModel", _TitleModel(line))
    return infer_title(model, request, "Here they are.", lambda: False)


def test_a_title_written_in_another_language_than_the_request_is_not_kept() -> None:
    # Asked in English for a song's lyrics, the model titled the chat in Chinese.
    assert _inferred("some song lyrics", "Some Song 歌词查询") is None
    assert _inferred("some song lyrics", "Some Song Lyrics") == "Some Song Lyrics"
    assert _inferred("תכנון גיבוי לשרת", "תכנון גיבוי") == "תכנון גיבוי"
    # Kana and kanji are written together: one is not another language for the other.
    assert _inferred("よるにかける の かし", "夜に駆ける 歌詞") == "夜に駆ける 歌詞"
    assert _inferred("パソコンの設定", "サーバー設定") == "サーバー設定"
    # A request with no words, such as a picture alone, can take any title.
    assert _inferred("📷", "Café Sunset") == "Café Sunset"


@pytest.mark.parametrize("hidden", ["\x01", "\u200b", "\u200d", "\x1b[0m"])
def test_a_title_shows_no_key_that_an_unseen_character_splits(hidden: str) -> None:
    assert provisional_title(f"use sk-abc{hidden}123def456 here") == "New chat"
