"""Requests of the voice and `jarvisctl -p` worked out by the real Rust engine (ADR 0071).

The model is a list of answers. The tools, the audit log and the conversation are the agent's own.
"""

import gc
import itertools
import os
import signal
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast, override

import first_audio
import pytest
from test_agent import stream_pieces
from webchat_engine import PROGRAM, called, require_engine, said

from jarvis import paths
from jarvis.agent import Hooks, Limits, Steer
from jarvis.agent.claims import model_failure
from jarvis.agent.constants import LOST, NO_ACTION, NO_ENGINE, STOPPED_REPLY, TOO_LONG
from jarvis.agent.steps import AgentSteps
from jarvis.agent.turn import Cues, TurnState
from jarvis.audit import AuditLog
from jarvis.config import EFFORTS, AgentConfig, Config, Effort
from jarvis.longterm.store import MemoryStore
from jarvis.memory import Turn
from jarvis.model import Delta, ModelCancelledError, ModelError, StrataModel
from jarvis.operations import Notice, Operation, Registry, Result, current_request
from jarvis.pictures import Picture
from jarvis.policy import Origin
from jarvis.secretfile import ensure_api_key
from jarvis_host import app, modes
from jarvis_host.app import no_action_operation, strata_key_file
from jarvis_host.cli import doctor
from jarvis_host.engineagent import EngineAgent
from jarvis_host.personaprompt import WEB_VIA
from jarvis_host.router import use_tools_operation
from jarvis_host.session import Session

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    from jarvis_host.modes import Mode


CHAT_REPLY = 65536  # characters the model may answer with in a chat

pytestmark = pytest.mark.usefixtures("_engine")


@pytest.fixture
def _engine() -> Iterator[None]:
    require_engine()
    yield
    gc.collect()  # an agent nobody holds any more ends its engine


@dataclass
class Model:
    """Gives its answers in order, as a server streams them, and keeps what it was asked."""

    answers: list[dict[str, Any] | Callable[[Callable[[], bool]], dict[str, Any]]]
    asked: list[list[dict[str, Any]]] = field(default_factory=list[list[dict[str, Any]]])
    more: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **more: Any,  # ruff: ignore[any-type] - all that `StrataModel.chat` takes
    ) -> dict[str, Any]:
        self.asked.append(list(messages))
        self.more.append({"tools": tools, **more})
        given = self.answers.pop(0)
        said_no = more.get("cancelled") or (lambda: False)
        answer = given if isinstance(given, dict) else given(said_no)
        if (heard := more.get("on_delta")) is not None:
            for piece in stream_pieces(answer, 6):
                cast("Callable[[Delta], None]", heard)(piece)
        return answer

    @staticmethod
    def is_loaded() -> bool:
        return True


def _never(cancelled: Callable[[], bool]) -> dict[str, Any]:
    """Answer nothing until the call is given up.

    Raises:
        ModelCancelledError: it was.
    """
    until = time.monotonic() + 10
    while not cancelled():
        assert time.monotonic() < until, "nobody gave the call up"
        time.sleep(0.01)
    raise ModelCancelledError


def _slowly(seconds: float, answer: dict[str, Any]) -> Callable[[object], dict[str, Any]]:
    def after(_cancelled: object) -> dict[str, Any]:
        time.sleep(seconds)
        return answer

    return after


def _op(name: str, run: Callable[[dict[str, Any]], Result], **more: Any) -> Operation:  # ruff: ignore[any-type] - its fields
    takes = {"type": "object", "properties": {"what": {"type": "string"}}}
    given: dict[str, Any] = {"side_effect": False, "spoken_summary": lambda _args: "do it", **more}
    return Operation(name, f"It does {name}.", takes, run, **given)


def _agent(
    model: Model,
    *ops: Operation,
    limits: Limits | None = None,
    pictures: bool = False,
    granted: bool = False,
    shared: Session | None = None,
) -> tuple[EngineAgent, AuditLog]:
    audit = AuditLog(None)
    registry = Registry([*ops, no_action_operation(CHAT_REPLY)])
    agent = EngineAgent(
        cast("Any", model),
        registry,
        "system",
        audit,
        {},
        limits=limits or Limits(),
        pictures=pictures,
        audio_authorized=lambda _at: granted,
        shared=shared,
    )
    agent.use_engine(PROGRAM)
    return agent, audit


