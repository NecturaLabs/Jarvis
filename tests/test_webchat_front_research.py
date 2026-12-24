"""The look-ups of computers through the Rust program, beside the Python server alone.

The model server is a stand-in on loopback and nothing asks the web: searches and pages are
stand-ins, too, that keep what they were asked.
"""

import json
import logging
import os
import signal
import socket
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from ctl_cases import keep_file
from front_program import needs_program
from front_sides import alike_lines
from looked_up import needs_program as needs_relayed
from stand_in_web import LISTED, web_of
from test_webchat_front_calls import Pair, model_pair
from test_webchat_front_gateway import ask, sign_in
from waiting import wait_until

from jarvis import contract, logfiles
from jarvis_host.toolprogram import ToolProgram
from jarvis_host.webchat import filterswitch, front_reader
from jarvis_host.webchat.gateway import COMPLETIONS
from jarvis_host.webchat.gateway_filter import LookupFilter
from jarvis_host.webchat.gateway_research import ResearchGateway

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis.config import ToolsConfig

PROGRAM = os.environ.get("JARVIS_TOOLS_PROGRAM", "")
pytestmark = [
    needs_program,
    needs_relayed,
    pytest.mark.skipif(not PROGRAM, reason="needs a build of jarvis-tools for the filters"),
]
SEARCH, READ = "/gateway/v1/web/search", "/gateway/v1/web/read"
THREADS, THREAD = "/gateway/v1/reddit/search", "/gateway/v1/reddit/read"
SAID, FAILED = contract.TEXTS["look_up"], contract.TEXTS["web_failure"]
KEY = "ghp_" + "x7K9mQ2vR4tY8wZ1" * 2 + "Ab3d"


@dataclass
class Web:
    """What left for the web, what the model was asked to judge, and how it answers."""

    left: list[str] = field(default_factory=list)
    judged: list[dict[str, Any]] = field(default_factory=list)
    says: Callable[[str], str | int] = lambda sent: "violence" if "bad" in sent else "allow"
    waits: Callable[[], object] = lambda: None  # before what left gets an answer

    def leaves(self, what: str) -> None:
        """Hear of what left."""
        self.left.append(what)
        self.waits()

    def judge(self, body: dict[str, Any]) -> tuple[int, bytes] | None:
        """Answer the question of the filters."""
        tools = body.get("tools") or [{}]
        if tools[0].get("function", {}).get("name") != "verdict":
            return None
        self.judged.append(body)
        said = self.says(json.loads(body["messages"][1]["content"])["requests"][0]["sends"])
        if isinstance(said, int):
            return said, b"{}"
        call = {"name": "verdict", "arguments": json.dumps({"verdict": said})}
        message = {"role": "assistant", "content": None, "tool_calls": [{"function": call}]}
        return 200, json.dumps({"choices": [{"message": message}]}).encode()


@dataclass
class Two:
    """The Python server alone and the one behind the program, each with what left from it."""

    pairs: tuple[Pair, Pair]
    webs: tuple[Web, Web]
    reader: dict[str, Any]  # what the program was told to start its reader with

    def same(self, path: str, body: object, who: str = "tester") -> str:
        """Ask both, and return the one reply once all of it is the same, and all that left."""
        replies = [self.one(at, path, body, who) for at in (0, 1)]
        assert replies[1] == replies[0], body
        python, rust = self.webs
        assert rust.left == python.left
        assert rust.judged == python.judged
        assert not self.pairs[1].side.handed_on
        return replies[1]

    def one(self, at: int, path: str, body: object, who: str = "tester") -> str:
        """Ask one of the two."""
        side = self.pairs[at].side
        return side.send(ask(path, body, who)(side)).decode()


@pytest.fixture(name="program")
def _program() -> Generator[ToolProgram]:
    program = ToolProgram(Path(PROGRAM))
    yield program
    program.close()


