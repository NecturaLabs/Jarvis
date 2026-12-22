"""A reply nothing in the request stands behind is sent back once, before the owner hears it."""

from typing import TYPE_CHECKING, Any

import pytest
from scripted_model import call as _call
from scripted_model import say as _say
from test_agent import Clock, Counter, ScriptedModel

from jarvis.agent import Agent, Hooks
from jarvis.agent.claims import asks_what_was_meant, guessed_reading, tells_program_state
from jarvis.agent.constants import (
    ASKED_FIRST_REMINDER,
    NO_ACTION,
    OPEN_APP,
    UNLOOKED_REMINDER,
)
from jarvis.audit import AuditLog
from jarvis.operations import OperationRefusedError, Registry
from jarvis.policy import Origin
from jarvis_host.app import no_action_operation
from jarvis_host.session import Session

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.operations import Operation

STATE = "It's already running in the background."
RUNNING = f"{STATE} You can see it there."  # two sentences: the first is streamed on its own
MEANT = "Did you mean the music player?"


def _agent(
    model: ScriptedModel, ops: list[Operation], session: Session | None = None
) -> tuple[Agent, AuditLog]:
    audit = AuditLog(None)
    registry = Registry([*ops, no_action_operation()])
    return Agent(model, registry, "system", audit, {}, clock=Clock(), shared=session), audit


def _voice(tmp_path: Path) -> Session:
    return Session(tmp_path / "conversation.json", "voice")


def _unlooked(audit: AuditLog) -> list[object]:
    return [e["text"] for e in audit.events if e["event"] == "reply_unlooked"]


def test_a_program_said_to_run_without_a_look_is_sent_back_and_never_spoken() -> None:
    # 2026-12-09: asked to open a program, Jarvis said it already ran, from an earlier turn. It
    # did not.
    counter = Counter()
    model = ScriptedModel([_say(RUNNING), _call(OPEN_APP, {"q": "player"}), _say("It's open now.")])
    agent, audit = _agent(model, [counter.op(OPEN_APP)])
    heard: list[str] = []

    reply = agent.handle("open the player", Hooks(speak=heard.append))

    assert reply == "It's open now."
    assert counter.runs == [{"op": OPEN_APP, "q": "player"}]
    assert model.seen[1][-1] == {"role": "user", "content": UNLOOKED_REMINDER}
    assert _unlooked(audit) == [RUNNING]
    assert STATE not in heard


def test_a_reply_said_again_after_the_reminder_stands() -> None:
    model = ScriptedModel([_say(RUNNING), _say(RUNNING)])
    agent, audit = _agent(model, [Counter().op(OPEN_APP)])

    assert agent.handle("is the player open", Hooks()) == RUNNING
    assert len(_unlooked(audit)) == 1


def test_a_program_state_after_a_look_is_the_answer() -> None:
    model = ScriptedModel([_call("look"), _say(RUNNING)])
    ops = [Counter().op(OPEN_APP), Counter().op("look", side_effect=False)]
    agent, audit = _agent(model, ops)

    assert agent.handle("is the player open", Hooks()) == RUNNING
    assert _unlooked(audit) == []


def test_a_spoken_request_is_tried_before_the_owner_is_asked_what_they_meant(
    tmp_path: Path,
) -> None:
    counter = Counter()
    model = ScriptedModel([_say(MEANT), _call(OPEN_APP, {"q": "player"}), _say("It's open now.")])
    agent, audit = _agent(model, [counter.op(OPEN_APP)], _voice(tmp_path))

    assert agent.handle("open the prayer", Hooks()) == "It's open now."
    assert model.seen[1][-1] == {"role": "user", "content": ASKED_FIRST_REMINDER}
    assert _unlooked(audit) == [MEANT]