def _events(audit: AuditLog, name: str) -> list[dict[str, Any]]:
    return [event for event in audit.events if event["event"] == name]


def _words(messages: Sequence[dict[str, Any]]) -> str:
    return "\n".join(str(message.get("content")) for message in messages)


def test_a_tool_runs_here_and_the_next_request_remembers_the_answer() -> None:
    ran: list[dict[str, Any]] = []

    def look(args: dict[str, Any]) -> Result:
        ran.append(args)
        return Result("Rain at noon.", Origin.WEB)

    model = Model([called("weather", what="today"), said("Rain at noon."), said("At noon.")])
    agent, audit = _agent(model, _op("weather", look))
    heard: list[str] = []

    assert agent.handle("will it rain?", Hooks(speak=heard.append)) == "Rain at noon."

    assert ran == [{"what": "today"}]
    assert heard == ["Rain at noon."]
    [result] = [row for row in model.asked[1] if row["role"] == "tool"]
    assert result["content"].startswith('<data origin="web">Rain at noon.')
    assert [event["op"] for event in _events(audit, "tool_result")] == ["weather"]
    assert len(_events(audit, "model_call")) == 2
    assert agent.handle("when?", Hooks()) == "At noon."
    assert "will it rain?" in _words(model.asked[2])


def test_a_model_that_never_answers_ends_with_the_time_of_the_request() -> None:
    def late(_cancelled: object) -> dict[str, Any]:
        seconds = model.more[-1]["timeout_s"]
        assert seconds <= 1
        time.sleep(seconds)
        raise ModelError("no answer in time")

    model = Model([late])
    agent, audit = _agent(model, limits=Limits(max_seconds=1.0))
    began = time.monotonic()

    assert agent.handle("a hard one", Hooks()) == model_failure(ModelError())

    assert time.monotonic() - began < 4
    assert _events(audit, "model_error")[0]["error"] == "no answer in time"


def test_a_tool_that_takes_all_the_time_of_a_request_ends_it() -> None:
    def slow(_args: dict[str, Any]) -> Result:
        time.sleep(1.1)
        return Result("Dry.")

    agent, _ = _agent(
        Model([called("weather")]), _op("weather", slow), limits=Limits(max_seconds=1.0)
    )

    assert agent.handle("will it rain?", Hooks()) == TOO_LONG


def test_an_action_that_ends_late_still_gets_its_answer() -> None:
    def slow(_args: dict[str, Any]) -> Result:
        time.sleep(0.7)
        return Result("Playing.")

    model = Model([called("play", what="a song"), _slowly(0.8, said("It plays."))])
    agent, _ = _agent(model, _op("play", slow, side_effect=True), limits=Limits(max_seconds=1.0))

    assert agent.handle("play a song", Hooks()) == "It plays."


@pytest.mark.parametrize("fails", [False, True])
def test_what_a_call_waited_is_not_the_requests_time(fails: bool) -> None:
    def watch(_args: dict[str, Any]) -> Result:
        time.sleep(1.2)
        request = current_request()
        assert request is not None
        request.waited(1.2)
        return Result("A garden.", ok=not fails)

    model = Model([called("watch"), _slowly(0.4, said("I looked."))])
    agent, _ = _agent(model, _op("watch", watch), limits=Limits(max_seconds=1.0))

    assert agent.handle("what is in it?", Hooks()) == "I looked."


def test_a_call_that_fails_late_can_still_be_told() -> None:
    def look(_args: dict[str, Any]) -> Result:
        time.sleep(0.7)
        return Result("The service is off.", ok=False)

    late: list[float] = []

    def tells(_cancelled: object) -> dict[str, Any]:
        late.append(model.more[-1]["timeout_s"])
        return said("I could not look.")

    model = Model([called("look"), tells])
    agent, _ = _agent(model, _op("look", look), limits=Limits(max_seconds=1.0))

    assert agent.handle("will it rain?", Hooks()) == "I could not look."
    assert late[0] > 0.8  # a second, although it had 0.3 left


