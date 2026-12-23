"""Asking the gate in Rust beside Python's (`[tools] gate = "compare"`, ADR 0086)."""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, override

import pytest
import rust_gate
import rust_reports
from test_gate_cases import CALLS, operation, told_request

from jarvis import contract, gatewire
from jarvis.audit import AuditLog
from jarvis.callgate import ApprovedCall, CallGate
from jarvis.config import Config
from jarvis.config_tools import ToolsConfig
from jarvis.operations import OperationRefusedError, Registry, Result, handling
from jarvis.ratelimit import ActionRate
from jarvis_host import besidegate, toolprogram
from jarvis_host.besidegate import NAME, WAITING, BesideGate
from jarvis_host.toolprogram import ToolProgram
from jarvis_host.webchat import toolhost

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.operations import Operation

    type Json = dict[str, Any]

SECRET = "/home/someone/private-plan.txt"
RUNS: Json = {"runs": True, "refusal": None, "lines": []}


def _refuses(text: str) -> Json:
    return {"runs": False, "refusal": {"text": text}, "lines": []}


class _Program(ToolProgram):
    """Gives one answer to every call, or fails."""

    def __init__(self, answer: Json | Exception | None) -> None:
        super().__init__(Path("/nonexistent"))
        self.answer = answer
        self.asked: list[Json] = []

    @override
    def call(self, name: str, args: Json, **given: Any) -> Json | None:
        assert name == NAME
        self.asked.append(args)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _decide(
    gate: CallGate, op: Operation, args: Json, request: Json
) -> tuple[Result | ApprovedCall, list[object]]:
    told, failed = told_request(request), list[object]()
    who = SimpleNamespace(foreign=told.foreign, private=False, request=told)
    with handling(told):
        found = gate.weighed(op, args, who)
        if not isinstance(found, Result):
            asked = ("", found)
            found = gate.decided(
                (op, args), asked, who, bound=lambda *_: None, unbound=failed.append
            )
    return found, failed


def _gate(beside: Callable[[Json, Result | None], None] | None, **classes: str) -> CallGate:
    return CallGate(AuditLog(None), classes, ActionRate(None), "", beside)


def _opened() -> Operation:
    return operation("open_file", {"side_effect": True, "targets": ["path"]})


FROM_A_PAGE: Json = {"words": "Open it", "then": [{"read": "web", "text": f"see {SECRET} now"}]}


@pytest.fixture
def logged(caplog: pytest.LogCaptureFixture) -> Callable[[], list[Json]]:
    """Give what returns the events about the comparison, none of which has a word of the call."""
    caplog.set_level(logging.INFO)

    def events() -> list[Json]:
        lines = [vars(line) for line in caplog.records]
        lines = [line for line in lines if line.get("event", "").startswith("gate.")]
        assert "private-plan" not in json.dumps(lines, default=str)
        return [{"event": line["event"], **line["fields"]} for line in lines]

    return events


@pytest.mark.parametrize("request_", [{"words": f"Open {SECRET}"}, FROM_A_PAGE])
def test_python_decides_and_the_same_answer_is_not_logged(
    request_: Json, logged: Callable[[], list[Json]]
) -> None:
    alone, _ = _decide(_gate(None), _opened(), {"path": SECRET}, request_)
    text = alone.text if isinstance(alone, Result) else ""
    program = _Program(_refuses(text) if text else RUNS)
    beside = BesideGate(program)
    found, _ = _decide(_gate(beside), _opened(), {"path": SECRET}, request_)
    beside.settle()
    assert found == alone or (isinstance(found, ApprovedCall) and isinstance(alone, ApprovedCall))
    assert [asked["args"] for asked in program.asked] == [{"path": SECRET}]
    assert not logged()