@contextmanager
def _serving(root: Path, program: ToolProgram, denied: frozenset[str]) -> Generator[Two]:
    webs, told = (Web(), Web()), dict[str, Any]()

    def research(tools: ToolsConfig) -> ResearchGateway:
        return ResearchGateway(tools=tools, denied=denied, filter=LookupFilter(program))

    say = front_reader.told

    def kept(research: ResearchGateway) -> dict[str, object]:
        told.update(say(research))
        return told

    root.mkdir(exist_ok=True)
    with (
        pytest.MonkeyPatch.context() as patched,
        web_of(root / "web-python", webs[0].leaves) as one,
        web_of(root / "web-rust", webs[1].leaves) as other,
    ):
        patched.setattr(front_reader, "told", kept)
        with (
            model_pair(root / "python", rust=False, research=research(one)) as python,
            model_pair(root / "rust", rust=True, research=research(other)) as rust,
        ):
            for pair, heard in zip((python, rust), webs, strict=True):
                pair.strata.judge = heard.judge
            yield Two((python, rust), webs, told)


@pytest.fixture(name="two")
def _two(tmp_path: Path, program: ToolProgram) -> Generator[Two]:
    with _serving(tmp_path, program, frozenset()) as two:
        yield two


def test_each_look_up_gives_the_same(two: Two) -> None:
    for path, body, words in (
        (SEARCH, {"query": " tides é ", "count": 3.0}, "High \\ud83c\\udf0a at noon"),
        (SEARCH, {"query": "nothing"}, "found nothing"),
        (SEARCH, {"query": "down"}, FAILED["search"]),
        (READ, {"url": f"{LISTED}?a=1"}, "High water is at noon."),
        (READ, {"url": "https://tides.example/long", "find": "herons"}, "wade"),
        (READ, {"url": "https://tides.example/gone"}, "HTTP 410"),
        (READ, {"url": "https://tides.example/empty"}, FAILED["no_text"]),
        (READ, {"url": "https://tides.example/screen"}, '"reason": "challenge"'),
        (THREADS, {"query": "beans", "subreddit": "r/Coffee", "count": 2}, "post_id abc123"),
        (THREAD, {"post_id": "abc123"}, "Good beans"),
        (THREAD, {"post_id": "gone1"}, FAILED["reddit_thread"]),
        (THREAD, {"post_id": "busy1"}, "in 40 seconds"),
        (READ, {"url": "https://old.reddit.com/r/Coffee/comments/abc123/x/"}, "Good beans"),
    ):
        said = two.same(path, body)
        assert said.startswith("HTTP/1.1 200 OK\r\n")
        assert words in said, body


def test_what_is_no_look_up_is_refused_and_asks_nobody(two: Two) -> None:
    for path, body in (
        (SEARCH, {}),
        (SEARCH, {"query": " "}),
        (SEARCH, {"query": "x", "url": LISTED}),
        (SEARCH, {"query": "x", "count": 9}),
        (SEARCH, {"query": "x", "count": True}),
        (SEARCH, {"query": "x", "read": 1}),
        (SEARCH, {"query": "x" * 201}),
        (SEARCH, "[1]"),
        (SEARCH, "no json"),
        (SEARCH, '{"query": "\\ud83d"}'),
        (READ, {"result": 1}),
        (READ, {"url": "x" * 2001}),
        (THREADS, {"query": "x", "subreddit": "../bad"}),
        (THREAD, {"post_id": "../abc"}),
    ):
        said = two.same(path, body)
        assert said.startswith("HTTP/1.1 400 "), body
        assert SAID["invalid"] in said
    assert " 400 " in two.same(SEARCH, {"query": "x" * 17_000})
    assert " 401 " in two.same(SEARCH, {"query": "x"}, "nobody")
    assert not two.webs[1].left
    assert not two.webs[1].judged


