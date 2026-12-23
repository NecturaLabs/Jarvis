"""Words typed while a web chat reply runs join it, and each request can start at its own effort."""

import contextlib
import io
import json
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from jarvis.config import ChatConfig, ModelConfig
from jarvis.memory import STEERED
from jarvis.model import StrataModel
from jarvis_host import childlog
from jarvis_host.media import watch
from jarvis_host.webchat import webconfig, worker
from jarvis_host.webchat import worker as worker_module
from jarvis_host.webchat.chat import ChatBusyError, ChatService
from jarvis_host.webchat.sandbox import WorkerEvents
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.steering import MAX_STEERS, Steering
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.terms import TERMS_VERSION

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


def _model(payloads: list[dict[str, Any]] | None = None) -> StrataModel:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        if payloads is not None:
            payloads.append(json.loads(request.content))
        piece = {"choices": [{"delta": {"content": "Ready."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )


def test_steering_sends_each_word_once_and_counts_only_what_was_sent() -> None:
    steering = Steering()
    assert steering.add("one")
    assert steering.add("two")
    assert steering.pending() == ["one", "two"]
    assert steering.pending() == []
    assert steering.took(3) is None  # more than was sent
    assert steering.took(True) is None
    assert steering.took(1) == 1
    assert steering.took(1) is None  # never falls back
    assert steering.close() == ("one",)
    assert not steering.add("late")


def test_steering_holds_a_bounded_number_of_words() -> None:
    steering = Steering()
    assert all(steering.add(str(n)) for n in range(MAX_STEERS))
    assert not steering.add("one more")


def test_the_worker_inbox_reads_steer_lines_and_reports_the_total_taken() -> None:
    totals: list[int] = []
    lines = io.StringIO(
        json.dumps({"steer": "Make it shorter."})
        + "\n"
        + json.dumps({"steer": "In French."})
        + "\n"
    )
    inbox = worker.SteerInbox(None, totals.append)
    inbox.read(lines)  # the reader thread's loop, run here
    assert inbox.waiting()
    assert inbox.take() == ["Make it shorter.", "In French."]
    assert not inbox.waiting()
    assert inbox.take() == []
    inbox.put("Also cite it.")
    assert inbox.take() == ["Also cite it."]
    assert totals == [2, 3]


def test_the_worker_inbox_stops_reading_at_a_line_that_is_not_a_steer() -> None:
    inbox = worker.SteerInbox()
    inbox.read(io.StringIO('{"other": 1}\n' + json.dumps({"steer": "ignored"}) + "\n"))
    assert inbox.take() == []


def test_build_hooks_hands_steers_to_the_agent() -> None:
    inbox = worker.SteerInbox()
    hooks = worker.build_hooks(lambda _t: None, None, None, inbox)
    assert not hooks.steering()
    inbox.put("Use metric units.")
    assert hooks.steering()
    assert list(hooks.steer()) == ["Use metric units."]
    plain = worker.build_hooks(lambda _t: None, None, None)
    assert not plain.steering()
    assert list(plain.steer()) == []


def test_typed_steers_never_cut_an_answer_already_on_the_page() -> None:
    hooks = worker.build_hooks(lambda _t: None, None, None, worker.SteerInbox())
    assert hooks.steer_cuts_answer is False  # a voice's words do; typed ones wait


def test_steered_words_reach_the_model_as_the_owners_added_words() -> None:
    payloads: list[dict[str, Any]] = []
    inbox = worker.SteerInbox()
    inbox.put("Answer in one word.")
    worker.answer(_model(payloads), [], "How is the weather?", lambda _t: None, steers=inbox)
    assert f"{STEERED.replace('owner', 'user')} Answer in one word." in json.dumps(
        payloads[0]["messages"]
    )


@pytest.mark.parametrize(
    ("effort", "thinking", "ceiling"),
    [("", None, None), ("none", "none", "high"), ("low", "low", "high"), ("high", "high", "high")],
)
def test_effort_limits_start_at_the_chosen_effort_and_keep_a_higher_ceiling(
    effort: str, thinking: str | None, ceiling: str | None
) -> None:
    limits = webconfig.effort_limits(ChatConfig(), effort)
    assert limits.get("thinking") == thinking
    assert limits.get("thinking_max") == ceiling


def test_effort_limits_raise_a_lower_ceiling_to_the_chosen_effort() -> None:
    chat = ChatConfig(thinking="none", thinking_max="low")
    assert webconfig.effort_limits(chat, "high") == {"thinking": "high", "thinking_max": "high"}
    assert webconfig.effort_limits(chat, "extreme") == {}


def test_the_chosen_effort_is_what_the_model_is_asked_to_think_at() -> None:
    payloads: list[dict[str, Any]] = []
    model = _model(payloads)
    worker.answer(model, [], "Plan a trip.", lambda _t: None, effort="high")
    worker.answer(model, [], "Plan a trip.", lambda _t: None, effort="")
    worker.answer(model, [], "Write a program.", lambda _t: None, mode="coding", effort="low")
    worker.answer(model, [], "Write a program.", lambda _t: None, mode="coding", effort="none")
    worker.answer(model, [], "Write a program.", lambda _t: None, mode="coding", effort="high")
    chosen, default, coding_floor, coding_off, coding_high = payloads
    assert chosen["reasoning_effort"] == "high"
    assert chosen["reasoning_budget_tokens"] == 4096
    assert default["reasoning_effort"] == "high"
    assert coding_floor["reasoning_effort"] == "low"
    assert coding_off["reasoning_effort"] == "none"
    assert coding_high["reasoning_effort"] == "high"
    assert coding_high["reasoning_budget_tokens"] == 4096


def test_the_worker_reads_its_request_line_then_steers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, object] = {}

    def fake_answer(*_args: object, effort: str, steers: worker.SteerInbox, **_kw: object) -> str:
        seen["effort"] = effort
        for _ in range(200):  # the reader thread delivers the line soon after start
            if steers.waiting():
                break
            threading.Event().wait(0.01)
        seen["steers"] = steers.take()
        return "Done."

    request: dict[str, object] = {"model": ModelConfig().model_dump(mode="json"), "key": "k"}
    request |= {"history": [], "words": "hi", "shell": False, "effort": "medium"}
    stdin = json.dumps(request) + "\n" + json.dumps({"steer": "Be brief."}) + "\n"
    monkeypatch.setattr(worker, "answer", fake_answer)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))

    monkeypatch.setattr(watch, "RELAY", None)  # main sets it for its process
    monkeypatch.setattr(worker, "shut_web", lambda _why: None)  # and shuts it for its commands
    worker.main()

    assert seen == {"effort": "medium", "steers": ["Be brief."]}
    out = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {"steered": 1} in out
    assert out[-1] == {"done": "Done."}


