"""A web chat's queue is the server's: it sends itself when a run ends (ADR 0055)."""

import json
import stat
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from jarvis.config import ModelConfig
from jarvis.model import ModelCancelledError, ModelError, StrataModel
from jarvis.webchat.chat import ChatService
from jarvis.webchat.queue import MAX_QUEUED, Queued, Queues, queue_file
from jarvis.webchat.server import Server, Site
from jarvis.webchat.steering import MAX_STEERS
from jarvis.webchat.store import Chats
from jarvis.webchat.terms import TERMS_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path


def _model() -> StrataModel:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        return httpx.Response(500)

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )


class _Worker:
    """Stands in for the sandboxed agent: each request waits for its gate unless told to fail."""

    def __init__(self) -> None:
        self.words: list[str] = []
        self.gates: dict[str, threading.Event] = {}
        self.fail: set[str] = set()
        self.running = threading.Event()

    def gate(self, words: str) -> threading.Event:
        return self.gates.setdefault(words, threading.Event())

    def reply(
        self, _profile: object, _model: object, _history: object, words: str, **kw: object
    ) -> str:
        cancelled = cast("Callable[[], bool]", kw["cancelled"])
        self.words.append(words)
        self.running.set()
        if words in self.fail:
            raise ModelError
        gate = self.gate(words)
        while not gate.wait(0.02):
            if cancelled():
                raise ModelCancelledError
        return f"Answered: {words}"


@pytest.fixture
def site(tmp_path: Path) -> Iterator[tuple[ChatService, _Worker, str]]:
    worker = _Worker()
    service = ChatService(_model(), sandbox=cast("Any", worker))
    server = Server(0, Site("", tmp_path, service))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _post(origin, "/api/consent", {"version": TERMS_VERSION})
    try:
        yield service, worker, origin
    finally:
        for gate in list(worker.gates.values()):
            gate.set()
        server.shutdown()
        server.server_close()


def _post(origin: str, path: str, body: Mapping[str, object]) -> httpx.Response:
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        return client.post(path, json=body, headers={"Origin": origin})


def _until(check: Callable[[], object], what: str = "the condition") -> None:
    end = time.monotonic() + 10
    while not check():
        assert time.monotonic() < end, f"{what} never held"
        time.sleep(0.01)


def _start(origin: str, words: str, request: str, chat: str | None = None) -> str:
    """Send a request, read its first event and leave: the run goes on. Returns its chat.

    Raises:
        AssertionError: the server sent no event.
    """
    body: dict[str, object] = {"message": words, "request": request}
    if chat:
        body["chat"] = chat
    with (
        httpx.Client(base_url=origin, timeout=10, trust_env=False) as client,
        client.stream("POST", "/api/send", json=body, headers={"Origin": origin}) as response,
    ):
        for line in response.iter_lines():
            if line:
                return json.loads(line)["id"]
    raise AssertionError("no event")


def _chat(origin: str, chat: str) -> dict[str, Any]:
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        return client.get(f"/api/chat?chat={chat}").json()


def _saved(tmp_path: Path, chat: str) -> list[str]:
    found = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3").get(chat)
    return [m["content"] for m in found[1]] if found else []


def _texts(view: Mapping[str, Any]) -> list[str]:
    return [item["text"] for item in view["items"]]


def test_queued_messages_send_in_order_when_the_reply_ends_with_no_page_watching(
    tmp_path: Path, site: tuple[ChatService, _Worker, str]
) -> None:
    service, worker, origin = site
    chat = _start(origin, "First.", "a" * 32)
    _until(worker.running.is_set)
    one = _post(origin, "/api/queue/add", {"chat": chat, "message": " Second. "})
    assert one.status_code == 200
    assert one.json()["chat"] == chat
    # A page that knows only its request (before the chat's first event) names that instead.
    two = _post(origin, "/api/queue/add", {"request": "a" * 32, "message": "Third."})
    assert _texts(two.json()["queue"]) == ["Second.", "Third."]
    assert _texts(_chat(origin, chat)["queue"]) == ["Second.", "Third."]
    run = service.run_of("local", chat)
    assert run is not None
    worker.gate("First.").set()
    worker.gate("Second.").set()
    worker.gate("Third.").set()
    _until(lambda: _saved(tmp_path, chat)[-1:] == ["Answered: Third."], "the queue sending")
    assert worker.words == ["First.", "Second.", "Third."]
    assert _saved(tmp_path, chat) == [
        "First.",
        "Answered: First.",
        "Second.",
        "Answered: Second.",
        "Third.",
        "Answered: Third.",
    ]
    assert _chat(origin, chat)["queue"] == {"items": [], "held": False}
    assert not queue_file(tmp_path / "profiles" / "local").exists()


