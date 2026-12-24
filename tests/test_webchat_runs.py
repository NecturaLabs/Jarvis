"""A web request is a run the server owns: it outlives the page, which follows it again."""

import io
import json
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, override

import httpx
import pytest
from PIL import Image

from jarvis.agent.constants import MAINTENANCE, STOPPED
from jarvis.config import ModelConfig
from jarvis.contract import TEXTS
from jarvis.model import ModelCancelledError, ModelError, StrataModel
from jarvis_host.webchat import runs
from jarvis_host.webchat.chat import (
    ChatBusyError,
    ChatDrainingError,
    ChatElsewhereError,
    ChatService,
    ChatStoppedError,
)
from jarvis_host.webchat.queue import Queued
from jarvis_host.webchat.runs import BUSY_ELSEWHERE, NO_RUN, Run, runs_folder
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.verification import LABEL
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from jarvis.pictures import Picture
    from jarvis_host.webchat.web_state import WebTurn

INCOMPLETE = "\n\n" + TEXTS["site_check"]["incomplete"]


def _model() -> StrataModel:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        piece = {"choices": [{"delta": {"content": "Ready."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )


@pytest.fixture
def make_run() -> Iterator[Callable[..., Run]]:
    """Make runs the way the service does, and close their files at the end of the test."""
    made: list[Run] = []

    def make(file: Path | None = None) -> Run:
        run = Run("p", "c" * 32, "r" * 32, file=file)
        made.append(run)
        return run

    yield make
    for run in made:
        run.close()


def _events(run: Run, after: int = 0) -> list[dict[str, Any]]:
    return [json.loads(line) for line in run.backlog(after, run.seq)]


# --- the numbered event log ----------------------------------------------------------------


def test_every_event_gets_its_number_in_order_and_audio_gets_none(
    tmp_path: Path, make_run: Callable[..., Run]
) -> None:
    run = make_run(tmp_path / "run.ndjson")
    run.emit("started", id="c" * 32, title="Hi")
    run.emit("audio", seq=4, data="AAAA")  # a piece of speech: heard now or never
    run.emit("draft", text="x")
    assert [(e["type"], e["seq"]) for e in _events(run)] == [("started", 1), ("progress", 2)]
    assert run.seq == 2
    assert run.title == "Hi"


def test_a_page_follows_from_where_it_stopped_then_live_to_the_end(
    tmp_path: Path, make_run: Callable[..., Run]
) -> None:
    run = make_run(tmp_path / "run.ndjson")
    for n in range(5):
        run.emit("draft", text=str(n))
    sub = run.subscribe(after=3)
    stream = sub.stream(ping_s=0.05)
    assert [json.loads(cast("bytes", next(stream)))["seq"] for _ in range(2)] == [4, 5]
    assert next(stream) is None  # quiet: the page is pinged
    run.emit("draft", text="live")
    assert json.loads(cast("bytes", next(stream)))["seq"] == 6
    run.emit("done", text="Finished.")
    run.close()
    assert json.loads(cast("bytes", next(stream)))["seq"] == 7
    assert list(stream) == []  # and its stream ends
    assert run.finished


def test_events_older_than_the_memory_are_read_back_from_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_run: Callable[..., Run]
) -> None:
    monkeypatch.setattr(runs, "MEMORY_BYTES", 600)
    run = make_run(tmp_path / "run.ndjson")
    for _ in range(40):
        run.emit("draft", text="x" * 50)
    assert [e["seq"] for e in _events(run)] == list(range(1, 41))
    (tmp_path / "run.ndjson").unlink()  # with the file gone only what memory kept is left
    kept = [e["seq"] for e in _events(run)]
    assert kept[-1] == 40
    assert 1 < len(kept) < 20


def test_a_page_that_lags_too_far_behind_is_let_go_and_follows_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runs, "SUBSCRIBER_BYTES", 300)
    run = Run("p", "c" * 32, "r" * 32)
    sub = run.subscribe()
    for _ in range(20):
        run.emit("draft", text="x" * 50)
    lines = [line for line in sub.stream(ping_s=0.05) if line is not None]
    assert sub.dropped
    assert len(lines) < 20
    last = json.loads(lines[-1])["seq"] if lines else 0
    assert [e["seq"] for e in _events(run, last)] == list(range(last + 1, 21))


def test_a_run_file_is_read_back_after_a_restart_and_a_cut_line_is_skipped(
    tmp_path: Path, make_run: Callable[..., Run]
) -> None:
    file = tmp_path / "run.ndjson"
    run = make_run(file)
    for n in range(3):
        run.emit("draft", text=str(n))
    run.suspend()
    with file.open("ab") as handle:
        handle.write(b'{"type": "draft", "seq": 4, "te')  # the crash cut this line
    again = Run.restore(file, "p", "c" * 32, "r" * 32)
    try:
        assert again.seq == 3
        again.emit("resumed", after_s=5)
        assert [e["seq"] for e in _events(again)] == [1, 2, 3, 4]
    finally:
        again.close()


def test_a_suspended_run_makes_no_more_events_and_ends_every_stream() -> None:
    run = Run("p", "c" * 32, "r" * 32)
    run.emit("draft", text="a")
    sub = run.subscribe()
    run.suspend()
    run.emit("stopped")  # the worker's end is not an end of the run
    assert run.cut
    assert not run.finished
    assert [json.loads(line)["seq"] for line in sub.stream(ping_s=0.05) if line] == [1]
    assert run.seq == 1


@pytest.mark.parametrize(
    ("reply", "failure"),
    [
        (MAINTENANCE, "ModelError"),
        (f"{LABEL}One file was read.\n\n{MAINTENANCE}", "ModelError"),
        (f"Note saved. {MAINTENANCE}", "ModelError"),
        (MAINTENANCE + INCOMPLETE, "ModelError"),
        ("Ready.", ""),
        (f"It says: {MAINTENANCE} That is all.", ""),
    ],
)
def test_a_reply_that_no_model_gave_is_known_as_a_failure(reply: str, failure: str) -> None:
    run = Run("p", "c" * 32, "r" * 32)
    run.emit("done", text=reply)
    assert (run.outcome, run.failure) == ("done", failure)


def test_a_run_file_is_bounded_but_keeps_the_events_that_matter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_run: Callable[..., Run]
) -> None:
    monkeypatch.setattr(runs, "FILE_BYTES", 400)
    file = tmp_path / "run.ndjson"
    run = make_run(file)
    for _ in range(30):
        run.emit("draft", text="x" * 50)
    run.emit("done", text="Finished.")
    assert file.stat().st_size < 1000
    assert b'"type": "done"' in file.read_bytes()


def test_even_the_events_that_matter_are_bounded_in_a_run_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_run: Callable[..., Run]
) -> None:
    monkeypatch.setattr(runs, "FILE_BYTES", 400)
    monkeypatch.setattr(runs, "ESSENTIAL_BYTES", 400)
    file = tmp_path / "run.ndjson"
    run = make_run(file)
    for n in range(500):  # a worker that spams its todo list
        run.emit("todos", todos=[{"content": f"item {n}", "status": "pending"}])
    run.emit("done", text="Finished.")
    assert file.stat().st_size < 1500
    assert b'"type": "done"' in file.read_bytes()