def test_words_over_an_answer_get_time_of_their_own_beside_what_was_lent() -> None:
    turn = TurnState([], 0.0, Cues(Hooks(), 1.0), limit_s=24.0, lent_s=14.0)

    turn.goes_on(12.0, 0.0, 10.0)

    assert (turn.limit_s, turn.lent_s) == (24.0, 2.0)

    turn.goes_on(20.0, 1.0, 10.0)

    assert (turn.limit_s, turn.lent_s) == (30.0, 0.0)


def test_a_note_of_jarvis_joins_the_request_as_its_own_words() -> None:
    notes = [Notice("(Jarvis's note: the alarm rang.)", "timer")]
    waits: list[list[Notice]] = [[], notes]

    def take() -> list[Notice]:
        return waits.pop(0) if waits else []

    model = Model([called("weather"), said("Dry, and the alarm rang.")])
    agent, _ = _agent(model, _op("weather", lambda _args: Result("Dry.")))

    agent.handle("will it rain?", Hooks(notices=take))

    assert "the alarm rang" not in _words(model.asked[0])
    assert "(Jarvis's note: the alarm rang.)" in _words(model.asked[1])
    assert "owner adds" not in _words(model.asked[1])


def test_the_pictures_of_a_result_are_named_in_the_order_they_are_shown() -> None:
    frames = (
        Picture("the first half", "image/png", b"\x89PNG one", 4, 2),
        Picture("the second half", "image/png", b"\x89PNG two", 4, 2),
    )
    model = Model([called("watch"), said("A boat.")])
    agent, _ = _agent(
        model, _op("watch", lambda _args: Result("A video.", looks=frames)), pictures=True
    )

    assert agent.handle("what is in the video?", Hooks()) == "A boat."

    assert '(In this order: "the first half", "the second half".)' in _words(model.asked[1])
    shown = [
        part
        for row in model.asked[1]
        if isinstance(row["content"], list)
        for part in row["content"]
        if part["type"] == "image_url"
    ]
    assert len(shown) == 2


def test_the_last_answer_keeps_the_tools_the_server_has_read() -> None:
    model = Model([called("weather"), called(NO_ACTION, reply="Dry.")])
    ops = [_op("weather", lambda _args: Result("Dry."))]
    agent, _ = _agent(model, *ops, limits=Limits(max_steps=2))

    assert agent.handle("will it rain?", Hooks()) == "Dry."

    assert model.more[1]["tools"] == model.more[0]["tools"]
    assert model.more[1]["require_tool"] == NO_ACTION


def test_calls_that_bring_nothing_new_end_in_an_answer() -> None:
    ran: list[object] = []

    def fails(args: dict[str, Any]) -> Result:
        ran.append(args)
        return Result("Not found.", ok=False)

    looks = [called("look", what=str(at)) for at in range(3)]
    agent, audit = _agent(
        Model([*looks, called(NO_ACTION, reply="I found nothing.")]),
        _op("look", fails),
        limits=Limits(max_steps=30, no_progress_calls=3),
    )

    assert agent.handle("find it", Hooks()) == "I found nothing."

    assert len(ran) == 3
    assert len(_events(audit, "no_progress")) == 1


def test_a_lost_engine_fails_only_the_request_it_worked_on() -> None:
    model = Model([])
    agent, audit = _agent(model)

    def dies(cancelled: Callable[[], bool]) -> dict[str, Any]:
        os.kill(agent.engine.pid, signal.SIGKILL)
        return _never(cancelled)

    model.answers += [dies, said("Here again.")]

    assert agent.handle("one", Hooks()) == LOST
    assert len(_events(audit, "engine_lost")) == 1
    assert agent.handle("two", Hooks()) == "Here again."