def test_a_page_following_the_chat_follows_the_queued_message_after_the_reply(
    site: tuple[ChatService, _Worker, str],
) -> None:
    service, worker, origin = site
    chat = _start(origin, "First.", "a" * 32)
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Next."})
    first = service.run_of("local", chat)
    assert first is not None
    worker.gate("First.").set()
    _until(lambda: first.finished, "the first reply")
    # The page saw `done` and follows the chat again at once: it gets the next run.
    with (
        httpx.Client(base_url=origin, timeout=10, trust_env=False) as client,
        client.stream(
            "POST", "/api/run/follow", json={"chat": chat, "after": 0}, headers={"Origin": origin}
        ) as response,
    ):
        lines = []
        for line in response.iter_lines():
            if line:
                lines.append(json.loads(line))
            if lines and lines[-1]["type"] == "started":
                break
    assert lines[0]["type"] == "run"
    assert lines[0]["message"] == "Next."
    assert {"type": "queue", "seq": 1, "items": [], "held": False} in lines
    worker.gate("Next.").set()


def test_the_queue_goes_on_after_the_persons_stop_and_holds_after_an_error(
    tmp_path: Path, site: tuple[ChatService, _Worker, str]
) -> None:
    service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Broken."})
    _post(origin, "/api/queue/add", {"chat": chat, "message": "After."})
    worker.fail.add("Broken.")
    # Stop, as Claude Code's Esc: the queue is kept and sent at once.
    assert _post(origin, "/api/stop", {"chat": chat}).json() == {"stopped": True}
    _until(lambda: "Broken." in worker.words, "the queue going on after Stop")
    _until(lambda: service.run_of("local") is None, "the failed reply")
    time.sleep(0.3)
    assert "After." not in worker.words  # held after the error
    held = _chat(origin, chat)["queue"]
    assert held == {"items": [{"id": held["items"][0]["id"], "text": "After."}], "held": True}
    sent = _post(origin, "/api/queue/send", {"chat": chat, "id": held["items"][0]["id"]})
    assert sent.status_code == 200
    assert sent.json()["run"]["chat"] == chat
    worker.gate("After.").set()
    _until(lambda: _saved(tmp_path, chat)[-1:] == ["Answered: After."])


def test_nothing_starts_after_a_sign_out_ended_the_run(
    site: tuple[ChatService, _Worker, str],
) -> None:
    service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Later."})
    service.stop_profile("local")  # not the person's Stop: a disconnect or a sign-out
    _until(lambda: service.run_of("local") is None)
    time.sleep(0.3)
    assert worker.words == ["Long."]
    assert _texts(_chat(origin, chat)["queue"]) == ["Later."]


def test_words_the_request_never_read_wait_first_and_send_next(
    tmp_path: Path, site: tuple[ChatService, _Worker, str]
) -> None:
    _service, worker, origin = site
    chat = _start(origin, "Write it.", "a" * 32)
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Queued."})
    # The stand-in worker never takes steers: the reply ends with the words unread.
    assert _post(origin, "/api/steer", {"chat": chat, "message": "Steered."}).json() == {
        "steered": True
    }
    worker.gate("Write it.").set()
    _until(lambda: len(worker.words) == 2)
    assert worker.words[1] == "Steered."
    worker.gate("Steered.").set()
    worker.gate("Queued.").set()
    _until(lambda: _saved(tmp_path, chat)[-1:] == ["Answered: Queued."])


def test_a_steer_the_request_cannot_take_waits_first_in_its_chats_queue(
    site: tuple[ChatService, _Worker, str],
) -> None:
    _service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Queued."})
    for n in range(MAX_STEERS):
        _post(origin, "/api/steer", {"request": "a" * 32, "message": f"Steer {n}."})
    refused = _post(origin, "/api/steer", {"request": "a" * 32, "message": "One too many."})
    assert refused.json()["steered"] is False
    assert refused.json()["chat"] == chat
    assert _texts(refused.json()["queue"]) == ["One too many.", "Queued."]