def test_a_runs_files_live_beside_the_profile_not_in_it(tmp_path: Path) -> None:
    folder = runs_folder(tmp_path / "profiles" / "abc")
    assert folder == tmp_path / "runs" / "abc"


# --- the service ---------------------------------------------------------------------------


class _Sandbox:
    """Stands in for the worker: reports a meter and a todo, then waits for the test."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.gate = threading.Event()
        self.resumes: list[object] = []
        self.words: list[str] = []
        self.owners: list[bool] = []  # whether each request was the owner's
        self.snapshot: dict[str, object] | None = None

    def reply(
        self,
        _profile: object,
        _model: object,
        _history: object,
        words: str,
        *,
        cancelled: Callable[[], bool],
        context: Callable[[dict[str, int | bool]], None],
        todos: Callable[[list[dict[str, str]]], None],
        checkpoint: Callable[[dict[str, object]], None],
        model_wait: Callable[[int | None], None],
        web_turn: WebTurn,
        resume: dict[str, object] | None = None,
        **_rest: object,
    ) -> str:
        self.words.append(words)
        self.owners.append(web_turn.web_owner)
        self.resumes.append(resume)
        model_wait(2)  # it waited for the model's turn behind two requests
        model_wait(None)
        context({"used": 10, "window": 100, "estimated": False})
        todos([{"content": "Plan it", "status": "in_progress"}])
        if self.snapshot is not None:
            checkpoint(self.snapshot)
        self.started.set()
        while not self.gate.wait(0.02):
            if cancelled():
                raise ModelCancelledError
        return "Finished."


def _snapshot(words: str = "Do the long thing.") -> dict[str, object]:
    return {
        "version": 1,
        "words": words,
        "steers": [],
        "summary": "Half done.",
        "ledger": [],
        "todos": [{"content": "Plan it", "status": "in_progress"}],
        "mode": "normal",
        "provenance": {},
        "elapsed_s": 1234.0,
        "thorough": False,
    }


def _site(tmp_path: Path, service: ChatService) -> tuple[Server, str]:
    server = Server(0, Site("", tmp_path, service))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        client.post("/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin})
    return server, origin


def _until(check: Callable[[], object], what: str = "the condition") -> None:
    end = time.monotonic() + 10
    while not check():
        assert time.monotonic() < end, f"{what} never held"
        time.sleep(0.01)


def _chats(tmp_path: Path, profile: str = "local") -> Chats:
    return Chats(tmp_path / "profiles" / profile / "chat.sqlite3")


def _open() -> tuple[ChatService, _Sandbox]:
    sandbox = _Sandbox()
    return ChatService(_model(), sandbox=cast("Any", sandbox)), sandbox


def _follow(
    origin: str, chat: str, *, after: int
) -> tuple[threading.Thread, list[dict[str, Any]], threading.Event]:
    """Follow a chat's run from a thread: the events it reads, and when the first one came."""
    lines: list[dict[str, Any]] = []
    joined = threading.Event()

    def follow() -> None:
        with (
            httpx.Client(base_url=origin, timeout=10, trust_env=False) as client,
            client.stream(
                "POST",
                "/api/run/follow",
                json={"chat": chat, "after": after},
                headers={"Origin": origin},
            ) as response,
        ):
            for line in response.iter_lines():
                if line:
                    lines.append(json.loads(line))
                    joined.set()

    thread = threading.Thread(target=follow)
    thread.start()
    return thread, lines, joined


def _send_and_leave(origin: str, body: dict[str, object], read: int) -> list[dict[str, Any]]:
    """Send a request, read `read` events, then close the connection (the tab is gone)."""
    events: list[dict[str, Any]] = []
    with (
        httpx.Client(base_url=origin, timeout=10, trust_env=False) as client,
        client.stream("POST", "/api/send", json=body, headers={"Origin": origin}) as response,
    ):
        for line in response.iter_lines():
            if line:
                events.append(json.loads(line))
            if len(events) >= read:
                break
    return events


def _assert_run_reported(origin: str, chat: str, run: Run) -> None:
    """The chat load and the profile payload say a run is going on (Contract C)."""
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        me = client.get("/api/me?init=1&chat=" + chat).json()
        loaded = client.get("/api/chat?chat=" + chat).json()
    assert me["run"]["chat"] == chat
    assert me["run"]["started_at"] == run.started_at
    assert me["active"]["running"]["seq"] >= 2
    assert loaded["running"]["started_at"] == run.started_at
    assert loaded["messages"] == []


def test_a_closed_connection_does_not_stop_the_run_and_a_follow_replays_it(
    tmp_path: Path,
) -> None:
    service, sandbox = _open()
    server, origin = _site(tmp_path, service)
    try:
        request = "a" * 32
        seen = _send_and_leave(origin, {"message": "Do it.", "request": request}, read=2)
        assert seen[0]["type"] == "started"
        chat = seen[0]["id"]
        assert [e["seq"] for e in seen] == [1, 2]
        assert sandbox.started.wait(5)
        run = service.run_of("local", chat)
        assert run is not None
        assert run.going()  # the page left; the run did not
        assert service.run_of("local", "f" * 32) is None

        _assert_run_reported(origin, chat, run)

        # A page that follows from event 2 gets the rest, live, until the run ends.
        thread, lines, joined = _follow(origin, chat, after=2)
        assert joined.wait(5)  # it is following: the run announces itself first
        sandbox.gate.set()
        thread.join(10)
        assert lines[0]["type"] == "run"
        assert lines[0]["chat"] == chat
        rest = lines[1:]
        assert all(e["seq"] > 2 for e in rest if e["type"] != "ping")
        seqs = [e["seq"] for e in rest if e["type"] != "ping"]
        assert seqs == sorted(seqs)
        assert rest[-1]["type"] == "done"

        # The reply is saved with its turn as before, and the run is forgotten.
        _until(lambda: service.run_of("local") is None, "the run ending")
        found = _chats(tmp_path).get(chat)
        assert found is not None
        assert [m["content"] for m in found[1]] == ["Do it.", "Finished."]
        # It lets go of its files after its queue went on, a moment after its last event.
        _until(lambda: not list((tmp_path / "runs").glob("*/*")), "the run forgetting its files")
    finally:
        sandbox.gate.set()
        server.shutdown()
        server.server_close()


def test_the_todo_list_and_meter_reach_the_page_and_the_todos_are_saved(tmp_path: Path) -> None:
    service, sandbox = _open()
    sandbox.gate.set()
    server, origin = _site(tmp_path, service)
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            response = client.post(
                "/api/send",
                json={"message": "Plan it.", "request": "b" * 32},
                headers={"Origin": origin},
            )
        events = [json.loads(line) for line in response.content.splitlines()]
        by_type = {e["type"]: e for e in events}
        assert by_type["context"]["used"] == 10
        assert by_type["context"]["window"] == 100
        assert by_type["todos"]["todos"] == [{"content": "Plan it", "status": "in_progress"}]
        assert [(e["waiting"], e["ahead"]) for e in events if e["type"] == "model_wait"] == [
            (True, 2),
            (False, 0),
        ]
        assert [e["seq"] for e in events if "seq" in e] == list(range(1, len(events) + 1))
        chat = by_type["started"]["id"]
        found = _chats(tmp_path).get(chat, with_images=True)
        assert found is not None
        assert found[1][-1]["todos"] == [{"content": "Plan it", "status": "in_progress"}]
    finally:
        server.shutdown()
        server.server_close()


