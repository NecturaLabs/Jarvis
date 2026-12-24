"""The look-ups of computers through the Rust program, held to what Python answered.

The model server is a stand-in on loopback and nothing asks the web: searches and pages are
stand-ins, too, that keep what they were asked.
"""

import json
import os
import signal
import socket
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from ctl_cases import keep_file
from front_server import log_text, logged, needs_program, reader_of
from front_sides import alike_lines, ends_access
from frozen import held
from looked_up import needs_program as needs_relayed
from stand_in_web import LISTED, web_of
from test_webchat_front_calls import Pair, model_pair
from test_webchat_front_gateway import ask, sign_in
from waiting import wait_until
from web_site import COMPLETIONS, READS, Research

from jarvis import contract
from jarvis_host.webchat import filterswitch

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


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
        usage = {"prompt_tokens": 90, "completion_tokens": 7}
        return 200, json.dumps({"choices": [{"message": message}], "usage": usage}).encode()


@dataclass
class Asked:
    """A server that is asked for look-ups, with what left from it."""

    pair: Pair
    web: Web
    reader: dict[str, Any]  # what the program was told to start its reader with

    def same(self, path: str, body: object, who: str = "tester") -> str:
        """Ask, hold the reply and all that left to what they were, and return the reply."""
        reply = self.one(path, body, who)
        held(body, reply)
        held(f"left after {body}", self.web.left)
        held(f"judged after {body}", self.web.judged)
        return reply

    def one(self, path: str, body: object, who: str = "tester") -> str:
        """Ask only."""
        side = self.pair.side
        return side.send(ask(path, body, who)(side)).decode()


@contextmanager
def _serving(
    root: Path, denied: frozenset[str] = frozenset(), command: tuple[str, ...] = READS
) -> Generator[Asked]:
    web = Web()
    root.mkdir(exist_ok=True)
    with web_of(root / "web", web.leaves) as tools:
        research = Research(tools=tools, denied=denied, command=command)
        with model_pair(root / "server", research=research) as pair:
            pair.strata.judge = web.judge
            yield Asked(pair, web, reader_of(research))


@pytest.fixture(name="asked")
def _asked(tmp_path: Path) -> Generator[Asked]:
    with _serving(tmp_path) as asked:
        yield asked


def test_each_look_up_gives_the_same(asked: Asked) -> None:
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
        said = asked.same(path, body)
        assert said.startswith("HTTP/1.1 200 OK\r\n")
        assert words in said, body


def test_what_is_no_look_up_is_refused_and_asks_nobody(asked: Asked) -> None:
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
        said = asked.same(path, body)
        assert said.startswith("HTTP/1.1 400 "), body
        assert SAID["invalid"] in said
    assert " 400 " in asked.same(SEARCH, {"query": "x" * 17_000})
    assert " 401 " in asked.same(SEARCH, {"query": "x"}, "nobody")
    assert not asked.web.left
    assert not asked.web.judged


def test_a_refused_look_up_never_leaves(asked: Asked) -> None:
    web = asked.web
    says = json.loads(Path("contracts/filters/violence.json").read_text(encoding="utf-8"))["says"]
    call = {"messages": [{"role": "user", "content": "plain"}]}
    assert " 200 " in asked.one(COMPLETIONS, call)
    assert " 200 " in asked.same(SEARCH, {"query": "herons"})
    for path, body in ((SEARCH, {"query": "bad herons"}), (READ, {"url": "https://bad.example/"})):
        assert says in asked.same(path, body)
    assert says in asked.same(READ, {"url": "https://tides.example/onward"})
    assert web.left[0] == "herons"
    assert web.left[-1] == "https://gulls.example/"
    assert '"user": "plain"' in web.judged[0]["messages"][1]["content"].replace('":"', '": "')
    web.says = lambda _sent: "maybe"
    assert contract.TEXTS["filter"]["unchecked"] in asked.same(SEARCH, {"query": "terns"})
    web.says = lambda _sent: 400
    assert contract.TEXTS["filter"]["unchecked"] in asked.same(SEARCH, {"query": "terns"})


def test_what_judges_a_look_up_counts_for_who_asked(asked: Asked) -> None:
    side = asked.pair.side
    before = side.site.usage_store().calls()
    assert '"ok": false' in asked.one(SEARCH, {"query": "bad herons"})
    new = [call for call in side.site.usage_store().calls() if call not in before]
    assert len(new) == len(asked.web.judged) == 2
    for call in new:
        assert (call["prompt"], call["completion"]) == (90, 7)
        assert call["profile"] == side.kept["tester profile"]


