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
            "--collect",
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

    assert launch.calls == [
        [SYSTEMCTL, "--user", "stop", f"{UNIT}.timer"],
        [SYSTEMCTL, "--user", "stop", f"{UNIT}.service"],
        [SYSTEMCTL, "--user", "reset-failed", f"{UNIT}.service"],
    ]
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


def test_with_consent_bypassed_a_power_change_runs_unasked() -> None:
    # Changed on purpose (owner, 2026-12-02: never ask); before, it was asked about.
    launch = Launcher()
    op = PowerOps(launch).operations()[0]
    model = ScriptedModel([_call("pc_power", {"action": "shut_down"}), _say("Okay.")])
    agent, audit = _bypassing(model, [op])
    asked: list[str] = []

    agent.handle("shut it down", Hooks(confirm=lambda q: asked.append(q) or False))

    assert asked == []
    assert len(launch.calls) == 1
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


def test_the_description_says_a_change_is_asked_and_a_cancel_is_not() -> None:
    # A cancel runs unasked whatever the consent setting (PCF-4), so the words are the same.
    description = PowerOps().operations()[0].description

    assert "cancelling one runs without a question" in description
    # Changed on purpose (2026-12-02): with consent bypassed a change is not asked about either.
    assert "asked first unless questions are off" in description
    assert " s after" not in description  # the delay is in words


# --- a cancel is never held up by a question; a refused change leaves nothing behind -------


def test_with_consent_on_a_cancel_runs_without_a_question() -> None:
    # PCF-4: the change runs ten seconds after the yes; a second question could outlast it.
    launch = Launcher()
    op = PowerOps(launch).operations()[0]
    model = ScriptedModel([_call("pc_power", {"action": "cancel"}), _say("Called off.")])
    registry = Registry([op, no_action_operation()])
    agent = Agent(model, registry, "system", AuditLog(None), {}, clock=Clock())
    asked: list[str] = []

    agent.handle("cancel that", Hooks(confirm=lambda q: asked.append(q) or False))

    assert asked == []
    assert [SYSTEMCTL, "--user", "stop", f"{UNIT}.timer"] in launch.calls


def test_with_consent_on_a_change_is_still_asked() -> None:
    launch = Launcher()
    op = PowerOps(launch).operations()[0]
    model = ScriptedModel([_call("pc_power", {"action": "suspend"}), _say("Okay.")])
    registry = Registry([op, no_action_operation()])
    agent = Agent(model, registry, "system", AuditLog(None), {}, clock=Clock())
    asked: list[str] = []

    agent.handle("suspend", Hooks(confirm=lambda q: asked.append(q) or False))

    assert asked == ["Should I suspend the PC?"]
    assert launch.calls == []


class FakeSystemd:
    """The user manager as the audit's experiment saw it (`systemd-run --on-active`, `stop`).

    `systemd-run` loads the timer and its transient service (inactive) together. A timer that
    fires runs the service and is unloaded (systemd-run turns RemainAfterElapse off); a service
    that ran well is unloaded too, one whose command failed stays loaded and failed unless it
    was made with `--collect`. One `stop` of several units fails whole when any is not loaded.
    """

    def __init__(self) -> None:
        super().__init__()
        self.timer = False
        self.service = ""  # "" (not loaded), "inactive" or "failed"
        self.collect = False
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> Ran:
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == SYSTEMD_RUN:
            return self._run(argv)
        verb, units = argv[2], argv[3:]
        return self._stop(units) if verb == "stop" else self._reset()

    def _run(self, argv: list[str]) -> Ran:
        if self.timer or self.service:
            return Ran(1, f"Unit {UNIT}.service was already loaded or has a fragment file.")
        self.timer, self.service, self.collect = True, "inactive", "--collect" in argv
        return Ran(0, f"Running timer as unit: {UNIT}.timer")

    def _stop(self, units: list[str]) -> Ran:
        loaded = {f"{UNIT}.timer": self.timer, f"{UNIT}.service": bool(self.service)}
        if not all(loaded[u] for u in units):
            return Ran(5, "Failed to enqueue jobs: Unit not loaded.")
        for unit in units:
            if unit.endswith(".timer"):
                self.timer = False
            elif self.service != "failed":  # a failed unit stays failed until it is reset
                self.service = ""
        return Ran(0, "")

    def _reset(self) -> Ran:
        if self.service != "failed":
            return Ran(1, "Unit not failed.")
        self.service = ""
        return Ran(0, "")

    def fire(self, *, ok: bool) -> None:
        """The timer elapses and the power command runs; a refused one fails the service."""
        self.timer = False
        self.service = "failed" if not ok and not self.collect else ""


