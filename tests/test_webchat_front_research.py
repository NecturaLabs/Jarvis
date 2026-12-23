"""The look-ups of computers through the Rust program, beside the Python server alone.

The model server is a stand-in on loopback and nothing asks the web: searches and pages are
stand-ins, too, that keep what they were asked.
"""

import json
import logging
import os
import socket
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from front_program import needs_program
from front_sides import alike_lines
from test_webchat_front_calls import Pair, model_pair
from test_webchat_front_gateway import ask, sign_in
from waiting import wait_until

from jarvis import contract, logfiles
from jarvis.config import Config, ToolsConfig
from jarvis.web.page import Page, PageError, PageReader
from jarvis_host.toolprogram import ToolProgram
from jarvis_host.web.arctic import ArcticShift, Comment, Post, RedditBusyError
from jarvis_host.web.searxng import Hit, Searched, SearchUnavailableError, Searxng
from jarvis_host.webchat import filterswitch, front, gateway_research
from jarvis_host.webchat.gateway import COMPLETIONS
from jarvis_host.webchat.gateway_filter import LookupFilter
from jarvis_host.webchat.gateway_research import ResearchGateway

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis_host.web.found import Found
    from jarvis_host.web.ops import WebOps
    from jarvis_host.webchat.server import Site

PROGRAM = os.environ.get("JARVIS_TOOLS_PROGRAM", "")
pytestmark = [
    needs_program,
    pytest.mark.skipif(not PROGRAM, reason="needs a build of jarvis-tools for the filters"),
]
SEARCH, READ = "/gateway/v1/web/search", "/gateway/v1/web/read"
THREADS, THREAD = "/gateway/v1/reddit/search", "/gateway/v1/reddit/read"
LISTED = "https://tides.example/today"
SAID, FAILED = contract.TEXTS["look_up"], contract.TEXTS["web_failure"]
KEY = "ghp_" + "x7K9mQ2vR4tY8wZ1" * 2 + "Ab3d"


@dataclass
class Web:
    """What left for the web, what the model was asked to judge, and how it answers."""

    left: list[str] = field(default_factory=list)
    judged: list[dict[str, Any]] = field(default_factory=list)
    says: Callable[[str], str | int] = lambda sent: "violence" if "bad" in sent else "allow"
    waits: Callable[[], object] = lambda: None  # before a search answers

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
    asked: list[dict[str, object]]  # what the program had the Python server look up

    def same(self, path: str, body: object, who: str = "tester", *, handed_on: bool = False) -> str:
        """Ask both, and return the one reply once all of it is the same, and all that left."""
        before = len(self.pairs[1].side.handed_on)
        replies = [self.one(at, path, body, who) for at in (0, 1)]
        assert replies[1] == replies[0], body
        python, rust = self.webs
        assert rust.left == python.left
        assert rust.judged == python.judged
        assert (len(self.pairs[1].side.handed_on) > before) == handed_on
        return replies[1]

    def one(self, at: int, path: str, body: object, who: str = "tester") -> str:
        """Ask one of the two."""
        side = self.pairs[at].side
        with _on(self.webs[at]):
            return side.send(ask(path, body, who)(side)).decode()


_now: list[Web] = []


@contextmanager
def _on(web: Web) -> Generator[None]:
    _now[:] = [web]
    yield


def _find(_self: Searxng, query: str, **_more: object) -> Searched:
    web = _now[0]
    web.left.append(query)
    web.waits()
    if query == "down":
        raise SearchUnavailableError("http://127.0.0.1:8888 is down", outside=True)
    if query == "nothing":
        return Searched([], [])
    return Searched([Hit("Tides “today”", LISTED, "High \U0001f30a at noon")], ["Noon"])


def _threads(_self: Searxng, query: str, *, limit: int, site: str) -> list[Hit]:
    _now[0].left.append(f"{query} {limit} {site}")
    return [Hit("Roasting", "https://www.reddit.com/r/Coffee/comments/abc123/beans/", "Beans")]


def _posts(_self: ArcticShift, ids: list[str]) -> dict[str, Post]:
    _now[0].left.append(f"posts {ids}")
    if ids == ["busy1"]:
        raise RedditBusyError(40)
    return (
        {"abc123": Post("abc123", "Coffee", "Roasting", 7, 1, "Light")} if "abc123" in ids else {}
    )


def _read(
    _self: PageReader, url: str, *, refuse: Callable[[str], bool] | None = None, **_more: object
) -> Page:
    web = _now[0]
    web.left.append(url)
    match url.rpartition("/")[2]:
        case "onward":
            for onward in (f"{url}/more", "https://gulls.example/", "https://bad.example/"):
                assert refuse is not None
                if refuse(onward):
                    raise PageError("no", status=403)
                web.left.append(onward)
        case "gone":
            raise PageError("a private address of the owner's network", status=410)
        case "screen":
            text = "A required part couldn't load. Disable any ad blockers."
            return Page(url, "Client Challenge", text)
        case "long":
            return Page(url, "Long", "“Herons” wade. \U0001f426 " * 4000)
        case "broken":
            return Page(url, "Broken", "One \ud83d two")
        case "fails":
            raise RuntimeError
    return Page(url, "Tides", "High water is at noon.")


