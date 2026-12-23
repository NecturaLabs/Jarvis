"""Whole conversations of the web tools with the Rust program (ADR 0072), and what may go wrong.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. The web is made up by `web_answers_world.py`. `fixtures/web/look_ups.json` holds what was
said in 160 conversations when Python and Rust both answered them, and agreed: whole for the first
eight, a digest of each call for the others. After a deliberate change of the words,
`JARVIS_WEB_KEEP=1` writes it anew; read what changed in the first eight.
"""

from __future__ import annotations

import functools
import hashlib
import html
import json
import os
import random
import re
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from zoneinfo import ZoneInfo

import httpx
import pytest
from looked_up import number
from rust_relay import RELAYED, Handled, Relay, World
from waiting import wait_until
from web_answers_world import WHY, WORDS, Web, calls, luck, run

from jarvis import contract
from jarvis.config import ClockConfig, Config, OwnerConfig, ResearchConfig
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    inert,
    request_scope,
)
from jarvis.pictures import PictureCache
from jarvis.web.page import NO_TEXT, NoTextError, Page
from jarvis_host.reader.lookups import reason
from jarvis_host.web import links
from jarvis_host.web import ops as web_ops
from jarvis_host.web.found import Found
from jarvis_host.web.links import SEARCHES, Talk
from jarvis_host.web.ops import PART, WebOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from jarvis.web.page import Body
    from jarvis_host.toolprogram import ToolProgram

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")

KEPT: Final = Path(__file__).with_name("fixtures") / "web" / "look_ups.json"
SEEDS: Final = 160
AT_ONCE: Final = 20  # conversations of one test
SERVICE: Final = "http://127.0.0.1:1"  # where nobody listens, should a request not end here
# A pause the archive asked for runs down while the test goes on.
_SECONDS = re.compile(r"about \d+ seconds|in \d+ seconds")
_HALF = re.compile(r"[\ud800-\udfff]")


class Net:
    """The web of the conversation under way, behind one program."""

    def __init__(self, folder: Path) -> None:
        """Start a program whose requests all end here."""
        super().__init__()
        self.web = Web(0)
        self.client = httpx.Client(transport=httpx.MockTransport(self.answer))
        world = World(time.monotonic, lambda _s: None, random.SystemRandom())
        self._relay = Relay(Handled(self.client), folder, world)
        self.program: ToolProgram = self._relay.program
        self.instead: Callable[[httpx.Request], httpx.Response | None] = lambda _request: None

    def answer(self, request: httpx.Request) -> httpx.Response:
        return self.instead(request) or self.web.answer(request)

    def close(self) -> None:
        self._relay.close()


@pytest.fixture(name="net")
def _net(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Net]:
    net = Net(tmp_path_factory.mktemp("rust"))
    yield net
    net.close()


def ops_of(net: Net, config: Config, **more: Any) -> WebOps:  # ruff: ignore[any-type] - `WebOps`' own
    return WebOps(config, net.program, **more)


def _told(name: str, call: Callable[[], object], cache: Path) -> dict[str, object]:
    """Return all that the model, the chat and the gateway are told by one call."""
    try:
        said = call()
    except OperationError as exc:
        told: dict[str, object] = {
            "error": type(exc).__name__,
            "text": str(exc),
            "origin": exc.origin,
            "note": exc.note,
            "category": exc.category,
            "gateway": reason(exc) if name in contract.WEB["lookups"] else "",
        }
    else:
        assert isinstance(said, Result)
        told = {
            "text": said.text,
            "origin": said.origin,
            "note": said.note,
            "caption": said.caption,
            "picture": said.picture.removeprefix(str(cache)),
            "looks": [(one.name, one.mime, one.width, one.height) for one in said.looks],
        }
    return {
        name: _plain(value) if isinstance(value, str) else value for name, value in told.items()
    }


def _plain(text: str) -> str:
    return _SECONDS.sub("some seconds", _HALF.sub("\ufffd", text))


