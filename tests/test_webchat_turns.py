"""A run holds the model one call at a time, so other profiles are answered between its calls."""

import dataclasses
import json
import os
import threading
import time
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from jarvis.agent import Hooks
from jarvis.config import ChatConfig, CodingChatConfig, Config, ModelConfig
from jarvis.model import ModelCancelledError, ModelError, StrataModel
from jarvis.webchat import worker
from jarvis.webchat.chat import ChatBusyError, ChatService, ChatStoppedError
from jarvis.webchat.sandbox import WORKER_MARGIN_S, Limits, WorkerEvents, read_reply
from jarvis.webchat.store import Chats
from jarvis.webchat.turns import GO, HOLD_MAX_S, TurnHeldTooLongError, TurnRelay
from jarvis.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Iterator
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


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class _FakeTurns:
    """A service's side of one request's turns, granted when the test says so."""

    def __init__(self, ahead: int = 0) -> None:
        self.calls: list[str] = []
        self.granted = False
        self.queue_ahead = ahead

    def want(self) -> None:
        self.calls.append("want")

    def poll(self) -> bool:
        if self.granted:
            self.granted = False
            return True
        return False

    def ahead(self) -> int:
        return self.queue_ahead

    def done(self) -> None:
        self.calls.append("done")

    def close(self) -> None:
        self.calls.append("close")


def test_a_relay_grants_the_turn_when_the_service_does_and_not_before() -> None:
    written: list[bytes] = []
    turns = _FakeTurns()
    relay = TurnRelay(turns, written.append, clock=_Clock())
    relay.want()
    relay.tick()
    assert written == []
    assert relay.asking
    turns.granted = True
    relay.tick()
    assert written == [GO]
    assert not relay.asking
    relay.want()  # a worker that asks again while it holds the turn is not given a second
    assert turns.calls == ["want"]
    relay.done()
    assert turns.calls == ["want", "done"]


def test_a_relay_tells_the_page_only_when_the_wait_is_long_and_when_it_ends() -> None:
    clock = _Clock()
    heard: list[int | None] = []
    turns = _FakeTurns(ahead=2)
    relay = TurnRelay(turns, lambda _line: None, waiting=heard.append, clock=clock)
    relay.want()
    clock.now += 1.5
    relay.tick()
    assert heard == []  # a short wait is not shown
    clock.now += 1.0
    relay.tick()
    relay.tick()
    assert heard == [2]
    turns.queue_ahead = 1
    relay.tick()
    assert heard == [2, 1]
    turns.granted = True
    clock.now += 1.0
    relay.tick()
    assert heard[-1] is None
    assert relay.waited_s == pytest.approx(3.5)  # the request's clock does not count the wait


def test_a_relay_without_a_service_grants_at_once() -> None:
    written: list[bytes] = []
    relay = TurnRelay(None, written.append, clock=_Clock())
    relay.want()
    assert written == [GO]
    relay.done()
    relay.close()


def test_a_worker_that_holds_a_turn_too_long_is_ended() -> None:
    clock = _Clock()
    turns = _FakeTurns()
    relay = TurnRelay(turns, lambda _line: None, clock=clock)
    turns.granted = True
    relay.want()
    clock.now += HOLD_MAX_S + 1
    with pytest.raises(TurnHeldTooLongError):
        relay.tick()
    assert issubclass(TurnHeldTooLongError, ModelError)


def test_closing_a_relay_gives_the_turn_back() -> None:
    turns = _FakeTurns()
    relay = TurnRelay(turns, lambda _line: None, clock=_Clock())
    relay.want()
    relay.close()
    assert turns.calls == ["want", "close"]
    assert not relay.asking


# --- the service's line --------------------------------------------------------------------


def _grant(service: ChatService, ticket: object) -> None:
    """Take the turn a running request asked for, as its relay does."""
    turns = service.turns(cast("Any", ticket))
    turns.want()
    deadline = time.monotonic() + 5
    while not turns.poll():
        assert time.monotonic() < deadline, "the turn was never granted"
        time.sleep(0.005)