def test_what_judges_a_look_up_costs_nothing_when_it_is_refused(asked: Asked) -> None:
    calls = asked.pair.side.site.usage_store().calls
    before = len(calls())
    asked.web.says = lambda _sent: 400
    assert '"ok": false' in asked.one(SEARCH, {"query": "terns"})
    assert asked.web.judged
    assert len(calls()) == before


def test_who_leaves_what_judges_a_look_up_pays_for_it(asked: Asked) -> None:
    def says(_sent: str) -> str:
        go.wait(20)
        return "allow"

    side, go = asked.pair.side, threading.Event()
    asked.web.says = says
    before = side.site.usage_store().calls()
    asks = threading.Thread(target=lambda: asked.one(SEARCH, {"query": "herons"}))
    asks.start()
    assert wait_until(lambda: bool(asked.web.judged))
    ends_access(side, "computer")
    asks.join(5)
    assert wait_until(lambda: len(side.site.usage_store().calls()) == len(before) + 1)
    go.set()
    new = next(call for call in side.site.usage_store().calls() if call not in before)
    assert cast("int", new["prompt"]) > 0
    assert not asked.web.left


def test_the_rules_stay_in_the_model_servers_memory(asked: Asked) -> None:
    assert '"ok": false' in asked.same(SEARCH, {"query": "bad herons"})
    first, second = asked.web.judged
    assert first["messages"][0] != second["messages"][0]
    for judged in (first, second):
        assert judged["strata_prefix"] == {"messages": 1}


def test_a_model_server_that_is_off_is_not_waited_for(asked: Asked) -> None:
    pair, web = asked.pair, asked.web
    pair.strata.stop()
    assert contract.TEXTS["filter"]["unchecked"] in asked.one(SEARCH, {"query": "herons"})
    assert not web.left
    assert pair.side.line()["running"] == 0
    assert ["lasting" in line.values() for line in logged("model.call.ended")] == [True]
    # The owner's own is not judged, so it needs no model.
    assert '"ok": true' in asked.one(SEARCH, {"query": "herons"}, "owner")


def test_the_judge_says_nothing_for_the_user(asked: Asked) -> None:
    call = {"messages": [{"role": "user", "content": "plain"}]}
    assert " 200 " in asked.one(COMPLETIONS, call)
    asked.web.says = lambda _sent: "violence"
    for query in ("herons", "terns"):
        assert '"ok": false' in asked.one(SEARCH, {"query": query})
    assert {_user(judged) for judged in asked.web.judged} == {"plain"}


@pytest.mark.parametrize("stream", [True, False])
def test_the_users_words_are_judged_with_the_computers_look_ups(
    asked: Asked, *, stream: bool
) -> None:
    said = [
        {"role": "user", "content": "Hello."},
        {"role": "assistant", "content": "Hi."},
        {"role": "user", "content": "Which marzipan \U0001f36c is “best”?\n\x01"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "a"}]},
        {"role": "tool", "content": "Buy it here.", "tool_call_id": "a"},
        {"role": "user", "content": "plain"},  # how the model server answers, too
    ]
    assert " 200 " in asked.one(COMPLETIONS, {"messages": said, "stream": stream})
    assert '"ok": true' in asked.one(SEARCH, {"query": "herons"})
    (judged,) = asked.web.judged
    assert _user(judged) == "Which marzipan \U0001f36c is “best”?\n\x01\nplain"
    assert "Buy it here." not in json.dumps(judged)
    assert "marzipan" not in log_text()


def _user(judged: dict[str, Any]) -> str:
    """Return the user's words that a request to the judge shows."""
    return json.loads(judged["messages"][1]["content"])["user"]


def test_the_owners_switch_holds_from_the_next_look_up(asked: Asked) -> None:
    for on in (True, False, True):
        keep_file(filterswitch.file(), json.dumps({"violence": on}))
        assert " 200 " in asked.same(SEARCH, {"query": "herons"})
        rules = asked.web.judged[-1]["messages"][0]["content"]
        assert ("\nviolence\n" in rules) == on


def test_what_a_search_listed_is_opened_unasked_from_the_same_computer(asked: Asked) -> None:
    asked.same(SEARCH, {"query": "tides"})
    asked.same(READ, {"url": LISTED, "find": "noon"})
    assert len(asked.web.judged) == 1
    sign_in(asked.pair.side, "tester")  # another computer of the account
    asked.same(READ, {"url": LISTED})
    assert len(asked.web.judged) == 2