def _conversation(net: Net, seed: int, folder: Path) -> list[Any]:
    """Return what every call of the seed's conversation says, asks and leaves, as JSON has it."""
    net.web = web = Web(seed)
    rng = random.Random(f"{seed} settings")  # ruff: ignore[suspicious-non-cryptographic-random-usage] - the same each time
    research = ResearchConfig(
        searxng_url=SERVICE,
        results=rng.randint(1, 8),
        page_chars=rng.choice([500, 900, 2800, 9000]),
        reddit_comments=rng.randint(1, 10),
        read_ahead=0,
        read_first=rng.choice([0, 2]) if web.reads else 0,
    )
    config = Config(
        research=research,
        clock=ClockConfig(twelve_hour=luck(rng, 0.5)),
        owner=OwnerConfig(name=rng.choice(["", "Vera Quill", "Ada"]), about="collects kettles"),
    )
    now = datetime(2026, 11, 21, 14, 5, 10, tzinfo=UTC) + timedelta(minutes=rng.randrange(600_000))
    found = Found()
    if luck(rng, 0.6):
        found.leaves = web.leaves
    ops = ops_of(
        net,
        config,
        clock=lambda: now,
        local_zone=ZoneInfo(
            rng.choice(["Europe/Berlin", "Asia/Kolkata", "America/St_Johns", "UTC"])
        ),
        shown=PictureCache(folder),
        uptime=lambda: 0.0,
        found=found,
        browser_offered=luck(rng, 0.3),
        memories=lambda _query: [
            "the owner keeps a kettle of steel in Hamburg",
            " ".join(WORDS[:9]),
        ],
        turn=_turned,
    )
    ops.check_sources = luck(rng, 0.3)
    ops.knows_given = luck(rng, 0.8)
    if luck(rng, 0.3):
        ops.browse = web.browse
    operations = {op.name: op for op in ops.operations()}
    foreign, words = luck(rng, 0.3), f"look at {web.addresses[0]} please"
    told: list[object] = []
    for name, args in calls(web, 12):
        with request_scope(foreign=foreign, words="" if foreign else words):
            said = _told(name, functools.partial(run, operations[name], args), folder)
        call = {"call": (name, args), "said": said, "record": _whole(found.record())}
        told.append({**call, "sent": sorted(web.sent), "asked": sorted(web.asked)})
        web.sent.clear()
        web.asked.clear()
    return json.loads(json.dumps(told, default=str))


def _turned(body: Body) -> Page:
    """Return a page of the made-up web without the parts of a page reader that may change.

    Raises:
        NoTextError: it shows none.
    """
    text = body.data.decode(body.encoding or "utf-8", "replace")
    if "html" not in body.kind:
        return Page(body.url, "", text)
    title = re.search(r"<title>(.*?)</title>", text, re.DOTALL)
    own = re.search(r'og:image" content="(.*?)"', text)
    shown = re.findall(r'<img src="(.*?)" alt="(.*?)"', text, re.DOTALL)
    text = re.sub(r"<script>.*?</script>|<head>.*?</head>", "", text, flags=re.DOTALL)
    text = html.unescape(re.sub(r"</(?:p|h2|li|ul)>", "\n", text).replace("\n\n", "\n"))
    text = re.sub(r"</?(?:html|body|article|div|p|h2|ul|li|img)\b[^>]*>", "", text).strip()
    if not text:
        raise NoTextError(NO_TEXT, url=body.url)
    return Page(
        body.url,
        html.unescape(title[1]) if title else "",
        text,
        own[1] if own else "",
        tuple((address, html.unescape(words)) for address, words in shown),
    )