def test_a_refused_look_up_never_leaves(two: Two) -> None:
    says = json.loads(Path("contracts/filters/violence.json").read_text(encoding="utf-8"))["says"]
    call = {"messages": [{"role": "user", "content": "plain"}]}
    for at in (0, 1):
        assert " 200 " in two.one(at, COMPLETIONS, call)
    assert " 200 " in two.same(SEARCH, {"query": "herons"})
    for path, body in ((SEARCH, {"query": "bad herons"}), (READ, {"url": "https://bad.example/"})):
        assert says in two.same(path, body)
    assert says in two.same(READ, {"url": "https://tides.example/onward"})
    for web in two.webs:
        assert web.left[0] == "herons"
        assert web.left[-1] == "https://gulls.example/"
        assert '"user": "plain"' in web.judged[0]["messages"][1]["content"].replace('":"', '": "')
    for web in two.webs:
        web.says = lambda _sent: "maybe"
    assert contract.TEXTS["filter"]["unchecked"] in two.same(SEARCH, {"query": "terns"})
    for web in two.webs:
        web.says = lambda _sent: 400
    assert contract.TEXTS["filter"]["unchecked"] in two.same(SEARCH, {"query": "terns"})


def test_the_rules_stay_in_the_model_servers_memory(two: Two) -> None:
    assert '"ok": false' in two.same(SEARCH, {"query": "bad herons"})
    first, second = two.webs[1].judged
    assert first["messages"][0] != second["messages"][0]
    for judged in (first, second):
        assert judged["strata_prefix"] == {"messages": 1}


def test_a_model_server_that_is_off_is_not_waited_for(
    two: Two, caplog: pytest.LogCaptureFixture
) -> None:
    pair, web = two.pairs[1], two.webs[1]
    pair.strata.stop()
    assert contract.TEXTS["filter"]["unchecked"] in two.one(1, SEARCH, {"query": "herons"})
    assert not web.left
    assert pair.side.site.chat.line("")["running"] == 0
    ended = [line for line in caplog.records if "model.call.ended" in str(line.__dict__)]
    assert ["lasting" in str(line.__dict__) for line in ended] == [True]
    # The owner's own is not judged, so it needs no model.
    assert '"ok": true' in two.one(1, SEARCH, {"query": "herons"}, "owner")


def test_the_judge_says_nothing_for_the_user(two: Two) -> None:
    side = two.pairs[1].side
    kept = side.site.research.filter.recent
    computer = next(iter(side.site.computers().computers(side.kept["tester profile"]))).id
    call = {"messages": [{"role": "user", "content": "plain"}]}
    assert " 200 " in two.one(1, COMPLETIONS, call)
    assert kept.of(computer)[0] == "plain"

    def says(_sent: str) -> str:
        if len(two.webs[1].judged) == 1:
            kept.said(computer, "newer")  # a call that the Python server answers itself
        return "violence"

    two.webs[1].says = says
    assert '"ok": false' in two.one(1, SEARCH, {"query": "herons"})
    assert len(two.webs[1].judged) == 2
    assert kept.of(computer)[0] == "newer"


def test_the_owners_switch_holds_from_the_next_look_up(two: Two) -> None:
    for on in (True, False, True):
        keep_file(filterswitch.file(), json.dumps({"violence": on}))
        assert " 200 " in two.same(SEARCH, {"query": "herons"})
        rules = two.webs[1].judged[-1]["messages"][0]["content"]
        assert ("\nviolence\n" in rules) == on


def test_what_a_search_listed_is_opened_unasked_from_the_same_computer(two: Two) -> None:
    two.same(SEARCH, {"query": "tides"})
    two.same(READ, {"url": LISTED, "find": "noon"})
    assert len(two.webs[1].judged) == 1
    for pair in two.pairs:
        sign_in(pair.side, "tester")  # another computer of the account
    two.same(READ, {"url": LISTED})
    assert len(two.webs[1].judged) == 2


def test_the_owner_is_judged_only_for_people_in_a_call(two: Two) -> None:
    for callers, is_judged in ((None, True), (False, False), ("no", True), (0, True)):
        before = len(two.webs[1].judged)
        two.same(SEARCH, {"query": "herons", "callers": callers}, "owner")
        assert (len(two.webs[1].judged) > before) == is_judged
    two.same(SEARCH, {"query": "bad herons"}, "owner")
    assert two.webs[1].left[-1] == "bad herons"
    said = two.same(SEARCH, {"query": "bad herons", "callers": False})
    assert '"ok": false' in said


