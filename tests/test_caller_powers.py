"""What people heard in PC audio may make Jarvis do under the owner's grant (#81)."""

import json
from typing import Any

from test_agent import Clock, Counter, ScriptedModel

from jarvis.agent import HEARD_NEVER_CHANGES, Agent, Hooks
from jarvis.app import no_action_operation
from jarvis.audit import AuditLog
from jarvis.operations import Origin, Registry
from jarvis.toolgroups import CORE, GROUPS


def _call(name: str, args: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    function = {"name": name, "arguments": json.dumps(args)}
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": call_id, "function": function}],
    }


def _say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _granted(model: ScriptedModel, counter: Counter, names: list[str]) -> tuple[Agent, AuditLog]:
    """An agent whose owner granted PC audio their tool access, with consent bypassed."""
    audit = AuditLog(None)
    agent = Agent(
        model,
        Registry([*(counter.op(name) for name in names), no_action_operation()]),
        "system",
        audit,
        {},
        clock=Clock(),
        audio_authorized=lambda _at: True,
        bypass_consent=True,
    )
    return agent, audit


def _heard(agent: Agent, asked: list[str]) -> str:
    hooks = Hooks(confirm=lambda question: asked.append(question) or False)
    return agent.handle("do it", hooks, origin=Origin.PC_AUDIO)


def test_a_granted_call_takes_a_screenshot_as_the_owner_would() -> None:
    counter, asked = Counter(), list[str]()
    model = ScriptedModel([_call("pc_screenshot", {"q": "x"}), _say("Took it.")])
    agent, _ = _granted(model, counter, ["pc_screenshot"])

    _heard(agent, asked)

    assert counter.runs == [{"op": "pc_screenshot", "q": "x"}]
    assert asked == []


def test_a_call_never_changes_the_volume_even_under_the_grant() -> None:
    for name in sorted(HEARD_NEVER_CHANGES):
        counter, asked = Counter(), list[str]()
        model = ScriptedModel([_call(name, {"q": "100"}), _say("I can't change that.")])
        agent, audit = _granted(model, counter, [name])

        _heard(agent, asked)

        assert counter.runs == [], name
        assert any(e.get("reason") == "volume, heard in PC audio" for e in audit.events), name


def test_a_call_may_still_ask_what_the_volume_is() -> None:
    counter, asked = Counter(), list[str]()
    model = ScriptedModel([_call("pc_volume", {}), _say("It is at 40.")])
    agent, _ = _granted(model, counter, ["pc_volume"])

    _heard(agent, asked)

    assert counter.runs == [{"op": "pc_volume"}]


def test_the_owner_changes_the_volume_as_before() -> None:
    counter = Counter()
    model = ScriptedModel([_call("pc_volume", {"q": "100"}), _say("Done.")])
    agent, _ = _granted(model, counter, ["pc_volume"])

    agent.handle("louder", Hooks(confirm=lambda _q: False))

    assert len(counter.runs) == 1


def test_every_name_a_call_may_never_change_is_a_shipped_operation() -> None:
    shipped = {name for group in (CORE, *GROUPS) for name in group.tools}

    assert shipped >= HEARD_NEVER_CHANGES
