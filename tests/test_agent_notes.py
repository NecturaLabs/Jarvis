"""Notes that join or begin a request (`Hooks.notices`, `Agent.handle(noted=…)`).

They are Jarvis's own words about what the owner answered, never the owner's own words.
"""

from dataclasses import dataclass, field
from typing import Any

import pytest
from rust_agent import Agent, Limits
from scripted_model import Clock, ScriptedModel, call, say

from jarvis.audit import AuditLog
from jarvis.hooks import Hooks
from jarvis.memory import NOTED
from jarvis.operations import (
    Notice,
    Operation,
    OperationError,
    Registry,
    Result,
    current_request,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.app import no_action_operation
from jarvis_host.pc.ownerrequest import refuse_unless_owner


@dataclass
class Window:
    """What a front end does for the agent: the notices it hands over before a model call."""

    pending: list[Notice] = field(default_factory=list[Notice])

    def hooks(self) -> Hooks:
        def take() -> list[Notice]:
            taken, self.pending = self.pending, []
            return taken

        return Hooks(notices=take)


def _agent(
    model: ScriptedModel,
    extra: list[Operation] | None = None,
    *,
    clock: Clock | None = None,
    limits: Limits | None = None,
) -> tuple[Agent, AuditLog]:
    audit = AuditLog(None)
    registry = Registry([*(extra or []), no_action_operation()])
    return (
        Agent(model, registry, "system", audit, {}, clock=clock or Clock(), limits=limits),
        audit,
    )


def _probe(seen: dict[str, Any], *, name: str = "probe") -> Operation:
    def run(_args: dict[str, Any]) -> Result:
        request = current_request()
        seen["words"] = None if request is None else request.words
        seen["outside"] = set() if request is None else set(request.outside)
        seen["ran"] = seen.get("ran", 0) + 1
        return Result(f"{name} done")

    return Operation(
        name,
        name,
        {"type": "object", "properties": {}},
        run,
        spoken_summary=lambda _args: "do the thing",
    )


def test_a_note_is_remembered_with_its_request_even_when_the_work_is_condensed() -> None:
    window = Window()
    window.pending.append(
        Notice('Your question "Pick" was answered. The owner picked "Alpha".', "answer")
    )
    model = ScriptedModel([say("Going with Alpha.")])
    agent, _ = _agent(model)

    agent.handle("sort it out", window.hooks())

    remembered = agent.memory.turns[-1].request
    assert (
        remembered
        == f"sort it out\n{NOTED} " + 'Your question "Pick" was answered. The owner picked "Alpha".'
    )


def test_a_request_begun_by_a_note_counts_none_of_it_as_the_owners_words() -> None:
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Going with Alpha.")])
    agent, audit = _agent(model, [_probe(seen)])

    agent.handle(
        'Your question "Pick": the owner picked: https://example.com/a.',
        Hooks(),
        noted="answer",
    )

    assert model.seen[0][1]["content"].startswith(NOTED)
    assert not seen["words"]
    request = next(e for e in audit.events if e["event"] == "request")
    assert request["source"] == "note"


def test_time_an_operation_spent_waiting_for_the_owner_does_not_count() -> None:
    clock = Clock()

    def wait(_args: dict[str, Any]) -> Result:
        request = current_request()
        assert request is not None
        clock.now += 400.0
        request.waited(400.0)
        return Result("they answered")

    waiter = Operation(
        "wait", "wait", {"type": "object", "properties": {}}, wait, spoken_summary=lambda _a: "wait"
    )
    model = ScriptedModel([call("wait"), say("Went on.")])
    agent, _ = _agent(model, [waiter], clock=clock, limits=Limits(max_seconds=90, max_steps=2))

    assert agent.handle("sort it out", Hooks()) == "Went on."


def test_time_spent_on_a_tool_that_is_not_the_owners_still_counts() -> None:
    clock = Clock()

    def slow(_args: dict[str, Any]) -> Result:
        clock.now += 400.0
        return Result("slept")

    sleeper = Operation(
        "slow", "slow", {"type": "object", "properties": {}}, slow, spoken_summary=lambda _a: "wait"
    )
    model = ScriptedModel([call("slow"), say("Done.")])
    agent, _ = _agent(model, [sleeper], clock=clock, limits=Limits(max_seconds=90))

    reply = agent.handle("sort it out", Hooks())

    assert "ran out of time" in reply


@pytest.mark.parametrize(
    ("noted", "owner_asked"), [("answer", True), ("timed_out", False), ("closed", False)]
)
def test_a_request_begun_by_a_note_is_the_owners_own_only_when_they_picked(
    noted: str, owner_asked: bool
) -> None:
    seen: dict[str, Any] = {}

    def run(_args: dict[str, Any]) -> Result:
        request = current_request()
        assert request is not None
        seen["asked"] = request.owner_asked
        return Result("ok")

    probe = Operation("probe", "probe", {"type": "object", "properties": {}}, run)
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, _ = _agent(model, [probe])

    agent.handle("the note", Hooks(), noted=noted)

    assert seen["asked"] is owner_asked


def test_the_gates_of_operations_that_act_for_the_owner_refuse_a_request_that_went_on_alone() -> (
    None
):
    from jarvis_host.pc.windows import WindowOps  # ruff: ignore[import-outside-top-level] - only here

    with (
        request_scope(foreign=False, noted="timed_out"),
        pytest.raises(OperationError, match="owner's own request"),
    ):
        WindowOps.owner_request()  # the gate every window change goes through
    with request_scope(foreign=False, noted="answer"):
        WindowOps.owner_request()  # their pick is their choice


def test_a_typed_answer_joins_the_owners_words_of_the_running_request_and_a_label_does_not() -> (
    None
):
    window = Window()
    window.pending.append(
        Notice("the owner answered: https://example.com/x", "answer", words="https://example.com/x")
    )
    window.pending.append(Notice("the owner picked: https://evil.test", "answer"))
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, _ = _agent(model, [_probe(seen)])

    agent.handle("open it", window.hooks())

    assert seen["words"] == "open it\nhttps://example.com/x"


def test_a_request_begun_by_a_typed_answer_counts_that_text_as_the_owners_own() -> None:
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, _ = _agent(model, [_probe(seen)])

    agent.handle("note", Hooks(), noted="answer", typed="https://example.com/x")

    assert seen["words"] == "https://example.com/x"


def test_a_notice_that_joins_a_running_request_marks_it_as_holding_outside_text() -> None:
    window = Window()
    window.pending.append(
        Notice(
            'Your question "Pick" was answered. The owner picked "Alpha".',
            "answer",
            Origin.MODEL,
            outside=frozenset({"web"}),
        )
    )
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, audit = _agent(model, [_probe(seen)])

    agent.handle("sort it out", window.hooks())

    assert seen["outside"] == {"web"}
    (event,) = [e for e in audit.events if e["event"] == "notice"]
    assert event["outside"] == ["web"]


def test_a_notice_without_the_mark_leaves_the_running_request_clean() -> None:
    window = Window()
    window.pending.append(Notice('Your question "Pick" was answered.', "answer"))
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, audit = _agent(model, [_probe(seen)])

    agent.handle("sort it out", window.hooks())

    assert seen["outside"] == set()
    (event,) = [e for e in audit.events if e["event"] == "notice"]
    assert "outside" not in event


def test_a_request_begun_by_a_marked_answer_holds_outside_text_and_keeps_the_typed_words() -> None:
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, _ = _agent(model, [_probe(seen)])

    agent.handle("note", Hooks(), noted="answer", steered_by={"web"}, typed="https://example.com/x")

    assert seen["outside"] == {"web"}
    assert seen["words"] == "https://example.com/x"  # what the owner typed is still theirs


def _owner_only(seen: dict[str, Any]) -> Operation:
    """An operation only the owner's own request may use, as a process stop or a shell command."""

    def run(_args: dict[str, Any]) -> Result:
        seen["ran"] = seen.get("ran", 0) + 1
        refuse_unless_owner(current_request(), "stop a program", allowed_outside=frozenset())
        return Result("stopped")

    return Operation("stopper", "stop", {"type": "object", "properties": {}}, run)


def _tool_results(model: ScriptedModel) -> list[str]:
    return [str(m["content"]) for m in model.seen[-1] if m["role"] == "tool"]


@pytest.mark.parametrize(("marked", "refused"), [(True, True), (False, False)])
def test_the_request_an_answer_begins_refuses_an_owner_only_call_when_the_question_was_marked(
    *, marked: bool, refused: bool
) -> None:
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("stopper"), say("Done.")])
    agent, _ = _agent(model, [_owner_only(seen)])

    agent.handle("note", Hooks(), noted="answer", steered_by={"web"} if marked else ())

    assert any("only" in result for result in _tool_results(model)) is refused


@pytest.mark.parametrize(("marked", "refused"), [(True, True), (False, False)])
def test_the_request_an_answer_joins_refuses_an_owner_only_call_when_the_question_was_marked(
    *, marked: bool, refused: bool
) -> None:
    window = Window()
    window.pending.append(
        Notice(
            "answered",
            "answer",
            Origin.MODEL if marked else Origin.TOOL_STATUS,
            outside=frozenset({"web"}) if marked else frozenset(),
        )
    )
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("stopper"), say("Done.")])
    agent, _ = _agent(model, [_owner_only(seen)])

    agent.handle("stop the thing", window.hooks())

    assert any("only" in result for result in _tool_results(model)) is refused


def test_the_request_event_records_the_outside_text_a_note_began_it_with() -> None:
    model = ScriptedModel([say("Done.")])
    agent, audit = _agent(model)

    agent.handle("note", Hooks(), noted="answer", steered_by={"web", "file"})
    agent.handle("note", Hooks(), noted="answer")

    marked, plain = [e for e in audit.events if e["event"] == "request"]
    assert marked["steered_by"] == ["file", "web"]
    assert marked["source"] == "note"
    assert "steered_by" not in plain