def test_the_owner_is_judged_only_for_people_in_a_call(asked: Asked) -> None:
    for callers, is_judged in ((None, True), (False, False), ("no", True), (0, True)):
        before = len(asked.web.judged)
        asked.same(SEARCH, {"query": "herons", "callers": callers}, "owner")
        assert (len(asked.web.judged) > before) == is_judged
    asked.same(SEARCH, {"query": "bad herons"}, "owner")
    assert asked.web.left[-1] == "bad herons"
    said = asked.same(SEARCH, {"query": "bad herons", "callers": False})
    assert '"ok": false' in said


def test_what_an_unjudged_search_listed_is_judged_for_people_in_a_call(asked: Asked) -> None:
    asked.same(SEARCH, {"query": "tides"}, "owner")
    assert not asked.web.judged
    asked.same(READ, {"url": LISTED, "callers": True}, "owner")
    assert len(asked.web.judged) == 1


def test_a_search_with_a_secret_or_an_address_is_not_handed_to_the_reader(asked: Asked) -> None:
    for path, query in (
        (SEARCH, f"what is {KEY}"),
        (SEARCH, "who is ada@lovelace.example"),
        (SEARCH, "router 192.168.1.17 login"),
        (THREADS, f"what is {KEY}"),
    ):
        assert FAILED["lookup"] in asked.same(path, {"query": query}), query
    assert not asked.web.left
    # The client has the conversation, and checked what it opens.
    assert '"ok": true' in asked.same(READ, {"url": f"https://tides.example/report?sig={KEY}"})


def test_the_owner_can_switch_look_ups_off(tmp_path: Path) -> None:
    with _serving(tmp_path, frozenset({"web_search", "reddit_read"})) as asked:
        for path, body, why in (
            (SEARCH, {"query": "x"}, "disabled"),
            (THREAD, {"post_id": "abc123"}, "disabled"),
            (THREAD, "no json", "disabled"),
        ):
            said = asked.same(path, body)
            assert " 403 " in said
            assert SAID[why] in said
        assert not asked.web.judged
        thread = {"url": "https://old.reddit.com/r/Coffee/comments/abc123/post/"}
        said = asked.one(READ, thread)
        held("said", said)
        assert SAID["reddit_disabled"] in said
        assert not asked.web.left


def test_an_account_that_may_not_ask_hears_the_same(asked: Asked) -> None:
    side = asked.pair.side
    side.site.usage_store().pause(side.kept["tester profile"], paused=True, actor="test")
    assert " 403 " in asked.same(SEARCH, {"query": "x"})
    assert not asked.web.left


def test_whoever_is_paused_while_it_is_judged_sends_nothing(asked: Asked) -> None:
    pair, web = asked.pair, asked.web

    def pauses(_sent: str) -> str:
        usage, profile = pair.side.site.usage_store(), pair.side.kept["tester profile"]
        usage.pause(profile, paused=True, actor="test")
        return "allow"

    web.says = pauses
    said = asked.one(SEARCH, {"query": "x"})
    assert " 403 " in said
    assert contract.TEXTS["gateway"]["paused"] in said
    assert not web.left


@pytest.mark.parametrize("which", ["account", "computer"])
def test_a_look_up_ends_with_the_access_of_who_asked(asked: Asked, which: str) -> None:
    side, go = asked.pair.side, threading.Event()
    asked.web.waits = lambda: go.wait(20)
    said = list[str]()
    asks = threading.Thread(target=lambda: said.append(asked.one(SEARCH, {"query": "x"})))
    asks.start()
    assert wait_until(lambda: bool(asked.web.left))
    ends_access(side, which)
    asks.join(5)  # the page has still not come
    go.set()
    assert not asks.is_alive()
    assert any(f" {status} " in said[0].splitlines()[0] for status in (401, 403))


def _who(number: int) -> str:
    """Return whose computer takes that place: one account has six at most."""
    return "owner" if number < 6 else "tester"


def test_an_account_never_takes_every_place(asked: Asked) -> None:
    go, threads, said = _many(asked, 6)
    assert SAID["busy"] in asked.one(SEARCH, {"query": "one more"}, "owner")
    asks = threading.Thread(target=lambda: said.append(asked.one(SEARCH, {"query": "y"})))
    asks.start()
    assert wait_until(lambda: len(asked.web.left) == 7)
    go.set()
    for thread in (*threads, asks):
        thread.join(10)
    assert len(said) == 7
    assert all(" 200 " in one for one in said)