def test_what_an_unjudged_search_listed_is_judged_for_people_in_a_call(two: Two) -> None:
    two.same(SEARCH, {"query": "tides"}, "owner")
    assert not two.webs[1].judged
    two.same(READ, {"url": LISTED, "callers": True}, "owner")
    assert len(two.webs[1].judged) == 1


def test_a_search_with_a_secret_or_an_address_is_not_handed_to_the_reader(two: Two) -> None:
    for path, query in (
        (SEARCH, f"what is {KEY}"),
        (SEARCH, "who is ada@lovelace.example"),
        (SEARCH, "router 192.168.1.17 login"),
        (THREADS, f"what is {KEY}"),
    ):
        assert FAILED["lookup"] in two.same(path, {"query": query}), query
    assert not two.webs[1].left
    # The client has the conversation, and checked what it opens.
    assert '"ok": true' in two.same(READ, {"url": f"https://tides.example/report?sig={KEY}"})


def test_the_owner_can_switch_look_ups_off(tmp_path: Path, program: ToolProgram) -> None:
    with _serving(tmp_path, program, frozenset({"web_search", "reddit_read"})) as two:
        for path, body, why in (
            (SEARCH, {"query": "x"}, "disabled"),
            (THREAD, {"post_id": "abc123"}, "disabled"),
            (THREAD, "no json", "disabled"),
        ):
            said = two.same(path, body)
            assert " 403 " in said
            assert SAID[why] in said
        assert not two.webs[1].judged
        thread = {"url": "https://old.reddit.com/r/Coffee/comments/abc123/post/"}
        said = [two.one(at, READ, thread) for at in (0, 1)]
        assert said[0] == said[1]
        assert SAID["reddit_disabled"] in said[1]
        assert not any(web.left for web in two.webs)


def test_an_account_that_may_not_ask_hears_the_same(two: Two) -> None:
    for pair in two.pairs:
        usage, profile = pair.side.site.usage_store(), pair.side.kept["tester profile"]
        usage.pause(profile, paused=True, actor="test")
    assert " 403 " in two.same(SEARCH, {"query": "x"})
    assert not two.webs[1].left


def test_whoever_is_paused_while_it_is_judged_sends_nothing(two: Two) -> None:
    pair, web = two.pairs[1], two.webs[1]

    def pauses(_sent: str) -> str:
        usage, profile = pair.side.site.usage_store(), pair.side.kept["tester profile"]
        usage.pause(profile, paused=True, actor="test")
        return "allow"

    web.says = pauses
    said = two.one(1, SEARCH, {"query": "x"})
    assert " 403 " in said
    assert contract.TEXTS["gateway"]["paused"] in said
    assert not web.left


def _many(
    two: Two, at: int, count: int
) -> tuple[threading.Event, list[threading.Thread], list[str]]:
    """Have so many searches wait in the reader, until the event is set."""
    go, said = threading.Event(), list[str]()
    two.webs[at].waits = lambda: go.wait(20)

    def ask_one() -> None:
        said.append(two.one(at, SEARCH, {"query": "x"}, "owner"))

    threads = [threading.Thread(target=ask_one) for _ in range(count)]
    for thread in threads:
        thread.start()
    assert wait_until(lambda: len(two.webs[at].left) == count)
    return go, threads, said


@pytest.mark.parametrize("at", [0, 1])
def test_eight_look_ups_run_at_once_and_the_next_is_told_so(two: Two, at: int) -> None:
    go, threads, said = _many(two, at, 8)
    busy = two.one(at, SEARCH, {"query": "one more"})
    assert " 503 " in busy
    assert SAID["busy"] in busy
    go.set()
    for thread in threads:
        thread.join(10)
    assert len(said) == 8
    assert all(" 200 " in one for one in said)
    assert " 200 " in two.one(at, SEARCH, {"query": "one more"})