def test_worker_events_accept_only_steered_counts_that_were_sent() -> None:
    steering = Steering()
    steering.add("one")
    told: list[int] = []
    events = WorkerEvents(lambda _d: None, None, None, steering=steering, steered=told.append)
    events.accept(b'{"steered": 1}')  # nothing was sent yet
    steering.pending()
    events.accept(b'{"steered": 1}')
    events.accept(b'{"steered": 5}')
    assert told == [1]
    assert steering.close() == ("one",)


class _SteeredSandbox:
    """Holds its reply until the test has steered, then takes the words as the worker does."""

    def __init__(self) -> None:
        self.running = threading.Event()
        self.steered = 0  # how many words to wait for: they may still be on their way
        self.efforts: list[str] = []

    def reply(
        self,
        *_args: object,
        effort: str,
        steering: Steering,
        steered: Callable[[int], None],
        **_kwargs: object,
    ) -> str:
        self.efforts.append(effort)
        self.running.set()
        events = WorkerEvents(lambda _d: None, None, None, steering=steering, steered=steered)
        sent: list[str] = []
        end = time.monotonic() + 5
        while not self.steered or len(sent) < self.steered:
            assert time.monotonic() < end
            time.sleep(0.01)
            sent += steering.pending()
        events.accept(json.dumps({"steered": len(sent)}).encode())
        return "Short and in French."


