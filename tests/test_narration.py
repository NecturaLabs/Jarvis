"""The model narrates its own work (#120): a line beside a look-up, said while it runs.

And research as deep as the request needs: a thorough look-up raises the request's ceilings on
look-ups, steps, calls and time, all of them still enforced in code.
"""

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
from prompt_size import registry_for
from router_bench import isolated
from test_agent import Clock, ScriptedModel

from jarvis.agent import Agent, Hooks, Limits, Steer
from jarvis.audit import AuditLog
from jarvis.config import AgentConfig, Config
from jarvis.operations import (
    DEPTH,
    MAX_PROGRESS,
    PROGRESS,
    ArgumentError,
    Operation,
    Registry,
    Result,
    validate_args,
)
from jarvis.policy import Origin
from jarvis_host.app import no_action_operation

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host import app


@dataclass
class Log:
    """What happened, in order: lines said, look-ups run, reply words spoken."""

    events: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    said: bool = True  # what the front end answers when a line is handed to it

    def narrate(self, line: str) -> bool:
        self.events.append(("said", line))
        return self.said

    def speak(self, words: str) -> None:
        self.events.append(("spoke", words))

    def slow(self, op: str) -> None:
        self.events.append(("slow", op))

    def hooks(self) -> Hooks:
        return Hooks(narrate=self.narrate, speak=self.speak, started_slow=self.slow)


def _lookup(
    log: Log,
    name: str = "search",
    *,
    narrated: bool = True,
    deepens: bool = False,
    then: Callable[[], object] = lambda: None,
    runs: list[dict[str, Any]] | None = None,
) -> Operation:
    """A slow look-up off the PC that notes in `log` when it runs."""

    def run(args: dict[str, Any]) -> Result:
        log.events.append(("ran", str(args.get("q", ""))))
        if runs is not None:
            runs.append(dict(args))
        then()
        return Result(f"Found something about {args.get('q', '')}.", Origin.WEB)

    return Operation(
        name,
        name,
        {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        run,
        side_effect=False,
        concurrent=True,
        slow=True,
        narrated=narrated,
        deepens=deepens,
    )


def _calls(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": f"c{number}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
            for number, (name, args) in enumerate(calls)
        ],
    }


def _look(q: str, line: str = "", **more: object) -> dict[str, Any]:
    return _calls(("search", {"q": q, **({PROGRESS: line} if line else {}), **more}))


def _say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _agent(
    model: ScriptedModel,
    ops: list[Operation],
    *,
    limits: Limits | None = None,
    clock: Clock | None = None,
) -> tuple[Agent, AuditLog]:
    audit = AuditLog(None)
    registry = Registry([*ops, no_action_operation()])
    return Agent(model, registry, "system", audit, {}, clock=clock or Clock(), limits=limits), audit


def _events(audit: AuditLog, name: str) -> list[dict[str, Any]]:
    return [e for e in audit.events if e["event"] == name]


def test_a_steer_that_supersedes_a_lookup_also_supersedes_its_narration() -> None:
    log = Log()
    pending: list[Steer] = []

    def take_steering() -> list[Steer]:
        taken = pending[:]
        pending.clear()
        return taken

    def steer_after_model_call() -> None:
        if len(model.seen) == 1:
            pending.append(Steer("make it about flasks instead", Origin.OWNER_SPEECH))

    model = ScriptedModel(
        [
            _look("kettles", "Checking reviews of kettles."),
            _look("flasks", "Checking reviews of flasks."),
            _say("Here is what I found."),
        ],
        during=steer_after_model_call,
    )
    agent, _ = _agent(model, [_lookup(log)])
    hooks = Hooks(narrate=log.narrate, steer=take_steering, steering=lambda: bool(pending))

    assert agent.handle("research kettles", hooks) == "Here is what I found."
    assert log.events == [("said", "Checking reviews of flasks."), ("ran", "flasks")]


# What the model is offered, and what never reaches the operation.


def test_a_narrated_look_up_offers_a_short_line_and_a_thorough_one_a_depth() -> None:
    op = _lookup(Log(), deepens=True)

    props = op.tool_schema()["function"]["parameters"]["properties"]

    assert props[PROGRESS]["type"] == "string"
    assert props[PROGRESS]["maxLength"] == MAX_PROGRESS
    assert props[DEPTH]["enum"] == ["quick", "thorough"]
    assert list(props)[-1] == PROGRESS  # written after the look-up's own arguments
    assert "progress" not in op.parameters["properties"]  # the operation's own schema is its own


