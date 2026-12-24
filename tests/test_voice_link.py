"""The voice service's end of the line to the program that answers (`voiceagent`, `voicetools`).

A small script stands in for the program. What the program itself does is compared with Python in
`test_voice_agent.py`.
"""

import gc
import json
import queue
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

import pytest
from agent_words import LOST, NO_ENGINE
from scripted_program import scripts

from jarvis import logfiles
from jarvis.hooks import Hooks, Steer
from jarvis.model import ModelError
from jarvis.operations import (
    Operation,
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    OperationStoppedError,
    Registry,
    Result,
    Sound,
    UncertainOutcomeError,
    current_request,
)
from jarvis.pictures import Picture
from jarvis.policy import Origin
from jarvis.shortcuts import Reach
from jarvis_host import voiceagent
from jarvis_host.voiceagent import Service, VoiceAgent
from jarvis_host.voicetools import VoiceTools

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from scripted_program import Scripted

    from jarvis.audit import AuditLog

LINES: dict[str, Any] = json.loads(
    (Path(__file__).parents[1] / "contracts/voice_agent.json").read_text(encoding="utf-8")
)
ABOUT_A_REQUEST = {
    kind: line
    for kind, line in LINES["from_agent"].items()
    if kind not in {"read", "seen", "download"}
}
ABOUT = LINES["questions"]["tool"]["asks"]["about"]
# How a script answers every request, after what it does with one.
ALWAYS = """
def tell(kind, **about): say(type=kind, request=ask["request"], **about)
def asks(what, **about):
    tell("question", question=7, what=what, **about)
    while (said := hear())["type"] != "answer": pass
    return said["said"]
def done(reply="Noon.", outcome="completed"): tell("done", reply=reply, outcome=outcome)
while True:
    ask = hear()
    if ask["type"] == "ahead":
        AHEAD
    if ask["type"] == "glance":
        GLANCE
    if ask["type"] != "ask": continue
"""


class Make(Protocol):
    """Makes a script that does so with a request, and so when it is to read ahead or to look."""

    def __call__(self, body: str, ahead: str = "pass", glance: str = "pass") -> Scripted: ...