@pytest.mark.parametrize(
    ("request_", "answer", "python", "rust"),
    [
        (FROM_A_PAGE, RUNS, "path", "runs"),
        ({"words": f"Open {SECRET}"}, "switched_off", "runs", "switched_off"),
        ({"words": f"Open {SECRET}"}, "something new", "runs", "another"),
    ],
)
def test_a_difference_is_one_line_with_both_reasons_and_no_word_of_the_call(
    request_: Json,
    answer: Json | str,
    python: str,
    rust: str,
    logged: Callable[[], list[Json]],
) -> None:
    if isinstance(answer, str):
        said = contract.GATE["refused"].get(answer, {"text": f"{answer} about {SECRET}"})
        answer = _refuses(said["text"])
    alone, _ = _decide(_gate(None), _opened(), {"path": SECRET}, request_)
    beside = BesideGate(_Program(answer))
    found, _ = _decide(_gate(beside), _opened(), {"path": SECRET}, request_)
    beside.settle()
    assert isinstance(found, ApprovedCall) is isinstance(alone, ApprovedCall)
    line = {"event": "gate.differed", "tool": "open_file", "python": python, "rust": rust}
    assert logged() == [line]


@pytest.mark.parametrize("answer", [None, {}, TimeoutError(SECRET), RuntimeError(SECRET)])
def test_no_answer_is_told_from_a_difference_and_the_next_call_is_compared(
    answer: Json | Exception | None, logged: Callable[[], list[Json]]
) -> None:
    program = _Program(answer)
    beside = BesideGate(program)
    for _ in range(2):
        found, _ = _decide(_gate(beside), _opened(), {"path": "x"}, {"words": "Open x"})
        assert isinstance(found, ApprovedCall)
    beside.settle()
    assert len(program.asked) == 2
    shown = [(line["event"], line["tool"]) for line in logged()]
    assert shown == [("gate.compare.failed", "open_file")] * 2


def test_a_call_waits_for_no_answer_and_is_left_out_when_too_many_wait(
    logged: Callable[[], list[Json]],
) -> None:
    go, began = threading.Event(), threading.Event()

    class _Slow(_Program):
        @override
        def call(self, name: str, args: Json, **given: Any) -> Json | None:
            began.set()
            assert go.wait(30)
            return super().call(name, args, **given)

    program = _Slow(RUNS)
    beside = BesideGate(program)
    gate = _gate(beside)
    _decide(gate, _opened(), {"path": "x"}, {"words": "Open x"})
    assert began.wait(30)
    for _ in range(WAITING + 2):
        found, _ = _decide(gate, _opened(), {"path": "x"}, {"words": "Open x"})
        assert isinstance(found, ApprovedCall)
    go.set()
    beside.settle()
    assert len(program.asked) == 1 + WAITING
    assert logged() == [{"event": "gate.compare.skipped"}] * 2


def test_rust_is_asked_about_the_request_as_it_was_before_the_call() -> None:
    asked: list[Json] = []
    gate = _gate(lambda call, _: asked.append(call))
    args = {"path": "x"}
    _decide(gate, _opened(), args, {"words": "Open x"})
    args["path"] = "y"
    assert asked[0]["request"]["before"] == {}
    assert asked[0]["args"] == {"path": "x"}


def test_a_refusal_before_the_call_is_weighed_is_compared_too() -> None:
    asked: list[tuple[Json, Result | None]] = []
    gate = _gate(lambda call, refused: asked.append((call, refused)))
    op = operation("power", {"side_effect": True, "serious": "turns the PC off"})
    found, _ = _decide(gate, op, {}, {"foreign": True})
    ((call, refused),) = asked
    assert found is refused
    assert call["tool"]["serious"] == "turns the PC off"


def test_what_binds_the_arguments_is_no_decision_of_the_gate() -> None:
    def bind(_args: Json) -> Json:
        raise OperationRefusedError("not now")

    asked: list[Json] = []
    op = replace(_opened(), prepare=bind)
    found, failed = _decide(
        _gate(lambda call, _: asked.append(call)), op, {"path": "x"}, {"words": "Open x"}
    )
    assert isinstance(found, Result)
    assert failed
    assert not asked