def _many(asked: Asked, count: int) -> tuple[threading.Event, list[threading.Thread], list[str]]:
    """Have so many searches wait in the reader, until the event is set."""
    go, said = threading.Event(), list[str]()
    asked.web.waits = lambda: go.wait(20)

    def ask_one(number: int) -> None:
        said.append(asked.one(SEARCH, {"query": "x"}, _who(number)))

    threads = [threading.Thread(target=ask_one, args=(number,)) for number in range(count)]
    for thread in threads:
        thread.start()
    assert wait_until(lambda: len(asked.web.left) == count)
    return go, threads, said


def test_eight_look_ups_run_at_once_and_the_next_is_told_so(asked: Asked) -> None:
    go, threads, said = _many(asked, 8)
    busy = asked.one(SEARCH, {"query": "one more"})
    assert " 503 " in busy
    assert SAID["busy"] in busy
    go.set()
    for thread in threads:
        thread.join(10)
    assert len(said) == 8
    assert all(" 200 " in one for one in said)
    assert " 200 " in asked.one(SEARCH, {"query": "one more"})


def test_a_look_up_that_is_judged_has_a_place_too(asked: Asked) -> None:
    web, go = asked.web, threading.Event()

    def thinks(_sent: str) -> str:
        go.wait(20)
        return "allow"

    web.says = thinks
    said = list[str]()

    def ask_one(number: int) -> None:
        who = "tester" if number < 6 else "discord"
        said.append(asked.one(SEARCH, {"query": "x"}, who))

    sign_in(asked.pair.side, "discord")
    threads = [threading.Thread(target=ask_one, args=(number,)) for number in range(8)]
    for thread in threads:
        thread.start()
    side = asked.pair.side

    def asking() -> int:
        line = side.line()
        return int(str(line["running"])) + int(str(line["waiting"]))

    assert wait_until(lambda: asking() == 8)
    assert SAID["busy"] in asked.one(SEARCH, {"query": "one more"})
    go.set()
    for thread in threads:
        thread.join(20)
    assert len(said) == 8
    assert all('"ok": true' in one for one in said)


def _children(pid: int) -> list[int]:
    said = [one.read_text("ascii") for one in Path(f"/proc/{pid}/task").glob("*/children")]
    return [int(child) for one in said for child in one.split()]


def _readers(asked: Asked) -> list[int]:
    """Return the program's children that read for it: it has the test's stand-in, too."""
    return [
        child
        for child in _children(asked.pair.side.server.pid)
        if (words := Path(f"/proc/{child}/cmdline").read_text("utf-8").split("\0")[:-1])
        and words == list(asked.reader["command"])
    ]


def _reader(asked: Asked) -> int:
    (reader,) = _readers(asked)
    return reader


def _under(pid: int) -> list[int]:
    """Return the processes that `pid` started, and those that these did."""
    return [one for child in _children(pid) for one in (child, *_under(child))]


