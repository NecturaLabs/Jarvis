"""Notes that join a request (`Hooks.notices`).

They are Jarvis's own words about what the owner answered, never the owner's own words.
"""

from dataclasses import dataclass, field
from typing import Any

import pytest
from rust_agent import Agent, Limits
from scripted_model import Clock, ScriptedModel, call, say

from jarvis.audit import AuditLog
from jarvis.hooks import Hooks
from jarvis.operations import (
    Notice,
    Operation,
    OperationError,
    Registry,
    Result,
    current_request,
    request_scope,
)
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


def _owner_only(seen: dict[str, Any]) -> Operation:
    """An operation only the owner's own request may use, as a process stop or a shell command."""

    def run(_args: dict[str, Any]) -> Result:
        seen["ran"] = seen.get("ran", 0) + 1
        refuse_unless_owner(current_request(), "stop a program", allowed_outside=frozenset())
        return Result("stopped")

    return Operation("stopper", "stop", {"type": "object", "properties": {}}, run)


def _tool_results(model: ScriptedModel) -> list[str]:
    return [str(m["content"]) for m in model.seen[-1] if m["role"] == "tool"]


def test_a_request_an_unmarked_answer_joins_may_make_an_owner_only_call() -> None:
    window = Window()
    window.pending.append(Notice("answered", "answer"))
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("stopper"), say("Done.")])
    agent, _ = _agent(model, [_owner_only(seen)])

    agent.handle("stop the thing", window.hooks())

    assert not any("only" in result for result in _tool_results(model))
    assert seen["ran"] == 1
