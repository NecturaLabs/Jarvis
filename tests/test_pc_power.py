# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""`pc_power`: always asked, the owner's own request only, ten seconds after the yes (ADR 0033)."""

import json
from typing import TYPE_CHECKING, Any

import pytest
from test_agent import Clock, ScriptedModel

from jarvis.agent import Agent, Hooks
from jarvis.app import no_action_operation
from jarvis.audit import AuditLog
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Registry,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.pc import power
from jarvis.pc.power import DELAY_S, SYSTEMCTL, SYSTEMD_RUN, UNIT, PowerOps, Ran
from jarvis.policy import OpClass, Origin

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    function = {"name": name, "arguments": json.dumps(args)}
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "type": "function", "function": function}],
    }


def _say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _bypassing(model: ScriptedModel, ops: list[Operation]) -> tuple[Agent, AuditLog]:
    audit = AuditLog(None)
    registry = Registry([*ops, no_action_operation()])
    agent = Agent(model, registry, "system", audit, {}, clock=Clock(), bypass_consent=True)
    return agent, audit


class Launcher:
    def __init__(self, ran: Ran | None = None) -> None:
        super().__init__()
        self.ran = ran or Ran(0, "")
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> Ran:
        self.calls.append(list(argv))
        return self.ran


def _set(ops: PowerOps, args: dict[str, Any]) -> str:
    op = ops.operations()[0]
    with request_scope(foreign=False, words="restart the pc"):
        assert op.prepare is not None
        return op.run(op.prepare(args)).text


def test_a_restart_is_set_on_a_timer_so_jarvis_answers_first() -> None:
    launch = Launcher()

    said = _set(PowerOps(launch), {"action": "restart"})

    assert launch.calls == [
        [
            SYSTEMD_RUN,
            "--user",
            f"--unit={UNIT}",
            f"--on-active={DELAY_S}",
            "--timer-property=AccuracySec=1s",
            "--description=Jarvis: restart the PC",
            "--",
            SYSTEMCTL,
            "reboot",
            "--no-wall",
        ]
    ]
    assert "in ten seconds" in said
    assert DELAY_S == 10


def test_cancel_stops_the_timer_and_is_not_serious() -> None:
    launch = Launcher()
    op = PowerOps(launch).operations()[0]

    said = _set(PowerOps(launch), {"action": "cancel"})

    assert launch.calls == [[SYSTEMCTL, "--user", "stop", f"{UNIT}.timer", f"{UNIT}.service"]]
    assert "called off" in said
    assert op.serious is not None
    assert not op.serious({"action": "cancel"})
    assert op.serious({"action": "shut_down"})


def test_a_second_change_while_one_waits_is_refused() -> None:
    launch = Launcher(Ran(1, "Unit jarvis-power.timer already exists."))

    with pytest.raises(OperationError, match="waiting already"):
        _set(PowerOps(launch), {"action": "suspend"})


def test_a_request_heard_in_pc_audio_or_scheduled_changes_nothing() -> None:
    launch = Launcher()
    op = PowerOps(launch).operations()[0]

    assert op.prepare is not None
    for scope in (request_scope(foreign=True), request_scope(foreign=False, scheduled=True)):
        with scope, pytest.raises(OperationError):
            op.prepare({"action": "shut_down"})

    assert launch.calls == []


def test_with_consent_bypassed_the_owner_is_still_asked_and_a_no_changes_nothing() -> None:
    launch = Launcher()
    op = PowerOps(launch).operations()[0]
    model = ScriptedModel([_call("pc_power", {"action": "shut_down"}), _say("Okay.")])
    agent, audit = _bypassing(model, [op])
    asked: list[str] = []

    agent.handle("shut it down", Hooks(confirm=lambda q: asked.append(q) or False))

    assert asked == ["Should I shut the PC down?"]
    assert launch.calls == []
    call = next(e for e in audit.events if e["event"] == "tool_call")
    assert call["serious"] == "it changes the PC's power"
    assert op.default_class is OpClass.CONFIRM


def test_heard_in_pc_audio_it_is_refused_before_any_question() -> None:
    launch = Launcher()
    model = ScriptedModel([_call("pc_power", {"action": "restart"}), _say("I can't.")])
    agent, _ = _bypassing(model, [PowerOps(launch).operations()[0]])

    agent.handle("restart", Hooks(confirm=lambda _q: True), Origin.PC_AUDIO)

    assert launch.calls == []


def test_a_launcher_that_times_out_may_have_armed_the_change() -> None:
    def slow(argv: Sequence[str]) -> Ran:
        msg = f"{argv[0]} did not answer in 15 s"
        raise TimeoutError(msg)

    with pytest.raises(UncertainOutcomeError):
        _set(PowerOps(slow), {"action": "restart"})
    with pytest.raises(UncertainOutcomeError):
        _set(PowerOps(slow), {"action": "cancel"})


def test_a_launcher_that_cannot_start_is_a_plain_failure_without_the_os_text() -> None:
    def missing(argv: Sequence[str]) -> Ran:
        msg = f"cannot run {argv[0]}"
        raise FileNotFoundError(msg)

    with pytest.raises(OperationError) as caught:
        _set(PowerOps(missing), {"action": "restart"})

    assert not isinstance(caught.value, UncertainOutcomeError)
    assert "cannot run" not in str(caught.value)


def test_a_refusal_says_what_the_request_was_and_that_the_owner_can_ask() -> None:
    op = PowerOps(Launcher()).operations()[0]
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


def test_the_set_text_speaks_to_the_model_and_names_no_one_but_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uwsm = tmp_path / "uwsm"
    uwsm.touch()
    monkeypatch.setattr(power, "UWSM", str(uwsm))  # log_out exists only where uwsm is installed

    said = _set(PowerOps(Launcher()), {"action": "log_out"})

    assert "log the owner out" in said
    assert "Jarvis" not in said
    assert "you" not in said.lower().split()  # not "log you out", which is the owner's phrase


def test_the_description_says_what_is_asked_as_consent_is_set() -> None:
    bypassing = PowerOps(bypass_consent=True).operations()[0].description
    asking = PowerOps(bypass_consent=False).operations()[0].description

    assert "cancelling one runs without a question" in bypassing
    assert "always asked before a change" in bypassing
    assert "always asked first" in asking
    assert "without a question" not in asking
    assert " s after" not in bypassing  # the delay is in words
