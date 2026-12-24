"""What both sides of an engine share: its decisions in the audit log, and a call to the model."""

import queue
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from jarvis.config import ModelConfig
from jarvis.failures import MAX_AUDIT_TEXT
from jarvis.model import Delta, ModelError, StrataModel
from jarvis_host import enginelink
from jarvis_host.enginelink import DECISIONS, ask_model, decision, delta

ENGINE = Path(__file__).parents[1] / "cli-rs"


def test_the_decisions_are_those_the_engine_writes() -> None:
    sources = [*ENGINE.glob("engine/src/**/*.rs"), *ENGINE.glob("process/src/**/*.rs")]
    told = {
        name
        for source in sources
        if "test" not in source.name
        for name in re.findall(r'json!\(\{\s*"event":"(\w+)"', source.read_text(encoding="utf-8"))
    }

    assert told == set(DECISIONS)


@pytest.mark.parametrize("name", ["tool_call", "tool_result", "request", "", None, 4])
def test_an_event_about_what_another_did_is_no_decision(name: object) -> None:
    assert decision({"event": name, "op": "send", "verdict": "run"}) is None


def test_a_decision_keeps_its_own_fields_only() -> None:
    long = "x" * (MAX_AUDIT_TEXT + 1)
    event = {"event": "narration_dropped", "op": long, "reason": ["a"], "self": 1, "ts": "now"}

    assert decision(event) == ("narration_dropped", {"op": long[:-1]})


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize(
    ("status", "passing"), [(400, False), (404, False), (429, True), (503, True)]
)
def test_a_request_the_model_server_turned_down_is_not_made_again(
    status: int, *, passing: bool, remote: bool
) -> None:
    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9/v1", model="tides"),
        "key",
        remote=remote,
        transport=httpx.MockTransport(lambda _asked: httpx.Response(status, json={})),
    )
    with pytest.raises(ModelError) as failed:
        model.chat([{"role": "user", "content": "When?"}], [])
    assert enginelink.failure(failed.value)["passing"] is passing


@pytest.mark.parametrize(
    ("piece", "sent"),
    [
        (Delta(text="Hi"), {"content": "Hi"}),
        (Delta(thinking=True, thought=3), {"reasoning_content": "   "}),
        (
            Delta(call=1, name="weather", arguments="{"),
            {"tool_calls": [{"index": 1, "function": {"arguments": "{", "name": "weather"}}]},
        ),
        (
            Delta(call=1, arguments="}"),
            {"tool_calls": [{"index": 1, "function": {"arguments": "}"}}]},
        ),
    ],
)
def test_a_piece_of_an_answer_is_told_as_the_server_sends_it(
    piece: Delta, sent: dict[str, object]
) -> None:
    assert delta(piece) == sent


def test_a_model_that_must_load_first_is_given_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()

    def chat(_model: StrataModel, _messages: object, _tools: object, **more: object) -> object:
        asked.put(more)
        return {"content": "Hi"}

    monkeypatch.setattr(StrataModel, "chat", chat)
    model = StrataModel(ModelConfig(), "key")
    body: dict[str, object] = {"messages": [], "max_tokens": 5}

    ask_model(model, body, seconds=3.0, cancelled=lambda: False, load_s=60.0)
    ask_model(model, body, seconds=3.0, cancelled=lambda: False)

    assert asked.get()["load_s"] == pytest.approx(60.0)
    assert "load_s" not in asked.get()