def _digest(call: object) -> str:
    said = json.dumps(call, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(said.encode()).hexdigest()[:12]


@pytest.mark.parametrize("first", range(0, SEEDS, AT_ONCE))
def test_the_words_stay_what_both_languages_said(net: Net, tmp_path: Path, first: int) -> None:
    kept = json.loads(KEPT.read_text(encoding="utf-8"))
    for seed in range(first, first + AT_ONCE):
        told = _conversation(net, seed, tmp_path)
        digests = [_digest(call) for call in told]
        if os.environ.get("JARVIS_WEB_KEEP"):
            kept["digests"][str(seed)] = digests
            if str(seed) in kept["said"]:
                kept["said"][str(seed)] = [call["said"] for call in told]
            continue
        for at, whole in enumerate(kept["said"].get(str(seed), [])):
            assert told[at]["said"] == whole, (f"seed {seed}, call {at}", told[at]["call"])
        assert digests == kept["digests"][str(seed)], seed
    if os.environ.get("JARVIS_WEB_KEEP"):
        KEPT.write_text(_lines(kept), encoding="utf-8")


def _lines(kept: dict[str, dict[str, object]]) -> str:
    """Return the file with a line for each conversation."""
    parts = (
        f'"{part}": {{\n'
        + ",\n".join(f'"{seed}": {json.dumps(one, ensure_ascii=False)}' for seed, one in of.items())
        + "\n}"
        for part, of in kept.items()
    )
    return "{" + ",\n".join(parts) + "}\n"


def _whole(value: Any) -> Any:  # ruff: ignore[any-type] - any JSON
    match value:
        case str():
            return _HALF.sub("\ufffd", value)
        case list() | tuple():
            return [_whole(one) for one in value]
        case dict():
            return {name: _whole(one) for name, one in value.items()}
        case _:
            return value


PAGE: Final = "https://kettles.example/descale"
HTML: Final = {"content-type": "text/html; charset=utf-8"}


def _page(*paragraphs: str) -> httpx.Response:
    text = "".join(f"<p>{one}</p>" for one in paragraphs)
    page = f"<html><title>Kettles</title><body><article>{text}</article></body></html>"
    return httpx.Response(200, headers=HTML, stream=httpx.ByteStream(page.encode()))


def _results(*addresses: str) -> httpx.Response:
    hits = [
        {"url": one, "title": f"T{n}", "content": "A kettle."} for n, one in enumerate(addresses)
    ]
    return httpx.Response(200, json={"results": hits})


def _small_web(net: Net, *addresses: str, page: Callable[[], httpx.Response] | None = None) -> None:
    """Have every search find `addresses`, and every page say how to descale."""
    text = "Descale with citric acid. " * 20

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "127.0.0.1":
            return _results(*(addresses or (PAGE,)))
        net.web.sent.append(str(request.url))
        return page() if page is not None else _page(text)

    net.instead = answer


def _run(ops: WebOps, name: str, **args: object) -> Result:
    op = next(op for op in ops.operations() if op.name == name)
    with request_scope(foreign=False, words="How do I descale it?"):
        said = run(op, args)
    assert isinstance(said, Result)
    return said


def _config(**research: Any) -> Config:  # ruff: ignore[any-type] - any setting
    return Config(research=ResearchConfig(searxng_url=SERVICE, **({"read_ahead": 0} | research)))


def test_a_result_number_opens_nothing_an_address_could_not(net: Net) -> None:
    _small_web(net)
    found = Found()
    ops = ops_of(net, _config(), found=found)
    number(found.listed, "http://127.0.0.1:8080/admin", "http://localhost/", "file:///etc/passwd")

    for result in (1, 2, 3):
        with pytest.raises(OperationError, match="could not be read"):
            _run(ops, "web_read", result=result)
    assert net.web.sent == []


@pytest.mark.parametrize("status", [200, 403])
def test_a_page_read_ahead_for_a_forgotten_conversation_is_not_kept(net: Net, status: int) -> None:
    asked, release = threading.Event(), threading.Event()

    def held() -> httpx.Response:
        asked.set()
        assert release.wait(5)
        old = _page("Old words of the page. " * 20)
        return old if status == 200 else httpx.Response(status, stream=httpx.ByteStream(b"no"))

    _small_web(net, page=held)
    found = Found()
    ops = ops_of(net, _config(read_ahead=1), found=found)
    _run(ops, "web_search", query="kettle")
    assert asked.wait(5)

    ops.reset()
    release.set()
    for thread in [one for one in threading.enumerate() if one.name == SEARCHES]:
        thread.join(5)
    assert found.record()["listed"] == {"last": 1, "items": []}
    assert not found.record()["given"]
    assert not found.record()["blocked"]

    _small_web(net, page=lambda: _page("New words of the page. " * 20))
    assert "New words" in _run(ops, "web_read", url=PAGE).text


def test_a_crash_loses_no_link_and_the_next_call_is_answered(net: Net) -> None:
    _small_web(net, PAGE, "https://tea.example/")
    found = Found()
    ops = ops_of(net, _config(), found=found)
    _run(ops, "web_search", query="kettle")
    before = found.record()

    os.kill(net.program.pid, signal.SIGKILL)
    assert wait_until(lambda: not net.program.pid)

    assert "citric acid" in _run(ops, "web_read", result=2).text
    assert found.record()["listed"] == before["listed"]
    assert _run(ops, "web_search", query="tea").text.count("\n3. T0") == 1


def test_a_program_that_ends_with_the_call_fails_that_call_alone(net: Net) -> None:
    ops = ops_of(net, _config())

    def kill() -> httpx.Response:
        if not net.web.sent[1:]:
            os.kill(net.program.pid, signal.SIGKILL)
        return _page("Descale with citric acid. " * 20)

    _small_web(net, page=kill)
    _run(ops, "web_search", query="kettle")
    with pytest.raises(OperationError, match="couldn't be read"):
        _run(ops, "web_read", result=1)
    assert net.web.sent == [PAGE]  # it is not asked for again
    assert "citric acid" in _run(ops, "web_read", result=1).text


def test_pages_are_read_side_by_side(net: Net) -> None:
    together = threading.Barrier(3, timeout=5)

    def page() -> httpx.Response:
        together.wait()
        return _page("Descale with citric acid. " * 20)

    _small_web(net, page=page)
    ops = ops_of(net, _config())
    with ThreadPoolExecutor(3) as pool:
        said = pool.map(lambda n: _run(ops, "web_read", url=f"{PAGE}/{n}").text, range(3))
        assert all("citric acid" in text for text in said)


def test_calls_at_once_give_no_number_twice(net: Net) -> None:
    net.instead = lambda request: (
        _results(*(f"https://{request.url.params['q']}.example/{n}" for n in range(5)))
        if request.url.host == "127.0.0.1"
        else _page("Descale with citric acid. " * 20)
    )
    found = Found()
    ops = ops_of(net, _config(results=5), found=found)

    def one(number: int) -> str:
        if number % 3 == 0:
            return _run(ops, "web_read", url=f"https://read{number}.example/").text
        return _run(ops, "web_search", query=f"q{number}").text

    with ThreadPoolExecutor(8) as pool:
        said = list(pool.map(one, range(30)))
    numbers = [int(n) for text in said for n in re.findall(r"^(\d+)\. T", text, re.MULTILINE)]
    assert sorted(numbers) == list(range(1, 101))
    for text in said:  # each number stands for what its own search said
        for given, address in re.findall(r"^(\d+)\. T.*\n   (\S+)", text, re.MULTILINE):
            assert found.listed.items.get(int(given), address) == address
    assert found.record()["listed"]["last"] == 100


def test_a_text_longer_than_a_line_comes_whole(net: Net) -> None:
    many = [f"🫖 абв {n} " + "ж" * 150 for n in range(4500)]
    many[4400] = "The lid is cleaned with oat flour."
    _small_web(net, page=lambda: _page(*many))
    ops = ops_of(net, _config())
    assert sum(map(len, many)) > 2 * PART

    assert "oat flour" in _run(ops, "web_read", url=PAGE, find="lid oat flour").text


def test_half_a_character_ends_no_look_up(net: Net) -> None:
    broken = (
        b'{"results": [{"url": "https://kettles.example/", "title": "a \\ud83e b", "content": ""}]}'
    )
    net.instead = lambda _request: httpx.Response(200, content=broken)
    ops = ops_of(net, _config())

    assert "a \ufffd b" in _run(ops, "web_search", query="kettle").text


def test_a_look_up_nobody_wants_any_more_ends_at_once(net: Net) -> None:
    release, stop = threading.Event(), threading.Event()

    def held() -> httpx.Response:
        stop.set()
        release.wait(20)
        return _page("Late.")

    _small_web(net, page=held)
    ops = ops_of(net, _config(), stopped=stop.is_set)
    began = time.monotonic()
    try:
        with pytest.raises(OperationStoppedError):
            _run(ops, "web_read", url=PAGE)
        assert time.monotonic() - began < 5
    finally:
        release.set()


def test_a_look_up_that_takes_too_long_says_so(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    def held() -> httpx.Response:
        release.wait(20)
        return _page("Late.")

    monkeypatch.setattr(links, "WITHIN_S", 0.5)
    _small_web(net, page=held)
    ops = ops_of(net, _config())
    try:
        with pytest.raises(OperationError, match="the page took too long to answer"):
            _run(ops, "web_read", url=PAGE)
    finally:
        release.set()
    _small_web(net)
    assert "citric acid" in _run(ops, "web_read", url=PAGE).text  # by another program


def test_what_the_program_waits_for_here_is_not_its_own_time(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(links, "WITHIN_S", 0.5)
    _small_web(net, page=lambda: _page(""))
    ops = ops_of(net, _config())

    def browse(url: str) -> Page:
        time.sleep(1.2)
        return Page(url, "Kettles", "Read slowly, in the browser.")

    ops.browse = browse
    assert "in the browser" in _run(ops, "web_read", url=PAGE).text


def test_a_filter_that_fails_lets_nothing_through(net: Net) -> None:
    def fails(_addresses: Sequence[str]) -> list[str]:
        raise RuntimeError

    away = httpx.Response(302, headers={"location": "https://away.example/"})
    _small_web(net, page=lambda: away)
    found = Found()
    found.leaves = fails
    ops = ops_of(net, _config(), found=found)

    with pytest.raises(OperationError):
        _run(ops, "web_read", url=PAGE)
    assert not any("away.example" in address for address in net.web.sent)


def test_a_filter_that_does_not_answer_for_each_address_lets_nothing_through(net: Net) -> None:
    away = httpx.Response(302, headers={"location": "https://away.example/"})
    _small_web(net, page=lambda: away)
    found = Found()
    found.leaves = lambda _addresses: []
    ops = ops_of(net, _config(), found=found)

    with pytest.raises(OperationRefusedError):
        _run(ops, "web_read", url=PAGE)
    assert net.web.sent == [PAGE]


@pytest.mark.parametrize("about", ["page", "see", "show"])
def test_what_python_fetches_for_the_program_is_held_to_the_filter(
    net: Net, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, about: str
) -> None:
    # A site whose encryption the program does not know: it says the address, and brings no bytes.
    away = httpx.Response(302, headers={"location": "https://away.example/x.png"})
    _small_web(net, page=lambda: away)
    monkeypatch.setattr(web_ops, "public_client", lambda: net.client)
    found = Found()
    found.leaves = lambda addresses: [WHY for _ in addresses]
    ops = ops_of(net, _config(), found=found, shown=PictureCache(tmp_path))
    asked = {"about": about, "url": "https://kettles.example/k.png", "data": None}

    said = ops.answer_program(
        {**asked, "name": "k", "title": "k", "number": 1, "at_full_size": True}, {}
    )

    assert WHY in str(said)
    assert net.web.sent == ["https://kettles.example/k.png"]


def test_a_verification_screen_the_browser_met_holds_for_the_program_too(net: Net) -> None:
    _small_web(net)
    found = Found()
    ops = ops_of(net, _config(), found=found)
    ops.check_sources = True
    _run(ops, "web_search", query="kettle")  # the program has the conversation from here on
    with found.lock:
        found.challenge(PAGE)

    with pytest.raises(OperationError, match="browser challenge"):
        _run(ops, "web_read", result=1)
    assert net.web.sent == []


def test_what_a_page_read_ahead_adds_after_the_answer_is_kept(net: Net) -> None:
    release = threading.Event()

    def held() -> httpx.Response:
        assert release.wait(5)
        return httpx.Response(403, stream=httpx.ByteStream(b"no"))

    _small_web(net, page=held)
    found = Found()
    ops = ops_of(net, _config(read_ahead=1), found=found)
    _run(ops, "web_search", query="kettle")
    assert not found.record()["blocked"]

    release.set()
    for thread in [one for one in threading.enumerate() if one.name == SEARCHES]:
        thread.join(5)
    assert found.record()["blocked"] == ["kettles.example"]


def test_marks_that_are_spelled_out_later_count_in_what_a_search_reads(net: Net) -> None:
    _small_web(net, page=lambda: _page("&lt;&gt;" * 3000))
    said = _run(ops_of(net, _config(page_chars=900)), "web_search", query="kettle", read=1).text

    _, read = said.split("(kettles.example):\n", 1)
    assert 0 < len(inert(read)) <= 900
    assert set(read) == {"<", ">"}


def test_a_page_read_ahead_for_a_stopped_search_holds_up_no_later_read(net: Net) -> None:
    release, stop = threading.Event(), threading.Event()

    def held() -> httpx.Response:
        stop.set()
        assert release.wait(20)
        return _page("Late words. " * 20)

    _small_web(net, page=held)
    ops = ops_of(net, _config(), stopped=stop.is_set)
    with pytest.raises(OperationStoppedError):
        _run(ops, "web_search", query="kettle", read=1)
    release.set()
    stop.clear()

    _small_web(net)
    began = time.monotonic()
    assert "citric acid" in _run(ops, "web_read", url=PAGE).text
    assert time.monotonic() - began < contract.WEB["answers"]["ahead_wait_s"] / 2


def test_after_a_crash_the_same_search_is_noted_too(net: Net) -> None:
    _small_web(net)
    found = Found()
    ops = ops_of(net, _config(), found=found)
    _run(ops, "web_search", query="kettle")

    os.kill(net.program.pid, signal.SIGKILL)
    assert wait_until(lambda: not net.program.pid)

    assert "\n2. T0" in _run(ops, "web_search", query="kettle").text
    assert found.record()["listed"] == {"last": 2, "items": [(1, PAGE), (2, PAGE)]}


def test_a_screen_the_browser_meets_during_a_look_up_is_not_forgotten(net: Net) -> None:
    found, other = Found(), "https://tea.example/screen"

    def meanwhile() -> httpx.Response:
        with found.lock:
            found.challenge(other)
        return _page("Descale with citric acid. " * 20)

    _small_web(net, page=meanwhile)
    ops = ops_of(net, _config(), found=found)
    ops.check_sources = True
    _run(ops, "web_read", url=PAGE)
    assert found.record()["challenges"] == [other]

    net.web.sent.clear()
    with pytest.raises(OperationError, match="browser challenge"):
        _run(ops, "web_read", url=other)
    assert net.web.sent == []


SECRET: Final = "https://kettles.example/f?token=9f8Kq2LmZ7xWv4TnR3bYc6HdJ1sGp5Ae"


@pytest.mark.parametrize("by", ["file", "user"])
def test_an_address_given_with_a_call_that_was_stopped_stays_given(
    net: Net, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    def stops(*_args: object, **_more: object) -> None:
        raise OperationStoppedError("stopped")

    _small_web(net)
    found = Found()
    ops = ops_of(net, _config(), found=found)
    _run(ops, "web_read", url=PAGE)  # the program has the conversation from here on
    with found.lock:
        found.challenge("https://tea.example/screen")
    if by == "file":
        found.given.add(SECRET)
    read = next(op for op in ops.operations() if op.name == "web_read")
    words = f"read {SECRET}" if by == "user" else "read it"
    with monkeypatch.context() as patch, request_scope(foreign=False, words=words):
        patch.setattr(Talk, "answered", stops)
        with pytest.raises(OperationStoppedError):
            run(read, {"url": SECRET})

    _run(ops, "web_read", url=f"{PAGE}/2")
    assert "citric acid" in _run(ops, "web_read", url=SECRET).text
    assert found.record()["challenges"] == ["https://tea.example/screen"]


def test_a_known_screen_that_python_is_led_to_is_told_as_one(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    away = httpx.Response(302, headers={"location": "https://tea.example/screen"})
    _small_web(net, page=lambda: away)
    monkeypatch.setattr(web_ops, "public_client", lambda: net.client)
    found = Found()
    found.challenge("https://tea.example/screen")
    ops = ops_of(net, _config(), found=found)
    ops.check_sources = True

    said = ops.answer_program({"about": "page", "url": PAGE, "data": None}, None)
    assert said["unread"]["kind"] == "challenge"


def test_the_program_forgets_with_the_conversation(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    _small_web(net)
    ops = ops_of(net, _config())
    _run(ops, "web_search", query="kettle")
    forgotten: list[str] = []
    monkeypatch.setattr(net.program, "forget", forgotten.append)
    ops.reset()
    assert len(forgotten) == 1
