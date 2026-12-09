"""A web request is a run the server owns: it outlives the page, which follows it again."""

import json
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from jarvis.config import ModelConfig
from jarvis.model import ModelCancelledError, StrataModel
from jarvis.webchat import runs
from jarvis.webchat.chat import ChatDrainingError, ChatElsewhereError, ChatService
from jarvis.webchat.runs import BUSY_ELSEWHERE, NO_RUN, Run, runs_folder
from jarvis.webchat.server import Server, Site
from jarvis.webchat.store import Chats
from jarvis.webchat.terms import TERMS_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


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
    assert [(e["type"], e["seq"]) for e in _events(run)] == [("started", 1), ("draft", 2)]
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
        resume: dict[str, object] | None = None,
        **_rest: object,
    ) -> str:
        self.words.append(words)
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
        "todos": [{"content": "Plan it", "status": "in_progress"}],
        "mode": "normal",
        "provenance": {},
        "elapsed_s": 1234.0,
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
        assert not list((tmp_path / "runs").glob("*/*"))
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
        run = service.run_of("local", chat)
        assert run is not None
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            # A page that was closed does not know the request: it names the chat.
            client.post(
                "/api/stop",
                json={"request": "f" * 32, "chat": chat},
                headers={"Origin": origin},
            )
        _until(lambda: run.finished, "the run stopping")
        assert _events(run)[-1]["type"] == "stopped"
        _until(lambda: service.run_of("local") is None)
        assert _chats(tmp_path).get(chat) is None  # nothing was saved for a stopped run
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
    assert (tmp_path / "runs" / "mine" / f"{chat}.json").exists()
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
    meta_file = tmp_path / "runs" / "mine" / f"{run.chat}.json"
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
