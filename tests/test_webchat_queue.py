"""A web chat's queue is the server's: it sends itself when a run ends (ADR 0055)."""

import contextlib
import hashlib
import io
import itertools
import json
import sqlite3
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import httpx
import messages
import pytest
from PIL import Image

from jarvis import contract
from jarvis.config import ModelConfig
from jarvis.model import ModelCancelledError, ModelError, StrataModel
from jarvis_host.webchat import chat, run_control, turn_worker
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.chat import ChatDrainingError, ChatService
from jarvis_host.webchat.queue import MAX_QUEUED, Queued, Queues, queue_file
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.steering import MAX_STEERS
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.terms import TERMS_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

CASE = contract.FOLDER / "cases" / "queue.json"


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
        self.ending: Callable[[], object] = lambda: None  # called when a request is cancelled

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
                self.ending()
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


def _post(origin: str, path: str, body: Mapping[str, object], token: str = "") -> httpx.Response:
    headers = {"Origin": origin, **({"Cookie": f"{SESSION_COOKIE}={token}"} if token else {})}
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        answer = client.post(path, json=body, headers=headers)
    if path in messages.MESSAGES["answer"] and answer.status_code == 200:
        assert not messages.problem("answer", path, answer.json())
    return answer


def _until(check: Callable[[], object], what: str = "the condition") -> None:
    end = time.monotonic() + 10
    while not check():
        assert time.monotonic() < end, f"{what} never held"
        time.sleep(0.01)


def _start(origin: str, words: str, request: str, chat: str | None = None, token: str = "") -> str:
    """Send a request, read its first event and leave: the run goes on. Returns its chat.

    Raises:
        AssertionError: the server sent no event.
    """
    body: dict[str, object] = {"message": words, "request": request}
    if chat:
        body["chat"] = chat
    headers = {"Origin": origin, **({"Cookie": f"{SESSION_COOKIE}={token}"} if token else {})}
    with (
        httpx.Client(base_url=origin, timeout=10, trust_env=False) as client,
        client.stream("POST", "/api/send", json=body, headers=headers) as response,
    ):
        for line in response.iter_lines():
            # A request can wait for the model turn a request still ending holds (`queued`) first.
            if line and "id" in (event := json.loads(line)):
                return event["id"]
    raise AssertionError("no started event")


def _chat(origin: str, chat: str) -> dict[str, Any]:
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        return client.get(f"/api/chat?chat={chat}").json()


def _hold(origin: str, worker: _Worker, chat: str, words: str) -> None:
    """Have a message wait in a held queue: its reply fails before anything of it is kept."""
    worker.fail.add(words)
    _post(origin, "/api/queue/add", {"chat": chat, "message": words})
    # Until it is back, the Python server knows no such chat.
    _until(lambda: _chat(origin, chat).get("queue", {}).get("held"), "the failed message")
    worker.fail.remove(words)
    assert worker.words.pop() == words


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
    # The message whose reply failed is first again, so nothing the person queued is lost.
    assert held["held"] is True
    assert _texts(held) == ["Broken.", "After."]
    worker.fail.clear()
    sent = _post(origin, "/api/queue/send", {"chat": chat, "id": held["items"][1]["id"]})
    assert sent.status_code == 200
    assert sent.json()["run"]["chat"] == chat
    worker.gate("After.").set()
    _until(lambda: _saved(tmp_path, chat)[-1:] == ["Answered: After."])


def test_nothing_starts_after_a_disconnect_ended_the_run(
    site: tuple[ChatService, _Worker, str],
) -> None:
    service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Later."})
    service.stop_profile("local")  # not the person's Stop: an integration disconnected
    _until(lambda: service.run_of("local") is None)
    time.sleep(0.3)
    assert worker.words == ["Long."]
    assert _texts(_chat(origin, chat)["queue"]) == ["Later."]


def test_steers_a_disconnect_left_unread_wait_first_in_the_queue(
    site: tuple[ChatService, _Worker, str],
) -> None:
    service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Later."})
    # The stand-in worker never takes steers: the run ends with this one unread.
    assert _post(origin, "/api/steer", {"chat": chat, "message": "Steered."}).json()["steered"]
    service.stop_profile("local")  # an integration disconnected: the person still wants their words
    _until(lambda: service.run_of("local") is None)
    _until(lambda: _texts(_chat(origin, chat)["queue"]) == ["Steered.", "Later."], "the steer kept")
    assert worker.words == ["Long."]


def test_steers_a_signed_out_run_left_unread_are_not_kept(
    tmp_path: Path, signed_in: tuple[ChatService, _Worker, str, dict[str, str]]
) -> None:
    service, worker, origin, ids = signed_in
    profile = ids["owner_profile"]
    chat = _start(origin, "Long.", "a" * 32, token=ids["owner_a"])
    _until(worker.running.is_set)
    steer = {"chat": chat, "message": "Steered."}
    assert _post(origin, "/api/steer", steer, ids["owner_a"]).json()["steered"]
    assert _post(origin, "/auth/logout", {}, ids["owner_a"]).status_code == 204
    _until(lambda: service.run_of(profile) is None, "the signed-out run ending")
    other = _start(origin, "Other.", "b" * 32, token=ids["owner_b"])
    worker.gate("Other.").set()
    _until(lambda: _saved_of(tmp_path, profile, other)[-1:] == ["Answered: Other."])
    # Nothing of the chat was kept, so it would be there for its queue alone.
    assert _get(origin, f"/api/chat?chat={chat}", ids["owner_b"]).status_code == 404
    assert worker.words == ["Long.", "Other."]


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