def test_a_follow_with_no_run_going_says_so_and_a_bad_body_is_refused(tmp_path: Path) -> None:
    service, _sandbox = _open()
    server, origin = _site(tmp_path, service)
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            gone = client.post(
                "/api/run/follow",
                json={"chat": "a" * 32, "after": 0},
                headers={"Origin": origin},
            )
            assert json.loads(gone.content) == {"type": "error", "error": NO_RUN}
            for body in ({"chat": "x", "after": 0}, {"chat": "a" * 32, "after": -1}, {"after": 1}):
                bad = client.post("/api/run/follow", json=body, headers={"Origin": origin})
                assert bad.status_code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_a_message_to_another_chat_while_a_run_goes_on_is_refused_with_the_busy_chat(
    tmp_path: Path,
) -> None:
    service, sandbox = _open()
    server, origin = _site(tmp_path, service)
    try:
        seen = _send_and_leave(origin, {"message": "Long one.", "request": "a" * 32}, read=1)
        chat = seen[0]["id"]
        assert sandbox.started.wait(5)
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            refused = client.post(
                "/api/send",
                json={"message": "Another.", "request": "b" * 32, "chat": "e" * 32},
                headers={"Origin": origin},
            )
            new = client.post(
                "/api/send",
                json={"message": "A new chat.", "request": "c" * 32},
                headers={"Origin": origin},
            )
        for response in (refused, new):
            assert json.loads(response.content) == {
                "type": "error",
                "error": BUSY_ELSEWHERE,
                "busy_chat": chat,
            }
    finally:
        sandbox.gate.set()
        server.shutdown()
        server.server_close()


def test_stop_ends_the_run_by_its_request_or_by_its_chat_after_the_page_came_back(
    tmp_path: Path,
) -> None:
    service, sandbox = _open()
    server, origin = _site(tmp_path, service)
    try:
        seen = _send_and_leave(origin, {"message": "Long.", "request": "a" * 32}, read=1)
        chat = seen[0]["id"]
        assert sandbox.started.wait(5)
        page, lines, joined = _follow(origin, chat, after=0)
        assert joined.wait(5)
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            # A page that was closed does not know the request: it names the chat.
            client.post(
                "/api/stop",
                json={"request": "f" * 32, "chat": chat},
                headers={"Origin": origin},
            )
        page.join(10)
        assert lines[-1]["type"] == "stopped"
        _until(lambda: service.run_of("local") is None)
        assert _chats(tmp_path).get(chat) is None  # stopped before it wrote or did anything
    finally:
        sandbox.gate.set()
        server.shutdown()
        server.server_close()


def test_a_run_belongs_to_its_profile(tmp_path: Path) -> None:
    service, sandbox = _open()
    mine = _chats(tmp_path, "mine")
    run = service.start_run(mine, None, "Long one.", request="a" * 32)
    try:
        assert sandbox.started.wait(5)
        assert service.run_of("mine", run.chat) is run
        assert service.run_of("other", run.chat) is None  # another profile finds nothing
        assert service.run_of("other") is None
        service.stop("other", "a" * 32, run.chat)  # nor can it stop it
        time.sleep(0.2)
        assert run.going()
        service.stop("mine", "a" * 32)
        _until(lambda: run.finished)
    finally:
        sandbox.gate.set()


def test_a_revoked_profile_ends_its_run(tmp_path: Path) -> None:
    service, sandbox = _open()
    allowed = threading.Event()
    allowed.set()
    run = service.start_run(
        _chats(tmp_path, "mine"), None, "Long.", request="a" * 32, alive=allowed.is_set
    )
    try:
        assert sandbox.started.wait(5)
        allowed.clear()
        _until(lambda: run.finished, "the run ending")
        assert _events(run)[-1]["type"] == "stopped"
    finally:
        sandbox.gate.set()


def test_a_second_chat_of_the_profile_is_refused_while_a_run_goes_on(tmp_path: Path) -> None:
    service, sandbox = _open()
    chats = _chats(tmp_path, "mine")
    run = service.start_run(chats, None, "Long one.", request="a" * 32)
    try:
        assert sandbox.started.wait(5)
        with pytest.raises(ChatElsewhereError) as refused:
            service.start_run(chats, "d" * 32, "Another.", request="b" * 32)
        assert refused.value.chat == run.chat
    finally:
        sandbox.gate.set()
        _until(lambda: service.run_of("mine") is None)


# --- a restart ------------------------------------------------------------------------------


def test_a_drained_restart_resumes_the_run_and_a_follow_replays_across_the_gap(
    tmp_path: Path,
) -> None:
    first, sandbox = _open()
    sandbox.snapshot = _snapshot()
    chats = _chats(tmp_path, "mine")
    run = first.start_run(chats, None, "Do the long thing.", request="a" * 32)
    assert sandbox.started.wait(5)
    chat = run.chat
    before = run.seq
    assert before >= 3  # started, the meter, the todo list

    # SIGTERM: no new run is taken; the running one is set aside, not stopped.
    assert first.drain(wait_s=10) == 1
    with pytest.raises(ChatDrainingError):
        first.start_run(_chats(tmp_path, "other"), None, "Late.", request="c" * 32)
    assert run.cut
    assert not run.finished
    assert first.run_of("mine") is None
    assert (tmp_path / "runs" / "mine" / f"{chat}.{'a' * 32}.json").exists()
    assert _chats(tmp_path, "mine").get(chat) is None

    # The next start finds it and takes it up in a new worker, with its checkpoint.
    second, sandbox2 = _open()
    sandbox2.gate.set()
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 1
    _until(lambda: second.run_of("mine") is None, "the resumed run ending")
    assert sandbox2.resumes == [
        _snapshot() | {"todos": [{"content": "Plan it", "status": "in_progress"}]}
    ]
    assert sandbox2.words == ["Do the long thing."]

    # The page that was following from before the restart sees one unbroken log.
    found = _chats(tmp_path, "mine").get(chat)
    assert found is not None
    assert [m["content"] for m in found[1]] == ["Do the long thing.", "Finished."]


@pytest.mark.parametrize("still", [True, False])
@pytest.mark.parametrize("began", [True, False])
def test_a_run_goes_on_as_the_owners_only_while_the_account_is(
    tmp_path: Path, began: bool, still: bool
) -> None:
    first, sandbox = _open()
    sandbox.snapshot = _snapshot()
    first.start_run(
        _chats(tmp_path, "mine"), None, "Do the long thing.", request="a" * 32, web_owner=began
    )
    assert sandbox.started.wait(5)
    assert first.drain(wait_s=10) == 1
    (tmp_path / "profiles" / "mine").mkdir(parents=True, exist_ok=True)
    second, sandbox2 = _open()
    accounts = SimpleNamespace(
        store=SimpleNamespace(is_owner={"mine": still}.__getitem__, prepare=lambda: None)
    )
    Server(0, Site("", tmp_path, second, cast("Any", accounts)), bind=False).server_close()
    sandbox2.gate.set()
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 1
    _until(lambda: second.run_of("mine") is None, "the resumed run ending")
    assert (sandbox.owners, sandbox2.owners) == ([began], [began and still])


