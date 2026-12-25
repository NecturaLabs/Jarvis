"""Requests in the chats of a server that a test runs, told when to end (ADR 0070)."""

import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast

import httpx
from front_files import Box
from front_sides import Side, get, post
from summed import Sums
from waiting import wait_until

from jarvis.model import ModelCancelledError
from jarvis_host.webchat.store import Chats

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from front_files import Workspaces

    from jarvis_host.webchat.engine import EngineSandbox


@dataclass
class Working(Sums, Box):
    """A sandbox in which a request works until the test ends it, or its server does."""

    ends: dict[str, str | Exception] = field(default_factory=dict[str, str | Exception])
    began: list[str] = field(default_factory=list[str])
    pictures: list[int] = field(default_factory=list[int])
    closing: threading.Event = field(default_factory=threading.Event)
    whole: bool = False  # a stop finds each reply already whole

    def reply(
        self,
        _state: object,
        _model: object,
        _history: object,
        words: str,
        *,
        cancelled: Callable[[], bool],
        checkpoint: Callable[[dict[str, object]], None],
        **more: Any,  # ruff: ignore[any-type] - what a sandbox is called with
    ) -> str:
        self.began.append(words)
        self.pictures.append(len(more.get("pictures") or ()))
        checkpoint({"version": 1, "words": words, "ledger": []})
        while words not in self.ends:
            if cancelled() or self.closing.wait(0.01):
                if self.whole:
                    return "Done."
                raise ModelCancelledError
        if isinstance(said := self.ends[words], Exception):
            raise said
        return said


@dataclass
class Served:
    """A server and its worker, asked as a browser asks."""

    side: Side
    worker: Working

    def ask(self, path: str, body: object, who: str = "tester") -> httpx.Response:
        head, _, words = post(path, body, who)(self.side).partition("\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.split("\r\n")[1:])
        url = f"http://127.0.0.1:{self.side.port}{path}"
        with httpx.Client(timeout=15, trust_env=False) as client:
            return client.post(url, content=words.encode(), headers=headers)

    def send(self, words: str, request: str, chat: str = "", who: str = "tester") -> str:
        """Send a message from a page that is closed at once, and return its chat."""
        body = {"message": words, "request": request * 32, "announce": True}
        head, _, sent = post("/api/send", body | ({"chat": chat} if chat else {}), who)(
            self.side
        ).partition("\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.split("\r\n")[1:])
        url = f"http://127.0.0.1:{self.side.port}/api/send"
        with (
            httpx.Client(timeout=15, trust_env=False) as client,
            client.stream("POST", url, content=sent.encode(), headers=headers) as page,
        ):
            assert page.status_code == HTTPStatus.OK
            return json.loads(next(page.iter_lines()))["chat"]

    def chat(self, chat: str, who: str = "tester") -> dict[str, Any]:
        reply = self.side.send(get(f"/api/chat?chat={chat}", who)(self.side))
        return json.loads(reply.partition(b"\r\n\r\n")[2] or b"{}")

    def said(self, chat: str, who: str = "tester") -> list[str]:
        """What is kept of the chat, message by message."""
        root = self.side.site.root / "profiles" / self.side.kept[f"{who} profile"]
        found = Chats(root / "chat.sqlite3").get(chat)
        return [message["content"] for message in found[1]] if found else []

    def is_busy(self) -> bool:
        return self.side.is_busy()

    def works_on(self, words: str) -> None:
        assert wait_until(lambda: words in self.worker.began), self.worker.began

    def end(self, words: str, said: str | Exception = "Done.") -> None:
        self.works_on(words)
        self.worker.ends[words] = said


@contextmanager
def running(side: Side) -> Generator[None]:
    """Have a request of the tester run, in the workspaces that the server has."""
    box = side.site.chat.sandbox
    assert box is not None
    worker = Working(cast("Workspaces", box.workspaces))
    side.site.chat.sandbox = cast("EngineSandbox", worker)
    served = Served(side, worker)
    served.send("Will it rain?", "f")
    served.works_on("Will it rain?")
    try:
        yield
    finally:
        served.end("Will it rain?")
        assert wait_until(lambda: not side.is_busy())
        side.site.chat.sandbox = box