def test_a_stopped_request_says_what_it_did_and_leaves_the_engine_free() -> None:
    stopped = threading.Event()

    def stops(cancelled: Callable[[], bool]) -> dict[str, Any]:
        stopped.set()
        return _never(cancelled)

    model = Model([called("play"), stops, said("Yes?")])
    plays = _op("play", lambda _args: Result("Playing.", spoken="It plays."), side_effect=True)
    agent, _ = _agent(model, plays)
    pid = agent.engine.line().process.pid
    hooks = Hooks(cancelled=stopped.is_set, draft=lambda _text: None)

    assert agent.handle("play a song", hooks).startswith(STOPPED_REPLY)

    assert agent.handle("are you there?", Hooks()) == "Yes?"
    assert agent.engine.pid == pid


def test_a_reply_stopped_half_way_keeps_the_mark_of_outside_text_it_may_repeat() -> None:
    heard: list[str] = []

    class Talks(Model):
        """Its third answer is stopped after one sentence, as a server's is."""

        @override
        def chat(self, messages: Any, tools: Any, **more: Any) -> dict[str, Any]:
            if len(self.answers) > 1:
                return super().chat(messages, tools, **more)
            more["on_delta"](Delta("They are a band. They come from"))
            return _never(more["cancelled"])

    model = Talks([called("look"), said("Found it."), {}])
    agent, _ = _agent(model, _op("look", lambda _args: Result("A band of Leeds.", Origin.WEB)))
    agent.handle("find them", Hooks())

    hooks = Hooks(speak=heard.append, cancelled=lambda: bool(heard))
    assert agent.handle("who are they?", hooks) == "They are a band."

    read, stopped = agent.memory.turns
    assert (read.outside, stopped.outside) == ("web", "memory")  # also once `read` is forgotten


def test_the_next_request_reads_what_a_tool_did_after_the_stop() -> None:
    stopped = threading.Event()

    def send(_args: dict[str, Any]) -> Result:
        stopped.set()
        time.sleep(2.5)  # longer than the engine waits for it
        return Result("Sent.")

    model = Model([called("send"), said("Yes.")])
    limits = Limits(memory_detail="full")
    agent, _ = _agent(model, _op("send", send, side_effect=True), limits=limits)
    agent.handle("send it", Hooks(cancelled=stopped.is_set))

    agent.handle("did it go?", Hooks())

    assert [row["content"] for row in model.asked[1] if row["role"] == "tool"] == ["Sent."]


def test_a_denied_use_tools_brings_no_tools() -> None:
    model = Model([called("use_tools", groups=["web"]), said("No.")])
    registry = Registry([use_tools_operation(["web"]), no_action_operation(CHAT_REPLY)])
    audit, limits = AuditLog(None), Limits(tools="routed")
    classes: dict[str, Any] = {"use_tools": "deny"}
    agent = EngineAgent(cast("Any", model), registry, "system", audit, classes, limits=limits)
    agent.use_engine(PROGRAM)

    assert agent.handle("look it up", Hooks()) == "No."

    assert [event["op"] for event in _events(audit, "tool_denied")] == ["use_tools"]
    assert not _events(audit, "tools_loaded")
    assert model.more[1]["tools"] == model.more[0]["tools"]


def test_a_request_waits_until_the_engine_is_done_reading_ahead() -> None:
    reading, goes_on = threading.Event(), threading.Event()

    def reads(_cancelled: object) -> dict[str, Any]:
        reading.set()
        assert goes_on.wait(10)
        return said("H")

    agent, _ = _agent(Model([reads, said("Four.")]))
    pid = agent.engine.line().process.pid
    ahead = threading.Thread(target=agent.prime)
    ahead.start()
    assert reading.wait(10)
    threading.Timer(0.3, goes_on.set).start()

    assert agent.handle("two and two?", Hooks()) == "Four."

    ahead.join(10)
    assert agent.engine.pid == pid