def test_the_resumed_runs_events_continue_the_numbering_with_a_resumed_event(
    tmp_path: Path,
) -> None:
    first, sandbox = _open()
    sandbox.snapshot = _snapshot()
    chats = _chats(tmp_path, "mine")
    chats.recent()  # the profile's folder exists once its page has loaded
    run = first.start_run(chats, None, "Do the long thing.", request="a" * 32)
    assert sandbox.started.wait(5)
    before = run.seq
    first.drain(wait_s=10)

    second, sandbox2 = _open()
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 1
    again = second.run_of("mine")
    assert again is not None
    assert sandbox2.started.wait(5)
    assert again.seq > before
    log = _events(again)
    assert [e["seq"] for e in log] == list(range(1, again.seq + 1))
    assert [e for e in log if e["type"] == "resumed"] == [
        {"type": "resumed", "seq": before + 1, "after_s": 1234}
    ]
    assert second.run_of("mine", again.chat) is again  # the page can follow it
    sandbox2.gate.set()
    _until(lambda: again.finished)
    assert _events(again)[-1]["type"] == "done"


def test_a_run_that_was_cut_too_often_or_whose_profile_is_gone_is_given_up(
    tmp_path: Path,
) -> None:
    first, sandbox = _open()
    sandbox.snapshot = _snapshot()
    _chats(tmp_path, "mine").recent()  # the profile's folder exists once its page has loaded
    run = first.start_run(_chats(tmp_path, "mine"), None, "Long.", request="a" * 32)
    assert sandbox.started.wait(5)
    first.drain(wait_s=10)
    meta_file = tmp_path / "runs" / "mine" / f"{run.chat}.{'a' * 32}.json"
    meta = json.loads(meta_file.read_text())
    meta["resumes"] = 3
    meta_file.write_text(json.dumps(meta))
    second, _sandbox2 = _open()
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 0
    assert not meta_file.exists()

    orphan = tmp_path / "runs" / "gone"
    orphan.mkdir(parents=True)
    (orphan / f"{'d' * 32}.json").write_text("{}")
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 0


def test_a_damaged_or_forged_run_file_is_not_resumed(tmp_path: Path) -> None:
    (tmp_path / "profiles" / "mine").mkdir(parents=True)  # the profile exists
    folder = tmp_path / "runs" / "mine"
    folder.mkdir(parents=True)
    forged = {
        "version": 1,
        "chat": "../../etc",
        "request": "a" * 32,
        "display": "x",
        "prompt": "x",
        "effort": "",
        "web_owner": True,
        "session": "not-a-session",
        "sent_ms": 1,
        "started_at": 1.0,
        "title": "t",
        "resumes": 0,
        "existing": False,
        "checkpoint": None,
    }
    (folder / f"{'a' * 32}.json").write_text(json.dumps(forged))
    (folder / f"{'b' * 32}.json").write_text("not json")
    service, _sandbox = _open()
    assert service.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 0
    assert not list(folder.glob("*.json"))


def test_signing_out_ends_only_the_run_that_session_started(tmp_path: Path) -> None:
    service, sandbox = _open()
    run = service.start_run(
        _chats(tmp_path, "mine"), None, "Long.", request="a" * 32, session="s" * 32
    )
    try:
        assert sandbox.started.wait(5)
        service.stop_session("mine", "t" * 32)  # another browser session signing out
        time.sleep(0.2)
        assert run.going()
        service.stop_session("mine", "s" * 32)
        _until(lambda: run.finished, "the run ending")
        assert _events(run)[-1]["type"] == "stopped"
    finally:
        sandbox.gate.set()


# --- stop, steer and the files of runs in one chat -------------------------------------------


def _post(origin: str, path: str, body: Mapping[str, object]) -> httpx.Response:
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        return client.post(path, json=body, headers={"Origin": origin})


def test_stop_and_steer_name_the_chat_alone_from_a_page_that_did_not_start_the_run(
    tmp_path: Path,
) -> None:
    service, sandbox = _open()
    server, origin = _site(tmp_path, service)
    try:
        seen = _send_and_leave(origin, {"message": "Long.", "request": "a" * 32}, read=1)
        chat = seen[0]["id"]
        assert sandbox.started.wait(5)
        page, lines, joined = _follow(origin, chat, after=0)
        assert joined.wait(5)
        # Another tab, or the page after a reload, knows the run only by its chat.
        steered = _post(origin, "/api/steer", {"chat": chat, "message": "Also this."})
        assert steered.status_code == 200
        assert steered.json()["steered"] is True
        stopped = _post(origin, "/api/stop", {"chat": chat})
        assert stopped.status_code == 200
        assert stopped.json() == {"stopped": True}
        page.join(10)
        assert lines[-1]["type"] == "stopped"
        for body in ({}, {"chat": "x"}, {"request": 5}):
            assert _post(origin, "/api/stop", body).status_code == 400
    finally:
        sandbox.gate.set()
        server.shutdown()
        server.server_close()


def test_a_stop_that_arrives_before_its_send_stops_the_send_when_it_comes(tmp_path: Path) -> None:
    service, sandbox = _open()
    sandbox.gate.set()
    server, origin = _site(tmp_path, service)
    try:
        # Over a slow link Stop can reach the server before the message it stops.
        early = _post(origin, "/api/stop", {"request": "a" * 32})
        assert early.json() == {"stopped": False}  # nothing was running yet
        sent = _post(origin, "/api/send", {"message": "Never mind.", "request": "a" * 32})
        events = [json.loads(line) for line in sent.content.splitlines()]
        assert [e["type"] for e in events] == ["stopped"]
        assert sandbox.words == []  # no worker started
        assert service.run_of("local") is None
        assert not _chats(tmp_path).recent()
        # Another request is not touched by it.
        again = _post(origin, "/api/send", {"message": "Now.", "request": "b" * 32})
        assert json.loads(again.content.splitlines()[-1])["type"] == "done"
    finally:
        server.shutdown()
        server.server_close()


class _Scripted:
    """A worker per request: each call runs the next script; a script may wait for its gate."""

    def __init__(self, *scripts: Callable[..., str]) -> None:
        self.scripts = list(scripts)
        self.words: list[str] = []
        self.histories: list[list[dict[str, Any]]] = []
        self.started = [threading.Event() for _ in scripts]

    def reply(
        self,
        _profile: object,
        _model: object,
        history: list[dict[str, Any]],
        words: str,
        **kw: object,
    ) -> str:
        n = len(self.words)
        self.words.append(words)
        self.histories.append(history)
        self.started[n].set()
        return self.scripts[n](**kw)


def _answers(text: str) -> Callable[..., str]:
    return lambda **_kw: text


def _waits(gate: threading.Event, text: str = "Finished.") -> Callable[..., str]:
    def script(*, cancelled: Callable[[], bool], **_kw: object) -> str:
        while not gate.wait(0.02):
            if cancelled():
                raise ModelCancelledError
        return text

    return script


class _Speaking:
    """A reply's speech that goes on after its text is done, until the test lets it end."""

    ends = threading.Event()

    def feed(self, _text: str) -> None: ...
    def abort(self) -> None: ...
    def close(self) -> None: ...

    def finish_later(self, _reply: str) -> threading.Thread:
        thread = threading.Thread(target=self.ends.wait, args=(10,), daemon=True)
        thread.start()
        return thread