def test_another_profile_is_answered_between_a_long_runs_calls_and_the_run_goes_on() -> None:
    service = ChatService(_model())
    order: list[str] = []
    run = service.admit("long", "r" * 32, threading.Event())
    inside = threading.Event()
    release = threading.Event()

    def other() -> None:
        with service.claim("quick", "q" * 32, threading.Event()):
            order.append("other request")
            inside.set()
            release.wait(5)

    with service.seated(run):
        _grant(service, run)  # the run's first model call
        order.append("run call 1")
        service.turns(run).done()
        thread = threading.Thread(target=other, daemon=True)
        thread.start()
        assert inside.wait(5)  # the model was free between the run's calls: it was taken
        turns = service.turns(run)
        turns.want()  # the run's second call waits for the other request's turn
        assert not turns.poll()
        release.set()
        thread.join(5)
        deadline = time.monotonic() + 5
        while not turns.poll():  # and then goes on
            assert time.monotonic() < deadline
            time.sleep(0.005)
        order.append("run call 2")
    assert order == ["run call 1", "other request", "run call 2"]


def test_a_worker_that_dies_holding_a_turn_gives_it_back() -> None:
    service = ChatService(_model())
    run = service.admit("long", "r" * 32, threading.Event())
    taken = threading.Event()

    def other() -> None:
        with service.claim("quick", "q" * 32, threading.Event()):
            taken.set()

    with service.seated(run):
        _grant(service, run)
        thread = threading.Thread(target=other, daemon=True)
        thread.start()
        assert not taken.wait(0.3)  # the run holds the only turn
        service.turns(run).close()  # its worker ended without saying done
        assert taken.wait(5)
    thread.join(5)


def test_a_stopped_request_leaves_the_line_for_a_turn_at_once() -> None:
    service = ChatService(_model())
    run = service.admit("long", "r" * 32, threading.Event())
    stop = threading.Event()
    waiter = service.admit("other", "o" * 32, stop)
    result: list[BaseException] = []

    def wait() -> None:
        try:
            with service.seated(waiter, lambda _place: False):
                pass
        except ChatStoppedError as exc:
            result.append(exc)

    with service.seated(run):
        thread = threading.Thread(target=wait, daemon=True)
        thread.start()
        while service.line("other")["place"] != 1:
            time.sleep(0.005)
        began = time.monotonic()
        service.stop("other", "o" * 32)
        thread.join(5)
        assert time.monotonic() - began < 3
    assert len(result) == 1
    assert not service.holds("other")


def test_a_second_request_of_a_profile_is_still_refused_while_one_runs() -> None:
    service = ChatService(_model())
    run = service.admit("long", "r" * 32, threading.Event())
    with service.seated(run), pytest.raises(ChatBusyError):
        service.admit("long", "s" * 32, threading.Event())


def test_a_running_request_waiting_between_calls_does_not_use_up_the_bounded_line() -> None:
    service = ChatService(_model())
    run = service.admit("long", "r" * 32, threading.Event())
    with service.seated(run):
        service.turns(run).want()  # between its calls it waits in the line too
        for n in range(24):  # the line is 24 requests that have not started
            service.admit(f"p{n}", "w" * 32, threading.Event())
        with pytest.raises(ChatBusyError):
            service.admit("one-more", "x" * 32, threading.Event())


# --- the worker's lines --------------------------------------------------------------------


def _events(**callbacks: object) -> WorkerEvents:
    return WorkerEvents(lambda _d: None, None, None, **cast("dict[str, Any]", callbacks))