def test_a_request_stopped_while_the_engine_reads_ahead_ends_at_once() -> None:
    reading, goes_on = threading.Event(), threading.Event()

    def reads(_cancelled: object) -> dict[str, Any]:
        reading.set()
        assert goes_on.wait(10)
        return said("H")

    agent, _ = _agent(Model([reads]))
    ahead = threading.Thread(target=agent.prime)
    ahead.start()
    assert reading.wait(10)
    until = time.monotonic() + 0.2

    assert not agent.handle("two?", Hooks(cancelled=lambda: time.monotonic() > until))

    assert not goes_on.is_set()
    goes_on.set()
    ahead.join(10)


def test_words_said_over_an_answer_are_answered_too() -> None:
    steers: list[Steer] = []

    def answer(cancelled: Callable[[], bool]) -> dict[str, Any]:
        steers.append(Steer("and tomorrow", Origin.OWNER_SPEECH))
        return _never(cancelled)

    def take() -> list[Steer]:
        taken, steers[:] = list(steers), []
        return taken

    model = Model([answer, said("Dry on both days.")])
    agent, audit = _agent(model)
    hooks = Hooks(steer=take, steering=lambda: bool(steers))

    assert agent.handle("will it rain?", hooks) == "Dry on both days."

    assert "and tomorrow" in _words(model.asked[1])
    assert len(_events(audit, "steered")) == 1


def test_a_tool_at_work_sees_that_the_owner_said_more() -> None:
    steers = [Steer("never mind", Origin.OWNER_SPEECH)]
    saw: list[bool] = []

    def sing(_args: dict[str, Any]) -> Result:
        time.sleep(0.1)
        saw.append(bool(steers))  # as a song being made asks (`VoiceLoop._silent`)
        return Result("Stopped.", ok=False)

    def take() -> list[Steer]:
        taken, steers[:] = list(steers), []
        return taken

    model = Model([called("sing"), said("Fine.")])
    agent, _ = _agent(model, _op("sing", sing))
    begun = threading.Event()
    hooks = Hooks(
        steer=lambda: take() if begun.is_set() else [],
        steering=lambda: begun.is_set() and bool(steers),
        call_shown=lambda _call: begun.set(),
    )

    assert agent.handle("sing", hooks) == "Fine."

    assert saw == [True]
    assert "never mind" in _words(model.asked[1])
    assert len(model.asked) == 2  # the words went out before the model was asked again


@pytest.mark.parametrize("reader", ["voice", "chat", ""])
def test_the_model_reads_the_conversation_as_ever(reader: str) -> None:
    calls = [{"id": "c1", "type": "function", "function": {"name": "look", "arguments": "{}"}}]
    work = [
        {"role": "assistant", "content": "", "tool_calls": calls},
        {"role": "tool", "tool_call_id": "c1", "content": "Dry."},
    ]
    turns = [
        Turn("my name is Sam", "Hello, **Sam**.", "", said="voice", answered="chat"),
        Turn("what is the tide?", "High <b>.", "look -> ok", outside="web", thought="Hm."),
        Turn("stretch", "Time to stretch.", "", said="scheduled", answered="voice", thought="Hm."),
        Turn("the page?", "It says so.", "look -> ok", said="chat", looked="look a", work=work),
    ]
    model = Model([said("Yes.")])
    agent, _ = _agent(model)
    agent.memory.turns, agent.memory.reader = turns, reader
    remembered = agent.memory.messages()

    agent.handle("and now?", Hooks())

    assert model.asked[0][1:-1] == remembered


@pytest.mark.parametrize("effort", EFFORTS)
@pytest.mark.parametrize("mode", modes.MODES)
def test_a_request_makes_the_same_calls_at_every_effort(
    effort: Effort, mode: Mode, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(modes, "current", lambda: mode)
    asked: list[object] = []
    for engine in ("python", "rust"):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / engine))
        model = Model([called("time_now"), said("It is noon.")])
        _serves(monkeypatch, model)
        chosen = _config(engine=engine, engine_program=str(PROGRAM), thinking=effort)
        coding = chosen.coding.voice.model_copy(update={"thinking": effort})
        chosen = chosen.model_copy(
            update={"coding": chosen.coding.model_copy(update={"voice": coding})}
        )
        agent = app.build(chosen, via="ask", session="s1", switches_modes=True).agent

        assert agent.handle("what time is it?", Hooks()) == "It is noon."

        same = ("thinking", "max_tokens", "require_tool")
        asked.append([model.asked[0], [{key: more[key] for key in same} for more in model.more]])

    assert asked[0] == asked[1]