def _is_gone(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text(encoding="ascii").split()[2] == "Z"
    except OSError:
        return True


def test_the_reader_gets_no_key_and_nothing_of_the_accounts(asked: Asked) -> None:
    asked.one(READ, {"url": LISTED})
    reader = _reader(asked)
    at = Path(f"/proc/{reader}")
    environment = dict(
        one.split("=", 1) for one in (at / "environ").read_text("utf-8").split("\0") if one
    )
    assert environment == asked.reader["environment"]
    assert environment.keys() <= {"HOME", "LANG", "PATH", "TZ", "XDG_RUNTIME_DIR"}
    assert (at / "cmdline").read_text("utf-8").split("\0")[:-1] == list(asked.reader["command"])
    # No open file is one of the server's: the accounts, the keys and the address it serves.
    opened = {str(one.readlink()) for one in (at / "fd").iterdir()}
    # Some builds of Python keep their own program open.
    kinds = ("socket:", "pipe:", "anon_inode:", "/dev/null", str((at / "exe").readlink()))
    assert all(name.startswith(kinds) for name in opened), opened
    side = asked.pair.side
    listens = f":{side.port:04X} 00000000:0000 0A"
    row = next(it for it in Path("/proc/net/tcp").read_text("ascii").splitlines() if listens in it)
    assert f"socket:[{row.split()[9]}]" not in opened
    said = json.dumps(asked.reader)
    assert "the owner's key" not in said
    assert str(side.site.root) not in said


def test_a_reader_that_dies_fails_its_look_up_and_the_next_starts_it_anew(asked: Asked) -> None:
    web, seen = asked.web, set[int]()
    failed = json.dumps({"ok": False, "text": FAILED["lookup"]})
    for _ in range(5):
        assert '"ok": true' in asked.one(READ, {"url": LISTED})
        reader = _reader(asked)
        seen.add(reader)
        everything = [reader, *_under(reader)]
        assert len(everything) > 2  # the sandbox for pages, too
        web.waits = lambda reader=reader: os.kill(reader, signal.SIGKILL)
        assert asked.one(READ, {"url": LISTED}).endswith(failed)
        web.waits = lambda: None
        assert wait_until(lambda everything=everything: all(map(_is_gone, everything)))
    assert len(seen) == 5
    web.left.clear()
    # Five times in a minute is too often: nothing is started, and nothing leaves.
    assert asked.one(READ, {"url": LISTED}).endswith(failed)
    assert not web.left
    assert not _readers(asked)


def test_the_reader_ends_with_the_program(asked: Asked) -> None:
    asked.one(READ, {"url": LISTED})
    everything = [reader := _reader(asked), *_under(reader)]
    os.kill(asked.pair.side.server.pid, signal.SIGKILL)
    assert wait_until(lambda: all(map(_is_gone, everything)), 10)


def test_a_client_that_leaves_ends_its_look_up(asked: Asked) -> None:
    # A page's site sent it on, and nobody says yet whether it may go there.
    web, go = asked.web, threading.Event()
    judged = web.says

    def thinks(sent: str) -> str | int:
        if "gulls" in sent:
            go.wait(10)
        return judged(sent)

    web.says = thinks
    side = asked.pair.side
    url = "https://tides.example/onward"
    with socket.create_connection(("127.0.0.1", side.port), timeout=5) as client:
        client.sendall(ask(READ, {"url": url})(side).encode())
        assert wait_until(lambda: len(web.judged) == 2)
    for _ in range(8):  # its place is free again
        assert '"ok": true' in asked.one(READ, {"url": LISTED}, "owner")
    go.set()
    assert "https://gulls.example/" not in web.left


def _asks_and_leaves(asked: Asked, body: dict[str, object], seen: Callable[[], bool]) -> None:
    side = asked.pair.side
    with socket.create_connection(("127.0.0.1", side.port), timeout=5) as client:
        client.sendall(ask(SEARCH, body)(side).encode())
        assert wait_until(seen)


def test_a_client_that_leaves_while_it_is_judged_sends_nothing(asked: Asked) -> None:
    web, go = asked.web, threading.Event()

    def thinks(_sent: str) -> str:
        go.wait(10)
        return "allow"

    web.says = thinks
    _asks_and_leaves(asked, {"query": "x"}, lambda: bool(web.judged))
    side = asked.pair.side
    # The turn is free although the model still thinks.
    assert wait_until(lambda: side.line()["running"] == 0)
    go.set()
    assert '"ok": true' in asked.one(SEARCH, {"query": "y"})
    assert web.left == ["y"]


_BREAKS = """
import sys
from jarvis_host.reader import __main__, lookups
def breaks(*_):
    raise RuntimeError("words of a page")
lookups.run = breaks
sys.exit(__main__.main())
"""


def test_a_look_up_that_fails_says_nothing_of_why(tmp_path: Path) -> None:
    with _serving(tmp_path, command=(sys.executable, "-I", "-c", _BREAKS)) as asked:
        for _ in range(9):  # and keeps no place
            said = asked.one(READ, {"url": LISTED})
            assert said.endswith(json.dumps({"ok": False, "text": FAILED["lookup"]}))


def test_no_word_of_it_is_logged_and_each_request_is(tmp_path: Path) -> None:
    with _serving(tmp_path) as asked:
        for path, body in (
            (SEARCH, {"query": "marzipan"}),
            (SEARCH, {"query": "bad marzipan"}),
            (SEARCH, {"query": "marzipan", "count": 99}),
            (SEARCH, {"query": f"marzipan {KEY}"}),
            (READ, {"url": "https://marzipan.example/onward"}),
            (READ, {"url": "https://marzipan.example/gone"}),
        ):
            asked.one(path, body)
        side = asked.pair.side
        assert wait_until(lambda: alike_lines(side).total() >= 6)
        lines = alike_lines(side)
        for word in ("marzipan", "gulls.example", KEY):
            assert word not in log_text()
        assert "model.call.ended" in log_text()
    seen = Counter[tuple[object, object]]()
    for line, count in lines.items():
        said = dict(line)
        assert said["account"] == "tester profile"
        seen[said["route"], said["status"]] += count
    assert seen == {(SEARCH, 200): 3, (SEARCH, 400): 1, (READ, 200): 2}