def test_runs_one_after_another_in_one_chat_keep_their_own_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    speaking = _Speaking()
    speaking.ends = threading.Event()
    monkeypatch.setattr(ChatService, "_make_speaker", lambda *_a, **_k: speaking)
    second_gate = threading.Event()
    sandbox = _Scripted(_answers("First."), _waits(second_gate, "Second."))
    service = ChatService(_model(), sandbox=cast("Any", sandbox))
    chats = _chats(tmp_path, "mine")
    first = service.start_run(chats, None, "One.", request="a" * 32, speak=True)
    _until(lambda: first.finished, "the first reply")
    # Its speech goes on; the next message of the chat starts meanwhile.
    second = service.start_run(chats, first.chat, "Two.", request="b" * 32)
    assert sandbox.started[1].wait(5)
    folder = tmp_path / "runs" / "mine"

    def own_files() -> tuple[Path, Path]:
        metas = [
            m for m in folder.glob("*.json") if json.loads(m.read_text())["request"] == "b" * 32
        ]
        assert len(metas) == 1, "the second run keeps its own request file"
        return metas[0], metas[0].with_suffix(".ndjson")

    meta, events = own_files()
    lines = [json.loads(line) for line in events.read_text().splitlines()]
    assert [e["seq"] for e in lines] == list(range(1, second.seq + 1))  # none of the first's
    speaking.ends.set()  # the first run's speech ends and it forgets its files
    _until(lambda: service.run_of("mine") is second and not first.going())
    time.sleep(0.2)
    assert meta.exists()
    assert events.exists()
    assert [json.loads(line)["seq"] for line in second.backlog(0, second.seq)] == list(
        range(1, second.seq + 1)
    )
    second_gate.set()
    _until(lambda: service.run_of("mine") is None, "the second reply")
    _until(lambda: not list(folder.glob("*")), "the second run forgetting its files")


def _partial(
    *,
    draft: Callable[[str], None],
    step: Callable[[dict[str, object]], None],
    cancelled: Callable[[], bool],
    **_kw: object,
) -> str:
    step({"kind": "tool", "step_id": 1, "op": "web_search", "detail": "checkers history"})
    draft("Checkers is older than")
    while not cancelled():
        time.sleep(0.02)
    raise ModelCancelledError


def test_a_stopped_request_keeps_steps_without_unchecked_words(
    tmp_path: Path,
) -> None:
    sandbox = _Scripted(_partial, _answers("Fine."))
    service = ChatService(_model(), sandbox=cast("Any", sandbox))
    chats = _chats(tmp_path, "mine")
    run = service.start_run(chats, None, "Tell me about checkers.", request="a" * 32)
    _until(lambda: any(e["type"] == "step" for e in _events(run)), "the tool receipt")
    service.stop("mine", "a" * 32)
    _until(lambda: service.run_of("mine") is None, "the run ending")
    assert _events(run)[-1]["type"] == "stopped"
    found = chats.get(run.chat, with_images=True)
    assert found is not None, "a stopped request with output is saved"
    asked, answer = found[1]
    assert asked["content"] == "Tell me about checkers."
    assert not answer["content"]
    assert "Checkers is older than" not in str(_events(run))
    assert answer.get("stopped") is True
    assert [s["action"] for s in answer.get("steps", [])] == ["search"]
    assert [s["status"] for s in answer.get("steps", [])] == ["stopped"]
    # The next request reads it, told that the owner stopped it there.
    service.start_run(chats, run.chat, "Go on.", request="b" * 32)
    _until(lambda: service.run_of("mine") is None and len(sandbox.words) == 2)
    told = sandbox.histories[1][-1]["content"]
    assert "Checkers is older than" not in told
    assert told.endswith(STOPPED.replace("owner", "user"))
    kept = sandbox.histories[1][-1]["memory"]
    assert "Searching the web (unconfirmed)" in kept["actions"]


def _breaks(how: Exception | str, *, acted: bool = True) -> Callable[..., str]:
    def script(*, step: Callable[[dict[str, object]], None], **_kw: object) -> str:
        if acted:
            step({"kind": "tool", "step_id": 1, "op": "run_command", "detail": "make"})
        if isinstance(how, str):
            return how
        raise how

    return script


@pytest.mark.parametrize(
    ("how", "reply"),
    [
        (ModelError("The engine stopped."), MAINTENANCE),
        (WorkspaceError(), "This profile's isolated workspace is unavailable."),
        (" ", "The model returned an empty reply. Try sending again."),
    ],
)
def test_a_request_that_fails_after_it_began_something_is_kept_and_told_to_the_next(
    tmp_path: Path, how: Exception | str, reply: str
) -> None:
    sandbox = _Scripted(_breaks(how), _answers("Fine."))
    service = ChatService(_model(), sandbox=cast("Any", sandbox))
    chats = _chats(tmp_path, "mine")
    run = service.start_run(chats, None, "Build it.", request="a" * 32)
    _until(lambda: service.run_of("mine") is None, "the run ending")
    done = _events(run)[-1]
    assert (done["type"], done["text"], done["turn"]) == ("done", reply, 0)
    found = chats.get(run.chat, with_images=True)
    assert found is not None
    asked, answer = found[1]
    assert (asked["content"], answer["content"]) == ("Build it.", reply)
    assert "stopped" not in answer
    assert [s["status"] for s in answer.get("steps", [])] == ["unconfirmed"]
    service.start_run(chats, run.chat, "Go on.", request="b" * 32)
    _until(lambda: service.run_of("mine") is None and len(sandbox.words) == 2)
    kept = sandbox.histories[1][-1]["memory"]
    assert kept["actions"].startswith(
        "failed before it finished, after: Running a workspace command (unc"
    )
    assert kept["unfinished"] == "failed"


def test_a_request_that_fails_as_it_is_stopped_was_stopped(tmp_path: Path) -> None:
    def script(*, step: Callable[..., None], cancelled: Callable[[], bool], **_kw: object) -> str:
        step({"kind": "tool", "step_id": 1, "op": "run_command", "detail": "make"})
        while not cancelled():
            time.sleep(0.02)
        raise ModelError

    service = ChatService(_model(), sandbox=cast("Any", _Scripted(script)))
    chats = _chats(tmp_path, "mine")
    run = service.start_run(chats, None, "Build it.", request="a" * 32)
    _until(lambda: any(e["type"] == "step" for e in _events(run)), "the step")
    service.stop("mine", "a" * 32)
    _until(lambda: service.run_of("mine") is None, "the run ending")
    last = _events(run)[-1]
    assert (last["type"], last.get("saved")) == ("stopped", True)


def test_a_request_that_fails_before_it_began_anything_keeps_nothing(tmp_path: Path) -> None:
    service = ChatService(
        _model(), sandbox=cast("Any", _Scripted(_breaks(ModelError(), acted=False)))
    )
    chats = _chats(tmp_path, "mine")
    run = service.start_run(chats, None, "Build it.", request="a" * 32)
    _until(lambda: service.run_of("mine") is None, "the run ending")
    assert _events(run)[-1]["type"] == "error"
    assert chats.get(run.chat, with_images=True) is None