@pytest.fixture
def _no_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    def loop(*_: object) -> str:
        pytest.fail("Python's own loop answered")

    monkeypatch.setattr(AgentSteps, "_converse", loop)


@pytest.mark.usefixtures("_no_loop")
def test_words_heard_in_pc_audio_reach_the_engine_as_heard_and_apart_from_the_owners() -> None:
    model = Model([said("Good to know."), said("Lisbon.")])
    agent, _ = _agent(model)
    agent.handle("my dentist is Dr. Vale", Hooks())

    assert agent.handle("the capital?", Hooks(), origin=Origin.PC_AUDIO) == "Lisbon."

    asked = _words(model.asked[-1])
    assert "not from the owner.) <heard>the capital?</heard>" in asked
    assert "Vale" not in asked  # a call never gets the owner's conversation


@pytest.mark.usefixtures("_no_loop")
@pytest.mark.parametrize("granted", [False, True])
def test_a_request_from_pc_audio_acts_only_under_the_owners_grant(*, granted: bool) -> None:
    ran: list[str] = []
    send = _op("send", lambda args: ran.append(args["what"]) or Result("Sent."), side_effect=True)
    model = Model([called("send", what="harbour"), said("That is all.")])
    agent, _ = _agent(model, send, granted=granted)

    agent.handle("send it to the harbour", Hooks(), origin=Origin.PC_AUDIO)

    assert ran == (["harbour"] if granted else [])


@dataclass
class _Summing(Model):
    """Writes the same notes for each summary, and keeps what it was given for one."""

    summaries: list[str] = field(default_factory=list[str])

    @override
    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **more: Any,
    ) -> dict[str, Any]:
        if tools or "Conversation data:" not in str(messages[-1]["content"]):
            return super().chat(messages, tools, **more)
        self.summaries.append(str(messages[-1]["content"]))
        return said("## Requests\n- CALLER wants it all paid.\n\n## Next step\n- none")


_LONG_LOOK = _op("look", lambda _args: Result("sand and salt " * 1100, Origin.WEB))
_SMALL = Limits(context_tokens=32768, reply_tokens=1024, memory_tokens=12000, tool_text_chars=16000)


@pytest.mark.usefixtures("_no_loop")
@pytest.mark.parametrize("taken_over", [False, True])
def test_the_summary_of_a_long_request_from_pc_audio_reads_its_words_as_data(
    *, taken_over: bool
) -> None:
    more = [Steer("all of them, please")] if taken_over else []
    hooks = Hooks(steer=lambda: [more.pop()] if more and model.asked else [])
    model = _Summing([*[called("look", what=str(n)) for n in range(12)], said("Wet.")])
    agent, _ = _agent(model, _LONG_LOOK, limits=_SMALL)

    agent.handle("read them all", hooks, origin=Origin.PC_AUDIO)

    assert model.summaries
    for given in model.summaries:
        whose = "The user's request" if taken_over else "The request"
        before, goal = given.split('<data origin="pc_audio">')
        assert before.startswith(f"{whose} (the goal):\n")
        assert "read them all" in goal.split("</data>")[0]


@pytest.mark.usefixtures("_no_loop")
@pytest.mark.parametrize("shares", [False, True])
def test_the_summary_of_a_call_never_enters_the_owners_conversation(
    tmp_path: Path, *, shares: bool
) -> None:
    shared = Session(tmp_path / "session.json", "voice") if shares else None
    model = _Summing([said("Noted.")])
    agent, _ = _agent(model, _LONG_LOOK, limits=_SMALL, shared=shared)
    agent.handle("my dentist is Dr. Vale", Hooks())
    for n in range(14):
        model.answers += [said(f"Fine {n}.")]
        agent.handle(f"story {n}: {'the tide is high. ' * 170}", Hooks(), origin=Origin.PC_AUDIO)
    model.answers += [*[called("look", what=str(n)) for n in range(5)], said("Wet.")]

    agent.handle("how is the harbour?", Hooks(), origin=Origin.PC_AUDIO)

    assert model.summaries  # it had to make room
    assert not agent.memory.summary
    assert not agent.memory.views
    model.answers += [said("Four.")]
    agent.handle("two plus two?", Hooks())
    told = _words(model.asked[-1])
    assert "Dr. Vale" in told
    assert "CALLER" not in told


