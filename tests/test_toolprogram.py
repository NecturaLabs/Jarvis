"""The Rust tool program's other end: how it is started, and what holds when it fails.

A small script stands in for the program, so nothing here needs it built. What the program itself
does is tested in `host-rs`, and with the web tools' own tests through `rust_web_plugin`.
"""

import json
import queue
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from scripted_program import VERSION, scripts

from jarvis import config_migrate, contract, logfiles, logline, paths
from jarvis.config import Config, OwnerConfig, ToolsConfig, WeatherConfig
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    request_scope,
)
from jarvis.web.page import READ_LIMIT_S, REFUSED_EARLIER, PageError, PageReader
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
from jarvis_host.web.arctic import (
    REQUEST_GAP_S,
    SHORT_BUSY_S,
    ArcticShift,
    RedditBusyError,
    RedditUnavailableError,
)
from jarvis_host.web.openmeteo import OpenMeteo
from jarvis_host.web.ops import Clients, WebOps
from jarvis_host.web.rustclients import (
    RustArchive,
    RustPages,
    RustSearch,
    RustTools,
    chosen_clients,
)
from jarvis_host.web.searxng import SearchUnavailableError, Searxng

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterator

    from scripted_program import Make, Scripted

    from jarvis.operations import Result

U = "http://public.example/"


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    with scripts(tmp_path, monkeypatch) as make:
        yield make


_CRASH = "hear()\n"  # and the script ends without an answer
_SILENT = "while True: hear()\n"
PYTHON = ToolsConfig.without_program()


class _Web:
    """The network Python's own clients reach: `answers` by address, and what was asked."""

    def __init__(self, **answers: httpx.Response) -> None:
        super().__init__()
        self.answers = answers
        self.asked: list[str] = []

    def client(self) -> httpx.Client:
        def answer(request: httpx.Request) -> httpx.Response:
            self.asked.append(str(request.url))
            name = request.url.path.strip("/") or "start"
            return self.answers.get(name, httpx.Response(200, json={"data": []}))

        return httpx.Client(transport=httpx.MockTransport(answer))


def _text(body: str) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/plain"}, content=iter([body.encode()])
    )


def _to(address: str) -> httpx.Response:
    return httpx.Response(302, headers={"location": address})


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
        path: Path, theirs: socket.socket, *, session: bool
    ) -> hostprogram.Process:
        script.link.forget("s")
        return start(path, theirs, session=session)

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