def test_an_operation_never_gets_the_line_or_the_depth() -> None:
    op = _lookup(Log(), deepens=True)

    args = validate_args(op, {"q": "kettles", PROGRESS: "Looking.", DEPTH: "thorough"})

    assert args == {"q": "kettles"}


def test_an_operation_that_does_not_narrate_refuses_the_line() -> None:
    with pytest.raises(ArgumentError):
        validate_args(_lookup(Log(), narrated=False), {"q": "kettles", PROGRESS: "Looking."})


# The line is said while the calls run, in order, and never over the answer.


def test_each_line_is_said_before_its_calls_run_and_before_the_answer() -> None:
    log = Log()
    model = ScriptedModel(
        [
            _look("kettle descaling", "Let me see what the web says about descaling."),
            _look("vinegar ratio", "Vinegar comes up a lot, so I'm checking how much to use."),
            _say("Use one part vinegar to one part water."),
        ]
    )
    agent, _ = _agent(model, [_lookup(log)])

    reply = agent.handle("how do I descale a kettle", log.hooks())

    assert reply == "Use one part vinegar to one part water."
    assert log.events == [
        ("said", "Let me see what the web says about descaling."),
        ("ran", "kettle descaling"),
        ("said", "Vinegar comes up a lot, so I'm checking how much to use."),
        ("ran", "vinegar ratio"),
        ("spoke", "Use one part vinegar to one part water."),
    ]


def test_the_line_never_reaches_the_audit_args_the_repeat_check_or_the_look_ups() -> None:
    log = Log()
    runs: list[dict[str, Any]] = []
    model = ScriptedModel(
        [
            _look("kettles", "Looking that up."),
            _look("kettles", "Trying that once more."),
            _say("Done."),
        ]
    )
    agent, audit = _agent(model, [_lookup(log, runs=runs)])

    agent.handle("kettles", log.hooks())

    assert runs == [{"q": "kettles"}]  # the second, with another line, is the same call
    assert [e["args"] for e in _events(audit, "tool_call")] == [{"q": "kettles"}]
    assert [e["args"] for e in _events(audit, "tool_repeated")] == [{"q": "kettles"}]
    (turn,) = agent.memory.turns
    assert "Looking" not in turn.looked


def test_copies_of_a_call_that_differ_only_in_their_line_run_once() -> None:
    log = Log()
    runs: list[dict[str, Any]] = []
    model = ScriptedModel(
        [
            _calls(
                ("search", {"q": "kettles", PROGRESS: "Looking."}),
                ("search", {"q": "kettles", PROGRESS: "Looking again."}),
            ),
            _say("Done."),
        ]
    )
    agent, audit = _agent(model, [_lookup(log, runs=runs)])

    agent.handle("kettles", log.hooks())

    assert runs == [{"q": "kettles"}]
    assert not _events(audit, "tool_repeated")  # dropped as a copy, not refused as a repeat
    assert [line for kind, line in log.events if kind == "said"] == ["Looking."]


def test_only_the_first_line_of_a_message_is_said() -> None:
    log = Log()
    model = ScriptedModel(
        [
            _calls(
                ("search", {"q": "a"}),
                ("search", {"q": "b", PROGRESS: "Reading two of these."}),
                ("search", {"q": "c", PROGRESS: "And a third."}),
            ),
            _say("Done."),
        ]
    )
    agent, _ = _agent(model, [_lookup(log)])

    agent.handle("compare them", log.hooks())

    assert [line for kind, line in log.events if kind == "said"] == ["Reading two of these."]


def test_a_step_with_a_line_is_not_also_told_by_the_fixed_slow_line() -> None:
    log = Log()
    model = ScriptedModel([_look("kettles", "Checking the web."), _say("Done.")])
    agent, _ = _agent(model, [_lookup(log)])

    agent.handle("kettles", log.hooks())

    assert ("slow", "search") not in log.events


def test_a_line_the_front_end_did_not_say_leaves_the_fixed_line_to_stand_in() -> None:
    log = Log(said=False)
    model = ScriptedModel([_look("kettles", "Checking the web."), _say("Done.")])
    agent, audit = _agent(model, [_lookup(log)])

    agent.handle("kettles", log.hooks())

    assert ("slow", "search") in log.events
    assert [e["said"] for e in _events(audit, "narrated")] == [False]