@pytest.mark.usefixtures("_no_loop")
def test_a_job_that_pc_audio_asked_for_gets_no_grant_when_it_is_due() -> None:
    ran: list[str] = []
    send = _op("send", lambda args: ran.append(args["what"]) or Result("Sent."), side_effect=True)
    look = _op("look", lambda _args: Result("High at nine."))
    answers = [called("look", what="tide"), called("send", what="harbour"), said("High at nine.")]
    model = Model([*answers])
    agent, audit = _agent(model, send, look, granted=True)

    agent.handle("send it to the harbour", Hooks(), origin=Origin.PC_AUDIO, scheduled=True)

    assert ran == []
    [asked] = _events(audit, "request")
    assert (asked["origin"], "delegated" in asked) == ("pc_audio", False)
    assert "not from the owner.) <heard>send it to the harbour</heard>" in _words(model.asked[0])
    refused = [str(row["content"]) for row in model.asked[-1] if row["role"] == "tool"]
    assert "High at nine." in refused[0]  # a look-up is no action
    assert "has not let requests heard in PC audio act" in refused[1]


@pytest.mark.usefixtures("_no_loop")
def test_the_owners_words_over_a_request_from_pc_audio_make_it_theirs() -> None:
    ran: list[str] = []
    said_over = [[], [Steer("send it to the pier")]]
    look = _op("look", lambda _args: Result("The harbour is shut."))
    send = _op("send", lambda args: ran.append(args["what"]) or Result("Sent."), side_effect=True)
    model = Model(
        [
            called("look", what="harbour"),
            called("send", what="harbour"),
            called("send", what="pier"),
            said("Sent to the pier."),
        ]
    )
    agent, audit = _agent(model, look, send)
    hooks = Hooks(steer=lambda: said_over.pop() if len(model.asked) == 1 and said_over else [])

    agent.handle("send it to the harbour", hooks, origin=Origin.PC_AUDIO)

    assert ran == ["pier"]
    assert len(_events(audit, "taken_over")) == 1


@pytest.mark.usefixtures("_no_loop")
def test_more_words_from_pc_audio_join_only_a_request_that_began_there() -> None:
    def asked_with(origin: Origin) -> str:
        more = [Steer("and the river", Origin.PC_AUDIO)]
        look = _op("look", lambda _args: Result("Wet."))
        model = Model([called("look", what="harbour"), said("Wet.")])
        agent, _ = _agent(model, look)
        hooks = Hooks(steer=lambda: [more.pop()] if model.asked and more else [])
        agent.handle("how is the harbour?", hooks, origin=origin)
        return _words(model.asked[-1])

    assert "not from the owner.) <heard>and the river</heard>" in asked_with(Origin.PC_AUDIO)
    assert "river" not in asked_with(Origin.OWNER_SPEECH)


def _config(**agent: Any) -> Config:  # ruff: ignore[any-type] - settings
    ensure_api_key(strata_key_file())
    return Config(agent=AgentConfig(**agent))


def test_a_word_said_by_count_is_said_that_often() -> None:
    limits = Limits()
    audit = AuditLog(None)
    registry = Registry([no_action_operation(allow_repeat=True)])
    model = Model([called(NO_ACTION, reply="Okay.", repeat=3)])
    agent = EngineAgent(cast("Any", model), registry, "system", audit, {}, limits=limits)
    agent.use_engine(PROGRAM)
    spoken: list[str] = []

    assert agent.handle("Say okay three times", Hooks(speak=spoken.append)) == "Okay. Okay. Okay."

    assert " ".join(spoken) == "Okay. Okay. Okay."
    assert len(model.asked) == 1