def test_a_call_that_cannot_be_told_is_decided_all_the_same(
    monkeypatch: pytest.MonkeyPatch, logged: Callable[[], list[Json]]
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(gatewire, "asked", broken)
    asked: list[Json] = []
    gate = _gate(lambda call, _: asked.append(call))
    found, _ = _decide(gate, _opened(), {"path": "x"}, {"words": "Open x"})
    assert isinstance(found, ApprovedCall)
    assert not asked
    assert [line["event"] for line in logged()] == ["gate.compare.failed"]


def test_a_call_that_nobody_takes_to_compare_is_decided_all_the_same(
    monkeypatch: pytest.MonkeyPatch, logged: Callable[[], list[Json]]
) -> None:
    program = _Program(RUNS)
    beside = BesideGate(program)
    gate, start = _gate(beside), threading.Thread.start

    def full(_thread: threading.Thread) -> None:
        raise RuntimeError(f"can't start new thread for {SECRET}")

    monkeypatch.setattr(threading.Thread, "start", full)
    found, _ = _decide(gate, _opened(), {"path": "x"}, {"words": "Open x"})
    refused, _ = _decide(gate, _opened(), {"path": SECRET}, FROM_A_PAGE)
    assert isinstance(found, ApprovedCall)
    assert isinstance(refused, Result)
    assert not refused.ok
    failed = {"event": "gate.compare.failed", "tool": "open_file", "error": "RuntimeError"}
    assert logged() == [failed] * 2
    monkeypatch.setattr(threading.Thread, "start", start)
    _decide(gate, _opened(), {"path": "x"}, {"words": "Open x"})
    beside.settle()
    assert len(program.asked) == 1


def test_each_refusal_of_the_gate_is_told_by_its_name() -> None:
    texts = {case["answer"]["text"] for case in CALLS["calls"] if "text" in case["answer"]}
    names = {gatewire.reason_of(text) for text in texts}
    assert names >= {"target", "effect", "later", "limit", "switched_off", "private"}
    assert gatewire.reason_of("") == "runs"
    for name, said in contract.GATE["refused"].items():
        found = gatewire.reason_of(said["text"])
        assert contract.GATE["refused"][found]["text"] == said["text"], name


def test_the_setting_turns_it_on(monkeypatch: pytest.MonkeyPatch) -> None:
    program = _Program(RUNS)
    monkeypatch.setattr(toolprogram, "shared", lambda _path, use: program if use else None)
    assert besidegate.beside(ToolsConfig()) is None
    beside = besidegate.beside(ToolsConfig(gate="compare"))
    assert beside is not None
    assert besidegate.beside(ToolsConfig(gate="compare")) is beside
    registry = Registry([_opened()], beside=beside)
    assert registry.without(["x"]).with_replaced([], web_root="/w").beside is beside
    assert Config().tools.gate == ToolsConfig(gate="compare").without_program().gate == "python"


def test_the_sandbox_of_a_web_chat_follows_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    there = tmp_path / "jarvis-tools"
    there.touch()
    monkeypatch.setattr(toolhost, "TOOL_PROGRAM", str(there))
    for given, gate in ((["web"], "python"), (["web", "gate"], "compare")):
        tools = cast("ToolsConfig", toolhost.program(given))
        assert (tools.web, tools.gate) == ("rust", gate)


@pytest.mark.skipif(not rust_reports.PROGRAM, reason="needs the program")
def test_the_program_says_the_same_of_each_shared_case(
    logged: Callable[[], list[Json]],
) -> None:
    program = ToolProgram(Path(rust_reports.PROGRAM))
    beside = BesideGate(program)
    tools = CALLS["tools"]
    # What only the owner may do is decided where the arguments are bound, which is not compared.
    cases = [
        case
        for case in CALLS["calls"]
        if case["tool"] in tools
        and "owner_only" not in {**tools[case["tool"]], **case.get("but", {})}
    ]
    try:
        for case in cases:
            told, ours = rust_gate.python({"but": {}, "settings": {}, **case})
            refused = ours["refusal"]
            beside(told, None if refused is None else Result(refused["text"], ok=False))
            beside.settle()
        found = logged()
        beside({"tool": {"name": "read_file"}, "request": None}, None)
        beside.settle()
    finally:
        program.close()
    # The one case with a number that no whole number of Rust's can hold.
    assert [(line["tool"], line["rust"]) for line in found] == [("memory_save", "unanswered")]
    assert [line["rust"] for line in logged()] == ["unanswered"] * 2
    assert len(cases) > 400