def test_a_step_without_words_gets_the_fixed_line_once() -> None:
    log = Log()
    model = ScriptedModel(
        [
            _calls(("search", {"q": "a"}), ("think", {}), ("search", {"q": "b"})),
            _say("Done."),
        ]
    )
    think = Operation(
        "think",
        "think",
        {"type": "object", "properties": {}},
        lambda _a: Result("ok"),
        side_effect=False,
        slow=True,
    )
    agent, _ = _agent(model, [_lookup(log), think])

    agent.handle("look twice", log.hooks())

    assert [event for event in log.events if event[0] in {"slow", "said"}] == [("slow", "search")]


@pytest.mark.parametrize(
    ("line", "said"),
    [
        ("Checking the reviews now.", "Checking the reviews now."),
        # Over the cap: the whole sentences that fit are said, and none at all when none do.
        ("Checking the reviews. " + "x" * MAX_PROGRESS, "Checking the reviews."),
        ("y" * (MAX_PROGRESS + 1), None),
        # An address, a tag or a call written as text is never read out.
        ("Reading https://example.org/a now.", None),
        ("Reading <data> now.", None),
        # A deed no action did is never claimed.
        ("I paused the music, now searching.", None),
        ("   ", None),
    ],
)
def test_a_line_is_said_only_when_it_is_short_plain_words(line: str, said: str | None) -> None:
    log = Log()
    model = ScriptedModel([_look("kettles", line), _say("Done.")])
    agent, audit = _agent(model, [_lookup(log)])

    agent.handle("kettles", log.hooks())

    assert [text for kind, text in log.events if kind == "said"] == ([said] if said else [])
    if said is None and line.strip():
        (dropped,) = _events(audit, "narration_dropped")
        assert dropped["op"] == "search"


def test_a_line_written_after_outside_text_is_marked_with_its_origin() -> None:
    log = Log()
    model = ScriptedModel(
        [
            _look("standing desks", "Let me look."),
            _look("standing desk back pain", "People seem to like them, checking the back pain."),
            _say("Most say they help."),
        ]
    )
    agent, audit = _agent(model, [_lookup(log)])

    agent.handle("are standing desks worth it", log.hooks())

    marks = [(e["text"], e.get("outside")) for e in _events(audit, "narrated")]
    assert marks == [
        ("Let me look.", None),
        ("People seem to like them, checking the back pain.", Origin.WEB.value),
    ]


def test_a_front_end_that_fails_to_say_a_line_does_not_stop_the_request() -> None:
    log = Log()

    def broken(_line: str) -> bool:
        raise RuntimeError("the speaker is gone")

    model = ScriptedModel([_look("kettles", "Checking."), _say("Descale them with vinegar.")])
    agent, _ = _agent(model, [_lookup(log)])

    assert agent.handle("kettles", Hooks(narrate=broken)) == "Descale them with vinegar."
    assert ("ran", "kettles") in log.events


@pytest.mark.parametrize(
    "how",
    [{"scheduled": True}, {"origin": Origin.PC_AUDIO}],
    ids=["scheduled", "pc-audio"],
)
def test_no_line_is_said_for_a_request_the_owner_did_not_just_make(how: dict[str, Any]) -> None:
    log = Log()
    model = ScriptedModel([_look("kettles", "Checking the web."), _say("Done.")])
    agent, _ = _agent(model, [_lookup(log)])

    agent.handle("kettles", log.hooks(), **how)

    assert [kind for kind, _ in log.events if kind == "said"] == []
    assert ("ran", "kettles") in log.events


# Research as deep as the request needs, within ceilings kept in code.


def _searches(count: int, *, depth: str = "") -> list[dict[str, Any]]:
    first = {DEPTH: depth} if depth else {}
    return [_look(f"q{n}", **(first if n == 0 else {})) for n in range(count)]


@pytest.mark.parametrize(("depth", "ran"), [("", 2), ("quick", 2), ("thorough", 4)])
def test_a_thorough_look_up_may_read_more_than_a_quick_one(depth: str, ran: int) -> None:
    log = Log()
    model = ScriptedModel([*_searches(6, depth=depth), _say("Done.")])
    limits = Limits(max_steps=10, max_lookups=2, thorough_lookups=4)
    agent, audit = _agent(model, [_lookup(log, deepens=True)], limits=limits)

    agent.handle("research it", log.hooks())

    assert [kind for kind, _ in log.events].count("ran") == ran
    assert [e["lookups"] for e in _events(audit, "lookups_capped")] == [ran]
    assert bool(_events(audit, "research_deepened")) is (depth == "thorough")