@pytest.fixture(name="program")
def _program() -> Generator[ToolProgram]:
    program = ToolProgram(Path(PROGRAM))
    yield program
    program.close()


@contextmanager
def _serving(root: Path, program: ToolProgram, denied: frozenset[str]) -> Generator[Two]:
    webs, asked = (Web(), Web()), list[dict[str, object]]()

    def research() -> ResearchGateway:
        tools = ToolsConfig(web="python")
        return ResearchGateway(tools=tools, denied=denied, filter=LookupFilter(program))

    look_up = front.HOLDS["look_up"]

    def kept(site: Site, question: dict[str, object], held: socket.socket) -> None:
        asked.append(question)
        look_up(site, question, held)

    with (
        pytest.MonkeyPatch.context() as patched,
        model_pair(root / "python", rust=False, research=research()) as python,
        model_pair(root / "rust", rust=True, research=research()) as rust,
    ):
        patched.setitem(front.HOLDS, "look_up", kept)
        patched.setattr(Searxng, "find", _find)
        patched.setattr(Searxng, "search", _threads)
        patched.setattr(PageReader, "read", _read)
        patched.setattr(ArcticShift, "posts", _posts)
        patched.setattr(ArcticShift, "top_comments", lambda *_: [Comment(4, "Good beans")])
        for pair, web in zip((python, rust), webs, strict=True):
            pair.strata.judge = web.judge
        yield Two((python, rust), webs, asked)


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
    assert len(two.asked) == 12
    assert "private" not in str(two.asked)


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
    assert " 400 " in two.same(SEARCH, {"query": "x" * 17_000}, handed_on=True)
    assert " 401 " in two.same(SEARCH, {"query": "x"}, "nobody", handed_on=True)
    assert not two.asked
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
        filterswitch.switch("violence", on=on)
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
    assert not two.asked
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
    assert " 403 " in two.same(SEARCH, {"query": "x"}, handed_on=True)
    assert not two.asked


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
    assert not two.asked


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


def test_both_servers_share_the_eight_places(two: Two) -> None:
    side = two.pairs[1].side
    slots = side.site.research
    held = [threading.Event() for _ in range(8)]
    for _ in held:  # as look-ups that the Python server answers itself
        assert slots.enter()
    assert SAID["busy"] in two.one(1, SEARCH, {"query": "x"})
    for _ in held:
        slots.leave()
    assert " 200 " in two.one(1, SEARCH, {"query": "x"})


def _asks_and_leaves(two: Two, body: dict[str, object], seen: Callable[[], bool]) -> None:
    side = two.pairs[1].side
    _now[:] = [two.webs[1]]
    with socket.create_connection(("127.0.0.1", side.port), timeout=5) as client:
        client.sendall(ask(SEARCH, body)(side).encode())
        assert wait_until(seen)


def test_a_client_that_leaves_ends_its_look_up(two: Two, monkeypatch: pytest.MonkeyPatch) -> None:
    ended, make = threading.Event(), gateway_research.web_ops
    web = two.webs[1]

    def made(config: Config, *, found: Found, stopped: Callable[[], bool]) -> WebOps:
        def waits() -> None:
            if wait_until(stopped):
                ended.set()

        web.waits = waits
        return make(config, found=found, stopped=stopped)

    monkeypatch.setattr(gateway_research, "web_ops", made)
    _asks_and_leaves(two, {"query": "x"}, lambda: bool(web.left))
    assert ended.wait(5)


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


def test_a_reader_that_fails_says_nothing_of_why(two: Two) -> None:
    for _ in range(9):  # and keeps no place
        said = two.one(1, READ, {"url": "https://tides.example/fails"})
        assert said.endswith(json.dumps({"ok": False, "text": FAILED["lookup"]}))
    assert "One \\ufffd two" in two.one(1, READ, {"url": "https://tides.example/broken"})


def test_a_program_that_answers_oddly_opens_no_site(two: Two) -> None:
    for answer in (b"{}", b'{"why": []}', b'{"why": [null]}', b'{"why": "no"}', b"[]"):
        web, side = two.webs[1], two.pairs[1].side
        web.left.clear()
        _now[:] = [web]
        ours, theirs = socket.socketpair()
        question = {
            "request": "0" * 8,
            "profile": side.kept["tester profile"],
            "name": "web_read",
            "args": {"url": "https://tides.example/onward"},
            "judged": True,
        }
        reads = threading.Thread(target=front.HOLDS["look_up"], args=(side.site, question, theirs))
        reads.start()
        with ours:
            ours.settimeout(5)
            assert json.loads(ours.recv(4096)) == {"reaches": ["https://gulls.example/"]}
            ours.sendall(answer + b"\n")
            assert not ours.recv(4096)
        reads.join(5)
        assert not reads.is_alive()
        assert "https://gulls.example/" not in web.left, answer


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