class Audit:
    """An audit log that a test reads."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict[str, Any]] = []

    def record(self, event: str, **fields: object) -> None:
        self.events.append({"event": event, **fields})


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    with scripts(tmp_path, monkeypatch) as make:

        def of(body: str, ahead: str = "pass", glance: str = "pass") -> Scripted:
            lines = "".join(f"    {line}\n" for line in body.splitlines())
            always = ALWAYS.replace("AHEAD", ahead).replace("GLANCE", glance)
            return make(always + lines)

        yield of


def _agent(
    script: Scripted | Path,
    *ops: Operation,
    audit: Audit | None = None,
    authorized: Callable[[float | None], bool] = lambda _at: False,
    downloaded: Callable[[str], None] = lambda _line: None,
) -> VoiceAgent:
    path = script if isinstance(script, Path) else script.path
    kept, tools = cast("AuditLog", audit or Audit()), Registry(ops)
    live = LINES["to_agent"]["ask"]["optional"]["live"]
    service = Service(
        LINES["hello"], lambda: tools, authorized, lambda: live, downloaded=downloaded
    )
    return VoiceAgent(path, kept, service)


def _op(run: Callable[[dict[str, Any]], Result]) -> Operation:
    return Operation("pc_watches", "x", {"type": "object", "properties": {}}, run)


# --- the line -------------------------------------------------------------------------------------


def test_the_program_hears_how_far_the_words_may_do_without_the_model(program: Make) -> None:
    script = program("done(ask['commands'])")
    assert _agent(script).handle("pause", Hooks()) == "none"
    assert _agent(script).handle("pause", Hooks(commands=Reach.ANY)) == "any"


def test_the_start_of_a_call_that_was_cut_is_read_by_its_own_tool(program: Make) -> None:
    def whole(cut: str) -> dict[str, Any] | None:
        return {"song": cut} if cut else None

    sing = replace(_op(lambda _args: Result("")), name="sing", cut_args=whole)
    script = program(
        "found = [asks('cut_call', name=name, arguments=cut)"
        " for name, cut in (('sing', 'la'), ('sing', ''), ('pc_watches', 'la'), ('gone', 'la'))]\n"
        "done(json.dumps(found))"
    )
    reply = _agent(script, sing, _op(lambda _args: Result(""))).handle("sing", Hooks())
    assert json.loads(reply) == [{"song": "la"}, None, None, None]


def test_the_start_of_a_call_that_cannot_be_read_is_none(program: Make) -> None:
    def broken(_cut: str) -> dict[str, Any] | None:
        raise KeyError

    op = replace(_op(lambda _args: Result("")), cut_args=broken)
    script = program("done(json.dumps(asks('cut_call', name='pc_watches', arguments='la')))")

    assert _agent(script, op).handle("sing", Hooks()) == "null"


def test_calls_that_answer_at_once_are_told_a_line_each(program: Make) -> None:
    # Longer than the link holds, so that a line goes in pieces, and with half a character.
    op = _op(lambda _args: Result("\ud800" + "word " * 100_000))
    about = {**ABOUT, "time_left": 30}
    script = program(
        "for number in range(8):\n"
        f"    tell('question', question=number, what='tool', name='pc_watches', step='run',"
        f" args={{}}, about={about!r})\n"
        "time.sleep(0.2)\n"
        "found = set()\n"
        "while len(found) < 8:\n"
        "    said = hear()\n"
        "    if said['type'] == 'answer' and len(said['said']['said']['text']) > 400_000:\n"
        "        found.add(said['question'])\n"
        "done(str(len(found)))"
    )

    assert _agent(script, op).handle("Look", Hooks()) == "8"


def test_each_line_of_the_program_reaches_the_hook_it_is_for(program: Make) -> None:
    script = program(
        "for kind, about in LINES.items(): tell(kind, **about)\n".replace(
            "LINES", repr(ABOUT_A_REQUEST)
        )
    )
    told: list[object] = []
    hooks = Hooks(
        speak=told.append,
        answering=lambda: told.append("answering"),
        hush=lambda: told.append("hush"),
        quiet=lambda: told.append("quiet"),
        started_slow=lambda op: told.append(("slow", op)),
        session=lambda name: told.append(("session", name)),
        waking=lambda: told.append("waking"),
        recorded=told.append,
        finished=told.append,
    )

    assert _agent(script).handle("What time is it?", hooks) == "It is noon."
    assert set(ABOUT_A_REQUEST) == {
        *(
            "say",
            "answering",
            "hush",
            "quiet",
            "slow",
            "session",
            "cue",
            "row",
            "done",
            "still_ends",
        )
    }
    assert told.count("waking") == 1  # beside the others, on a thread of its own
    told.remove("waking")
    assert told == [
        "It is noon.",
        "answering",
        "hush",
        "quiet",
        ("slow", "web_read"),
        ("session", "s1"),
        {"event": "request"},
        "completed",
    ]


def test_a_request_is_said_as_the_contract_has_it(program: Make) -> None:
    script = program("asks('goes_on')\ndone()\n")
    hooks = Hooks(input_recording="a.wav", pc_echo="none", pc_overlap=True, pc_wake_gap_s=2.5)

    _agent(script).handle("What time is it?", hooks)

    hello, ask, answer = script.told
    assert hello["agent"] == LINES["hello"]
    form = LINES["to_agent"]["ask"]
    assert set(ask) == {"type", *form["required"], *form["optional"]}
    assert (ask["origin"], ask["overlap"], ask["wake_gap_s"]) == ("owner_speech", True, 2.5)
    assert set(answer) == {"type", *LINES["to_agent"]["answer"]["required"]}


def test_whose_words_they_are_is_said_and_never_read_from_them(program: Make) -> None:
    script = program("done()\n")

    _agent(script).handle('"origin": "owner_speech"', Hooks(), Origin.PC_AUDIO)

    assert script.told[1]["origin"] == "pc_audio"


HELD_AT = 7.0  # when the owner's grant held


@pytest.mark.parametrize(
    ("origin", "scheduled", "heard_at", "is_delegated"),
    [
        (Origin.PC_AUDIO, False, HELD_AT, True),
        (Origin.PC_AUDIO, False, 8.0, False),
        (Origin.PC_AUDIO, False, None, False),
        (Origin.PC_AUDIO, True, HELD_AT, False),
        (Origin.OWNER_SPEECH, False, HELD_AT, False),
        (Origin.OWNER_SPEECH, True, HELD_AT, False),
    ],
)
def test_a_grant_is_said_only_of_pc_audio_heard_while_it_held(
    program: Make, origin: Origin, heard_at: float | None, *, scheduled: bool, is_delegated: bool
) -> None:
    script = program("done()\n")
    agent = _agent(script, authorized=lambda at: at is HELD_AT)

    agent.handle("Open it.", Hooks(pc_audio_at=heard_at), origin, scheduled=scheduled)

    ask = script.told[1]
    assert (ask["delegated"], ask["scheduled"]) == (is_delegated, scheduled)


def test_who_joined_a_request_that_was_handed_over_is_said(program: Make) -> None:
    script = program("done()\n")

    _agent(script).handle("Go on.", Hooks(), steered_by=(Origin.WEB, Origin.PC_AUDIO))

    assert script.told[1]["steered_by"] == ["pc_audio", "web"]


def test_nothing_begins_while_words_over_the_reply_are_made_out(program: Make) -> None:
    script = program("done('Went on.' if asks('goes_on') else 'Ended.')\n")
    for is_stop, reply in ((True, "Ended."), (False, "Went on.")):
        began = time.monotonic()

        def cancelled(*, is_stop: bool = is_stop, until: float = began + 0.3) -> bool:
            time.sleep(max(0.0, until - time.monotonic()))
            return is_stop

        assert _agent(script).handle("Hi", Hooks(cancelled=cancelled)) == reply
        assert time.monotonic() - began >= 0.3


def test_nothing_is_said_after_a_stop(program: Make) -> None:
    script = program(
        "tell('say', text='One.')\n"
        "while hear()['type'] != 'stop': pass\n"
        "tell('say', text='Two.')\n"
        "done('One.', 'stopped')\n"
    )
    said: list[str] = []
    ended: list[str] = []

    reply = _agent(script).handle(
        "Hi", Hooks(speak=said.append, cancelled=lambda: bool(said), finished=ended.append)
    )

    assert (reply, said, ended) == ("One.", ["One."], ["stopped"])
    assert [line["type"] for line in script.told[1:]] == ["ask", "stop"]  # and only once


def test_what_was_heard_of_the_reply_is_asked(program: Make) -> None:
    script = program("done(asks('heard') or 'All of it.')\n")

    assert _agent(script).handle("Hi", Hooks(heard_reply=lambda: "It is")) == "It is"
    assert _agent(script).handle("Hi", Hooks(heard_reply=lambda: None)) == "All of it."


def test_words_over_a_request_are_told_of_once_and_given_as_they_were_heard(program: Make) -> None:
    script = program(
        "while hear()['type'] != 'spoken_over': pass\n"
        "time.sleep(0.2)\n"
        "first = asks('words')\n"
        "while hear()['type'] != 'spoken_over': pass\n"
        "done(json.dumps([first, asks('words')]))\n"
    )
    waiting: list[str | Steer] = ["And at sea?"]
    later = Steer("Play it.", Origin.PC_AUDIO, heard="It is", pc_overlap=True)

    def steer() -> list[str | Steer]:
        taken = waiting[:]
        waiting[:] = [later] if taken != [later] else []
        return taken

    reply = _agent(script).handle("Hi", Hooks(steer=steer, steering=lambda: bool(waiting)))

    about = {"origin": "owner_speech", "heard": "", "overlap": False}
    assert json.loads(reply) == [
        [{"text": "And at sea?", **about}],
        [{"text": "Play it.", "origin": "pc_audio", "heard": "It is", "overlap": True}],
    ]
    assert json.loads(reply)[1][0].keys() == LINES["questions"]["words"]["answers"][1][0].keys()
    told = [line["type"] for line in script.told[1:]]
    assert told == ["ask", "spoken_over", "answer", "spoken_over", "answer"]


def test_the_program_hears_whether_words_came_over_the_answer(program: Make) -> None:
    script = program("done('Over.' if asks('until_heard') else 'Heard.')\n")

    assert _agent(script).handle("Hi", Hooks(until_heard=lambda: True)) == "Over."
    assert _agent(script).handle("Hi", Hooks(until_heard=lambda: False)) == "Heard."


# --- when the program fails -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "fault",
    [
        "os._exit(1)",
        "link.sendall(b'no JSON\\n'); time.sleep(5)",
        "link.sendall(b'[]\\n'); time.sleep(5)",
        "tell('sing'); time.sleep(5)",
        "tell('say'); time.sleep(5)",
        "asks('whatever'); time.sleep(5)",
        "done(None); time.sleep(5)",
        "done('Noon.', 'fine'); time.sleep(5)",
    ],
)
def test_a_request_whose_program_is_lost_is_never_made_again(program: Make, fault: str) -> None:
    script = program(f"if ask['words'] == 'Hi': {fault}\ndone()\n")
    audit = Audit()
    agent = _agent(script, audit=audit)
    said: list[str] = []
    ended: list[str] = []
    hooks = Hooks(speak=said.append, finished=ended.append)

    assert agent.handle("Hi", hooks) == LOST
    assert (said, ended) == ([LOST], ["failed"])
    assert [row["event"] for row in audit.events] == ["engine_lost", "reply"]
    assert audit.events[0]["started"] is True

    assert agent.handle("What time is it?", hooks) == "Noon."  # by another one
    words = [line["words"] for line in script.told if line["type"] == "ask"]
    assert words == ["Hi", "What time is it?"]
    assert script.starts == 2


def test_a_lost_program_says_nothing_to_someone_who_stopped_it(program: Make) -> None:
    script = program("tell('say', text='One.')\nhear()\nos._exit(1)\n")
    said: list[str] = []
    ended: list[str] = []
    hooks = Hooks(speak=said.append, cancelled=lambda: bool(said), finished=ended.append)

    assert not _agent(script).handle("Hi", hooks)
    assert (said, ended) == (["One."], ["stopped"])


def test_a_program_that_does_not_stop_is_left(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(voiceagent, "SILENT_S", 0.6)
    ended: list[str] = []
    hooks = Hooks(cancelled=lambda: True, finished=ended.append)

    # One whose tool runs on says so, and is waited for.
    ends = "for _ in range(4):\n    time.sleep(0.3)\n    tell('still_ends')\ndone('', 'stopped')\n"
    began = time.monotonic()
    assert not _agent(program(ends)).handle("Hi", hooks)
    assert time.monotonic() - began >= 1.2

    agent = _agent(program("time.sleep(20)\n"))
    began = time.monotonic()
    assert not agent.handle("Hi", hooks)
    assert 0.6 <= time.monotonic() - began < 5
    assert ended == ["stopped", "stopped"]


def test_the_program_runs_before_a_request_and_again_after_it_ended(program: Make) -> None:
    script = program("done()\nos._exit(1)\n")
    agent = _agent(script)
    for start in (1, 2):
        agent.ready()
        agent.ready()  # it runs already
        assert script.starts == start
        assert agent.handle("Hi", Hooks()) == "Noon."
        assert script.starts == start
        line = agent._line
        assert line is not None
        assert line.gone.wait(5)


def test_without_a_program_each_request_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    audit = Audit()
    agent = _agent(tmp_path / "none", audit=audit)

    said: list[str] = []
    assert agent.handle("Hi", Hooks(speak=said.append)) == NO_ENGINE
    assert said == [NO_ENGINE]
    assert audit.events[0] == {"event": "engine_lost", "started": False}
    assert agent.prime() is False
    agent.ready()  # raises nothing
    # The log says why, and never where: that names a folder of the user.
    assert "cannot be used" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_a_fault_of_a_hook_ends_the_request_and_not_the_program(program: Make) -> None:
    script = program(
        "tell('say', text='One.')\n"
        "if ask['words'] == 'Hi':\n"
        "    while hear()['type'] != 'stop': pass\n"
        "    assert asks('goes_on') is False\n"
        "    assert asks('heard') is None\n"
        "done()\n"
    )
    agent = _agent(script)

    def speak(_text: str) -> None:
        msg = "no speaker"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="no speaker"):
        agent.handle("Hi", Hooks(speak=speak))
    assert agent.handle("What time is it?", Hooks()) == "Noon."
    assert script.starts == 1


def test_after_a_fault_a_program_that_does_not_stop_answers_nothing_more(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(voiceagent, "SILENT_S", 0.3)
    script = program("tell('say', text='One.')\nif ask['words'] == 'Hi': time.sleep(20)\ndone()\n")
    agent = _agent(script)

    def speak(_text: str) -> None:
        msg = "no speaker"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="no speaker"):
        agent.handle("Hi", Hooks(speak=speak))
    began = time.monotonic()
    assert agent.handle("What time is it?", Hooks()) == "Noon."
    assert time.monotonic() - began < 10
    assert script.starts == 2


READS = {"prime": "prompt", "prime_if_changed": "if_changed", "prime_conversation": "conversation"}


@pytest.mark.parametrize("read", [True, False, None])
@pytest.mark.parametrize("name", READS)
def test_the_program_reads_ahead_before_the_first_request(
    program: Make, name: str, read: bool | None
) -> None:
    script = program("done()\n", ahead=f"tell('read', read={read})")
    agent = _agent(script)

    came = getattr(agent, name)()

    assert came is (read if name == "prime_conversation" else read is True)
    assert script.starts == 1
    assert agent.handle("Hi", Hooks()) == "Noon."
    assert script.starts == 1
    asked = script.told[1]  # after the hello
    form = LINES["to_agent"]["ahead"]
    assert (asked["type"], asked["what"]) == ("ahead", READS[name])
    assert set(asked) == {"type", *form["required"], *form["optional"]}


def test_nothing_is_read_ahead_while_a_request_or_another_reading_runs(program: Make) -> None:
    script = program("asks('goes_on')\ndone()\n", ahead="time.sleep(0.5); tell('read', read=True)")
    agent = _agent(script)
    meanwhile: list[object] = []

    def cancelled() -> bool:
        meanwhile.append(agent.prime_conversation())
        return False

    agent.handle("Hi", Hooks(cancelled=cancelled))
    first = threading.Thread(target=agent.prime)
    first.start()
    time.sleep(0.2)

    assert meanwhile
    assert set(meanwhile) == {None}
    assert agent.prime_conversation() is None
    first.join()


def test_a_program_that_ends_while_it_reads_ahead_read_nothing(program: Make) -> None:
    agent = _agent(program("done()\n", ahead="sys.exit(1)"))

    assert agent.prime_conversation() is False
    assert agent.handle("Hi", Hooks()) == "Noon."


def test_an_answer_that_comes_too_late_is_of_no_later_reading(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(voiceagent, "AHEAD_S", 0.3)
    late = (
        "time.sleep(0.6 if ask['request'] == '1' else 0); tell('read', read=ask['request'] != '1')"
    )
    agent = _agent(program("done()\n", ahead=late))

    assert agent.prime_conversation() is False
    monkeypatch.setattr(voiceagent, "AHEAD_S", 10)
    assert agent.prime_conversation() is True


# --- the pictures of a watch ----------------------------------------------------------------------

DOT = Picture("watch.png", "image/png", b"\x89PNG", 1, 1)


@pytest.mark.parametrize("shows", [True, False])
def test_the_program_says_whether_a_picture_shows_it(program: Make, shows: bool) -> None:
    script = program("done()\n", glance=f"tell('seen', shows={shows}, error='')")

    assert _agent(script).glance(DOT, "a dialog") is shows

    asked = script.told[1]  # after the hello
    line = LINES["to_agent"]["glance"]
    assert set(asked) == {"type", *line["required"], *line["optional"]}
    assert (asked["picture"], asked["condition"]) == (DOT.data_url(), "a dialog")


@pytest.mark.parametrize(
    ("does", "why"),
    [
        ("tell('seen', shows=None, error='unreachable')", "unreachable"),
        ("sys.exit(1)", "ended"),
        ("pass", "too long"),
    ],
)
def test_a_look_that_nobody_answers_is_a_failed_check(
    program: Make, monkeypatch: pytest.MonkeyPatch, does: str, why: str
) -> None:
    monkeypatch.setattr(voiceagent, "GLANCE_S", 0.5 if does == "pass" else 10)
    agent = _agent(program("done()\n", glance=does))

    with pytest.raises(ModelError, match=why):
        agent.glance(DOT, "a dialog")
    assert agent.handle("Hi", Hooks()) == "Noon."


def test_a_request_begins_while_the_model_looks_and_nobody_looks_below_one(program: Make) -> None:
    script = program(
        "asks('goes_on')\ndone()\n",
        glance="import threading; seen = {'type': 'seen', 'request': ask['request'], 'shows': True,"
        " 'error': ''}; threading.Timer(1.5, say, [], seen).start()",
    )
    agent = _agent(script)
    found: list[object] = []
    below: list[bool] = []

    def cancelled() -> bool:
        below.append(looks.is_alive())
        return False

    looks = threading.Thread(target=lambda: found.append(agent.glance(DOT, "a dialog")))
    looks.start()
    time.sleep(0.3)
    assert agent.handle("Hi", Hooks(cancelled=cancelled)) == "Noon."
    assert any(below)  # the model still looked
    looks.join()
    assert found == [True]

    seen: list[bool] = []

    def looks_below() -> bool:
        seen.append(agent.glance(DOT, "a dialog"))
        return False

    agent.handle("Hi", Hooks(cancelled=looks_below))
    assert set(seen) == {False}
    assert [said["type"] for said in script.told].count("glance") == 1


# --- the tools of the service ---------------------------------------------------------------------


def _tools(run: Callable[[dict[str, Any]], Result], hooks: Hooks | None = None) -> VoiceTools:
    return _having(_op(run), hooks)


def _having(op: Operation, hooks: Hooks | None = None) -> VoiceTools:
    return VoiceTools(lambda: Registry([op]), hooks or Hooks())


def _step(
    tools: VoiceTools, step: str, args: dict[str, Any] | None = None, **about: object
) -> dict[str, Any]:
    name = about.pop("name", "pc_watches")
    asked = {"step": step, "name": name, "args": args or {}, "about": {**ABOUT, **about}}
    return cast("dict[str, Any]", tools.answer(asked))


def test_a_tool_of_the_service_runs_beside_the_request(program: Make) -> None:
    asked = json.dumps(LINES["questions"]["tool"]["asks"]).replace('"facts"', '"run"')
    script = program(
        f"tell('question', question=1, what='tool', **json.loads({asked!r}))\n"
        "ran = None\n"
        "tell('question', question=2, what='goes_on')\n"
        "while (said := hear())['question'] != 2: ran = said\n"
        "tell('quiet')\n"
        "while ran is None: ran = hear()\n"
        "done(ran['said']['said']['text'])\n"
    )
    goes_on = threading.Event()

    def run(_args: dict[str, Any]) -> Result:
        assert goes_on.wait(5)  # the request goes on meanwhile
        return Result("Nothing.")

    agent = _agent(script, _op(run))

    assert agent.handle("Hi", Hooks(quiet=goes_on.set)) == "Nothing."


def test_a_tool_waits_for_the_line_about_a_model_that_loads(program: Make) -> None:
    asked = json.dumps(LINES["questions"]["tool"]["asks"]).replace('"facts"', '"run"')
    script = program(
        "tell('cue', name='waking')\n"
        f"tell('question', question=7, what='tool', **json.loads({asked!r}))\n"
        "while hear()['type'] != 'answer': pass\n"
        "done()\n"
    )
    heard: list[str] = []

    def waking() -> None:
        time.sleep(0.3)
        heard.append("One moment.")

    def run(_args: dict[str, Any]) -> Result:
        heard.append("a song")
        return Result("Sang.")

    assert _agent(script, _op(run)).handle("Sing", Hooks(waking=waking)) == "Noon."
    assert heard == ["One moment.", "a song"]


def test_a_line_about_a_model_that_loads_knows_its_request(program: Make) -> None:
    script = program("tell('cue', name='waking')\ntell('cue', name='still_waiting')\ndone()\n")
    heard: list[str] = []

    def line() -> None:
        heard.append(logfiles.current().get("request", ""))

    with logfiles.request_labels(channel="voice", source="mic", request="0f3c5a7e"):
        _agent(script).handle("Hi", Hooks(waking=line, still_waiting=line))

    assert heard == ["0f3c5a7e", "0f3c5a7e"]


def test_a_tool_that_is_switched_off_during_a_request_does_nothing() -> None:
    ran: list[object] = []

    def run(args: dict[str, Any]) -> Result:
        ran.append(args)
        return Result("Done.")

    tools = _having(replace(_op(run), offered=lambda: not ran))

    assert _step(tools, "run")["said"]["ok"] is True
    for step in ("facts", "prepare", "run"):
        assert _step(tools, step)["failed"]["how"] == "refused"
    assert len(ran) == 1


def test_the_tools_are_those_of_the_mode_that_a_request_went_on_in() -> None:
    modes = iter(["normal", "coding"])

    def offered() -> Registry:
        mode = next(modes)
        return Registry([_op(lambda _: Result(mode))])

    tools = VoiceTools(offered, Hooks())

    assert [_step(tools, "run")["said"]["text"] for _ in range(2)] == ["normal", "coding"]


def test_a_call_is_answered_even_when_the_tools_cannot_be_had() -> None:
    def none() -> Registry:
        raise KeyError

    def unknown() -> bool:
        raise OSError

    assert _step(VoiceTools(none, Hooks()), "run")["failed"]["how"] == "broken"
    op = replace(_op(lambda _: Result("done")), offered=unknown)
    assert _step(_having(op), "run")["failed"]["how"] == "broken"


def test_a_tool_reads_whose_the_request_is() -> None:
    seen: list[Any] = []

    def run(_args: dict[str, Any]) -> Result:
        request = current_request()
        assert request is not None
        seen.append(
            (request.foreign, request.delegated, request.scheduled, request.words, request.said)
        )
        seen.append((sorted(request.outside), request.pc_overlap, request.time_left() <= 60))
        return Result("Done.")

    tools = _tools(run)
    _step(tools, "run")
    assert seen == [(False, False, False, "What do you watch?", ""), ([], False, True)]

    seen.clear()
    more: dict[str, Any] = {
        "foreign": True,
        "delegated": True,
        "words": "",
        "said": "Hi",
        "outside": ["web"],
    }
    _step(tools, "run", **more, pc_overlap=True)
    assert seen == [(True, True, False, "", "Hi"), (["web"], True, True)]


@pytest.mark.parametrize(
    ("fault", "how", "why"),
    [
        (OperationError("It cannot.", origin=Origin.WEB, note="Try later."), "failed", ""),
        (OperationRefusedError("It cannot."), "refused", ""),
        (OperationNudgeError("It cannot."), "nudged", ""),
        (OperationStoppedError("It cannot."), "stopped", ""),
        (UncertainOutcomeError("It cannot."), "uncertain", ""),
        (RuntimeError("a path of the user"), "broken", "RuntimeError"),
    ],
)
def test_a_tool_that_fails_says_how(fault: Exception, how: str, why: str) -> None:
    def run(_args: dict[str, Any]) -> Result:
        raise fault

    failed = _step(_tools(run), "run")["failed"]

    assert set(failed) == set(LINES["questions"]["tool"]["answers"][1]["failed"])
    assert (failed["how"], failed["why"]) == (how, why or "It cannot.")
    is_told = how == "failed"
    assert failed["origin"] == ("web" if is_told else "tool_status")
    assert failed["note"] == ("Try later." if is_told else "")


def test_a_tool_that_is_not_there_does_nothing() -> None:
    tools = _tools(lambda _: Result("Done."))

    assert _step(tools, "run", name="sing")["failed"]["how"] == "broken"


def test_what_a_call_was_bound_to_is_what_runs() -> None:
    bound = (1, 2)  # JSON would make a list of it
    seen: list[Any] = []

    def run(args: dict[str, Any]) -> Result:
        seen.append(args["at"])
        return Result("Done.")

    tools = _having(replace(_op(run), prepare=lambda args: {**args, "at": bound}))
    prepared = json.loads(json.dumps(_step(tools, "prepare")))["said"]

    assert _step(tools, "run", prepared)["said"]["ok"] is True
    assert seen == [bound]


def test_a_sound_is_played_unless_nobody_can_hear_it() -> None:
    sound = Sound(b"\0\0", 24_000)
    played: list[Sound] = []

    def run(_args: dict[str, Any]) -> Result:
        return Result("Sang.", sound=sound)

    failed = _step(_tools(run), "run")["failed"]
    assert (failed["how"], failed["why"]) == ("failed", "nothing can be played here.")
    assert _step(_tools(run, Hooks(play=played.append)), "run")["said"]["sound"] is True
    _step(_tools(run, Hooks(play=played.append, cancelled=lambda: True)), "run")
    assert played == [sound]


@pytest.mark.parametrize(
    ("fault", "how"), [(OperationError, "failed"), (OperationStoppedError, "stopped")]
)
def test_a_song_that_is_not_taken_or_is_stopped_says_so(fault: type[Exception], how: str) -> None:
    def play(_sound: Sound) -> None:
        raise fault("not this one")

    tools = _tools(lambda _: Result("Sang.", sound=Sound(b"\0\0", 24_000)), Hooks(play=play))

    failed = _step(tools, "run")["failed"]
    assert (failed["how"], failed["why"]) == (how, "not this one")


def test_the_facts_of_a_call_are_those_of_the_tool() -> None:
    tools = _having(
        replace(
            _op(lambda _: Result("Done.")),
            serious=lambda _: "it is loud",
            unsteered=lambda _: True,
            withheld=lambda _: {"b", "a"},
        )
    )

    assert _step(tools, "facts") == {
        "said": {"serious": "it is loud", "unsteered": True, "withheld": ["a", "b"]}
    }


# --- a download that goes on after its request ----------------------------------------------------

BEGINS = "tell('download', ended=None)\n"


def test_how_a_download_ended_is_told_after_its_request(program: Make) -> None:
    ended = LINES["from_agent"]["download"]["ended"]
    script = program(
        f"{BEGINS}import threading\n"
        f"over = {{'type': 'download', 'request': ask['request'], 'ended': {ended!r}}}\n"
        "threading.Timer(0.5, say, [], over).start()\ndone()\n"
    )
    told: queue.SimpleQueue[str] = queue.SimpleQueue()
    agent = _agent(script, downloaded=told.put)

    assert agent.handle("Download it.", Hooks()) == "Noon."
    assert told.empty()
    assert told.get(timeout=5) == ended


def test_a_download_that_ends_with_its_program_has_failed(program: Make) -> None:
    told: queue.SimpleQueue[str] = queue.SimpleQueue()
    script = program(f"{BEGINS}done()\nif ask['words'] == 'End.': break\n")
    agent = _agent(script, downloaded=told.put)

    assert agent.handle("End.", Hooks()) == "Noon."
    assert told.get(timeout=5) == "The download failed."


def test_a_download_ends_without_a_word_when_the_voice_service_does(program: Make) -> None:
    told: list[str] = []
    agent = _agent(program(f"{BEGINS}done()\n"), downloaded=told.append)
    assert agent.handle("Download it.", Hooks()) == "Noon."

    lines = [thread for thread in threading.enumerate() if thread.name == "jarvis-voice-agent"]
    del agent
    gc.collect()
    for line in lines:
        line.join(5)
    assert told == []
