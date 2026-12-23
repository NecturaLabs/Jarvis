"""A run holds the model one call at a time, so other profiles are answered between its calls."""

import json
import threading
import time
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from jarvis.config import ChatConfig, CodingChatConfig, ModelConfig
from jarvis.model import StrataModel
from jarvis_host.webchat import webconfig
from jarvis_host.webchat.chat import ChatBusyError, ChatService, ChatStoppedError
from jarvis_host.webchat.store import Chats

if TYPE_CHECKING:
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


# --- the process's side --------------------------------------------------------------------


# --- the worker process --------------------------------------------------------------------


_NEW_HOOKS = ("model_turn", "context", "compacted", "checkpoint")


@pytest.mark.parametrize("budget", [{"max_seconds": 5.0}, {"max_seconds": None}])
def test_the_servers_budgets_replace_the_profiles_own(budget: dict[str, object]) -> None:
    section = ChatConfig()
    changed = webconfig.apply_limits(section, budget)
    assert changed.max_seconds == budget["max_seconds"]


def test_a_budget_that_is_not_a_number_or_not_in_this_version_is_left_out() -> None:
    section = ChatConfig()
    same = webconfig.apply_limits(
        section,
        {"max_seconds": "9999", "nonsense": 4, "max_steps": True, "thorough_seconds": float("nan")},
    )
    assert same == section
    assert webconfig.apply_limits(section, "not a dict") is section
    coding = webconfig.apply_limits(CodingChatConfig(), {"max_seconds": 7200})
    assert coding.max_seconds == 7200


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