def test_send_now_stops_then_runs_only_the_selected_message_first(
    site: tuple[ChatService, _Worker, str],
) -> None:
    _service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Later."})
    added = _post(origin, "/api/queue/add", {"chat": chat, "message": "Now."}).json()
    key = added["queue"]["items"][1]["id"]
    sent = _post(origin, "/api/queue/send", {"chat": chat, "id": key})
    assert sent.json()["interrupted"] is True
    _until(lambda: len(worker.words) == 2)
    assert worker.words == ["Long.", "Now."]
    assert _texts(_chat(origin, chat)["queue"]) == ["Later."]
    worker.gate("Now.").set()
    _until(lambda: worker.words[-1] == "Later.")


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


def test_deleting_a_chat_deletes_its_queue(site: tuple[ChatService, _Worker, str]) -> None:
    service, worker, origin = site
    worker.gate("Saved.").set()
    chat = _start(origin, "Saved.", "a" * 32)
    _until(lambda: service.run_of("local") is None)
    _hold(origin, worker, chat, "Waits.")
    _until(lambda: not service.holds("local"))
    assert _post(origin, "/api/chats/delete", {"chat": chat}).status_code == 200
    again = _post(origin, "/api/queue/add", {"chat": chat, "message": "New."}).json()
    assert again["queue"]["items"] == []  # the new one runs, and nothing else waits


def _listed(origin: str) -> list[dict[str, Any]]:
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        return client.get("/api/me?init=1").json()["chats"]


def test_a_chat_that_only_holds_a_queue_is_listed_until_its_queue_is_empty(
    tmp_path: Path, site: tuple[ChatService, _Worker, str]
) -> None:
    service, worker, origin = site
    worker.gate("Saved.").set()
    saved = _start(origin, "Saved.", "b" * 32)
    _until(lambda: service.run_of("local") is None)
    assert _saved(tmp_path, saved) == ["Saved.", "Answered: Saved."]
    _start(origin, "Over there.", "a" * 32)
    _until(lambda: "Over there." in worker.words)
    added = _post(origin, "/api/queue/add", {"message": "  Only   queued\nwords  "}).json()
    here = added["chat"]
    rows = {row["id"]: row for row in _listed(origin)}
    assert rows[here]["title"] == "Only queued words"
    assert rows[here]["waiting"] == 1
    assert "waiting" not in rows[saved]
    _post(origin, "/api/queue/add", {"chat": here, "message": "Second."})
    assert {r["id"]: r for r in _listed(origin)}[here]["waiting"] == 2
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        assert any(row["id"] == here for row in client.get("/api/chats").json())
    for item in _chat(origin, here)["queue"]["items"]:
        _post(origin, "/api/queue/remove", {"chat": here, "id": item["id"]})
    assert here not in {row["id"] for row in _listed(origin)}


def test_a_new_chat_whose_first_reply_still_runs_is_listed(
    site: tuple[ChatService, _Worker, str],
) -> None:
    service, worker, origin = site
    chat = _start(origin, "  A first\nquestion  ", "a" * 32)
    _until(worker.running.is_set)
    rows = {row["id"]: row for row in _listed(origin)}  # a reload while it runs
    assert rows[chat]["title"] == "A first question"
    assert rows[chat]["running"] is True
    worker.gate(worker.words[0]).set()
    _until(lambda: service.run_of("local") is None)
    assert "running" not in {row["id"]: row for row in _listed(origin)}[chat]


def test_a_chat_that_only_holds_a_queue_can_be_deleted_from_the_list(
    site: tuple[ChatService, _Worker, str],
) -> None:
    service, worker, origin = site
    held = "d" * 32
    _hold(origin, worker, held, "Held.")
    _until(lambda: not service.holds("local"))
    assert held in {row["id"] for row in _listed(origin)}
    assert _post(origin, "/api/chats/delete", {"chat": held}).status_code == 200
    assert held not in {row["id"] for row in _listed(origin)}
    assert _post(origin, "/api/chats/delete", {"chat": held}).status_code == 404
    _hold(origin, worker, held, "Again.")
    _until(lambda: not service.holds("local"))
    many = _post(origin, "/api/chats/delete-many", {"chats": [held]})
    assert many.json() == {"deleted": [held]}
    assert held not in {row["id"] for row in _listed(origin)}


def test_a_queued_message_can_be_added_at_an_index_which_is_clamped(
    site: tuple[ChatService, _Worker, str],
) -> None:
    _service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    for words in ("One.", "Two.", "Three."):
        _post(origin, "/api/queue/add", {"chat": chat, "message": words})
    placed = _post(origin, "/api/queue/add", {"chat": chat, "message": "Back.", "at": 1})
    assert _texts(placed.json()["queue"]) == ["One.", "Back.", "Two.", "Three."]
    first = _post(origin, "/api/queue/add", {"chat": chat, "message": "Top.", "at": 0})
    assert _texts(first.json()["queue"])[0] == "Top."
    last = _post(origin, "/api/queue/add", {"chat": chat, "message": "End.", "at": 99})
    assert _texts(last.json()["queue"])[-1] == "End."
    for bad in (-1, 1.5, "1", True, [], 10**9):
        body = {"chat": chat, "message": "Bad.", "at": bad}
        assert _post(origin, "/api/queue/add", body).status_code == 400, bad
    # No index is the end of the queue.
    body = {"chat": chat, "message": "Null.", "at": None}
    assert _texts(_post(origin, "/api/queue/add", body).json()["queue"])[-1] == "Null."