def _site(tmp_path: Path, service: ChatService) -> tuple[Server, str]:
    server = Server(0, Site("", tmp_path, service))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        client.post("/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin})
    return server, origin


def _post(origin: str, path: str, body: dict[str, object]) -> httpx.Response:
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        return client.post(path, json=body, headers={"Origin": origin})


def test_words_steered_into_a_running_reply_join_its_request(tmp_path: Path) -> None:
    sandbox = _SteeredSandbox()
    service = ChatService(_model(), sandbox=cast("Any", sandbox))
    server, origin = _site(tmp_path, service)
    request = "a" * 32
    try:
        assert _post(origin, "/api/steer", {"request": request, "message": "x"}).json() == {
            "steered": False
        }  # nothing runs yet: the browser sends the words as the next request
        replies: list[httpx.Response] = []
        sending = threading.Thread(
            target=lambda: replies.append(
                _post(
                    origin,
                    "/api/send",
                    {"message": "Summarize it.", "request": request, "effort": "high"},
                )
            )
        )
        sending.start()
        assert sandbox.running.wait(5)
        other = _post(origin, "/api/steer", {"request": "b" * 32, "message": "Nope."})
        assert other.json() == {"steered": False}
        for words in ("Keep it short.", "In French."):
            assert _post(origin, "/api/steer", {"request": request, "message": words}).json() == {
                "steered": True
            }
        sandbox.steered = 2
        sending.join(10)
        events = [json.loads(line) for line in replies[0].content.splitlines()]
        assert {"type": "steered", "seq": 2, "count": 2} in events
        done = events[-1]
        assert (done["type"], done["steered"]) == ("done", 2)
        assert sandbox.efforts == ["high"]
        chat = next(e["id"] for e in events if e["type"] == "started")
        assert _post(origin, "/api/steer", {"request": request, "message": "Late."}).json() == {
            "steered": False
        }
        chats = Chats(next(tmp_path.glob("profiles/*/chat.sqlite3")))
        _title, history = chats.get(chat) or ("", [])
        assert history[0]["content"] == "Summarize it.\n\nKeep it short.\n\nIn French."
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("effort", ["extreme", 3, ["high"]])
def test_send_refuses_an_effort_it_does_not_know(tmp_path: Path, effort: object) -> None:
    server, origin = _site(tmp_path, ChatService(_model()))
    try:
        response = _post(
            origin, "/api/send", {"message": "Hi", "request": "c" * 32, "effort": effort}
        )
        assert response.status_code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_steer_refuses_empty_or_oversized_words(tmp_path: Path) -> None:
    server, origin = _site(tmp_path, ChatService(_model()))
    try:
        for words in ("   ", "x" * 10_001, 5):
            response = _post(origin, "/api/steer", {"request": "d" * 32, "message": words})
            assert response.status_code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_a_reply_without_the_agent_takes_no_steers_and_thinks_at_the_chosen_effort(
    tmp_path: Path,
) -> None:
    payloads: list[dict[str, Any]] = []
    service = ChatService(_model(payloads))
    chats = Chats(tmp_path / "local" / "chat.sqlite3")
    events: list[tuple[str, dict[str, object]]] = []
    service.reply(
        chats, None, "Hi", lambda: False, lambda k, **v: events.append((k, v)), effort="medium"
    )
    assert payloads[-1]["reasoning_effort"] == "medium"
    assert not service.steer("local", "e" * 32, "More.")
    assert events[-1][0] == "done"
    assert "steered" not in events[-1][1]


def test_a_chat_keeps_the_effort_it_was_sent_or_set_to(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "local" / "chat.sqlite3")
    assert not chats.set_effort("a" * 32, "low")  # not saved yet
    chats.add("a" * 32, "Trip", "Plan it.", "Done.", 1, effort="medium")
    chats.add("b" * 32, "Other", "Hi", "Hello", 2)
    assert (chats.effort("a" * 32), chats.effort("b" * 32)) == ("medium", "")
    chats.add("a" * 32, "Trip", "More.", "Done.", 3)  # a turn sent without one keeps it
    assert chats.effort("a" * 32) == "medium"
    assert chats.set_effort("a" * 32, "high")
    assert chats.effort("a" * 32) == "high"
    chats.delete("a" * 32)
    assert not chats.effort("a" * 32)


def test_the_effort_route_keeps_it_with_the_chat_and_the_chat_reports_it(tmp_path: Path) -> None:
    service = ChatService(_model())
    server, origin = _site(tmp_path, service)
    try:
        sent = _post(origin, "/api/send", {"message": "Hi", "request": "c" * 32, "effort": "low"})
        chat = next(
            json.loads(line)["id"] for line in sent.content.splitlines() if b"started" in line
        )
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            assert client.get(f"/api/chat?chat={chat}").json()["effort"] == "low"
            assert _post(origin, "/api/chats/effort", {"chat": chat, "effort": "high"}).json() == {}
            assert client.get(f"/api/chat?chat={chat}").json()["effort"] == "high"
        assert (
            _post(origin, "/api/chats/effort", {"chat": chat, "effort": "auto"}).status_code == 400
        )
        missing = _post(origin, "/api/chats/effort", {"chat": "d" * 32, "effort": "low"})
        assert missing.status_code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_an_effort_chosen_while_a_turn_ran_stays_when_the_turn_is_saved(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "local" / "chat.sqlite3")
    chats.add("a" * 32, "Trip", "Plan it.", "Done.", 1, effort="low")
    assert chats.set_effort("a" * 32, "high")  # chosen while the next turn runs at low
    chats.add("a" * 32, "Trip", "More.", "Done.", 2, effort="low")
    assert chats.effort("a" * 32) == "high"


def test_words_steered_while_a_request_waits_in_line_join_it() -> None:
    service = ChatService(_model(), slots=1, sandbox=cast("Any", _SteeredSandbox()))
    in_line = threading.Event()

    def waiting(_place: int) -> bool:
        in_line.set()
        return False

    def queued() -> None:
        with service.claim("b", "b" * 32, threading.Event(), waiting):
            pass

    with service.claim("a", "a" * 32, threading.Event()):
        thread = threading.Thread(target=queued)
        thread.start()
        assert in_line.wait(5)
        assert service.steer("b", "b" * 32, "Use the metric system.")
        assert not service.steer("b", "c" * 32, "Not this request.")
    thread.join(5)


def test_the_next_request_sent_as_a_reply_ends_waits_for_its_turn(tmp_path: Path) -> None:
    service = ChatService(_model())
    chats = Chats(tmp_path / "p" / "chat.sqlite3")
    outcome: list[str] = []
    followers: list[threading.Thread] = []

    def follow_up() -> None:
        try:
            with service.claim("p", "b" * 32, threading.Event()):
                outcome.append("claimed")
        except ChatBusyError:
            outcome.append("busy")

    def send(kind: str, **_values: object) -> None:
        if kind == "done":  # the browser sends a queued message as soon as it reads this
            followers.append(threading.Thread(target=follow_up))
            followers[-1].start()
            followers[-1].join(0.3)  # it arrives before this request lets its turn go

    with service.claim("p", "a" * 32, threading.Event()):
        service.reply(chats, None, "Hi", lambda: False, send)
    for thread in followers:
        thread.join(10)
    assert outcome == ["claimed"]


@pytest.mark.parametrize(("window", "planned"), [(65536, 65536), (None, 49152), (10**9, 49152)])
def test_a_web_request_plans_with_the_window_the_model_server_serves(
    window: int | None, planned: int
) -> None:
    stats: dict[str, object] = {}
    worker.answer(_model(), [], "Hello.", lambda _t: None, stats=stats, window=window)
    assert cast("dict[str, int]", stats["context"])["window"] == planned


def test_the_worker_takes_the_served_window_from_its_request_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    def fake_answer(*_args: object, window: int | None, **_kw: object) -> str:
        seen["window"] = window
        return "Done."

    request: dict[str, object] = {"model": ModelConfig().model_dump(mode="json"), "key": "k"}
    request |= {"history": [], "words": "hi", "shell": False, "window": 65536}
    monkeypatch.setattr(worker, "answer", fake_answer)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(request) + "\n"))
    monkeypatch.setattr(watch, "RELAY", None)
    monkeypatch.setattr(worker, "shut_web", lambda _why: None)  # and shuts it for its commands
    worker.main()
    assert seen == {"window": 65536}