def test_the_servers_reading_of_a_worker_line_accepts_turns_and_reports() -> None:
    written: list[bytes] = []
    turns = _FakeTurns()
    relay = TurnRelay(turns, written.append, clock=_Clock())
    meter: list[dict[str, Any]] = []
    compacted: list[dict[str, int]] = []
    todos: list[list[dict[str, str]]] = []
    checkpoints: list[dict[str, object]] = []
    events = _events(
        relay=relay,
        context=meter.append,
        compacted=compacted.append,
        todos=todos.append,
        checkpoint=checkpoints.append,
    )
    turns.granted = True
    assert events.accept(b'{"turn": "want"}') is None
    assert written == [GO]
    assert events.accept(b'{"turn": "done"}') is None
    assert turns.calls == ["want", "done"]
    events.accept(b'{"context": {"used": 5, "window": 100, "estimated": false}}')
    events.accept(b'{"compacted": {"before": 90, "after": 20}}')
    events.accept(b'{"todos": [{"content": "Plan", "status": "pending"}]}')
    events.accept(json.dumps({"checkpoint": _snapshot()}).encode())
    events.accept(b'{"alive": 1}')
    assert meter == [{"used": 5, "window": 100, "estimated": False}]
    assert compacted == [{"before": 90, "after": 20}]
    assert todos == [[{"content": "Plan", "status": "pending"}]]
    assert checkpoints
    assert checkpoints[0]["words"] == "Build it."


def _snapshot() -> dict[str, object]:
    return {
        "version": 1,
        "words": "Build it.",
        "steers": [],
        "summary": "",
        "todos": [],
        "mode": "normal",
        "provenance": {},
        "elapsed_s": 5,
    }


def test_a_report_that_is_not_well_formed_is_dropped_and_a_bad_turn_line_ends_the_worker() -> None:
    meter: list[dict[str, Any]] = []
    todos: list[object] = []
    checkpoints: list[object] = []
    events = _events(context=meter.append, todos=todos.append, checkpoint=checkpoints.append)
    events.accept(b'{"context": {"used": "lots", "window": 100}}')
    events.accept(b'{"context": 7}')
    events.accept(b'{"todos": "not a list"}')
    events.accept(b'{"checkpoint": {"version": 9}}')
    assert (meter, todos, checkpoints) == ([], [], [])
    with pytest.raises(WorkspaceError):
        events.accept(b'{"turn": "keep"}')


def test_an_oversized_line_is_refused_unless_it_is_a_checkpoint_or_a_shown_image() -> None:
    events = _events(checkpoint=lambda _s: None)
    big = "x" * 140_000
    with pytest.raises(WorkspaceError):
        events.accept(json.dumps({"context": {"used": 1, "window": 2}, "pad": big}).encode())
    snapshot = _snapshot() | {"summary": "y" * 140_000}
    events.accept(json.dumps({"checkpoint": snapshot}).encode())  # allowed, and bounded in wire


def test_a_meter_estimate_is_sent_no_faster_than_a_few_times_a_second_and_never_twice() -> None:
    meter: list[dict[str, Any]] = []
    events = _events(context=meter.append)
    for used in range(50):
        events.accept(
            json.dumps({"context": {"used": used, "window": 100, "estimated": True}}).encode()
        )
    assert len(meter) == 1  # estimates in a burst
    exact = {"context": {"used": 60, "window": 100, "estimated": False}}
    events.accept(json.dumps(exact).encode())
    events.accept(json.dumps(exact).encode())  # a repeat is not sent again
    assert len(meter) == 2
    assert meter[-1]["estimated"] is False


def test_a_runs_log_is_bounded_by_bytes_not_by_a_step_count() -> None:
    steps: list[dict[str, object]] = []
    events = _events(step=steps.append)
    for n in range(1, 2001):  # far more than the old 400-step cap
        tool = {"kind": "tool", "op": "read_file", "step_id": n, "action": "read", "label": "x"}
        events.accept(json.dumps({"step": tool}).encode())
    assert len(steps) == 2000


# --- the process's side --------------------------------------------------------------------


def _pipe() -> tuple[int, int]:
    return os.pipe()