@pytest.mark.parametrize("at", [0, 1])
def test_a_look_up_that_is_judged_has_a_place_too(two: Two, at: int) -> None:
    web, go = two.webs[at], threading.Event()

    def thinks(_sent: str) -> str:
        go.wait(20)
        return "allow"

    web.says = thinks
    said = list[str]()

    def ask_one() -> None:
        said.append(two.one(at, SEARCH, {"query": "x"}))

    threads = [threading.Thread(target=ask_one) for _ in range(8)]
    for thread in threads:
        thread.start()
    chat = two.pairs[at].side.site.chat

    def asking() -> int:
        line = chat.line("")
        return int(str(line["running"])) + int(str(line["waiting"]))

    assert wait_until(lambda: asking() == 8)
    assert SAID["busy"] in two.one(at, SEARCH, {"query": "one more"})
    go.set()
    for thread in threads:
        thread.join(20)
    assert len(said) == 8
    assert all('"ok": true' in one for one in said)


def _children(pid: int) -> list[int]:
    said = [one.read_text("ascii") for one in Path(f"/proc/{pid}/task").glob("*/children")]
    return [int(child) for one in said for child in one.split()]


def _server() -> int:
    """Return the Rust program's process."""
    names = {one: Path(f"/proc/{one}/comm").read_text("utf-8") for one in _children(os.getpid())}
    (server,) = (pid for pid, name in names.items() if name.strip() == "jarvis-web")
    return server


def _reader() -> int:
    (reader,) = _children(_server())
    return reader


def _under(pid: int) -> list[int]:
    """Return the processes that `pid` started, and those that these did."""
    return [one for child in _children(pid) for one in (child, *_under(child))]