def test_the_web_tools_leave_a_call_once_nobody_waits_for_it(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = program("""
        while True: hear()
    """)
    monkeypatch.setattr(toolprogram, "shared", lambda _path: script.link)
    http = _Web().client()
    python = Clients(
        search=Searxng("http://127.0.0.1:9", http),
        weather=OpenMeteo(http),
        reddit=ArcticShift(http),
        pages=PageReader(http),
    )
    clients = chosen_clients(Config(), python, lambda: True)
    began = time.monotonic()

    for ask in (
        lambda: clients.search.find("tides", limit=3),
        lambda: clients.reddit.posts(["abc123"]),
        lambda: clients.pages.read("https://tides.example/"),
    ):
        with pytest.raises(OperationStoppedError):
            ask()

    assert time.monotonic() - began < 5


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
    address = U + "x" * toolprogram.LONGEST_LINE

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


# --- the web tools when it fails ------------------------------------------------------------------


def _pages(script: Scripted, web: _Web, clock: Callable[[], float] = time.monotonic) -> RustPages:
    return RustPages(RustTools(script.link), web.client, clock=clock)


def _redirects(*to: str) -> str:
    """Return a script that asks about each redirect, then ends without an answer."""
    lines = ["call = hear()"]
    lines += [
        f"say(type='redirect', request='s', id=call['id'], url={url!r}); hear()" for url in to
    ]
    return "\n".join(lines) + "\n"


def test_python_reads_a_page_the_program_crashed_on(program: Make) -> None:
    web = _Web(start=_text("hello"))

    assert _pages(program(_CRASH), web).read(U).text == "hello"
    assert web.asked == [U]


def test_python_goes_on_from_the_last_redirect(program: Make) -> None:
    web = _Web(three=_text("hello"))
    script = program(_redirects(U + "two", U + "three"))

    page = _pages(script, web).read(U)

    assert (page.text, page.url) == ("hello", U + "three")
    assert web.asked == [U + "three"]


def test_python_follows_only_the_redirects_that_are_left(program: Make) -> None:
    web = _Web(**{str(n): _to(f"/{n + 1}") for n in range(20)})
    script = program(_redirects(U + "a", U + "b", U + "0"))

    with pytest.raises(PageError, match="too many times"):
        _pages(script, web).read(U)

    assert web.asked == [U + "0", U + "1", U + "2"]  # six addresses in all, as ever


def test_python_has_only_the_time_that_is_left(program: Make) -> None:
    web = _Web(start=_text("hello"))
    times = iter([0.0])
    pages = _pages(program(_CRASH), web, clock=lambda: next(times, READ_LIMIT_S + 1))

    with pytest.raises(PageError, match="too long"):
        pages.read(U)

    assert web.asked == []


def test_an_address_the_program_refused_is_not_tried_again(program: Make) -> None:
    web = _Web(start=_text("the router's page"))
    script = program(
        "answer(hear(), ok=False, text=\"that site can't be reached from here\", status=0, url='',"
        " no_shared_tls=False)\n"
    )

    with pytest.raises(PageError, match="can't be reached"):
        _pages(script, web).read(U)

    assert web.asked == []


def test_a_redirect_that_was_refused_is_final_whatever_becomes_of_the_program(
    program: Make,
) -> None:
    web = _Web(there=_text("hello"))
    refused = U + "there"

    with pytest.raises(PageError) as said:
        _pages(program(_redirects(refused)), web).read(U, refuse=refused.__eq__)

    assert (str(said.value), said.value.url) == (REFUSED_EARLIER, refused)
    assert web.asked == []


@pytest.mark.parametrize("url", ["http://public.example:8080/", "file:///etc/passwd"])
def test_a_redirect_that_may_not_be_opened_is_refused_here_too(program: Make, url: str) -> None:
    web = _Web()
    script = program(_redirects(url))

    with pytest.raises(PageError):
        _pages(script, web).read(U)

    assert web.asked == []
    assert script.told[-1] == {"type": "redirect", "id": script.told[1]["id"], "go": False}


def test_a_page_with_encryption_the_program_does_not_know_is_read_by_python(
    program: Make,
) -> None:
    web = _Web(start=_text("old but public"))
    script = program(
        "answer(hear(), ok=False, text='x', status=0, url='', no_shared_tls=True)\nhear()\n"
    )

    assert _pages(script, web).read(U).text == "old but public"


def _archive(script: Scripted, web: _Web) -> tuple[RustArchive, list[float], list[float]]:
    """Return the archive on a clock that only its own waits move, and those waits."""
    now, waits = [1000.0], list[float]()

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    archive = RustArchive(
        RustTools(script.link), web.client, clock=lambda: now[0], sleep=sleep, gap=REQUEST_GAP_S
    )
    return archive, now, waits


def test_python_keeps_the_archives_pace_after_a_crash(program: Make) -> None:
    web = _Web()
    archive, _, waits = _archive(program(_CRASH), web)

    assert archive.posts(["abc"]) == {}

    # The program may just have been told to wait, for as long as is ever waited here.
    assert waits == [SHORT_BUSY_S]
    assert len(web.asked) == 1


def test_a_program_that_never_ran_holds_nothing_back(program: Make) -> None:
    web = _Web()
    script = program(_CRASH)
    script.path.unlink()
    archive, now, waits = _archive(script, web)

    for post in ("abc", "def"):
        assert archive.posts([post]) == {}
        now[0] += 60

    assert waits == []
    assert len(web.asked) == 2


@pytest.mark.parametrize("name", ["search", "weather", "reddit"])
def test_a_crash_after_a_while_is_a_failed_call(
    program: Make, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # Python would begin again with all of its own time, on top of what the program took.
    monkeypatch.setattr("jarvis_host.web.rustclients.AGAIN_S", 0.2)
    web = _Web()
    script = program("hear()\ntime.sleep(0.4)\n")
    archive, _, waits = _archive(script, web)

    tools = RustTools(script.link)
    calls: dict[str, Callable[[], object]] = {
        "search": lambda: RustSearch("http://127.0.0.1:9", tools).find("x", limit=1),
        "weather": lambda: tools.answer("weather", {}, Config(), datetime.now(tz=UTC)),
        "reddit": lambda: archive.posts(["abc"]),
    }

    with pytest.raises((SearchUnavailableError, OperationError, RedditUnavailableError)):
        calls[name]()

    assert web.asked == []
    if name == "reddit":
        script.path.write_text("", encoding="utf-8")
        script.link.close()
        archive.top_comments("abc", 1)  # another look-up of the same archive
        assert waits == [SHORT_BUSY_S]


def test_a_failed_search_still_says_which_engines_answered(
    program: Make, caplog: pytest.LogCaptureFixture
) -> None:
    script = program(
        "answer(hear(), ok=False, text='refused', origin='web',"
        " engines={'answered': [], 'silent': ['one']})\nhear()\n"
    )

    with caplog.at_level("INFO"), pytest.raises(SearchUnavailableError, match="refused"):
        RustSearch("http://127.0.0.1:9", RustTools(script.link)).find("x", limit=1)

    assert "did not answer one" in caplog.text


def test_python_leaves_a_busy_archive_alone_after_a_crash(program: Make) -> None:
    web = _Web()
    script = program(
        "answer(hear(), ok=False, text='busy', busy=20.0, left=20.0, why='', pause=0.5)\nhear()\n"
    )
    archive, now, _ = _archive(script, web)

    with pytest.raises(RedditBusyError, match="about 20 seconds"):
        archive.posts(["abc"])
    now[0] += 19
    with pytest.raises(RedditBusyError, match="about 1 seconds"):
        archive.posts(["abc"])  # the script ended at this call
    assert web.asked == []
    now[0] += 1
    script.path.write_text("", encoding="utf-8")
    assert archive.posts(["abc"]) == {}
    assert len(web.asked) == 1


def test_the_program_is_told_what_python_knows_of_the_archive(program: Make) -> None:
    script = program(
        "answer(hear(), ok=False, text='down', busy=None, left=12.0, why='down', pause=0.4)\n"
        "answer(hear(), ok=True, found=[], pause=0.5)\nhear()\n"
    )
    archive, _, _ = _archive(script, _Web())

    with pytest.raises(RedditUnavailableError):
        archive.posts(["abc"])
    archive.posts(["abc"])

    first, second = (call["args"] for call in script.told[1:3])
    assert first["left_alone"] == {"seconds": 0.0, "why": ""}
    assert first["pause"] == 0
    assert second["left_alone"] == {"seconds": 12.0, "why": "down"}
    assert second["pause"] == pytest.approx(0.4)


def test_a_thread_read_before_a_crash_is_not_asked_for_again(program: Make) -> None:
    web = _Web()
    comment = {"score": 3, "body": "good"}
    script = program(f"answer(hear(), ok=True, found=[{comment}], pause=0.5)\n")
    archive, _, _ = _archive(script, web)

    first = archive.top_comments("abc", 5)

    assert [c.body for c in first] == ["good"]
    assert archive.top_comments("abc", 5) == first
    assert web.asked == []


def test_a_silent_program_is_a_failed_call_and_nothing_is_asked_twice(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("_SEARCH_S", "_SERVICE_S"):
        monkeypatch.setattr(f"jarvis_host.web.rustclients.{name}", 0.2)
    web = _Web()
    script = program(_SILENT)
    archive, _, _ = _archive(script, web)

    with pytest.raises(SearchUnavailableError, match="isn't running"):
        RustSearch("http://127.0.0.1:9", RustTools(script.link)).find("x", limit=1)
    with pytest.raises(OperationError, match="didn't answer"):
        RustTools(script.link).answer("weather", {}, Config(), datetime.now(tz=UTC))
    with pytest.raises(RedditUnavailableError, match="didn't answer"):
        archive.posts(["abc"])
    script.path.write_text("", encoding="utf-8")
    script.link.close()
    with pytest.raises(RedditUnavailableError, match="left alone"):
        archive.posts(["abc"])  # by Python, which knows of the failure
    assert web.asked == []


def test_a_conversation_has_its_own_session_and_is_forgotten_with_its_clients(
    program: Make,
) -> None:
    script = program("while True:\n    call = hear()\n    if 'id' in call: answer(call, ok=True)\n")
    one, two = RustTools(script.link), RustTools(script.link)
    for tools in (one, two):
        tools.ask("x", {}, within=5.0)
    first, second = (call["session"] for call in script.told[1:])
    assert first != second

    del one, tools
    two.ask("x", {}, within=5.0)

    assert {"type": "forget", "session": first} in script.told
    assert {"type": "forget", "session": second} not in script.told


def test_cookies_go_with_the_conversation(program: Make) -> None:
    web = _Web(start=httpx.Response(200, headers={"set-cookie": "a=b", "content-type": "x/y"}))
    script = program(
        "while True:\n    call = hear()\n"
        "    if 'id' in call: answer(call, ok=False, text='x', no_shared_tls=True)\n"
    )
    client = web.client()
    pages = RustPages(RustTools(script.link), lambda: client)
    with pytest.raises(PageError):
        pages.read(U)
    assert dict(client.cookies) == {"a": "b"}

    pages.forget()
    script.link.close()

    assert not client.cookies
    assert script.told[-1] == {"type": "forget", "session": script.told[1]["session"]}


@pytest.mark.parametrize("name", ["time_now", "weather"])
def test_the_program_is_not_told_a_place_that_may_not_leave(program: Make, name: str) -> None:
    script = program("answer(hear(), ok=True, text='Sunny.', spoken=None, note=None)\n")
    nothing: Any = None
    tools = RustTools(script.link)
    ops = WebOps(Config(), Clients(nothing, nothing, nothing, nothing, tools=tools))
    run = next(op.run for op in ops.operations() if op.name == name)

    with request_scope(foreign=True), pytest.raises(OperationRefusedError, match="e-mail address"):
        run({"place": "someone@mail.example"})
    assert script.told == []

    with request_scope(foreign=True):
        assert run({"place": "Little Harrow"}).text == "Sunny."


def _look_ups(
    script: Scripted, web: _Web, config: Config | None = None, kept: str = ""
) -> dict[str, Callable[[dict[str, Any]], Result]]:
    """Return the tools that send the model's words, asking `script` first and then `web`."""
    http, tools = web.client(), RustTools(script.link)
    search = RustSearch("http://127.0.0.1:9", tools)
    clients = Clients(search, OpenMeteo(http), ArcticShift(http), PageReader(http), tools)
    ops = WebOps(config or Config(), clients, memories=lambda _query: [kept])
    return {
        "web_search": ops.web_search,
        "image_search": ops.image_search,
        "reddit_search": ops.reddit_search,
        "time_now": ops.time,
        "weather": ops.weather,
    }


def test_what_the_program_would_not_send_is_not_sent_from_here(program: Make) -> None:
    script = program(
        "while True:\n"
        "    answer(hear(), ok=False, refused=True, text='not sent', origin='tool', engines=None)\n"
    )
    web = _Web()

    with request_scope(foreign=False):
        for run in _look_ups(script, web).values():
            with pytest.raises(OperationRefusedError, match="not sent"):
                run({"query": "news", "place": "Little Harrow"})
    assert web.asked == []


# Answers of a program that is older, broken or wrong about what it was asked.
_NONSENSE = (
    {"ok": True, "text": 0},
    {"ok": True, "text": []},
    {"ok": False, "text": ""},
    {"ok": True, "text": "", "spoken": None, "note": None, "refused": False},
    {},
)


@pytest.mark.parametrize("said", _NONSENSE)
def test_python_checks_a_look_up_first_whatever_the_program_says(
    program: Make, said: dict[str, Any]
) -> None:
    script = program(f"while True:\n    answer(hear(), **{said})\n")
    web = _Web()
    config = Config(owner=OwnerConfig(name="Avery Quinlan", birthday="12 March"))
    runs = _look_ups(script, web, config, "The bike lock code is kept in the hallway drawer.")
    card = "4111 1111 " + "1111 1111"

    with request_scope(foreign=True):
        for query in (card, "avery quinlan", "bike lock code is kept"):
            for name in ("web_search", "image_search", "reddit_search"):
                with pytest.raises(OperationRefusedError, match="the search was not sent"):
                    runs[name]({"query": query})
        for name in ("time_now", "weather"):
            with pytest.raises(OperationRefusedError, match="not looked up"):
                runs[name]({"place": card})
    assert web.asked == []
    assert script.told == []


def test_what_is_told_of_the_owners_settings_is_what_the_tool_needs(program: Make) -> None:
    script = program("answer(hear(), ok=True, text='Sunny.', spoken=None, note=None)\n")
    config = Config(weather=WeatherConfig(place="Berlin"))
    now = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)

    said = RustTools(script.link).answer("weather", {"when": "now"}, config, now)

    assert said is not None
    assert (said.text, said.spoken) == ("Sunny.", "")
    assert script.told[1]["setting"] == {
        "now": round(now.timestamp() * 1_000_000),
        "ahead": 0,
        "twelve_hour": config.clock.twelve_hour,
        "home": {"place": "Berlin", "point": None},
        "temperature_unit": config.weather.temperature_unit,
        "wind_unit": config.weather.wind_unit,
        "outside": True,  # outside any request it counts as read
    }


@pytest.mark.parametrize("foreign", [False, True])
def test_the_program_is_told_whether_text_from_outside_was_read(
    program: Make, *, foreign: bool
) -> None:
    script = program("answer(hear(), ok=True, text='Sunny.', spoken=None, note=None)\n")
    now = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)

    with request_scope(foreign=foreign):
        RustTools(script.link).answer("weather", {"when": "now"}, Config(), now)

    assert script.told[1]["setting"]["outside"] is foreign


# --- the setting ----------------------------------------------------------------------------------


def test_the_program_is_the_default_and_python_alone_is_chosen_by_name(tmp_path: Path) -> None:
    http = _Web().client()
    python = Clients(
        search=Searxng("http://127.0.0.1:9", http),
        weather=OpenMeteo(http),
        reddit=ArcticShift(http),
        pages=PageReader(http),
    )
    assert Config().tools.web == "rust"
    alone = Config(tools=ToolsConfig(web="python", spotify="python"))
    assert chosen_clients(alone, python) is python
    config = Config(tools=ToolsConfig(program=str(tmp_path / "mine")))

    clients = chosen_clients(config, python)

    assert isinstance(clients.pages, RustPages)
    assert isinstance(clients.search, RustSearch)
    assert isinstance(clients.reddit, RustArchive)
    assert clients.tools is not None
    assert toolprogram.chosen(config.tools) == tmp_path / "mine"
    assert toolprogram.chosen(ToolsConfig()) == toolprogram.BUILT


def test_the_doctor_says_whether_the_chosen_program_can_be_used(program: Make) -> None:
    script = program(_SILENT)
    config = Config(tools=PYTHON.model_copy(update={"web": "rust", "program": str(script.path)}))
    always = (
        "videos, files, windows and programs, long-term memory, commands, processes, artifacts, "
        "documents, sums, reminders, guides and facts about Jarvis"
    )

    assert doctor.tools_program_check(config) == (
        [(True, f"the Rust program for web tools, {always}", "")],
        [],
    )
    both = config.model_copy(update={"tools": config.tools.model_copy(update={"spotify": "rust"})})
    (((_, what, _),), _) = doctor.tools_program_check(both)
    assert what == f"the Rust program for web tools, Spotify, {always}"
    alone = Config(tools=PYTHON.model_copy(update={"program": str(script.path)}))
    assert doctor.tools_program_check(alone)[0] == [(True, f"the Rust program for {always}", "")]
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
    assert len([said for said in caplog.messages if "is not used until" in said]) == 1
    assert str(script.path) not in caplog.text


def test_the_program_is_named_by_a_whole_path() -> None:
    with pytest.raises(ValueError, match="whole path"):
        ToolsConfig(program="jarvis-tools")


def test_the_chosen_program_missing_leaves_python_answering(tmp_path: Path) -> None:
    web = _Web(start=_text("hello"))
    tools = RustTools(ToolProgram(tmp_path / "missing"))

    assert RustPages(tools, web.client).read(U).text == "hello"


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

    (said,) = (record for record in caplog.records if "is not used until" in record.message)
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