# --- the queue after a sign-out or a revoked profile -----------------------------------------


@pytest.fixture
def signed_in(tmp_path: Path) -> Iterator[tuple[ChatService, _Worker, str, dict[str, str]]]:
    """A site with sign-in: the owner in two browsers, and a tester in one."""
    worker = _Worker()
    service = ChatService(_model(), sandbox=cast("Any", worker))
    store = AuthStore(tmp_path / "access.sqlite3")
    owner = Identity("1111", "Owner", email="o@example.com")
    tester = Identity("2222", "Tester", email="t@example.com")
    store.allow_discord(owner.principal, permitted=True, owner=True)
    store.allow_discord(tester.principal, permitted=True)
    ids = {"owner_profile": owner.profile, "tester_profile": tester.profile}
    for name, who in (("owner_a", owner), ("owner_b", owner), ("tester", tester)):
        token = store.grant(who)
        assert token is not None
        ids[name] = token
    auth = DiscordAuth("2000", "fixture", "http://127.0.0.1/auth/callback", store)
    server = Server(0, Site("", tmp_path, service, auth=auth))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name in ("owner_a", "owner_b", "tester"):
        _post(origin, "/api/consent", {"version": TERMS_VERSION}, ids[name])
    try:
        yield service, worker, origin, ids
    finally:
        for gate in list(worker.gates.values()):
            gate.set()
        server.shutdown()
        server.server_close()


def test_a_message_queued_by_a_session_that_signed_out_is_never_sent(
    tmp_path: Path, signed_in: tuple[ChatService, _Worker, str, dict[str, str]]
) -> None:
    service, worker, origin, ids = signed_in
    profile = ids["owner_profile"]
    chat = _start(origin, "Long.", "a" * 32, token=ids["owner_a"])
    _until(worker.running.is_set)
    queued = _post(origin, "/api/queue/add", {"chat": chat, "message": "Later."}, ids["owner_a"])
    assert queued.status_code == 200
    assert _post(origin, "/auth/logout", {}, ids["owner_a"]).status_code == 204
    _until(lambda: service.run_of(profile) is None, "the signed-out run ending")
    # The same person goes on in another browser; its reply ends and the queue goes on.
    other = _start(origin, "Other.", "b" * 32, token=ids["owner_b"])
    worker.gate("Other.").set()
    _until(lambda: _saved_of(tmp_path, profile, other)[-1:] == ["Answered: Other."])
    time.sleep(0.3)
    assert worker.words == ["Long.", "Other."]
    assert not queue_file(tmp_path / "profiles" / profile).exists()


def test_a_revoked_profile_loses_its_whole_queue_and_its_file(
    tmp_path: Path, signed_in: tuple[ChatService, _Worker, str, dict[str, str]]
) -> None:
    service, worker, origin, ids = signed_in
    profile = ids["tester_profile"]
    chat = _start(origin, "Long.", "a" * 32, token=ids["tester"])
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Later."}, ids["tester"])
    _post(origin, "/api/queue/add", {"message": "Elsewhere."}, ids["tester"])
    root = tmp_path / "profiles" / profile
    assert queue_file(root).exists()
    revoked = _post(
        origin, "/api/access/revoke", {"provider": "discord", "id": "2222"}, ids["owner_a"]
    )
    assert revoked.status_code == 200
    _until(lambda: service.run_of(profile) is None, "the revoked run ending")
    assert service.queues.view(root, chat) == {"items": [], "held": False}
    assert not queue_file(root).exists()
    assert worker.words == ["Long."]


@pytest.mark.parametrize("ending", ["logout", "revoke"])
def test_a_sign_out_or_revoke_drops_the_queue_before_it_stops_the_run(
    ending: str,
    signed_in: tuple[ChatService, _Worker, str, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stopped first, the run could end `done` and start a queued message before the drop.
    _service, _worker, origin, ids = signed_in
    order: list[str] = []
    for name in ("stop_session", "stop_profile"):
        monkeypatch.setattr(ChatService, name, lambda *_a, n=name: order.append(n))
    for name in ("drop_session", "clear"):
        monkeypatch.setattr(Queues, name, lambda *_a, n=name: order.append(n))
    if ending == "logout":
        assert _post(origin, "/auth/logout", {}, ids["owner_a"]).status_code == 204
        assert order == ["drop_session", "stop_session"]
    else:
        body = {"provider": "discord", "id": "2222"}
        assert _post(origin, "/api/access/revoke", body, ids["owner_a"]).status_code == 200
        assert order == ["clear", "stop_profile"]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/queue/add", {"message": "Queued."}),
        ("/api/steer", {"message": "Steered."}),
    ],
)
def test_queueing_and_steering_count_as_activity(
    signed_in: tuple[ChatService, _Worker, str, dict[str, str]],
    path: str,
    body: dict[str, str],
) -> None:
    _service, worker, origin, ids = signed_in
    chat = _start(origin, "Long.", "a" * 32, token=ids["tester"])
    _until(worker.running.is_set)

    def activity() -> str:
        entries = _get(origin, "/api/access", ids["owner_a"]).json()["entries"]
        return next(e for e in entries if e["id"] == "2222")["last_activity"]

    assert activity() == "Sent a message"  # the request that started the run
    _post(origin, "/api/profile", {"personality": "x"}, ids["tester"])  # something else, later
    _until(lambda: activity() != "Sent a message", "another kind of activity")
    assert _post(origin, path, {"chat": chat, **body}, ids["tester"]).status_code == 200
    assert activity() == "Sent a message"