def test_a_resumed_run_stopped_at_once_keeps_what_its_checkpoint_held(tmp_path: Path) -> None:
    def waits(*, cancelled: Callable[[], bool], step: Callable[..., None], **_kw: object) -> str:
        step({"kind": "tool", "step_id": 1, "op": "write_file"})
        while not cancelled():
            time.sleep(0.02)
        raise ModelCancelledError

    first, sandbox = _open()
    sandbox.snapshot = {**_snapshot(), "provenance": {"turn_outside": "web", "outside": ["web"]}}
    chats = _chats(tmp_path, "mine")
    chats.recent()
    run = first.start_run(chats, None, "Long.", request="a" * 32)
    assert sandbox.started.wait(5)
    first.drain(wait_s=10)
    second = ChatService(_model(), sandbox=cast("Any", _Scripted(waits)))
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 1
    resumed = second.run_of("mine")
    assert resumed is not None
    _until(lambda: any(e["type"] == "step" for e in _events(resumed)))
    second.stop("mine", "a" * 32)
    _until(lambda: second.run_of("mine") is None, "the run ending")
    found = chats.get(run.chat, with_memory=True)
    assert found is not None
    kept = found[1][-1].get("memory")
    assert kept is not None
    assert kept["outside"] == "web"
    assert "Half done." in kept["looked"]


def test_a_run_cut_before_its_files_were_named_by_request_is_still_resumed(
    tmp_path: Path,
) -> None:
    first, sandbox = _open()
    sandbox.snapshot = _snapshot()
    _chats(tmp_path, "mine").recent()
    run = first.start_run(_chats(tmp_path, "mine"), None, "Long.", request="a" * 32)
    assert sandbox.started.wait(5)
    first.drain(wait_s=10)
    folder = tmp_path / "runs" / "mine"
    for suffix in (".json", ".ndjson"):  # as the version before kept them: by chat alone
        (folder / f"{run.chat}.{'a' * 32}{suffix}").rename(folder / f"{run.chat}{suffix}")
    second, sandbox2 = _open()
    sandbox2.gate.set()
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 1
    _until(lambda: second.run_of("mine") is None, "the resumed run ending")
    assert sandbox2.words == ["Long."]
    _until(lambda: not list(folder.glob("*")), "the resumed run forgetting its files")


def test_a_drained_run_with_words_on_the_page_saves_its_turn_once_after_the_resume(
    tmp_path: Path,
) -> None:
    sandbox = _Scripted(_partial)
    first = ChatService(_model(), sandbox=cast("Any", sandbox))
    chats = _chats(tmp_path, "mine")
    chats.recent()  # the profile's folder exists once its page has loaded
    run = first.start_run(chats, None, "Tell me about checkers.", request="a" * 32)
    _until(lambda: any(e["type"] == "step" for e in _events(run)), "the tool receipt")
    assert first.drain(wait_s=10) == 1
    assert chats.get(run.chat) is None  # a restart's cut keeps no turn: the resume makes it
    second = ChatService(_model(), sandbox=cast("Any", _Scripted(_answers("Fine."))))
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 1
    _until(lambda: second.run_of("mine") is None, "the resumed run ending")
    found = chats.get(run.chat)
    assert found is not None
    assert [m["content"] for m in found[1]] == ["Tell me about checkers.", "Fine."]