def test_a_look_alone_is_not_trying_what_was_likely_meant(tmp_path: Path) -> None:
    counter = Counter()
    model = ScriptedModel([_call("look"), _say(MEANT), _call(OPEN_APP), _say("It's open now.")])
    ops = [counter.op(OPEN_APP), counter.op("look", side_effect=False)]
    agent, audit = _agent(model, ops, _voice(tmp_path))

    assert agent.handle("open the prayer", Hooks()) == "It's open now."
    assert _unlooked(audit) == [MEANT]


def test_a_question_after_an_action_was_tried_stands(tmp_path: Path) -> None:
    refused = OperationRefusedError("no program has that name")
    model = ScriptedModel([_call(OPEN_APP), _say(MEANT)])
    agent, audit = _agent(model, [Counter().op(OPEN_APP, error=refused)], _voice(tmp_path))

    assert agent.handle("open the prayer", Hooks()) == MEANT
    assert _unlooked(audit) == []


@pytest.mark.parametrize("told", [RUNNING, MEANT])
@pytest.mark.parametrize("why", ["heard", "no programs"])
def test_a_reply_stands_for_pc_audio_and_where_no_program_can_be_opened(
    told: str, why: str, tmp_path: Path
) -> None:
    model = ScriptedModel([_say(told)])
    ops = [] if why == "no programs" else [Counter().op(OPEN_APP)]
    agent, audit = _agent(model, ops, _voice(tmp_path))
    origin: dict[str, Any] = {"origin": Origin.PC_AUDIO} if why == "heard" else {}

    assert agent.handle("the player", Hooks(), **origin) == told
    assert _unlooked(audit) == []


def test_typed_words_are_not_misheard_so_the_question_stands() -> None:
    model = ScriptedModel([_say(MEANT)])
    agent, audit = _agent(model, [Counter().op(OPEN_APP)])

    assert agent.handle("open the prayer", Hooks()) == MEANT
    assert _unlooked(audit) == []


def test_a_scheduled_request_is_not_misheard_so_the_question_stands(tmp_path: Path) -> None:
    model = ScriptedModel([_say(MEANT)])
    agent, audit = _agent(model, [Counter().op(OPEN_APP)], _voice(tmp_path))

    assert agent.handle("open the prayer", Hooks(), scheduled=True) == MEANT
    assert _unlooked(audit) == []


GUESS = "It's 4:20 PM there right now."
LOOKED_UP = "It's 9:05 PM there."


def test_a_made_up_time_is_dropped_and_looked_up_instead() -> None:
    # 2026-12-22: told that it had made a figure up, the model insisted that it had looked.
    counter = Counter()
    model = ScriptedModel([_say(GUESS), _call("time_now", {"q": "there"}), _say(LOOKED_UP)])
    agent, audit = _agent(model, [counter.op("time_now", side_effect=False)])
    heard: list[str] = []

    assert agent.handle("what time is it there", Hooks(speak=heard.append)) == LOOKED_UP

    assert model.required[1] is True  # the same step again, and it must call a tool
    assert model.seen[1] == model.seen[0]
    assert _unlooked(audit) == [GUESS]
    assert GUESS not in heard


def test_a_made_up_time_in_a_reply_call_is_looked_up_with_the_tool_that_tells_it() -> None:
    model = ScriptedModel(
        [_call(NO_ACTION, {"reply": GUESS}), _call("time_now", {"q": "there"}), _say(LOOKED_UP)]
    )
    agent, _ = _agent(model, [Counter().op("time_now", side_effect=False)])

    assert agent.handle("what time is it there", Hooks()) == LOOKED_UP

    # A reply call answers "a tool is required" too, so the look-up is named.
    assert model.required[1] == "time_now"
    assert model.seen[1] == model.seen[0]


@pytest.mark.parametrize(
    ("words", "reply"),
    [
        ("remind me what I said: lunch is at 1:30 PM", "Lunch is at 1:30 PM."),
        ("tell me a story", "At 4:20 PM the bell rang. " + "Nobody came to the door. " * 40),
    ],
)
def test_a_time_the_user_wrote_or_a_long_text_stands(words: str, reply: str) -> None:
    model = ScriptedModel([_say(reply)])
    agent, audit = _agent(model, [Counter().op("time_now", side_effect=False)])

    assert agent.handle(words, Hooks()) == reply.strip()
    assert _unlooked(audit) == []


