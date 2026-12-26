"""The base of the benchmarks of Jarvis Web: what stands before the model and beside the tools."""

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import turn_line
from turn_line import Relay, Written
from turn_program import PROGRAM as TURN
from turn_program import require_turn
from web_turn import Beside, web_turn
from webchat_engine import PROGRAM, built_tools, called, require_sandbox, said

from jarvis.config import ModelConfig
from jarvis.contract import TEXTS
from jarvis.model import StrataModel
from jarvis.operations import Result
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["built_tools"]

KEY = "a-key"


def _served(answer: Callable[[httpx.Request], httpx.Response]) -> StrataModel:
    config = ModelConfig(base_url="http://127.0.0.1:9999/v1", model="fixture")
    return StrataModel(config, KEY, transport=httpx.MockTransport(answer))


def _stream(*deltas: dict[str, Any], **beside: object) -> bytes:
    chunks = [{"choices": [{"index": 0, "delta": delta}]} for delta in deltas]
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in (*chunks, {"choices": [], **beside})]
    return "".join([*lines, "data: [DONE]\n\n"]).encode()


def test_the_program_of_the_turn_says_that_it_is_of_these_sources() -> None:
    require_turn()
    assert not turn_line.problem(TURN)


def test_a_question_goes_on_and_its_answer_comes_back_as_they_are() -> None:
    heard: list[httpx.Request] = []
    given = _stream({"content": "At "}, {"content": "noon."}, usage={"prompt_tokens": 7})

    def answer(request: httpx.Request) -> httpx.Response:
        heard.append(request)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=given)

    noted: list[Any] = []
    drafts: list[str] = []

    def through(ask: turn_line.Asks, messages: list[Any], tools: list[Any], **more: Any) -> Any:  # ruff: ignore[any-type] - passed on
        noted.append((messages, tools, more, ask(messages, tools, **more)))
        return noted[-1][-1]

    body = b'{"messages": [ {"role":"user"} ],  "stream": true}'
    with Relay(_served(answer), through, drafts.append) as relay:
        headers = {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}
        got = httpx.post(f"{relay.address}/chat/completions", content=body, headers=headers)
    (sent,) = heard
    assert str(sent.url) == "http://127.0.0.1:9999/v1/chat/completions"
    assert sent.content == body
    assert sent.headers["Authorization"] == f"Bearer {KEY}"
    assert got.content == given
    ((messages, tools, more, message),) = noted
    assert (messages, tools, more) == ([{"role": "user"}], [], {"require_tool": False})
    assert (message["content"], message["usage"]) == ("At noon.", {"prompt_tokens": 7})
    assert drafts[-1] == "At noon."


def test_a_server_that_refuses_is_heard_and_nothing_is_noted() -> None:
    noted: list[object] = []

    def through(ask: turn_line.Asks, *args: Any, **more: Any) -> Any:  # ruff: ignore[any-type] - passed on
        noted.append(ask(*args, **more))

    with Relay(_served(lambda _: httpx.Response(503, content=b"full")), through) as relay:
        got = httpx.post(f"{relay.address}/chat/completions", json={"messages": []})
    assert (got.status_code, got.content, noted) == (503, b"full", [])


@pytest.mark.parametrize("size", [1, 7, 10_000])
def test_an_answer_is_put_together_wherever_it_was_cut(size: int) -> None:
    function = {"name": "write_file", "arguments": ""}
    calls = [
        {"index": 1, "id": "b", "function": {"name": "calculate", "arguments": "{}"}},
        {"index": 0, "id": "a", "function": function},
        {"index": 0, "function": {"arguments": '{"path": '}},
        {"index": 0, "function": {"arguments": '"é"}'}},
    ]
    given = _stream(*({"tool_calls": [call]} for call in calls), timings={"cache_n": 3})
    answer = Written()
    for at in range(0, len(given), size):
        answer.add(given[at : at + size])
    message = answer.message()
    made = [(call["id"], *call["function"].values()) for call in message["tool_calls"]]
    assert made == [("a", "write_file", '{"path": "é"}'), ("b", "calculate", "{}")]
    assert message["timings"] == {"cache_n": 3}


def test_calls_that_begin_together_are_told_together_without_those_answered_for() -> None:
    # The tools begin none of them before the one that says that no other follows.
    beside = Beside([], frozenset(), lambda name, _: Result("x") if name == "stood" else None)
    told: list[dict[str, Any]] = []
    names = ("runs", "stood", "runs", "stood")
    calls = [
        {"call": {"id": str(at), "name": name, "args": {}, "following": 3 - at}}
        for at, name in enumerate(names)
    ]
    sent = [one["call"] for call in calls for one in beside.asked(call, told.append)]
    assert [(call["id"], call["following"]) for call in sent] == [("0", 1), ("2", 0)]
    assert [said["result"]["id"] for said in told] == ["1", "3"]


@pytest.mark.usefixtures("built_tools")
def test_a_stand_in_answers_and_the_rest_runs(tmp_path: Path) -> None:
    require_sandbox()
    require_turn()
    asked: list[str] = []
    twice = called("about_jarvis", "b")  # it runs, though the next one is only answered for
    twice["tool_calls"] += called("artifact_list", "a")["tool_calls"]
    twice["tool_calls"] += called("artifact_list", "a", path="x")["tool_calls"]
    answers = [
        twice,
        called("write_file", content="no path"),
        called("run_command", command="echo tide > t.txt; exit 3"),
    ]
    told: list[tuple[str, dict[str, Any], bool]] = []
    seen: list[str] = []

    def stands(name: str, args: dict[str, Any]) -> Result | None:
        asked.append(name)
        return None if name == "about_jarvis" else Result(f"None in {args}.", Origin.TOOL_STATUS)

    def chat(body: dict[str, Any], *, wanted: bool | str) -> dict[str, Any]:
        if wanted == "workspace_intent":
            return called("workspace_intent", label="CHANGE")
        seen.append(json.dumps(body["messages"]))
        assert "web_search" not in [one["function"]["name"] for one in body["tools"]]
        return answers.pop(0) if answers else said("Done.")  # it asks once more after a failure

    reply = web_turn(
        _served(lambda _: httpx.Response(500)),
        [],
        "Write down the tide.",
        program=PROGRAM,
        profile=tmp_path / "p1",
        shut=["web_search"],
        stands=stands,
        chat=chat,
        ended=lambda *over: told.append(over),
    )
    # What failed is told above the answer, so the answer itself stands as it was given.
    failed = "An edit did not run (invalid). A command failed or stopped. Exit status 3."
    assert reply == f"**Verification** {failed}\n\nDone."
    assert sorted(asked) == ["about_jarvis", "artifact_list"]
    assert "None in {}." in seen[1]
    assert TEXTS["request"]["no_such_tool"] not in seen[-1]
    assert sorted(told[:3], key=str) == [
        ("about_jarvis", {}, True),
        ("artifact_list", {"path": "x"}, False),  # it takes no path
        ("artifact_list", {}, True),
    ]
    assert [(name, began) for name, _args, began in told[3:]] == [
        ("write_file", False),
        ("run_command", True),  # it failed, but it ran
    ]
    assert (tmp_path / "p1-workspace" / "t.txt").read_text() == "tide\n"