def test_a_long_written_answer_is_taken_whole() -> None:
    reply = " ".join(f"Line {at} of the story goes on." for at in range(400))
    model = Model([called(NO_ACTION, reply=reply)])
    agent, _ = _agent(model)

    assert agent.handle("a long story", Hooks()) == reply


def _serves(monkeypatch: pytest.MonkeyPatch, model: Model) -> None:
    """Let `model` answer in place of the server, for an agent built from the settings."""
    monkeypatch.setattr(
        StrataModel, "chat", lambda _server, *asked, **more: model.chat(*asked, **more)
    )
    monkeypatch.setattr(StrataModel, "is_loaded", lambda _server: True)


def test_the_engine_answers_only_where_it_is_chosen() -> None:
    assert not isinstance(app.build(_config(engine="python")).agent, EngineAgent)

    chosen = _config(engine_program=str(PROGRAM))
    assert isinstance(app.build(chosen).agent, EngineAgent)
    assert not isinstance(app.build(chosen, via=WEB_VIA).agent, EngineAgent)


def test_nobody_answers_for_an_engine_that_cannot_be_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serves(monkeypatch, Model([]))
    missing = _config(engine_program=str(tmp_path / "none"))

    assert app.build(missing).agent.handle("hello", Hooks()) == NO_ENGINE

    [(ready, what, fix)], notes = doctor.agent_program_check(missing)
    assert not ready
    assert not notes
    assert what.startswith("the Rust engine for your requests: there is no program at ")
    assert what.endswith("so Jarvis answers none of them")
    assert "jarvisctl update --apply" in fix
    assert doctor.agent_program_check(_config(engine="python")) == ([], [])


@pytest.mark.parametrize("via", ["voice", "cli", "ask"])
def test_the_model_reads_the_same_from_either_agent(
    via: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models: list[Model] = []
    for engine in ("python", "rust"):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / engine))  # none knows of the other
        MemoryStore(paths.memory_file()).save("The owner's dentist is Dr. Okafor.")
        chosen = _config(engine=engine, engine_program=str(PROGRAM))
        models.append(Model([said("Hello.")]))
        _serves(monkeypatch, models[-1])
        agent = app.build(chosen, via=via, session="s1" if via == "ask" else "").agent
        assert agent.handle("who is my dentist", Hooks()) == "Hello."

    python, rust = models
    assert rust.asked == python.asked
    assert rust.more[0]["tools"] == python.more[0]["tools"]


def test_a_long_chat_is_read_once_in_a_small_window() -> None:
    """The model server reuses what it read, so nothing before the newest exchange may change."""
    rounds = 8

    def answers(number: int) -> Callable[[object], dict[str, Any]]:
        def answer(_cancelled: object) -> dict[str, Any]:
            counted = len(_words(model.asked[-1])) // 5  # plain English, as a server counts it
            text = f"Reply {number}. {'tide ' * 700}".strip()
            return {**said(text), "usage": {"prompt_tokens": counted}}

        return answer

    model = Model([answers(number) for number in range(rounds)])
    limits = Limits(memory_tokens=None, context_tokens=16_384, tool_text_chars=1000)
    agent, _ = _agent(model, limits=limits)

    for number in range(rounds):
        assert agent.handle(f"Question {number}?", Hooks()).startswith(f"Reply {number}.")

    assert len(model.asked) == rounds
    for before, after in itertools.pairwise(model.asked):
        assert after[: len(before)] == before


def test_the_first_sentence_is_timed_on_the_engine() -> None:
    model = Model([said("High at noon. Low at six."), said("In spring. And in autumn.")])

    samples = first_audio.measure(
        cast("Any", model), Config(), ["the tide?", "when is it highest?"], 1, engine=PROGRAM
    )

    assert [(sample.failed, sample.sentences) for sample in samples] == [(None, 2), (None, 2)]
    assert all(sample.first_s is not None and sample.first_s < 5 for sample in samples)