def test_a_worker_that_goes_silent_is_ended_but_a_heartbeat_keeps_it_alive() -> None:
    read_fd, write_fd = _pipe()
    try:
        with pytest.raises(ModelError):
            read_reply(read_fd, lambda: False, _events(), timeout=30, silent_s=0.3)

        def beat() -> None:
            for _ in range(8):
                os.write(write_fd, b'{"alive": 1}\n')
                time.sleep(0.1)
            os.write(write_fd, b'{"done": "Finished."}\n')

        threading.Thread(target=beat, daemon=True).start()
        reply = read_reply(read_fd, lambda: False, _events(), timeout=30, silent_s=0.3)
        assert reply == "Finished."
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_stopping_while_a_request_waits_for_a_turn_ends_at_once() -> None:
    read_fd, write_fd = _pipe()
    stop = threading.Event()
    relay = TurnRelay(_FakeTurns(), lambda _line: None)
    events = _events(relay=relay)
    try:
        os.write(write_fd, b'{"turn": "want"}\n')
        threading.Timer(0.2, stop.set).start()
        began = time.monotonic()
        with pytest.raises(ModelCancelledError):
            read_reply(read_fd, stop.is_set, events, timeout=60, feed=relay.tick)
        assert time.monotonic() - began < 3
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_the_time_a_request_waits_for_a_turn_does_not_count_against_its_limit() -> None:
    read_fd, write_fd = _pipe()
    clock = _Clock()
    turns = _FakeTurns()
    relay = TurnRelay(turns, lambda _line: None, clock=clock)
    relay.asked_at = clock.now - 100.0
    turns.granted = True
    relay.tick()  # 100 s waiting, then granted
    events = _events(relay=relay)
    try:
        os.write(write_fd, b'{"done": "Late."}\n')
        # a limit of 0.01 s would end it, but the waiting time adds to it
        assert read_reply(read_fd, lambda: False, events, timeout=0.01) == "Late."
    finally:
        os.close(read_fd)
        os.close(write_fd)


# --- the worker process --------------------------------------------------------------------


def test_the_worker_asks_for_each_model_call_and_waits_for_the_go() -> None:
    sent: list[dict[str, object]] = []
    turns = worker.ModelTurns(sent.append)
    entered = threading.Event()

    def call() -> None:
        with turns():
            entered.set()

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while sent != [{"turn": "want"}]:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    assert not entered.is_set()  # it waits for the server's word
    turns.grant()
    thread.join(5)
    assert entered.is_set()
    assert sent == [{"turn": "want"}, {"turn": "done"}]


def test_a_worker_whose_input_ended_gets_no_turn() -> None:
    turns = worker.ModelTurns(lambda _line: None)
    failed: list[BaseException] = []

    def call() -> None:
        try:
            with turns():
                pass
        except ModelCancelledError as exc:
            failed.append(exc)

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    time.sleep(0.1)
    turns.close()
    thread.join(5)
    assert len(failed) == 1
    with pytest.raises(ModelCancelledError), turns():
        pass


def test_the_inbox_hands_the_servers_go_to_the_turns() -> None:
    sent: list[dict[str, object]] = []
    turns = worker.ModelTurns(sent.append)
    inbox = worker.SteerInbox(None, None, None, turns)
    finish = threading.Event()

    def source() -> Iterator[str]:
        deadline = time.monotonic() + 5
        while not sent and time.monotonic() < deadline:  # the worker asked for its turn
            time.sleep(0.005)
        yield '{"turn": "go"}\n'
        finish.wait(5)  # then the server's input ends

    entered = threading.Event()

    def call() -> None:
        with turns():
            entered.set()

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    reader = threading.Thread(target=inbox.read, args=(source(),), daemon=True)
    reader.start()
    assert entered.wait(5)
    thread.join(5)
    assert sent == [{"turn": "want"}, {"turn": "done"}]
    finish.set()
    reader.join(5)


_NEW_HOOKS = ("model_turn", "context", "compacted", "checkpoint")