def test_the_server_sends_the_window_its_model_server_serves(tmp_path: Path) -> None:
    class _Recording:
        def __init__(self) -> None:
            self.windows: list[int | None] = []

        def reply(self, *_args: object, window: int | None = None, **_kwargs: object) -> str:
            self.windows.append(window)
            return "Ready."

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            loaded = {"id": "fixture-model", "status": {"value": "loaded"}}
            return httpx.Response(200, json={"data": [loaded | {"context_length": 65536}]})
        return httpx.Response(500)

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )
    sandbox = _Recording()
    server, origin = _site(tmp_path, ChatService(model, sandbox=cast("Any", sandbox)))
    try:
        _post(origin, "/api/send", {"message": "Hello.", "request": "c" * 32})
        assert sandbox.windows == [65536]
    finally:
        server.shutdown()
        server.server_close()


def test_the_worker_logs_to_the_server_that_started_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # Its standard error went nowhere: nine browser failures left no trace (2026-12-09).
    spoke: list[str] = []
    monkeypatch.setattr(childlog, "speak", spoke.append)
    monkeypatch.setattr(childlog, "log_crashes", lambda: spoke.append("crashes, too"))
    monkeypatch.setattr(worker, "main", lambda: None)
    monkeypatch.setattr(watch, "RELAY", None)
    worker.run()
    assert spoke == ["web-worker", "crashes, too"]