def _get(origin: str, path: str, token: str) -> httpx.Response:
    headers = {"Cookie": f"{SESSION_COOKIE}={token}"}
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        return client.get(path, headers=headers)


def _saved_of(tmp_path: Path, profile: str, chat: str) -> list[str]:
    found = Chats(tmp_path / "profiles" / profile / "chat.sqlite3").get(chat)
    return [m["content"] for m in found[1]] if found else []


def test_a_sign_out_drops_what_no_session_is_known_for_and_its_own_session(
    tmp_path: Path,
) -> None:
    root, chat, other = tmp_path / "profiles" / "mine", "c" * 32, "d" * 32
    before = Queues()
    before.add(root, chat, Queued("Old.", session="s" * 64))
    again = Queues()  # after a restart: nobody knows which browser queued it
    again.add(root, chat, Queued("Mine.", session="t" * 64))
    again.add(root, other, Queued("Theirs.", session="u" * 64))
    again.drop_session(root, "t" * 64)
    assert _texts(again.view(root, chat)) == []  # its own, and the one nobody can vouch for
    assert _texts(again.view(root, other)) == ["Theirs."]
    assert list(json.loads(queue_file(root).read_text())["chats"]) == [other]


def test_clearing_a_profile_removes_its_queue_even_when_it_was_never_read(
    tmp_path: Path,
) -> None:
    root, chat = tmp_path / "profiles" / "mine", "c" * 32
    Queues().add(root, chat, Queued("Kept."))
    fresh = Queues()  # after a restart, before anything read the file
    fresh.clear(root)
    assert fresh.view(root, chat) == {"items": [], "held": False}
    assert not queue_file(root).exists()


# --- how a queued message starts ------------------------------------------------------------


def test_a_refused_send_leaves_a_held_queue_held(
    tmp_path: Path, site: tuple[ChatService, _Worker, str]
) -> None:
    service, _worker, _origin = site
    root, chat = tmp_path / "profiles" / "local", "c" * 32
    service.queues.add(root, chat, Queued("Waiting."))
    service.queues.hold(root, chat, held=True)
    service.draining = True
    with pytest.raises(ChatDrainingError):
        service.start_run(
            Chats(root / "chat.sqlite3"), None, "Now.", request="b" * 32, new_chat=chat
        )
    assert service.queues.view(root, chat)["held"] is True


