"""What people heard in PC audio may make Jarvis do under the owner's grant (#81)."""

import json
from typing import Any

from test_agent import Clock, Counter, ScriptedModel

from jarvis.agent import HEARD_FREELY, Agent, Hooks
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


def _granted(model: ScriptedModel, counter: Counter, names: list[str], **kinds: bool) -> Agent:
    """An agent whose owner granted PC audio their tool access, with consent bypassed."""
    ops = [counter.op(name, side_effect=kinds.get(name, True)) for name in names]
    return Agent(
        model,
        Registry([*ops, no_action_operation()]),
        "system",
        AuditLog(None),
        {},
        clock=Clock(),
        audio_authorized=lambda _at: True,
        bypass_consent=True,
    )


def _heard(agent: Agent, asked: list[str], *, yes: bool) -> str:
    hooks = Hooks(confirm=lambda question: asked.append(question) or yes)
    return agent.handle("do it", hooks, origin=Origin.PC_AUDIO)


def test_a_screenshot_asked_for_in_pc_audio_needs_the_owners_yes_under_the_grant() -> None:
    counter, asked = Counter(), list[str]()
    model = ScriptedModel([_call("pc_screenshot", {"q": "x"}), _say("I didn't take it.")])
    agent = _granted(model, counter, ["pc_screenshot"])

    _heard(agent, asked, yes=False)

    assert counter.runs == []
    assert len(asked) == 1


def test_a_file_read_asked_for_in_pc_audio_needs_the_owners_yes_under_the_grant() -> None:
    counter, asked = Counter(), list[str]()
    model = ScriptedModel([_call("read_file", {"q": "x"}), _say("Read it.")])
    agent = _granted(model, counter, ["read_file"], read_file=False)

    _heard(agent, asked, yes=True)

    assert counter.runs == [{"op": "read_file", "q": "x"}]
    assert len(asked) == 1


def test_each_such_call_is_asked_about_even_after_a_yes() -> None:
    counter, asked = Counter(), list[str]()
    model = ScriptedModel(
        [
            _call("pc_window_close", {"q": "a"}),
            _call("pc_window_close", {"q": "b"}, "c2"),
            _say("Closed both."),
        ]
    )
    agent = _granted(model, counter, ["pc_window_close"])

    _heard(agent, asked, yes=True)

    assert len(asked) == 2


def test_music_and_searches_heard_in_pc_audio_still_run_unasked_under_the_grant() -> None:
    counter, asked = Counter(), list[str]()
    model = ScriptedModel(
        [_call("spotify_pause", {"q": "x"}), _call("web_search", {"q": "y"}, "c2"), _say("Ok.")]
    )
    agent = _granted(model, counter, ["spotify_pause", "web_search"], web_search=False)

    _heard(agent, asked, yes=False)

    assert [run["op"] for run in counter.runs] == ["spotify_pause", "web_search"]
    assert asked == []


def test_the_owners_own_request_is_not_asked_about() -> None:
    counter, asked = Counter(), list[str]()
    model = ScriptedModel([_call("pc_screenshot", {"q": "x"}), _say("Took it.")])
    agent = _granted(model, counter, ["pc_screenshot"])

    agent.handle("take one", Hooks(confirm=lambda q: asked.append(q) or False))

    assert len(counter.runs) == 1
    assert asked == []


def test_every_name_callers_may_run_freely_is_a_shipped_operation() -> None:
    shipped = {name for group in (CORE, *GROUPS) for name in group.tools}

    assert shipped >= HEARD_FREELY
