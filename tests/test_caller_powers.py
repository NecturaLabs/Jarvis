"""What people heard in PC audio may make Jarvis do (#81)."""

import json
from typing import Any

from agent_words import HEARD_NEVER_CHANGES
from rust_agent import Agent
from test_agent import Clock, Counter, ScriptedModel

from jarvis.audit import AuditLog
from jarvis.hooks import Hooks
from jarvis.operations import Origin, Registry
from jarvis.toolgroups import CORE, GROUPS
from jarvis_host.app import no_action_operation


def _call(name: str, args: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    function = {"name": name, "arguments": json.dumps(args)}
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": call_id, "function": function}],
    }


def _say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _asked(model: ScriptedModel, counter: Counter, names: list[str]) -> tuple[Agent, AuditLog]:
    audit = AuditLog(None)
    agent = Agent(
        model,
        Registry([*(counter.op(name) for name in names), no_action_operation()]),
        "system",
        audit,
        {},
        clock=Clock(),
    )
    return agent, audit


def _heard(agent: Agent) -> str:
    hooks = Hooks()
    return agent.handle("do it", hooks, origin=Origin.PC_AUDIO)


def test_a_call_takes_no_screenshot() -> None:
    counter = Counter()
    model = ScriptedModel([_call("pc_screenshot", {"q": "x"}), _say("I can't.")])
    agent, _ = _asked(model, counter, ["pc_screenshot"])

    _heard(agent)

    assert counter.runs == []


def test_a_call_never_changes_the_volume() -> None:
    for name in sorted(HEARD_NEVER_CHANGES):
        counter = Counter()
        model = ScriptedModel([_call(name, {"q": "100"}), _say("I can't change that.")])
        agent, audit = _asked(model, counter, [name])

        _heard(agent)

        assert counter.runs == [], name
        assert any(e.get("reason") == "volume, heard in PC audio" for e in audit.events), name


def test_a_call_may_still_ask_what_the_volume_is() -> None:
    counter = Counter()
    model = ScriptedModel([_call("pc_volume", {}), _say("It is at 40.")])
    agent, _ = _asked(model, counter, ["pc_volume"])

    _heard(agent)

    assert counter.runs == [{"op": "pc_volume"}]


def test_the_owner_changes_the_volume_as_before() -> None:
    counter = Counter()
    model = ScriptedModel([_call("pc_volume", {"q": "100"}), _say("Done.")])
    agent, _ = _asked(model, counter, ["pc_volume"])

    agent.handle("louder", Hooks())

    assert len(counter.runs) == 1


def test_every_name_a_call_may_never_change_is_a_shipped_operation() -> None:
    shipped = {name for group in (CORE, *GROUPS) for name in group.tools}

    assert shipped >= HEARD_NEVER_CHANGES