def test_send_now_steers_a_queued_message_into_the_running_reply(
    site: tuple[ChatService, _Worker, str],
) -> None:
    _service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    added = _post(origin, "/api/queue/add", {"chat": chat, "message": "Now."}).json()
    key = added["queue"]["items"][0]["id"]
    sent = _post(origin, "/api/queue/send", {"chat": chat, "id": key})
    assert sent.json() == {"steered": True, "queue": {"items": [], "held": False}}


def test_a_queued_message_can_be_edited_or_removed_and_the_queue_is_bounded(
    site: tuple[ChatService, _Worker, str],
) -> None:
    _service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    key = _post(origin, "/api/queue/add", {"chat": chat, "message": "Typo."}).json()["queue"][
        "items"
    ][0]["id"]
    edited = _post(origin, "/api/queue/edit", {"chat": chat, "id": key, "message": "Fixed."})
    assert _texts(edited.json()["queue"]) == ["Fixed."]
    removed = _post(origin, "/api/queue/remove", {"chat": chat, "id": key})
    assert removed.json()["item"] == {"id": key, "text": "Fixed."}
    assert _post(origin, "/api/queue/remove", {"chat": chat, "id": key}).status_code == 404
    for n in range(MAX_QUEUED):
        assert _post(origin, "/api/queue/add", {"chat": chat, "message": f"{n}"}).status_code == 200
    assert _post(origin, "/api/queue/add", {"chat": chat, "message": "More."}).status_code == 429
    for body in (
        {"chat": chat, "message": "x" * 10_001},
        {"chat": chat, "message": "  "},
        {"chat": "nope", "message": "Hi."},
    ):
        assert _post(origin, "/api/queue/add", body).status_code == 400


def test_a_message_queued_while_another_chat_runs_starts_when_that_run_ends(
    tmp_path: Path, site: tuple[ChatService, _Worker, str]
) -> None:
    _service, worker, origin = site
    _start(origin, "Over there.", "a" * 32)
    _until(worker.running.is_set)
    # A new chat: it has no ID until its message is queued.
    added = _post(origin, "/api/queue/add", {"message": "Here."}).json()
    here = added["chat"]
    assert _texts(_chat(origin, here)["queue"]) == ["Here."]
    worker.gate("Over there.").set()
    worker.gate("Here.").set()
    _until(lambda: _saved(tmp_path, here) == ["Here.", "Answered: Here."])


def test_a_queue_belongs_to_its_profile_is_kept_privately_and_goes_with_its_chat(
    tmp_path: Path,
) -> None:
    queues = Queues()
    mine, other = tmp_path / "profiles" / "mine", tmp_path / "profiles" / "other"
    chat = "c" * 32
    queues.add(mine, chat, Queued("Mine.", speak=True, effort="high", session="s" * 64))
    assert queues.view(other, chat) == {"items": [], "held": False}
    item = queues.view(mine, chat)["items"][0]
    assert queues.remove(other, chat, str(item["id"])) is None
    assert not queues.edit(other, chat, str(item["id"]), "Theirs.")
    file = queue_file(mine)
    assert file == tmp_path / "queues" / "mine.json"  # outside the profile's own folder
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert "s" * 64 not in file.read_text()  # the browser session is never written
    again = Queues()  # after a restart
    kept = again.pop(mine, chat)
    assert kept is not None
    assert (kept.text, kept.speak, kept.effort, kept.session) == ("Mine.", True, "high", "")
    queues.drop(mine, chat)
    assert not file.exists()


def test_deleting_a_chat_deletes_its_queue(
    tmp_path: Path, site: tuple[ChatService, _Worker, str]
) -> None:
    service, worker, origin = site
    worker.gate("Saved.").set()
    chat = _start(origin, "Saved.", "a" * 32)
    _until(lambda: service.run_of("local") is None)
    root = tmp_path / "profiles" / "local"
    service.queues.add(root, chat, Queued("Waits."))
    service.queues.hold(root, chat, held=True)  # held, so it waits for the delete
    assert _post(origin, "/api/chats/delete", {"chat": chat}).status_code == 200
    assert service.queues.view(root, chat)["items"] == []