class _Blocking(_Speaking):
    """A reply's speech that holds the reply's model turn after its text is done."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    @override
    def finish_later(self, _reply: str) -> threading.Thread:
        self.entered.set()
        self.release.wait(10)
        thread = threading.Thread(target=lambda: None)
        thread.start()
        return thread


def test_a_stop_that_comes_while_a_request_waits_for_the_finished_reply_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    speaking = _Blocking()
    monkeypatch.setattr(ChatService, "_make_speaker", lambda *_a, **_k: speaking)
    sandbox = _Scripted(_answers("First."), _answers("Second."))
    service = ChatService(_model(), sandbox=cast("Any", sandbox))
    chats = _chats(tmp_path, "mine")
    first = service.start_run(chats, None, "One.", request="a" * 32, speak=True)
    assert speaking.entered.wait(5)  # its text is done, its model turn is not let go yet
    outcome: list[BaseException | None] = []

    def second() -> None:
        try:
            service.start_run(chats, first.chat, "Two.", request="b" * 32)
            outcome.append(None)
        except ChatStoppedError as error:
            outcome.append(error)

    thread = threading.Thread(target=second)
    thread.start()
    time.sleep(0.3)  # the second request waits for the first to let go
    assert service.stop("mine", "b" * 32) is False  # it is not here yet: the stop is kept
    speaking.release.set()
    thread.join(10)
    assert len(outcome) == 1
    assert isinstance(outcome[0], ChatStoppedError)
    assert sandbox.words == ["One."]
    _until(lambda: first.finished, "the first run letting go")


def test_a_stop_by_chat_while_a_run_is_being_set_up_ends_it(tmp_path: Path) -> None:
    sandbox = _Scripted(_waits(threading.Event()))
    service = ChatService(_model(), sandbox=cast("Any", sandbox))
    chats = _chats(tmp_path, "mine")
    stopped: list[bool] = []
    run = service.start_run(
        chats,
        None,
        "Long.",
        request="a" * 32,
        before_start=lambda run: stopped.append(service.stop("mine", "", run.chat)),
    )
    assert stopped == [True]  # the run was admitted but not launched when the stop named its chat
    _until(lambda: service.run_of("mine") is None, "the run ending")
    assert _events(run)[-1]["type"] == "stopped"


def test_a_corrupt_checkpoint_cannot_turn_into_a_fresh_request(tmp_path: Path) -> None:
    first, sandbox = _open()
    chats = _chats(tmp_path, "mine")
    chats.recent()
    run = first.start_run(chats, None, "Long.", request="c" * 32)
    assert sandbox.started.wait(5)
    first.drain(wait_s=10)
    assert run.file is not None
    file = run.file.with_suffix(".json")
    meta = json.loads(file.read_text())
    meta["checkpoint"] = {"version": 2, "words": "Long.", "proof": {}}
    file.write_text(json.dumps(meta))
    second, worker = _open()
    worker.gate.set()
    second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile))
    _until(lambda: second.run_of("mine") is None, "the reconciliation ending")
    assert worker.words == []
    saved = chats.get(run.chat)
    assert saved is not None
    assert "interrupted" in saved[1][-1]["content"].lower()


def test_restart_after_the_reply_commit_does_not_add_a_second_turn(tmp_path: Path) -> None:
    first, worker = _open()
    chats = _chats(tmp_path, "mine")
    chats.recent()
    run = first.start_run(chats, None, "Long.", request="e" * 32)
    assert worker.started.wait(5)
    first.drain(wait_s=10)
    assert run.file
    meta = json.loads(run.file.with_suffix(".json").read_text())
    chats.add(
        run.chat,
        "title",
        "Long.",
        "Saved.",
        time.time_ns(),
        sent=meta["sent_ms"],
        session=meta["session"],
    )
    second, again = _open()
    again.gate.set()
    second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile))
    _until(lambda: second.run_of("mine") is None, "restart to finish")
    assert not again.words
    found = chats.get(run.chat)
    assert found
    assert [m["content"] for m in found[1]] == ["Long.", "Saved."]


def test_drain_never_picks_up_an_acknowledged_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, sandbox = _open()
    sandbox.snapshot = _snapshot()
    ready = threading.Event()
    release = threading.Event()

    def held(timeout: float | None = None) -> bool:
        del timeout
        ready.set()
        release.wait(10)
        return False

    monkeypatch.setattr(sandbox.gate, "wait", held)
    chats = _chats(tmp_path, "mine")
    chats.recent()
    run = first.start_run(chats, None, "Do the long thing.", request="a" * 32)
    try:
        assert sandbox.started.wait(5)
        assert ready.wait(5)
        assert first.stop("mine", run.request)
        assert first.drain(wait_s=0) == 0
        assert not list((tmp_path / "runs" / "mine").glob("*.json"))
    finally:
        release.set()
        _until(lambda: first.run_of("mine") is None)
    second, _ = _open()
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 0


@pytest.mark.parametrize("bad", [1.5, 10**500, -(10**20)])
def test_invalid_recovery_timestamp_never_interrupts_startup(tmp_path: Path, bad: float) -> None:
    first, worker = _open()
    chats = _chats(tmp_path, "mine")
    chats.recent()
    run = first.start_run(chats, None, "Long.", request="e" * 32)
    assert worker.started.wait(5)
    first.drain(wait_s=10)
    assert run.file
    path = run.file.with_suffix(".json")
    meta = json.loads(path.read_bytes())
    path.write_text(json.dumps({**meta, "sent_ms": bad}))
    second, again = _open()
    again.gate.set()
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 0
    assert not again.words


@pytest.mark.parametrize("how", ["", "replaced"])
def test_a_request_the_program_noted_as_stopped_does_not_go_on(tmp_path: Path, how: str) -> None:
    first, worker = _open()
    chats = _chats(tmp_path, "mine")
    chats.recent()
    run = first.start_run(chats, None, "Long.", request="e" * 32)
    assert worker.started.wait(5)
    first.drain(wait_s=10)
    assert run.file
    run.file.with_suffix(".stopped").write_text(how)
    second, again = _open()
    again.gate.set()
    assert second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile)) == 0
    assert not again.words
    assert not list(run.file.parent.iterdir())
    _, messages = chats.get(run.chat) or ("", [])
    # The page gives back the words of a stopped one, but nobody those of a replaced one.
    assert [message["content"] for message in messages] == (["Long.", ""] if how else [])


@pytest.mark.parametrize("resumes", [0, 3])
def test_restart_after_a_committed_turn_advances_its_queue(tmp_path: Path, resumes: int) -> None:
    first, worker = _open()
    chats = _chats(tmp_path, "mine")
    chats.recent()
    run = first.start_run(chats, None, "Long.", request="e" * 32)
    assert worker.started.wait(5)
    first.drain(wait_s=10)
    assert run.file
    meta = json.loads(run.file.with_suffix(".json").read_bytes())
    chats.add(
        run.chat,
        "title",
        "Long.",
        "Saved.",
        time.time_ns(),
        sent=meta["sent_ms"],
        session=meta["session"],
    )
    run.file.with_suffix(".json").write_text(json.dumps({**meta, "resumes": resumes}))
    first.queues.add(chats.file.parent, run.chat, Queued("Next"))
    second, again = _open()
    again.gate.set()
    second.resume_runs(tmp_path, lambda profile: _chats(tmp_path, profile))
    _until(lambda: second.run_of("mine") is None, "next turn to finish")
    assert again.words == ["Next"]


def test_restore_keeps_cursor_after_journal_cap_and_repairs_torn_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_run: Callable[..., Run]
) -> None:
    path = tmp_path / "run.ndjson"
    monkeypatch.setattr(runs, "FILE_BYTES", 100)
    run = make_run(path)
    for _ in range(10):
        run.emit("draft", text="x" * 50)
    run.suspend()
    with path.open("ab") as stream:
        stream.write(b'{"seq":')
    again = Run.restore(path, "p", "c", "r")
    assert again.seq == run.seq
    again.emit("resumed")
    again.suspend()
    final = Run.restore(path, "p", "c", "r")
    assert final.seq == run.seq + 1
    assert _events(final)[-1]["type"] == "resumed"
    final.remove()
    assert not list(tmp_path.iterdir())


def test_follow_targets_the_committed_request_even_during_its_successor(tmp_path: Path) -> None:
    service, sandbox = _open()
    server, origin = _site(tmp_path, service)
    try:
        key = "a" * 32
        first = _send_and_leave(origin, {"message": "First", "request": key}, read=2)
        chat = first[0]["id"]
        sandbox.gate.set()
        _until(lambda: service.run_of("local") is None)
        body = {"chat": chat, "after": 2, "request": key}
        replay = json.loads(_post(origin, "/api/run/follow", body).content)
        assert replay["type"] == "done"
        assert replay["text"] == "Finished."
        assert replay["request"] == key
        sandbox.gate.clear()
        sandbox.started.clear()
        _send_and_leave(origin, {"chat": chat, "message": "Second", "request": "b" * 32}, read=2)
        assert sandbox.started.wait(5)
        assert json.loads(_post(origin, "/api/run/follow", body).content) == replay
    finally:
        sandbox.gate.set()
        server.shutdown()
        server.server_close()


def test_another_service_cannot_process_the_same_profile(tmp_path: Path) -> None:
    first, sandbox = _open()
    second, peer = _open()
    chats = _chats(tmp_path)
    try:
        first.start_run(chats, None, "First", request="a" * 32)
        assert sandbox.started.wait(5)
        with pytest.raises(ChatBusyError):
            second.start_run(chats, None, "Another", request="b" * 32)
    finally:
        sandbox.gate.set()
        peer.gate.set()
        _until(lambda: first.run_of("local") is None and second.run_of("local") is None)


def test_restarting_keeps_attached_picture_and_prior_activity(tmp_path: Path) -> None:
    chats = _chats(tmp_path, "mine")
    chats.recent()
    first = ChatService(_model(), sandbox=cast("Any", _Scripted(_partial)), vision=True)
    data = io.BytesIO()
    Image.new("RGB", (4, 4)).save(data, format="PNG")
    image = str(first.images.store_pending(chats.file.parent, data.getvalue())["image"])
    run = first.start_run(chats, None, "Inspect", request="a" * 32, images=[image])
    _until(lambda: any(e["type"] == "step" for e in _events(run)))
    assert first.drain(wait_s=10) == 1
    received: list[Picture] = []

    def finish(**kw: object) -> str:
        received.extend(cast("list[Picture]", kw["pictures"]))
        step = cast("Callable[[dict[str,object]],None]", kw["step"])
        step({"kind": "tool", "step_id": 1, "op": "web_search", "detail": "second search"})
        step({"kind": "tool_done", "step_id": 1, "outcome": "done"})
        return "Finished."

    second = ChatService(_model(), sandbox=cast("Any", _Scripted(finish)), vision=True)
    assert second.resume_runs(tmp_path, lambda _: chats) == 1
    _until(lambda: second.run_of("mine") is None)
    assert len(received) == 1
    assert received[0].width == 4
    saved = chats.get(run.chat, with_images=True)
    assert saved is not None
    rows = saved[1][-1]["steps"]
    assert [s["action"] for s in rows] == ["search", "note", "search"]
    assert rows[0]["status"] == "unconfirmed"
    assert rows[-1]["status"] == "done"
    _until(lambda: not list((tmp_path / "runs" / "mine").iterdir()))


def test_a_list_cleared_before_a_restart_is_still_cleared_when_the_run_goes_on(
    tmp_path: Path,
) -> None:
    chats = _chats(tmp_path, "mine")
    chat = "c" * 32
    open_task = [{"content": "Plan it", "status": "pending"}]
    chats.add(chat, "Plan", "Plan it", "Started.", 1, todos=open_task)

    def clear(*, todos: Callable[[list[dict[str, str]]], None], **kw: object) -> str:
        todos([])
        return cast("Callable[..., str]", _partial)(**kw)

    first = ChatService(_model(), sandbox=cast("Any", _Scripted(clear)))
    run = first.start_run(chats, chat, "Drop the plan", request="a" * 32)
    _until(lambda: any(e["type"] == "step" for e in _events(run)))
    assert first.drain(wait_s=10) == 1

    second = ChatService(_model(), sandbox=cast("Any", _Scripted(lambda **_: "Dropped.")))
    assert second.resume_runs(tmp_path, lambda _: chats) == 1
    _until(lambda: second.run_of("mine") is None)
    saved = chats.get(chat, with_images=True)
    assert saved is not None
    assert [reply.get("todos") for reply in saved[1][1::2]] == [open_task, []]


def test_chat_activity_loads_in_bounded_pages_by_request(tmp_path: Path) -> None:
    service, _ = _open()
    server, origin = _site(tmp_path, service)
    chats = _chats(tmp_path)
    chat = "c" * 32
    try:
        for n in range(12):
            chats.add(
                chat,
                "title",
                str(n),
                "ok",
                n,
                request=f"{n:032x}",
                activity=json.dumps(
                    [
                        {
                            "step_id": 1,
                            "action": "search",
                            "label": "Searching the web",
                            "status": "done",
                        }
                    ]
                ),
            )
        with httpx.Client(base_url=origin, trust_env=False) as client:
            details = client.get(f"/api/chat?chat={chat}&paged=1").json()
            assert len(details["messages"]) == 24
            assert len([m for m in details["messages"] if m.get("deferred_steps")]) == 4
            result = client.get(f"/api/chat?chat={chat}&activity={0:032x}").json()
            assert result["steps"][0]["action"] == "search"
    finally:
        server.shutdown()
        server.server_close()


def test_new_chat_can_follow_before_first_step(tmp_path: Path) -> None:
    service, sandbox = _open()
    server, origin = _site(tmp_path, service)
    try:
        request = "b" * 32
        first = _send_and_leave(
            origin, {"request": request, "message": "wait", "announce": True}, 1
        )
        assert first[0]["type"] == "run"
        assert first[0]["request"] == request
        assert first[0]["chat"]
    finally:
        sandbox.gate.set()
        server.shutdown()
        server.server_close()


def test_clean_restore_respects_bytes_already_in_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_run: Callable[..., Run]
) -> None:
    path = tmp_path / "run.ndjson"
    first = make_run(path)
    first.emit("draft", text="already written")
    first.suspend()
    size = path.stat().st_size
    monkeypatch.setattr(runs, "FILE_BYTES", size)
    second = Run.restore(path, "p", "c", "r")
    second.emit("draft", text="beyond cap")
    second.suspend()
    assert path.stat().st_size == size
    final = Run.restore(path, "p", "c", "r")
    assert final.seq == first.seq + 1
    final.remove()


def test_finished_request_cannot_resume_while_speech_drains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    speaking = _Speaking()
    speaking.ends = threading.Event()
    monkeypatch.setattr(ChatService, "_make_speaker", lambda *_a, **_k: speaking)
    service = ChatService(_model(), sandbox=cast("Any", _Scripted(_answers("Done."))))
    chats = _chats(tmp_path, "mine")
    run = service.start_run(chats, None, "Hello", request="a" * 32, speak=True)
    try:
        _until(lambda: run.finished and not service.holds("mine"))
        assert run.file is not None
        assert not run.file.with_suffix(".json").exists()
    finally:
        speaking.ends.set()
        _until(lambda: run.closed)


def test_restart_does_not_replay_legacy_prose(tmp_path: Path) -> None:
    journal = tmp_path / "run.ndjson"
    journal.write_bytes(
        b'{"seq":1,"type":"draft","text":"SECRET"}\n'
        b'{"seq":2,"type":"text","text":"SECRET"}\n'
        b'{"seq":3,"type":"text","text":"Safe","accepted":true}\n'
    )
    run = Run.restore(journal, "p", "c", "r")
    try:
        assert run.seq == 3
        assert "SECRET" not in str(_events(run))
        assert _events(run, 2)[0]["text"] == "Safe"
    finally:
        run.close()


def test_uncommitted_words_do_not_reach_speech_or_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heard: list[str] = []

    class Speaker(_Speaking):
        @override
        def feed(self, _text: str) -> None:
            heard.append(_text)

        @override
        def finish_later(self, _reply: str) -> threading.Thread:
            heard.append(_reply)
            self.ends = threading.Event()
            self.ends.set()
            return super().finish_later(_reply)

    def answer(*, draft: Callable[[str], None], **_kw: object) -> str:
        draft("REPLACED. It is not final.")
        return "Final <think>PRIVATE</think>answer. `<tool_call>`<tool_call>ARGUMENT"

    monkeypatch.setattr(ChatService, "_make_speaker", lambda *_a, **_k: Speaker())
    service = ChatService(_model(), sandbox=cast("Any", _Scripted(answer)))
    chats = _chats(tmp_path, "mine")
    run = service.start_run(chats, None, "Explain", request="a" * 32, speak=True)
    _until(lambda: run.closed)
    assert heard == ["Final answer. `<tool_call>`"]
    assert all(word not in str(_events(run)) for word in ("REPLACED", "PRIVATE", "ARGUMENT"))


def test_preview_only_commits_plain_prefix_and_hides_every_split_of_controls() -> None:
    from jarvis.model import Delta  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.preview import preview_delta  # ruff: ignore[import-outside-top-level]

    raw = "<think>HIDDEN</think>End. <tool_call>ARGS</tool_call>"
    shown: list[str] = []
    for index in range(len(raw) + 1):
        shown.clear()

        def send(kind: str, **data: object) -> None:
            if kind == "text":
                shown.append(str(data["text"]))
                assert data.get("accepted") is True

        feed = preview_delta(send, None, None)
        feed(Delta(text="Start. "))
        assert shown == ["Start. "]
        feed(Delta(thinking=True, thought=8))
        feed(Delta(text=raw[:index]))
        feed(Delta(text=raw[index:]))
        assert "".join(shown) == "Start. "


def test_unaccepted_legacy_events_never_enter_live_or_in_memory_replay(
    tmp_path: Path, make_run: Callable[..., Run]
) -> None:
    file = tmp_path / "run.ndjson"
    run = make_run(file)
    live = run.subscribe()
    run.emit("draft", text="DISCARDED")
    run.emit("text", text="DISCARDED")
    run.emit("text", text="Checked.", accepted=True)
    run.emit("done", text="Checked.")
    run.close()
    lines = [json.loads(raw) for raw in live.stream() if raw]
    assert lines == _events(run)
    assert [e["seq"] for e in lines] == [1, 2, 3, 4]
    assert [e["type"] for e in lines] == ["progress", "progress", "text", "done"]
    assert "DISCARDED" not in json.dumps(lines)
    assert b"DISCARDED" not in file.read_bytes()
    assert lines[2]["text"] == "Checked."
