"""The Rust tool program's other end: how it is started, and what holds when it fails.

A small script stands in for the program, so nothing here needs it built. What the program itself
does is tested in `host-rs`, and with the tools' own tests through the built one.
"""

import errno
import json
import os
import queue
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from scripted_program import VERSION, scripts

from jarvis import config_migrate, contract, logfiles, logline, paths
from jarvis.config import Config, ToolsConfig
from jarvis.operations import (
    OperationStoppedError,
)
from jarvis_host import hostprogram, toolprogram
from jarvis_host.cli import doctor
from jarvis_host.toolprogram import (
    CRASHES,
    DEEPEST,
    NAME,
    PROTOCOL,
    ToolProgram,
    UnsendableError,
    Waiting,
    check,
    problem,
)

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterator, Mapping

    from scripted_program import Make


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    with scripts(tmp_path, monkeypatch) as make:
        yield make


_CRASH = "hear()\n"  # and the script ends without an answer
_SILENT = "while True: hear()\n"
PYTHON = ToolsConfig.without_program()


def _ask(
    link: ToolProgram,
    name: str = "x",
    *,
    within: float = 5.0,
    setting: dict[str, Any] | None = None,
    stopped: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    return link.call(name, {"a": 1}, session="s", within=within, setting=setting, stopped=stopped)


# --- the program ----------------------------------------------------------------------------------


def test_a_call_is_answered_and_the_program_starts_once(program: Make) -> None:
    script = program(
        "while True:\n    call = hear()\n    answer(call, ok=True, name=call['name'])\n"
    )

    assert _ask(script.link, "one") == {"ok": True, "name": "one"}
    with logfiles.request_labels(channel="web", source="typed", request="0f3c5a7e"):
        assert _ask(script.link, "two", setting={"b": 2}) == {"ok": True, "name": "two"}
    assert script.starts == 1
    hello, first, second = script.told
    assert hello["versions"] == [PROTOCOL]
    assert hello["log_level"] in logline.LEVELS
    assert (first["request"], second["request"]) == ("", "0f3c5a7e")  # for its log lines
    assert Path(hello["certificates"]).is_file()
    assert second["args"] == {"a": 1}
    assert (second["session"], second["setting"]) == ("s", {"b": 2})


def test_a_call_says_that_its_request_has_ended_already(program: Make) -> None:
    # A `stop` that follows the call can come after a fast program has closed the window.
    script = program(
        "while True:\n    call = hear()\n    if 'name' in call: answer(call, ok=True)\n"
    )

    for stopped in (None, lambda: False, lambda: True):
        assert _ask(script.link, stopped=stopped) == {"ok": True}

    calls = [said for said in script.told if said["type"] == "tool_call"]
    assert [call["stopped"] for call in calls] == [False, False, True]


def test_the_program_gets_only_the_way_to_systemd_and_where_the_users_folders_are(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in hostprogram.SESSION:  # it runs videos' programs in scopes of the user's
        monkeypatch.setenv(name, "/nonexistent")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("JARVIS_TEST_SECRET", "x")
    monkeypatch.setenv("XDG_CONFIG_HOME", "not/whole")  # is no folder: the usual one holds
    script = program(
        "answer(hear(), env=dict(os.environ), cwd=os.getcwd(), files=os.listdir('/proc/self/fd'))\n"
    )

    said = _ask(script.link)

    assert said is not None
    env = said["env"]
    env.pop("LC_CTYPE", None)  # Python's own, in the script
    home = Path.home()
    assert env == dict.fromkeys(hostprogram.SESSION, "/nonexistent") | {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(paths.xdg_data_home()),
        "XDG_STATE_HOME": str(paths.xdg_state_home()),
    }
    assert {*env} == {*hostprogram.SESSION, *hostprogram.FOLDERS}
    assert said["cwd"] == "/"
    # The socket, its errors, nowhere for output, and the listing itself; Python opens the script.
    assert len(said["files"]) <= 5


def test_a_conversation_that_ends_while_the_program_starts_does_not_block_it(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its last object may be collected at any moment, in the thread that is starting the program.
    script = program(_CRASH)
    assert _ask(script.link) == {}
    start = hostprogram.start

    def start_and_forget(
        path: Path, theirs: socket.socket, *, session: bool, also: Mapping[str, str]
    ) -> hostprogram.Process:
        script.link.forget("s")
        return start(path, theirs, session=session, also=also)

    monkeypatch.setattr(hostprogram, "start", start_and_forget)
    again = threading.Thread(target=_ask, args=(script.link,), daemon=True)
    again.start()
    again.join(5)

    assert not again.is_alive()
    assert script.starts == 2


def test_calls_side_by_side_each_get_their_own_answer(program: Make) -> None:
    script = program(
        "one, two = hear(), hear()\n"
        "answer(two, name=two['name'])\nanswer(one, name=one['name'])\nhear()\n"
    )
    said: dict[str, Any] = {}
    calls = [
        threading.Thread(target=lambda name=name: said.update({name: _ask(script.link, name)}))
        for name in ("a", "b")
    ]
    for call in calls:
        call.start()
    for call in calls:
        call.join(5)

    assert said == {"a": {"name": "a"}, "b": {"name": "b"}}


def test_a_missing_program_and_one_of_another_version_are_named(
    program: Make, tmp_path: Path
) -> None:
    assert "no program" in problem(tmp_path / "nothing")
    old = program(_SILENT, version=f"{NAME} 0 protocol {PROTOCOL + 1}")
    assert "another version" in problem(old.path)
    other = program(_SILENT, version="something else")
    assert "another version" in problem(other.path)
    broken = tmp_path / "broken"
    broken.write_text("not a program", encoding="utf-8")
    assert "does not run" in problem(broken)
    assert not problem(program(_SILENT).path)

    for path in (tmp_path / "nothing", old.path):
        assert _ask(ToolProgram(path)) is None
    assert old.starts == 0


def test_a_program_that_crashes_is_started_again_until_it_does_so_too_often(
    program: Make,
) -> None:
    script = program(_CRASH)

    said = [_ask(script.link) for _ in range(CRASHES + 3)]

    assert said == [{}] * CRASHES + [None] * 3  # it had the first ones, and never the others
    assert script.starts == CRASHES


def test_a_program_that_crashed_too_often_is_tried_again_after_a_while(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = program(_CRASH)
    assert [_ask(script.link) for _ in range(CRASHES + 1)] == [{}] * CRASHES + [None]

    now = time.monotonic()
    later = now + toolprogram.AGAIN_S + 1
    monkeypatch.setattr(toolprogram, "time", SimpleNamespace(monotonic=lambda: later))
    assert _ask(script.link) == {}
    assert script.starts == CRASHES + 1


def test_a_start_that_failed_once_does_not_end_the_tools_for_good(
    program: Make, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    script = program("while True:\n    call = hear()\n    answer(call, ok=True)\n")
    start = hostprogram.start

    def fails(*_args: object, **_named: object) -> hostprogram.Process:
        raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN))

    monkeypatch.setattr(hostprogram, "start", fails)
    assert _ask(script.link) is None
    now = time.monotonic()
    later = [now + toolprogram.AGAIN_S + 1]
    monkeypatch.setattr(toolprogram, "time", SimpleNamespace(monotonic=lambda: later[0]))
    assert _ask(script.link) is None
    assert len([said for said in caplog.messages if "is not used for now" in said]) == 1

    monkeypatch.setattr(hostprogram, "start", start)
    assert _ask(script.link) is None  # not at every call
    later[0] += toolprogram.AGAIN_S + 1
    assert _ask(script.link) == {"ok": True}


def test_every_call_that_waits_learns_of_a_crash(program: Make) -> None:
    script = program("hear(); hear()\n")
    said: list[object] = []
    calls = [
        threading.Thread(target=lambda: said.append(_ask(script.link, within=30.0)))
        for _ in range(2)
    ]
    started = time.monotonic()
    for call in calls:
        call.start()
    for call in calls:
        call.join(10)

    assert said == [{}, {}]
    assert time.monotonic() - started < 10


def test_a_call_past_its_time_is_cancelled_and_not_asked_for_again(program: Make) -> None:
    script = program(_SILENT)

    with pytest.raises(TimeoutError):
        _ask(script.link, within=0.3)

    until = time.monotonic() + 5
    while len(script.told) < 3 and time.monotonic() < until:
        time.sleep(0.01)  # it is ended behind the call's back, and writes down what it was told
    call, cancel = script.told[1:]
    assert cancel == {"type": "cancel", "id": call["id"]}


def test_a_program_that_hangs_is_replaced(program: Make) -> None:
    script = program(
        "said = os.path.join(os.path.dirname(sys.argv[0]), 'said')\n"
        "if open(said).read().count('started') > 1: answer(hear(), ok=True)\n"
        "while True: time.sleep(9)\n"
    )

    with pytest.raises(TimeoutError):
        _ask(script.link, within=0.3)

    assert _ask(script.link) == {"ok": True}
    assert script.starts == 2


def test_a_program_that_stopped_reading_blocks_no_call(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(toolprogram, "SEND_S", 0.2)
    script = program("while True: time.sleep(9)\n")
    text = "x" * 250_000  # more than the socket holds

    for _ in range(2):
        assert script.link.call("x", {"a": text}, session="s", within=5.0) is None

    assert script.starts == 2  # each time a new one


def test_a_call_that_only_reads_is_left_when_it_is_stopped_and_the_program_goes_on(
    program: Make,
) -> None:
    script = program("""
        hear()
        hear()  # that nobody waits for it
        answer(hear(), ok=True)
        while True: hear()
    """)
    began = time.monotonic()

    with pytest.raises(OperationStoppedError):
        script.link.call("x", {}, session="s", within=60.0, stopped=lambda: True, only_reads=True)

    assert time.monotonic() - began < 5
    assert _ask(script.link) == {"ok": True}
    assert script.starts == 1


def test_closing_leaves_no_program_behind(
    program: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(toolprogram, "SEND_S", 0.2)
    script = program(f"""
        with open({str(tmp_path / "pids")!r}, "a") as pids: pids.write(f"{{os.getpid()}} ")
        while True: time.sleep(9)
    """)
    for _ in range(2):  # neither reads nor ends, so each is given up for the next
        assert script.link.call("x", {"a": "x" * 250_000}, session="s", within=5.0) is None

    script.link.close()

    pids = (tmp_path / "pids").read_text(encoding="utf-8").split()
    assert len(pids) == 2
    assert not [pid for pid in pids if Path(f"/proc/{pid}").exists()]


def test_a_line_longer_than_the_program_reads_is_not_sent(program: Make) -> None:
    script = program("while True: answer(hear(), ok=True)\n")
    address = "http://public.example/" + "x" * toolprogram.LONGEST_LINE

    assert script.link.call("fetch", {"url": address}, session="s", within=5.0) is None

    assert _ask(script.link) == {"ok": True}
    assert script.starts == 1


def _nested(deep: int) -> object:
    return json.loads("[" * deep + "]" * deep)


# As `json.loads` reads them from what a client sent.
_UNREADABLE = {
    "nan": json.loads("NaN"),
    "infinity": json.loads("[1, -Infinity]"),
    "beyond a double": json.loads('{"b": 1e400}'),
    "an integer beyond a double": json.loads("9" * 400),
    "deep": _nested(DEEPEST - 1),  # the line and its `args` are around it
    "very deep": _nested(900),
    "half a character": "\ud800",
    "long": "x" * toolprogram.LONGEST_LINE,
    "a field without a number": {json.loads("NaN"): 1},
}


@pytest.mark.parametrize("value", _UNREADABLE.values(), ids=_UNREADABLE)
def test_what_the_program_cannot_read_is_not_sent_and_disturbs_no_other_call(
    program: Make, value: object, caplog: pytest.LogCaptureFixture
) -> None:
    script = program("""
        first = hear()
        call = hear()
        answer(call, name=call['name'])
        answer(first, name=first['name'])
        hear()
    """)
    said: list[object] = []
    other = threading.Thread(target=lambda: said.append(_ask(script.link, "first")))
    other.start()
    until = time.monotonic() + 5
    while len(script.told) < 2 and time.monotonic() < until:
        time.sleep(0.01)

    for _ in range(CRASHES + 1):
        assert script.link.call("bad", {"a": value}, session="s", within=5.0) is None
    with pytest.raises(UnsendableError):
        check({"a": value})

    assert _ask(script.link, "good") == {"name": "good"}
    other.join(5)
    assert said == [{"name": "first"}]
    assert script.starts == 1
    assert [line["name"] for line in script.told[1:]] == ["first", "good"]
    assert [record.levelname for record in caplog.records] == ["WARNING"] * (CRASHES + 1)


@pytest.mark.parametrize("value", [_nested(DEEPEST - 2), 1.7976931348623157e308, -(10**308), None])
def test_what_the_program_can_just_read_is_sent(program: Make, value: object) -> None:
    script = program("call = hear()\nanswer(call, args=call['args'])\n")

    check({"a": value})
    assert script.link.call("x", {"a": value}, session="s", within=5.0) == {"args": {"a": value}}


def test_a_call_ends_when_what_it_asked_back_cannot_be_sent(program: Make) -> None:
    script = program("""
        call = hear()
        say(type='hear', request='', id=call['id'], piece={})
        cancel = hear()
        while True:
            call = hear()
            answer(call, told=cancel)
    """)

    def back(_said: dict[str, Any]) -> dict[str, Any]:
        return {"words": "\ud800"}

    # As after a crash: what it had done until then is not known.
    assert script.link.call("x", {}, session="s", within=5.0, back=back) == {}
    assert _ask(script.link) == {"told": {"type": "cancel", "id": "1"}}
    assert script.starts == 1


def test_a_call_the_program_could_not_read_is_as_one_it_does_not_take(
    program: Make, caplog: pytest.LogCaptureFixture
) -> None:
    script = program("""
        call = hear()
        say(type='tool_result', id=call['id'], result=None, error='unreadable')
        hear()
    """)

    assert _ask(script.link) is None

    (record,) = caplog.records
    assert record.__dict__["event"] == "tools.line.unread"
    assert record.__dict__["fields"] == {"tool": "x", "error": "unreadable"}


@pytest.mark.parametrize(
    "said",
    [
        "what",
        "[]",
        '["id", "1"]',
        '{"id": 1}',
        '{"result": {"x": "y", "id": "1"}, NaN}',
        '}{{"id": "1"',
        '{"id": "1',
    ],
)
def test_an_unreadable_answer_to_nobody_ends_the_program(program: Make, said: str) -> None:
    script = program(f"hear()\nlink.sendall({said.encode()!r} + b'\\n')\nhear()\n")

    assert _ask(script.link) == {}
    assert script.link.pid == 0


# Of the call 1, with what a page can hold: another call's number.
_OTHER = r'"a \", \"id\": \"2", "b": {"x": "y", "id": "2"}'


@pytest.mark.parametrize(
    "said",
    [
        b'{"type": "tool_result", "id": "1"}',
        b'{"id": "1"}',
        b'{"id": "1", "type": "tool_result", "result": {"text": "cut off',
        f'{{"result": {{"a": {_OTHER}, "c": [nan]}}, "id": "1"}}'.encode(),
        b'{"result": "\\\\", "id": "1", "text": "\xff"}',
        b'{"id": "1", "result": ' + b"[" * 100_000 + b"]" * 100_000 + b"}",
    ],
    ids=["no result", "no type", "cut off", "another within", "no text", "very deep"],
)
def test_an_unreadable_answer_ends_only_its_call(
    program: Make, said: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    script = program(f"""
        first = hear()
        second = hear()
        link.sendall({said!r} + b"\\n")
        cancel = hear()
        answer(second, told=cancel)
        while True: answer(hear(), ok=True)
    """)
    answers: dict[str, object] = {}

    def ask(name: str) -> None:
        answers[name] = _ask(script.link, name, within=20.0)

    calls = [threading.Thread(target=ask, args=(name,)) for name in ("first", "second")]
    until = time.monotonic() + 10
    for sent, call in enumerate(calls, start=2):  # the hello, and each call
        call.start()
        while len(script.told) < sent and time.monotonic() < until:
            time.sleep(0.01)
    for call in calls:
        call.join(10)

    # As after a crash for the one, and the program is told; nothing happened to the other.
    assert answers == {"first": {}, "second": {"told": {"type": "cancel", "id": "1"}}}
    assert _ask(script.link) == {"ok": True}
    assert script.starts == 1
    # Another test's program may say only now that it ended.
    unread = [r.__dict__ for r in caplog.records if r.__dict__.get("event") == "tools.line.unread"]
    assert len(unread) == 1
    assert "cut off" not in str(unread)


@pytest.mark.parametrize("then", [r"link.sendall(b'\n'); hear()", "sys.exit()"])
def test_a_long_line_without_its_end_is_looked_through_quickly(program: Make, then: str) -> None:
    line = r"""b'{"a": "' + b'\\"' * 500_000 + b"\\" """
    script = program(f"hear()\nlink.sendall({line})\n{then}\n")
    started = time.monotonic()

    assert _ask(script.link, within=60.0) == {}

    assert time.monotonic() - started < 10


# --- the setting ----------------------------------------------------------------------------------


def test_the_settings_say_which_program_is_used(tmp_path: Path) -> None:
    named = ToolsConfig(program=str(tmp_path / "mine"))
    assert toolprogram.chosen(named) == tmp_path / "mine"
    assert toolprogram.chosen(ToolsConfig()) == toolprogram.BUILT


def test_the_doctor_says_whether_the_chosen_program_can_be_used(program: Make) -> None:
    script = program(_SILENT)
    config = Config(tools=PYTHON.model_copy(update={"program": str(script.path)}))
    always = (
        "web tools, what of a page is told, videos, files, windows and programs, long-term "
        "memory, commands, processes, artifacts, documents, sums, reminders, guides, facts about "
        "Jarvis and switching"
    )

    assert doctor.tools_program_check(config) == (
        [(True, f"the Rust program for {always}", "")],
        [],
    )
    both = config.model_copy(update={"tools": config.tools.model_copy(update={"spotify": "rust"})})
    (((_, what, _),), _) = doctor.tools_program_check(both)
    assert what == f"the Rust program for {always.replace('told, ', 'told, Spotify, ')}"
    script.path.write_text("not a program", encoding="utf-8")
    ((ok, what, fix),), _ = doctor.tools_program_check(config)
    assert not ok
    assert "does not run, so none of these tools work" in what
    assert "cargo build" in fix
    script.path.unlink()
    ((ok, what, fix),), notes = doctor.tools_program_check(config)
    assert (ok, notes) == (False, [])
    assert "there is no program at" in what
    assert "cargo build" in fix


def test_the_doctor_fails_without_the_program_that_decides_about_calls(program: Make) -> None:
    script = program("")
    tools = ToolsConfig(gate="rust", program=str(script.path))
    decides = "the Rust program that decides about tool calls"
    assert doctor.gate_program_check(Config(tools=tools)) == ([(True, decides, "")], [])
    script.path.unlink()
    ((ok, what, fix),), notes = doctor.gate_program_check(Config(tools=tools))
    assert (ok, notes) == (False, [])
    assert what.startswith(f"{decides}: there is no program at ")
    assert what.endswith(", so Jarvis makes no tool call")
    assert "cargo build" in fix
    asked = tools.model_copy(update={"gate": "compare"})
    assert doctor.gate_program_check(Config(tools=asked)) == ([], [])


def test_a_program_that_was_given_up_is_used_once_it_is_built_again(
    program: Make, caplog: pytest.LogCaptureFixture
) -> None:
    script = program("while True:\n    call = hear()\n    answer(call, ok=True)\n")
    good = script.path.read_text(encoding="utf-8")
    script.path.write_text(good.replace(VERSION, f"{NAME} 0 protocol 0"), encoding="utf-8")

    assert script.link.call("x", {}, session="s", within=5.0) is None
    assert script.link.call("x", {}, session="s", within=5.0) is None
    script.path.write_text(good, encoding="utf-8")

    assert script.link.call("x", {}, session="s", within=5.0) == {"ok": True}
    assert len([said for said in caplog.messages if "is not used for now" in said]) == 1
    assert str(script.path) not in caplog.text


def test_the_program_is_named_by_a_whole_path() -> None:
    with pytest.raises(ValueError, match="whole path"):
        ToolsConfig(program="jarvis-tools")


@pytest.mark.parametrize(("named", "level"), [(False, "INFO"), (True, "ERROR")])
def test_a_program_that_was_never_built_is_no_error_unless_the_settings_name_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    named: bool,
    level: str,
) -> None:
    absent = tmp_path / "jarvis-tools"
    monkeypatch.setattr(toolprogram, "BUILT", tmp_path / "other" if named else absent)
    caplog.set_level("INFO", "jarvis_host.toolprogram")

    assert toolprogram.ToolProgram(absent).call("x", {}, session="s", within=5.0) is None

    (said,) = (record for record in caplog.records if "is not used for now" in record.message)
    assert said.levelname == level


def test_the_doctor_knows_every_tool_that_can_run_in_the_program() -> None:
    """A new one belongs in `tools_of` of `contracts/doctor.json`."""
    named = [key for key, _ in contract.doctor()["tools_of"]]

    # `gate` judges the tools and is none; `program` is where the program lies.
    switches = ToolsConfig.model_fields.keys() - {"gate", "program"}
    assert set(named) == switches | set(config_migrate.RETIRED["tools"])


def test_an_answer_at_the_last_moment_gives_the_program_its_time_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()
    waiting = Waiting(answers, time.monotonic() - 1, None, within=30.0)
    waiting.begins()
    ending: list[threading.Thread] = []

    def ends_now() -> float:
        if not ending:  # the question is answered while the time that is left is worked out
            ending.append(thread := threading.Thread(target=waiting.ends))
            thread.start()
            thread.join(0.2)
            threading.Timer(0.5, answers.put, [{"type": "tool_result"}]).start()
        return time.monotonic()

    monkeypatch.setattr(toolprogram, "time", SimpleNamespace(monotonic=ends_now))
    assert waiting.next(lambda: None) == {"type": "tool_result"}