def test_a_time_after_a_look_up_that_failed_stands_but_an_earlier_requests_does_not_count() -> None:
    failed = OperationRefusedError("the clock is not there")
    counter = Counter()
    model = ScriptedModel(
        [_call("time_now"), _say(GUESS), _say(GUESS), _call("time_now"), _say(LOOKED_UP)]
    )
    ops = [counter.op("time_now", side_effect=False, error=failed)]
    agent, audit = _agent(model, ops)

    assert agent.handle("what time is it there", Hooks()) == GUESS
    assert _unlooked(audit) == []
    assert agent.handle("and now", Hooks()) == LOOKED_UP
    assert _unlooked(audit) == [GUESS]


def test_a_time_stands_where_nothing_could_look_it_up() -> None:
    model = ScriptedModel([_say(GUESS)])
    agent, audit = _agent(model, [Counter().op(OPEN_APP)])

    assert agent.handle("what time is it there", Hooks()) == GUESS
    assert _unlooked(audit) == []


@pytest.mark.parametrize(
    ("reply", "tool"),
    [
        ("It's 16:20 there.", "time_now"),
        ("It's 4.20 p.m. there.", "time_now"),
        ("Cloudy, 7\u00b0C.", "weather"),
        ("-3.5 \u00b0 and snow.", "weather"),
        ("The ratio is 16:9 and the score was 3-2.", ""),
        ("Version 4.20 is out.", ""),
    ],
)
def test_which_readings_a_reply_gives(reply: str, tool: str) -> None:
    assert guessed_reading(reply, "") == tool


def test_a_refused_action_may_be_made_again_once_another_one_ran() -> None:
    # 2026-12-09: a program refused beside a fullscreen window could not be opened once that
    # window had changed: the second call was taken for a repeat.
    counter = Counter()
    refusals = [OperationRefusedError("a fullscreen window is in the way")]

    def once() -> None:
        if refusals:
            raise refusals.pop()

    model = ScriptedModel(
        [_call(OPEN_APP), _call("change_window"), _call(OPEN_APP), _say("It's open now.")]
    )
    agent, audit = _agent(model, [counter.op(OPEN_APP, then=once), counter.op("change_window")])

    agent.handle("open the player", Hooks())

    assert [run["op"] for run in counter.runs] == [OPEN_APP, "change_window", OPEN_APP]
    assert "tool_repeated" not in [e["event"] for e in audit.events]


def test_an_action_that_ran_is_still_not_repeated_at_once() -> None:
    counter = Counter()
    model = ScriptedModel(
        [_call(OPEN_APP), _call("change_window"), _call("change_window"), _say("It's open now.")]
    )
    agent, _ = _agent(model, [counter.op(OPEN_APP), counter.op("change_window")])

    agent.handle("open the player", Hooks())

    assert [run["op"] for run in counter.runs] == [OPEN_APP, "change_window"]


@pytest.mark.parametrize(
    "reply",
    [
        RUNNING,
        "The player is open in the background.",
        "The player\u2019s already open.",
        "Both are still running on workspace 2.",
    ],
)
def test_a_program_said_to_be_open_or_running_is_told(reply: str) -> None:
    assert tells_program_state(reply)


@pytest.mark.parametrize(
    "reply",
    [
        "The shop is open until nine.",
        "It is already open to visitors.",
        "Elections are already running for a week.",
        "I can open it on workspace 1.",
    ],
)
def test_other_things_that_are_open_are_not_a_program(reply: str) -> None:
    assert not tells_program_state(reply)


def test_a_question_what_was_meant_is_told_from_other_questions() -> None:
    assert asks_what_was_meant("Sorry, do you mean the player?")
    assert not asks_what_was_meant("Which workspace?")