@pytest.mark.parametrize(("depth", "ran"), [("quick", 2), ("thorough", 4)])
def test_parallel_look_ups_stop_at_the_research_ceiling(depth: str, ran: int) -> None:
    log = Log()
    answer = "The reviews cover several models."
    model = ScriptedModel(
        [
            _look("first", depth=depth),
            _calls(*[("search", {"q": f"q{n}"}) for n in range(5)]),
            _say(answer),
        ]
    )
    limits = Limits(max_lookups=2, thorough_lookups=4)
    agent, audit = _agent(model, [_lookup(log, deepens=True)], limits=limits)

    assert agent.handle("research it", log.hooks()) == answer
    assert sorted(text for kind, text in log.events if kind == "ran") == [
        "first",
        *(f"q{n}" for n in range(ran - 1)),
    ]
    assert [event["lookups"] for event in _events(audit, "lookups_capped")] == [ran]


def test_a_thorough_request_gets_as_many_more_steps_and_calls_as_look_ups() -> None:
    log = Log()
    model = ScriptedModel([*_searches(8, depth="thorough"), _say("Done.")])
    limits = Limits(max_steps=3, max_tool_calls=3, max_lookups=2, thorough_lookups=6)
    agent, _ = _agent(model, [_lookup(log, deepens=True)], limits=limits)

    agent.handle("research it", log.hooks())

    # Three steps and three calls, and four more of each for the four more look-ups: the six
    # look-ups run, then the last step answers.
    assert [kind for kind, _ in log.events].count("ran") == 6


def test_a_thorough_request_may_take_longer_than_a_quick_one() -> None:
    log = Log()
    clock = Clock()

    def slow_search() -> None:
        clock.now += 20  # each look-up takes 20 s

    for depth, ran in (("quick", 2), ("thorough", 4)):
        log.events.clear()
        model = ScriptedModel([*_searches(4, depth=depth), _say("Done.")])
        limits = Limits(max_steps=10, max_seconds=30, thorough_seconds=90)
        op = _lookup(log, deepens=True, then=slow_search)
        agent, _ = _agent(model, [op], limits=limits, clock=clock)

        agent.handle("research it", log.hooks())

        assert [kind for kind, _ in log.events].count("ran") == ran, depth


def test_a_look_up_that_does_not_deepen_refuses_a_depth() -> None:
    log = Log()
    model = ScriptedModel([_look("kettles", depth="thorough"), _say("Done.")])
    agent, audit = _agent(model, [_lookup(log, deepens=False)])

    agent.handle("kettles", log.hooks())

    assert ("ran", "kettles") not in log.events
    assert _events(audit, "tool_rejected")


def test_a_request_heard_in_pc_audio_is_never_made_thorough() -> None:
    log = Log()
    model = ScriptedModel([*_searches(4, depth="thorough"), _say("Done.")])
    limits = Limits(max_steps=10, max_lookups=2, thorough_lookups=4)
    agent, audit = _agent(model, [_lookup(log, deepens=True)], limits=limits)

    agent.handle("research it", log.hooks(), Origin.PC_AUDIO)

    assert [kind for kind, _ in log.events].count("ran") == 2
    assert not _events(audit, "research_deepened")


def test_the_ceilings_come_from_the_config_and_never_fall_below_the_quick_ones() -> None:
    section = AgentConfig(max_lookups=5, thorough_lookups=12, max_seconds=90, thorough_seconds=60)

    limits = Limits.of(section, 24576)

    assert limits.thorough_lookups == 12
    assert limits.thorough_seconds == 90  # never less time than a quick request has
    assert AgentConfig().thorough_lookups > AgentConfig().max_lookups
    assert AgentConfig().thorough_seconds > AgentConfig().max_seconds


@pytest.mark.parametrize("channel", ["voice", "chat"])
def test_only_the_voice_narrates_its_research_and_both_channels_may_make_it_thorough(
    channel: app.Channel, tmp_path: Path
) -> None:
    cfg = Config()
    with isolated(tmp_path):
        registry = registry_for(cfg, channel, tmp_path, everything=False)
    spoken = channel == "voice"

    for name in ("web_search", "web_read", "reddit_search", "reddit_read"):
        op = registry.get(name)
        assert op is not None
        assert op.narrated is spoken, name
        # the written channels may look deeper too: a thorough request runs for hours (2026-12-09)
        assert op.deepens is (name in {"web_search", "reddit_search"}), name
    assert not any(
        op.narrated or op.deepens
        for name in registry.names()
        if (op := registry.get(name)) is not None and not op.slow
    )