def test_a_message_whose_run_fails_to_start_unexpectedly_is_put_back(
    tmp_path: Path, site: tuple[ChatService, _Worker, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _worker, origin = site
    root, chat = tmp_path / "profiles" / "local", "c" * 32
    service.queues.add(root, chat, Queued("Keep me."))
    key = service.queues.view(root, chat)["items"][0]["id"]

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(ChatService, "start_run", boom)
    _post(origin, "/api/queue/send", {"chat": chat, "id": key})
    assert _texts(service.queues.view(root, chat)) == ["Keep me."]


def test_a_send_now_that_cannot_start_says_so_and_not_that_another_chat_is_busy(
    tmp_path: Path, site: tuple[ChatService, _Worker, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _worker, origin = site
    root, chat = tmp_path / "profiles" / "local", "c" * 32
    service.queues.add(root, chat, Queued("Keep me."))
    key = service.queues.view(root, chat)["items"][0]["id"]

    def refused(*_args: object, **_kwargs: object) -> None:
        raise OSError

    monkeypatch.setattr(ChatService, "start_run", refused)
    answer = _post(origin, "/api/queue/send", {"chat": chat, "id": key})
    assert answer.status_code == 503
    assert "busy_chat" not in answer.json()
    assert _texts(answer.json()["queue"]) == ["Keep me."]


def test_a_start_that_ends_does_not_clear_another_starts_pending_flag(tmp_path: Path) -> None:
    queues = Queues()
    root, one, two = tmp_path / "profiles" / "mine", "a" * 32, "b" * 32
    queues.add(root, one, Queued("One."))
    queues.add(root, two, Queued("Two."))
    assert queues.pop(root, one) is not None
    assert queues.pop(root, two) is not None
    queues.started(root, one)
    assert queues.expects(root, two)
    assert not queues.expects(root, one)
    queues.started(root, two)
    assert not queues.expects(root, two)


def test_a_page_does_not_wait_for_a_run_that_cannot_start_yet(
    tmp_path: Path, site: tuple[ChatService, _Worker, str]
) -> None:
    service, worker, origin = site
    _start(origin, "Over there.", "a" * 32)
    _until(worker.running.is_set)
    root, chat = tmp_path / "profiles" / "local", "d" * 32
    service.queues.add(root, chat, Queued("Later."))  # waits for the run in another chat
    chats = Chats(root / "chat.sqlite3")
    began = time.monotonic()
    assert run_control.await_run(service, chats.file.parent, chat) is None
    assert time.monotonic() - began < 2
    service.draining = True
    worker.gate("Over there.").set()
    _until(lambda: service.run_of("local") is None)
    began = time.monotonic()
    assert (
        run_control.await_run(service, chats.file.parent, chat) is None
    )  # restarting: nothing starts
    assert time.monotonic() - began < 2


def test_a_deeply_nested_queue_file_reads_as_empty(tmp_path: Path) -> None:
    root, chat = tmp_path / "profiles" / "mine", "c" * 32
    file = queue_file(root)
    file.parent.mkdir(parents=True)
    file.write_text("[" * 200_000)  # deeper than the JSON reader goes
    assert Queues().view(root, chat) == {"items": [], "held": False}


def test_a_queue_that_cannot_be_written_is_logged_and_kept_in_memory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root, chat = tmp_path / "profiles" / "mine", "c" * 32
    queue_file(root).parent.write_text("a file where the folder should be")
    queues = Queues()
    with caplog.at_level("ERROR"):
        queues.add(root, chat, Queued("Kept in memory."))
    assert "queue" in caplog.text.lower()
    assert _texts(queues.view(root, chat)) == ["Kept in memory."]


def test_steers_the_request_never_read_are_not_queued_in_a_chat_deleted_meanwhile(
    tmp_path: Path, site: tuple[ChatService, _Worker, str]
) -> None:
    service, worker, origin = site
    worker.gate("Saved.").set()
    chat = _start(origin, "Saved.", "a" * 32)
    _until(lambda: service.run_of("local") is None)
    _start(origin, "Long.", "b" * 32, chat=chat)
    _until(lambda: "Long." in worker.words)
    assert _post(origin, "/api/steer", {"chat": chat, "message": "Unread."}).json() == {
        "steered": True
    }
    Chats(tmp_path / "profiles" / "local" / "chat.sqlite3").delete(chat)  # the person deleted it
    assert _post(origin, "/api/stop", {"chat": chat}).json() == {"stopped": True}
    _until(lambda: service.run_of("local") is None)
    time.sleep(0.3)
    assert "Unread." not in worker.words
    assert _chat(origin, chat) == {"error": contract.TEXTS["chats"]["missing"]}


def test_a_queued_message_whose_run_fails_is_first_in_its_held_queue_again(
    site: tuple[ChatService, _Worker, str],
) -> None:
    service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    worker.fail.add("Broken.")
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Broken."})
    worker.gate("Long.").set()
    _until(lambda: "Broken." in worker.words, "the queued message starting")
    _until(lambda: service.run_of("local") is None, "its failed run ending")
    view = _chat(origin, chat)["queue"]
    assert _texts(view) == ["Broken."]
    assert view["held"] is True


def test_undoing_the_removal_of_a_paused_queues_only_message_keeps_it_paused(
    site: tuple[ChatService, _Worker, str],
) -> None:
    service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    worker.fail.add("Broken.")
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Broken."})
    worker.gate("Long.").set()
    _until(lambda: service.run_of("local") is None and "Broken." in worker.words)
    view = _chat(origin, chat)["queue"]
    assert view["held"] is True
    removed = _post(origin, "/api/queue/remove", {"chat": chat, "id": view["items"][0]["id"]})
    assert removed.json()["queue"]["items"] == []
    back = _post(origin, "/api/queue/add", {"chat": chat, "message": "Broken.", "at": 0}).json()
    assert back["queue"]["held"] is True
    assert "run" not in back
    assert worker.words == ["Long.", "Broken."]


def test_a_new_message_in_a_paused_queue_emptied_by_remove_is_not_paused(tmp_path: Path) -> None:
    queues = Queues()
    root, chat = tmp_path / "profiles" / "mine", "a" * 32
    queues.add(root, chat, Queued("Failed."))
    queues.hold(root, chat, held=True)
    removed = queues.view(root, chat)["items"][0]["id"]
    assert queues.remove(root, chat, removed) is not None
    queues.add(root, chat, Queued("Fresh."))  # typed anew, not an Undo
    assert queues.view(root, chat)["held"] is False
    assert queues.has(root, chat)


def test_first_reply_and_simultaneous_readers_initialize_chat_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "chat.sqlite3"
    start = threading.Barrier(8)
    connect = sqlite3.connect
    initializations: list[str] = []

    def trace(statement: str) -> None:
        if statement.startswith("PRAGMA journal_mode"):
            initializations.append(statement)

    def traced(file: str, *, timeout: float, uri: bool) -> sqlite3.Connection:
        db = connect(file, timeout=timeout, uri=uri)
        db.set_trace_callback(trace)
        return db

    def access(index: int) -> None:
        chats = Chats(path)
        start.wait(timeout=5)
        if index == 0:
            chats.add("a" * 32, "Title", "Question", "Answer", 1)
        else:
            chats.get("a" * 32)

    monkeypatch.setattr(sqlite3, "connect", traced)
    with ThreadPoolExecutor(max_workers=start.parties) as pool:
        list(pool.map(access, range(start.parties)))
    saved = Chats(path).get("a" * 32)
    assert saved
    assert saved[1][-1]["content"] == "Answer"
    assert len(initializations) == 1


def test_interrupt_compact_uses_lease_once_before_other_messages(
    tmp_path: Path, site: tuple[ChatService, _Worker, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, worker, origin = site
    chats = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3")
    chat = "d" * 32
    chats.add(chat, "Title", "Early " * 800, "Response", 1)
    chats.add(chat, "Title", "Latest", "Still here", 2)
    calls: list[str] = []

    def summary(
        _model: object, messages: list[dict[str, str]], *_args: object, **_kw: object
    ) -> dict[str, str]:
        assert service.holds("local")
        calls.append(messages[1]["content"])
        return {"content": "Checked summary."}

    monkeypatch.setattr(StrataModel, "chat", summary)
    _start(origin, "First", "a" * 32, chat)
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "/compact literal"})
    result = _post(
        origin,
        "/api/queue/add",
        {
            "chat": chat,
            "kind": "compact",
            "message": "/compact decisions",
            "interrupt": True,
        },
    )
    assert result.status_code == 200
    assert result.json()["queue"]["items"][0]["kind"] == "compact"
    _until(lambda: len(worker.words) == 2)
    assert len(calls) == 1
    assert "decisions" in calls[0]
    assert worker.words == ["First", "/compact literal"]
    assert "compact_summary" not in _chat(origin, chat)
    assert (chats.memory_summary(chat) or {}).get("summary") == "Checked summary."


def test_compact_command_does_not_change_type_on_edit_or_restart(tmp_path: Path) -> None:
    root, chat = tmp_path / "profiles" / "mine", "a" * 32
    queues = Queues()
    item = Queued("/compact literal")
    queues.add(root, chat, item)
    file = queue_file(root)
    data = json.loads(file.read_text())
    data["chats"][chat]["items"][0]["kind"] = "compact"
    file.write_text(json.dumps(data))
    again = Queues()
    assert not again.edit(root, chat, item.id, "ordinary text")
    assert again.edit(root, chat, item.id, "/compact changes")
    assert Queues().view(root, chat)["items"][0]["kind"] == "compact"


def test_late_compaction_cannot_overwrite_a_new_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis_host.webchat.compact import compact_chat  # ruff: ignore[import-outside-top-level]

    chat = "d" * 32
    chats = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3")
    chats.add(chat, "Title", "Earlier " * 800, "Response", 1)
    chats.add(chat, "Title", "Latest", "Still here", 2)
    service = ChatService(_model())

    def summary(*_args: object, **_kw: object) -> dict[str, str]:
        chats.add(chat, "Title", "New", "Revision", 3)
        return {"content": "This was written before the new turn."}

    monkeypatch.setattr(StrataModel, "chat", summary)
    _, status = compact_chat(service, chats, "local", {"chat": chat})
    assert status == 409
    assert chats.memory_summary(chat) is None


def test_identical_steers_have_distinct_ids_until_dispatch(
    site: tuple[ChatService, _Worker, str],
) -> None:
    service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    body = {"identified": True, "chat": chat, "message": "Again."}
    ids = [_post(origin, "/api/steer", body).json()["id"] for _ in range(2)]
    assert len(set(ids)) == 2
    assert [row["id"] for row in _chat(origin, chat)["steers"]] == ids
    service.stop_profile("local")
    _until(lambda: len(_chat(origin, chat)["queue"]["items"]) == 2)
    assert [row["id"] for row in _chat(origin, chat)["queue"]["items"]] == ids


def test_steer_controls_target_only_unsent_ids(site: tuple[ChatService, _Worker, str]) -> None:
    service, worker, origin = site
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    body = {"identified": True, "chat": chat, "message": "Again."}
    ids = [_post(origin, "/api/steer", body).json()["id"] for _ in range(3)]
    selected = {"chat": chat, "id": ids[0]}
    assert _post(origin, "/api/queue/edit", {**selected, "message": "Edited."}).status_code == 200
    assert _post(origin, "/api/queue/remove", {"chat": chat, "id": ids[2]}).status_code == 200
    assert _post(origin, "/api/queue/send", selected).json()["interrupted"]
    _until(lambda: len(worker.words) == 2)
    assert worker.words == ["Long.", "Edited."]
    assert _post(origin, "/api/queue/remove", selected).status_code == 404
    assert [e["id"] for e in _chat(origin, chat)["queue"]["items"]] == [ids[1]]
    service.stop_profile("local")


def test_promoting_a_steer_from_another_browser_keeps_the_issuing_session(
    signed_in: tuple[ChatService, _Worker, str, dict[str, str]],
) -> None:
    service, worker, origin, ids = signed_in
    issued_by = hashlib.sha256(ids["owner_a"].encode()).hexdigest()
    chat = _start(origin, "Long.", "a" * 32, token=ids["owner_a"])
    _until(worker.running.is_set)
    add = {"identified": True, "chat": chat, "message": "Later."}
    key = _post(origin, "/api/steer", add, ids["owner_a"]).json()["id"]
    refusal = service.queue_refusal
    assert refusal is not None
    checked: list[bool] = []

    def confirm(profile: str, session: str, owner: bool) -> str:
        checked.append(session == issued_by)
        return refusal(profile, session, owner)

    service.queue_refusal = confirm
    selected = {"chat": chat, "id": key}
    assert _post(origin, "/api/queue/send", selected, ids["owner_b"]).status_code == 200
    _until(lambda: len(worker.words) == 2)
    assert checked == ([True] if service.keeper is None else [])  # the program checks by itself
    assert _post(origin, "/auth/logout", {}, ids["owner_a"]).status_code == 204
    _until(lambda: service.run_of(ids["owner_profile"]) is None)


def test_explicit_send_reauthorizes_only_the_selected_restored_message(
    tmp_path: Path, signed_in: tuple[ChatService, _Worker, str, dict[str, str]]
) -> None:
    service, worker, origin, ids = signed_in
    root = tmp_path / "profiles" / ids["owner_profile"]
    chat = "d" * 32
    kept = Queues()
    first = Queued("After restart.")
    kept.add(root, chat, first)
    kept.add(root, chat, Queued("Still waiting."))
    kept.hold(root, chat, held=True)
    service.queues = Queues()
    worker.gate(first.text).set()
    sent = _post(origin, "/api/queue/send", {"chat": chat, "id": first.id}, ids["owner_b"])
    assert sent.status_code == 200
    _until(lambda: service.run_of(ids["owner_profile"]) is None)
    assert worker.words == [first.text]
    assert _texts(service.queues.view(root, chat)) == ["Still waiting."]


@pytest.mark.parametrize("words", ["Next.", ""])
def test_interrupt_message_runs_before_waiting_text_with_its_images(
    site: tuple[ChatService, _Worker, str], tmp_path: Path, words: str
) -> None:
    service, worker, origin = site
    service.vision = True
    chat = _start(origin, "Long.", "a" * 32)
    _until(worker.running.is_set)
    _post(origin, "/api/queue/add", {"chat": chat, "message": "Later."})
    data = io.BytesIO()
    Image.new("RGB", (32, 24)).save(data, format="PNG")
    root = tmp_path / "profiles" / "local"
    image = service.images.store_pending(root, data.getvalue())["image"]
    body = {
        "request": "a" * 32,
        "chat": chat,
        "message": words,
        "images": [image],
        "interrupt": True,
    }
    assert _post(origin, "/api/queue/add", {**body, "images": ["invalid"]}).status_code == 400
    assert _post(origin, "/api/queue/add", {**body, "request": "b" * 32}).status_code == 409
    assert worker.words == ["Long."]
    assert _post(origin, "/api/queue/add", body).status_code == 200
    _until(lambda: len(worker.words) == 2)
    assert worker.words == ["Long.", words or "What is in this picture?"]
    assert _texts(_chat(origin, chat)["queue"]) == ["Later."]
    assert not list((tmp_path / "uploads" / "local").glob(f"{image}.*"))
    worker.gate(worker.words[1]).set()
    _until(lambda: worker.words[-1] == "Later.")


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("in_line", [False, True])
def test_a_message_another_interrupts_stays_in_the_chat_though_nothing_came_of_it(
    site: tuple[ChatService, _Worker, str], *, known: bool, queued: bool, in_line: bool
) -> None:
    service, worker, origin = site
    chat = None
    if known:
        worker.gate("Before.").set()
        chat = _start(origin, "Before.", "b" * 32)
        _until(lambda: not service.holds("local"))
    with contextlib.ExitStack() as held:
        if in_line:  # another account's request has the only model turn
            held.enter_context(service.claim("another", "c" * 32, threading.Event()))
        first = {"chat": chat, "message": "First."}
        run = _post(origin, "/api/queue/add", first).json()["run"]
        chat, request = run["chat"], run["request"]
        _until(lambda: in_line or "First." in worker.words)
        if queued:
            waiting = _post(origin, "/api/queue/add", {"chat": chat, "message": "Second."})
            item = waiting.json()["queue"]["items"][0]["id"]
            sent = _post(origin, "/api/queue/send", {"chat": chat, "id": item})
        else:
            body = {"chat": chat, "request": request, "message": "Second.", "interrupt": True}
            sent = _post(origin, "/api/queue/add", body)
        assert sent.status_code == 200
        _until(lambda: (run := service.run_of("local", chat)) and run.request != request)
    worker.gate("Second.").set()
    _until(lambda: not service.holds("local"))
    said = _chat(origin, chat)["messages"][2 if known else 0 :]
    assert [(one["role"], one["content"], one.get("stopped", False)) for one in said] == [
        ("user", "First.", False),
        ("assistant", "", True),
        ("user", "Second.", False),
        ("assistant", "Answered: Second.", False),
    ]
    assert ("First." in worker.words) != in_line


def test_a_stop_after_an_interrupt_takes_no_message_away(
    site: tuple[ChatService, _Worker, str], tmp_path: Path
) -> None:
    service, worker, origin = site
    worker.ending = lambda: service.stop("local", "a" * 32)
    chat = _start(origin, "First.", "a" * 32)
    _until(worker.running.is_set)
    worker.gate("Second.").set()
    body = {"chat": chat, "request": "a" * 32, "message": "Second.", "interrupt": True}
    assert _post(origin, "/api/queue/add", body).status_code == 200
    _until(lambda: "Second." in worker.words and not service.holds("local"))
    assert _saved(tmp_path, chat) == ["First.", "", "Second.", "Answered: Second."]


@pytest.mark.parametrize("replaced", [True, False])
def test_a_stop_during_the_look_at_the_account_is_not_missed_in_the_line(
    tmp_path: Path, *, replaced: bool
) -> None:
    service = ChatService(_model(), sandbox=cast("Any", _Worker()))
    chats = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3")
    chats.file.parent.mkdir(parents=True)

    def alive() -> bool:
        service.stop("local", "a" * 32, replaced=replaced)
        return True

    with service.seated(service.admit("another", "c" * 32, threading.Event())):
        run = service.start_run(chats, None, "First.", request="a" * 32, alive=alive)
        _until(lambda: run.outcome)
    assert run.outcome == "stopped"
    assert _saved(tmp_path, run.chat) == (["First.", ""] if replaced else [])


def test_a_revoked_account_keeps_nothing_of_what_waits_in_the_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ChatService(_model(), sandbox=cast("Any", _Worker()))
    chats = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3")
    chats.file.parent.mkdir(parents=True)
    kept: list[object] = []
    monkeypatch.setattr(chat, "keep_waiting", lambda *args, **_kw: bool(kept.append(args)))
    for stop in (service.stop_profile, lambda name: service.stop_session(name, "browser")):
        with service.seated(service.admit("another", "c" * 32, threading.Event())):
            run = service.start_run(chats, None, "First.", request="a" * 32, session="browser")
            stop("local")
            _until(lambda run=run: run.outcome and not service.holds("local"))
    assert not kept


def test_a_chat_whose_first_message_was_interrupted_still_gets_a_title(
    site: tuple[ChatService, _Worker, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, worker, origin = site
    for module in (chat, turn_worker):
        monkeypatch.setattr(module, "infer_title", lambda _model, words, *_: f"About {words}")
    worker.gate("Second.").set()
    worker.gate("Third.").set()
    key = _start(origin, "First.", "a" * 32)
    _until(worker.running.is_set)
    body = {"chat": key, "request": "a" * 32, "message": "Second.", "interrupt": True}
    assert _post(origin, "/api/queue/add", body).status_code == 200
    _until(lambda: _chat(origin, key)["title"] == "About Second.")
    _start(origin, "Third.", "d" * 32, key)
    _until(lambda: "Third." in worker.words and not service.holds("local"))
    assert _chat(origin, key)["title"] == "About Second."


def test_a_new_chat_is_found_while_its_next_message_starts(
    site: tuple[ChatService, _Worker, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its first message was stopped, so nothing of it is saved yet and nothing runs in it.
    service, worker, origin = site
    starting, go = threading.Event(), threading.Event()
    real = cast("Callable[..., object]", service.start_run)

    def slow(*args: object, **kw: object) -> object:
        starting.set()
        assert go.wait(10)
        return real(*args, **kw)

    key = _start(origin, "First.", "a" * 32)
    _until(worker.running.is_set)
    monkeypatch.setattr(ChatService, "start_run", lambda _self, *args, **kw: slow(*args, **kw))
    body = {"chat": key, "request": "a" * 32, "message": "Second.", "interrupt": True}
    with ThreadPoolExecutor(2) as pool:
        added = pool.submit(_post, origin, "/api/queue/add", body)
        assert starting.wait(10)
        look = pool.submit(_chat, origin, key)
        threading.Timer(0.3, go.set).start()
        opened = look.result(timeout=10)
        assert added.result(timeout=10).status_code == 200
    assert opened.get("running"), opened


def test_a_chat_saved_while_it_is_opened_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ChatService(_model(), sandbox=cast("Any", _Worker()))
    chats = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3")
    chats.file.parent.mkdir(parents=True)
    key, looks = "a" * 32, itertools.count()
    real = cast("Callable[..., object]", chats.get)

    def first_look_misses(*args: object, **kw: object) -> object:
        if next(looks) == 0:
            assert real(*args, **kw) is None
            chats.add(key, "A title", "First.", "Answered: First.", 1)
            return None
        return real(*args, **kw)

    monkeypatch.setattr(Chats, "get", lambda _self, *args, **kw: first_look_misses(*args, **kw))
    found = run_control.chat_detail(service, chats, key)
    assert found is not None
    assert found["title"] == "A title"


def test_a_reply_that_is_whole_when_the_stop_comes_is_kept(tmp_path: Path) -> None:
    worker = _Worker()
    ticks = itertools.count()  # so late each time that the account is looked at again
    service = ChatService(_model(), sandbox=cast("Any", worker), clock=lambda: next(ticks))
    chats = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3")
    chats.file.parent.mkdir(parents=True)
    worker.gate("First.").set()
    looks: list[None] = []

    def alive() -> bool:
        if worker.words:
            looks.append(None)
        return len(looks) < 3  # after its worker's end and once more it is kept, unasked

    run = service.start_run(chats, None, "First.", request="a" * 32, alive=alive)
    _until(lambda: run.outcome)
    assert run.outcome == "done"
    assert _saved(tmp_path, run.chat) == ["First.", "Answered: First."]


def test_interrupt_again_uses_the_replacement_request(
    site: tuple[ChatService, _Worker, str],
) -> None:
    service, worker, origin = site
    chat = _start(origin, "First.", "a" * 32)
    _until(worker.running.is_set)
    for words in ("Second.", "Third."):
        run = service.run_of("local", chat)
        assert run is not None
        body = {"chat": chat, "request": run.request, "message": words, "interrupt": True}
        assert _post(origin, "/api/queue/add", body).status_code == 200
        _until(lambda expected=words: worker.words[-1] == expected)
    assert worker.words == ["First.", "Second.", "Third."]


def test_what_waits_is_kept_as_both_servers_read_it(tmp_path: Path) -> None:
    """The Rust server reads the same cases (`host-rs/web/src/runs/queue.rs`)."""
    root, chat, other = tmp_path / "profiles" / "mine", "a" * 32, "b" * 32
    case = json.loads(CASE.read_text("utf-8"))
    file = queue_file(root)
    file.parent.mkdir()

    def kept(words: str) -> Queues:
        file.write_text(words, "utf-8")
        return Queues()

    queues = kept(case["kept"])
    assert {name: queues.view(root, name) for name in case["shown"]} == case["shown"]
    assert queues.edit(root, chat, f"{3:032x}", "/compact the plan")
    assert file.read_text("utf-8") == case["kept"]
    for words in case["damaged"]:
        assert kept(words).waiting(root) == []
    for item in case["odd"]:
        chats = {chat: {"held": False, "items": [item, case["older"]]}}
        queues = kept(json.dumps({"version": 1, "chats": chats}))
        assert [row["id"] for row in queues.view(root, chat)["items"]] == [case["older"]["id"]]
    many = [case["older"] | {"id": f"{n:032x}"} for n in range(25)]
    chats = {name: {"items": many} for name in (chat, other, "c" * 32)}
    found = kept(json.dumps({"version": 1, "chats": chats})).waiting(root)
    assert {name: count for name, _, count in found} == {chat: 20, other: 20}