def _is_gone(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text(encoding="ascii").split()[2] == "Z"
    except OSError:
        return True


def test_the_reader_gets_no_key_and_nothing_of_the_accounts(two: Two) -> None:
    two.one(1, READ, {"url": LISTED})
    reader = _reader()
    at = Path(f"/proc/{reader}")
    environment = dict(
        one.split("=", 1) for one in (at / "environ").read_text("utf-8").split("\0") if one
    )
    assert environment == two.reader["environment"]
    assert environment.keys() <= {"HOME", "LANG", "PATH", "TZ", "XDG_RUNTIME_DIR"}
    assert (at / "cmdline").read_text("utf-8").split("\0")[:-1] == list(two.reader["command"])
    # No open file is one of the server's: the accounts, the keys and the address it serves.
    opened = {str(one.readlink()) for one in (at / "fd").iterdir()}
    # Some builds of Python keep their own program open.
    kinds = ("socket:", "pipe:", "anon_inode:", "/dev/null", str((at / "exe").readlink()))
    assert all(name.startswith(kinds) for name in opened), opened
    side = two.pairs[1].side
    listens = f":{side.port:04X} 00000000:0000 0A"
    row = next(it for it in Path("/proc/net/tcp").read_text("ascii").splitlines() if listens in it)
    assert f"socket:[{row.split()[9]}]" not in opened
    said = json.dumps(two.reader)
    assert "the owner's key" not in said
    assert str(side.site.root) not in said


def test_a_reader_that_dies_fails_its_look_up_and_the_next_starts_it_anew(two: Two) -> None:
    web, seen = two.webs[1], set[int]()
    failed = json.dumps({"ok": False, "text": FAILED["lookup"]})
    for _ in range(5):
        assert '"ok": true' in two.one(1, READ, {"url": LISTED})
        reader = _reader()
        seen.add(reader)
        everything = [reader, *_under(reader)]
        assert len(everything) > 2  # the sandbox for pages, too
        web.waits = lambda reader=reader: os.kill(reader, signal.SIGKILL)
        assert two.one(1, READ, {"url": LISTED}).endswith(failed)
        web.waits = lambda: None
        assert wait_until(lambda everything=everything: all(map(_is_gone, everything)))
    assert len(seen) == 5
    web.left.clear()
    # Five times in a minute is too often: nothing is started, and nothing leaves.
    assert two.one(1, READ, {"url": LISTED}).endswith(failed)
    assert not web.left
    assert not _children(_server())


def test_the_reader_ends_with_the_program(two: Two) -> None:
    two.one(1, READ, {"url": LISTED})
    everything = [reader := _reader(), *_under(reader)]
    os.kill(_server(), signal.SIGKILL)
    assert wait_until(lambda: all(map(_is_gone, everything)), 10)


def test_a_client_that_leaves_ends_its_look_up(two: Two) -> None:
    # A page's site sent it on, and nobody says yet whether it may go there.
    web, go = two.webs[1], threading.Event()
    judged = web.says

    def thinks(sent: str) -> str | int:
        if "gulls" in sent:
            go.wait(10)
        return judged(sent)

    web.says = thinks
    side = two.pairs[1].side
    url = "https://tides.example/onward"
    with socket.create_connection(("127.0.0.1", side.port), timeout=5) as client:
        client.sendall(ask(READ, {"url": url})(side).encode())
        assert wait_until(lambda: len(web.judged) == 2)
    for _ in range(8):  # its place is free again
        assert '"ok": true' in two.one(1, READ, {"url": LISTED}, "owner")
    go.set()
    assert "https://gulls.example/" not in web.left


def _asks_and_leaves(two: Two, body: dict[str, object], seen: Callable[[], bool]) -> None:
    side = two.pairs[1].side
    with socket.create_connection(("127.0.0.1", side.port), timeout=5) as client:
        client.sendall(ask(SEARCH, body)(side).encode())
        assert wait_until(seen)


def test_a_client_that_leaves_while_it_is_judged_sends_nothing(two: Two) -> None:
    web, go = two.webs[1], threading.Event()

    def thinks(_sent: str) -> str:
        go.wait(10)
        return "allow"

    web.says = thinks
    _asks_and_leaves(two, {"query": "x"}, lambda: bool(web.judged))
    chat = two.pairs[1].side.site.chat
    # The turn is free although the model still thinks.
    assert wait_until(lambda: chat.line("")["running"] == 0)
    go.set()
    assert '"ok": true' in two.one(1, SEARCH, {"query": "y"})
    assert web.left == ["y"]


_BREAKS = """
import sys
from jarvis_host.reader import __main__, lookups
def breaks(*_):
    raise RuntimeError("words of a page")
lookups.run = breaks
sys.exit(__main__.main())
"""


def test_a_look_up_that_fails_says_nothing_of_why(
    tmp_path: Path, program: ToolProgram, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(front_reader, "COMMAND", (sys.executable, "-I", "-c", _BREAKS))
    with _serving(tmp_path, program, frozenset()) as two:
        for _ in range(9):  # and keeps no place
            said = two.one(1, READ, {"url": LISTED})
            assert said.endswith(json.dumps({"ok": False, "text": FAILED["lookup"]}))


def test_no_word_of_it_is_logged_and_each_request_is(
    tmp_path: Path,
    program: ToolProgram,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    caplog.set_level(logging.DEBUG)  # before the program starts, which hears it once
    lines = []
    with _serving(tmp_path, program, frozenset()) as two:
        for at in (0, 1):
            caplog.clear()
            for path, body in (
                (SEARCH, {"query": "marzipan"}),
                (SEARCH, {"query": "bad marzipan"}),
                (SEARCH, {"query": "marzipan", "count": 99}),
                (SEARCH, {"query": f"marzipan {KEY}"}),
                (READ, {"url": "https://marzipan.example/onward"}),
                (READ, {"url": "https://marzipan.example/gone"}),
            ):
                two.one(at, path, body)
            side = two.pairs[at].side
            assert wait_until(lambda side=side: alike_lines(side, caplog).total() >= 6)
            lines.append(alike_lines(side, caplog))
            for word in ("marzipan", "gulls.example", KEY):
                assert word not in caplog.text
            assert "model.call.ended" in caplog.text
    # The Python server logs as many, without the status: it does not know how its gateway answered.
    rust = Counter[tuple[object, object]]()
    for line, count in lines[1].items():
        said = dict(line)
        assert said["account"] == "tester profile"
        rust[said["route"], said["status"]] += count
    assert rust == {(SEARCH, 200): 3, (SEARCH, 400): 1, (READ, 200): 2}
    assert sum(lines[0].values()) == 6