def _hooks_class(*, with_new: bool) -> type:
    """The agent's `Hooks` as it is with or without the long-run hooks."""
    names = [f.name for f in dataclasses.fields(Hooks) if f.name not in _NEW_HOOKS]
    names += list(_NEW_HOOKS) if with_new else []
    return dataclasses.make_dataclass(
        "Hooks", [(name, Any, dataclasses.field(default=None)) for name in names]
    )


def test_build_hooks_gives_the_agent_the_long_run_hooks_when_it_has_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker, "Hooks", _hooks_class(with_new=True))
    sent: list[dict[str, object]] = []
    turns = worker.ModelTurns(sent.append)
    hooks: Any = worker.build_hooks(
        lambda _t: None, None, None, None, turns=turns, report=sent.append
    )
    assert hooks.model_turn is turns
    hooks.context({"used": 1, "window": 2, "estimated": False})
    hooks.compacted({"before": 9, "after": 3})
    hooks.checkpoint({"version": 1})
    assert sent == [
        {"context": {"used": 1, "window": 2, "estimated": False}},
        {"compacted": {"before": 9, "after": 3}},
        {"checkpoint": {"version": 1}},
    ]


def test_build_hooks_still_builds_for_an_agent_without_the_long_run_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker, "Hooks", _hooks_class(with_new=False))
    turns = worker.ModelTurns(lambda _line: None)
    hooks: Any = worker.build_hooks(lambda _t: None, None, None, None, turns=turns, report=print)
    assert not any(hasattr(hooks, name) for name in _NEW_HOOKS)


@pytest.mark.parametrize("budget", [{"max_seconds": 5.0}, {"max_seconds": None}])
def test_the_servers_budgets_replace_the_profiles_own(budget: dict[str, object]) -> None:
    section = ChatConfig()
    changed = worker.apply_limits(section, budget)
    assert changed.max_seconds == budget["max_seconds"]


def test_a_budget_that_is_not_a_number_or_not_in_this_version_is_left_out() -> None:
    section = ChatConfig()
    same = worker.apply_limits(
        section,
        {"max_seconds": "9999", "nonsense": 4, "max_steps": True, "thorough_seconds": float("nan")},
    )
    assert same == section
    assert worker.apply_limits(section, "not a dict") is section
    coding = worker.apply_limits(CodingChatConfig(), {"max_seconds": 7200})
    assert coding.max_seconds == 7200


def test_the_worker_time_follows_the_longest_budget_a_request_may_reach() -> None:
    config = Config()
    limits = Limits.from_config(config, 180)
    longest = max(
        getattr(config.chat, "max_seconds", 0) or 0,
        getattr(config.chat, "thorough_seconds", 0) or 0,
    ) + (config.coding.chat.max_seconds or 0)
    assert limits.worker_s() == pytest.approx(longest + WORKER_MARGIN_S)
    assert limits.request()["shell_s"] == 180
    bigger = Limits({"max_seconds": 100.0}, {"max_seconds": 40000.0}, 60)
    assert bigger.worker_s() == pytest.approx(100 + 40000 + WORKER_MARGIN_S)
    unbounded = Limits({"max_seconds": None}, {"max_seconds": 10.0})
    assert unbounded.worker_s() >= 86_400  # no ceiling set: a day, not forever


def test_the_preview_gives_the_model_back_after_its_one_call(tmp_path: Path) -> None:
    # Without a sandbox the whole request is one model call: the next request may have the model
    # as soon as it is made, while this one's reply is still being delivered.
    service = ChatService(_model())
    chats = Chats(tmp_path / "long" / "chat.sqlite3")
    taken = threading.Event()

    def other() -> None:
        with service.claim("quick", "q" * 32, threading.Event()):
            taken.set()

    with service.claim("long", "r" * 32, threading.Event()):
        thread = threading.Thread(target=other, daemon=True)
        thread.start()
        assert not taken.wait(0.3)
        events: list[str] = []
        service.reply(chats, None, "Hi", lambda: False, lambda kind, **_v: events.append(kind))
        assert events[-1] == "done"
        assert taken.wait(5)
    thread.join(5)
