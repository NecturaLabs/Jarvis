# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""`pc_power`: the owner's own request only (ADR 0033, ADR 0041).

What is set and called off is tested with the program (`host-rs/tools-desktop/tests/control.rs`).
"""

import json
from typing import Any

import pytest
from rust_agent import Agent
from scripted_program import Canned
from test_agent import Clock, ScriptedModel

from jarvis.audit import AuditLog
from jarvis.hooks import Hooks
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Registry,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.app import no_action_operation
from jarvis_host.pc.power import PowerOps


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    function = {"name": name, "arguments": json.dumps(args)}
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "type": "function", "function": function}],
    }


def _say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _agent_for(model: ScriptedModel, ops: list[Operation]) -> tuple[Agent, AuditLog]:
    audit = AuditLog(None)
    registry = Registry([*ops, no_action_operation()])
    agent = Agent(model, registry, "system", audit, {}, clock=Clock())
    return agent, audit


DONE = {"text": "Set to restart the PC in ten seconds.", "ok": True, "acted": True}


def _program() -> Canned:
    return Canned(check_power={}, pc_power=DONE)


def test_a_change_is_looked_at_before_it_is_set() -> None:
    program = _program()
    op = PowerOps(program).operations()[0]
    assert op.prepare is not None
    asked = {"action": "restart"}

    with request_scope(foreign=False, words="restart the pc"):
        result = op.run(op.prepare(asked))

    assert (result.text, result.acted) == (DONE["text"], True)
    assert program.told == [("check_power", asked), ("pc_power", asked)]


def test_only_calling_it_off_is_not_serious() -> None:
    op = PowerOps(_program()).operations()[0]

    assert op.serious is not None
    assert not op.serious({"action": "cancel"})
    assert op.serious({"action": "shut_down"})


def test_a_power_change_of_the_owners_own_runs_at_once() -> None:
    # Changed on purpose (owner, 2026-12-02: never ask); before, it was asked about.
    program = _program()
    op = PowerOps(program).operations()[0]
    model = ScriptedModel([_call("pc_power", {"action": "shut_down"}), _say("Okay.")])
    agent, audit = _agent_for(model, [op])

    agent.handle("shut it down", Hooks())

    assert program.told[-1] == ("pc_power", {"action": "shut_down"})
    call = next(e for e in audit.events if e["event"] == "tool_call")
    assert call["serious"] == "it changes the PC's power"


def test_heard_in_pc_audio_it_is_refused() -> None:
    program = _program()
    model = ScriptedModel([_call("pc_power", {"action": "restart"}), _say("I can't.")])
    agent, _ = _agent_for(model, [PowerOps(program).operations()[0]])

    agent.handle("restart", Hooks(), Origin.PC_AUDIO)

    assert program.told == []


def test_a_refusal_says_what_the_request_was_and_that_the_owner_can_ask() -> None:
    op = PowerOps(_program()).operations()[0]
    assert op.prepare is not None

    with request_scope(foreign=True), pytest.raises(OperationRefusedError) as heard:
        op.prepare({"action": "restart"})
    with (
        request_scope(foreign=False, scheduled=True),
        pytest.raises(OperationRefusedError) as scheduled,
    ):
        op.prepare({"action": "restart"})

    assert "was heard in PC audio" in str(heard.value)
    assert "was scheduled earlier" in str(scheduled.value)
    assert "Say that only the owner can ask for this." in str(heard.value)


def test_the_description_gives_the_delay_in_words() -> None:
    description = PowerOps(_program()).operations()[0].description

    assert "asked first" not in description
    assert " s after" not in description


# --- a cancel after the change began is uncertain; a refused change leaves nothing behind ----


def test_a_cancel_runs_and_is_not_marked_serious() -> None:
    program = _program()
    op = PowerOps(program).operations()[0]
    model = ScriptedModel([_call("pc_power", {"action": "cancel"}), _say("Called off.")])
    audit = AuditLog(None)
    agent = Agent(
        model,
        Registry([op, no_action_operation()]),
        "system",
        audit,
        {},
        clock=Clock(),
    )

    agent.handle("cancel that", Hooks())

    call = next(e for e in audit.events if e["event"] == "tool_call")
    assert call["verdict"] == "run"
    assert "serious" not in call


@pytest.mark.parametrize("action", ["suspend", "restart", "shut_down", "cancel"])
def test_a_request_heard_in_pc_audio_or_scheduled_does_nothing_even_to_cancel(action: str) -> None:
    program = _program()
    op = PowerOps(program).operations()[0]
    assert op.prepare is not None

    for scope in (request_scope(foreign=True), request_scope(foreign=False, scheduled=True)):
        with scope, pytest.raises(OperationError):
            op.prepare({"action": action})

    assert program.told == []