def test_a_refused_power_change_does_not_block_the_next_one() -> None:
    # PCF-10: an inhibitor refused the restart; the failed unit must not hold pc_power hostage.
    systemd = FakeSystemd()
    ops = PowerOps(systemd)

    _set(ops, {"action": "restart"})
    systemd.fire(ok=False)
    said = _set(ops, {"action": "restart"})

    assert said.startswith("Set to restart the PC")


def test_cancel_clears_a_failed_change_left_from_before_and_stops_each_unit_on_its_own() -> None:
    systemd = FakeSystemd()
    systemd.service = "failed"  # left by a build without --collect

    said = _set(PowerOps(systemd), {"action": "cancel"})

    assert said == "No power change was waiting, so nothing changed."
    assert not systemd.service
    assert _set(PowerOps(systemd), {"action": "suspend"}).startswith("Set to suspend the PC")


def test_cancel_calls_off_a_waiting_change() -> None:
    systemd = FakeSystemd()
    ops = PowerOps(systemd)
    _set(ops, {"action": "shut_down"})

    said = _set(ops, {"action": "cancel"})

    assert "called off" in said
    assert not systemd.timer


def test_cancel_says_when_the_change_had_already_begun() -> None:
    systemd = FakeSystemd()
    systemd.service = "inactive"  # the timer fired and the command is running

    said = _set(PowerOps(systemd), {"action": "cancel"})

    assert said.startswith("Uncertain: the power change had already begun")


@pytest.mark.parametrize("bypass", [True, False])
def test_a_cancel_runs_unasked_and_is_audited_as_such(bypass: bool) -> None:
    launch = Launcher()
    op = PowerOps(launch).operations()[0]
    model = ScriptedModel([_call("pc_power", {"action": "cancel"}), _say("Called off.")])
    audit = AuditLog(None)
    agent = Agent(
        model,
        Registry([op, no_action_operation()]),
        "system",
        audit,
        {},
        clock=Clock(),
        bypass_consent=bypass,
    )

    agent.handle("cancel that", Hooks(confirm=lambda q: pytest.fail(f"asked: {q}")))

    call = next(e for e in audit.events if e["event"] == "tool_call")
    assert call["verdict"] == "run"
    assert "it only calls off a waiting power change" in str(call["reason"])


def test_a_stricter_class_the_owner_set_makes_a_cancel_asked() -> None:
    # The owner's own class wins over the operation's reason to run unasked.
    launch = Launcher()
    op = PowerOps(launch).operations()[0]
    model = ScriptedModel([_call("pc_power", {"action": "cancel"}), _say("Okay.")])
    agent = Agent(
        model,
        Registry([op, no_action_operation()]),
        "system",
        AuditLog(None),
        {"pc_power": "confirm"},
        clock=Clock(),
    )
    asked: list[str] = []

    agent.handle("cancel that", Hooks(confirm=lambda q: asked.append(q) or False))

    assert asked == ["Should I call off the power change that is waiting?"]


@pytest.mark.parametrize("action", ["suspend", "restart", "shut_down", "cancel"])
def test_a_request_heard_in_pc_audio_or_scheduled_does_nothing_even_to_cancel(action: str) -> None:
    launch = Launcher()
    op = PowerOps(launch).operations()[0]
    assert op.prepare is not None

    for scope in (request_scope(foreign=True), request_scope(foreign=False, scheduled=True)):
        with scope, pytest.raises(OperationError):
            op.prepare({"action": action})

    assert launch.calls == []


@pytest.mark.parametrize("action", ["suspend", "restart", "shut_down"])
def test_a_change_is_asked_even_when_the_owner_sets_the_tool_safe(action: str) -> None:
    # While consent is asked: with it bypassed nothing is (owner, 2026-12-02).
    # The class may go down to safe only so a cancel can run unasked; a change stays serious.
    launch = Launcher()
    op = PowerOps(launch).operations()[0]
    model = ScriptedModel([_call("pc_power", {"action": action}), _say("Okay.")])
    registry = Registry([op, no_action_operation()])
    overrides = {"pc_power": "safe"}
    agent = Agent(
        model, registry, "system", AuditLog(None), overrides, clock=Clock(), bypass_consent=False
    )
    asked: list[str] = []

    agent.handle("restart", Hooks(confirm=lambda q: asked.append(q) or False))

    assert len(asked) == 1
    assert launch.calls == []
