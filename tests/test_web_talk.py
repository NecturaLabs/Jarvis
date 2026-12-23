"""What the web tools tell the Rust program, and what they make of its answers.

A stand-in answers in the program's place, so nothing here needs it built. What the program itself
finds, reads and refuses is tested with the built one (`looked_up`) and in `host-rs`.
"""

import base64
import errno
import io
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
from PIL import Image
from scripted_program import scripts

from jarvis import contract
from jarvis.config import Config, WeatherConfig
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    request_scope,
)
from jarvis.pictures import PictureCache
from jarvis.policy import Origin
from jarvis.web.page import NoTextError, Page, PageError, PageReader
from jarvis_host.toolprogram import ToolProgram
from jarvis_host.web.found import (
    ChallengeError,
    Found,
    NotSentError,
    RedditBusyError,
    RedditUnavailableError,
    SearchUnavailableError,
)
from jarvis_host.web.links import Talk
from jarvis_host.web.ops import PART, WebOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from scripted_program import Make

SAID = contract.WEB["said"]
URL = "https://tides.example/today"
_PLAIN: dict[str, Any] = {
    "ok": True,
    "text": "Fine.",
    "origin": "tool",
    "note": "",
    "refused": None,
    "cause": "",
    "engines": [],
}


class Answers(ToolProgram):
    """Asks what a test has it ask, keeps what it hears, and gives the test's answer."""

    def __init__(self, *asks: dict[str, Any], says: Any = None, **answer: object) -> None:  # ruff: ignore[any-type] - an answer, none or an exception
        super().__init__(Path("/nonexistent"))
        self.asks = asks
        self.says = says if says is not None else {**_PLAIN, **answer}
        self.heard: list[dict[str, Any]] = []
        self.told: list[dict[str, Any]] = []
        self.forgotten: list[str] = []

    @override
    def call(self, name: str, args: dict[str, Any], **given: Any) -> dict[str, Any] | None:
        self.told.append({"name": name, "args": args, **given})
        for number, asked in enumerate(self.asks):
            answered = given["back"]({"ask": number, **asked})
            assert answered["ask"] == number
            self.heard.append(answered["said"])
        if isinstance(self.says, Exception):
            raise self.says
        return dict(self.says) if self.says else None

    @override
    def forget(self, session: str) -> None:
        self.forgotten.append(session)


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    with scripts(tmp_path, monkeypatch) as make:
        yield make


# --- answers --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("origin", "marked"), [("web", Origin.WEB), ("tool", Origin.TOOL_STATUS)])
def test_an_answer_says_whether_its_words_are_someone_elses(origin: str, marked: Origin) -> None:
    ops = WebOps(Config(), Answers(text="High at noon.", origin=origin, note="Say so."))
    said = ops.web_read({"url": URL})
    assert (said.text, said.origin, said.note) == ("High at noon.", marked, "Say so.")


@pytest.mark.parametrize(
    ("cause", "kind"),
    [
        ("not_sent", NotSentError),
        ("challenge", ChallengeError),
        ("no_text", NoTextError),
        ("search", SearchUnavailableError),
        ("reddit", RedditUnavailableError),
        ({"page": 403}, PageError),
        ({"busy": 40}, RedditBusyError),
        ("", None),
        ("one of a later version", None),
    ],
)
def test_a_failure_says_what_it_came_from(cause: object, kind: type[Exception] | None) -> None:
    ops = WebOps(Config(), Answers(ok=False, text="It failed.", origin="web", cause=cause))
    with pytest.raises(OperationError, match="It failed") as failed:
        ops.web_read({"url": URL})
    assert not isinstance(failed.value, OperationRefusedError)
    assert failed.value.origin is Origin.WEB
    assert type(failed.value.__cause__) is (kind or type(None))
    if isinstance(cause, dict):
        number = getattr(failed.value.__cause__, "status" if "page" in cause else "seconds")
        assert [number] == list(cause.values())


@pytest.mark.parametrize("refused", ["", "secret"])
def test_a_refusal_is_no_failure(refused: str) -> None:
    ops = WebOps(Config(), Answers(ok=False, text="Not sent.", refused=refused))
    with pytest.raises(OperationRefusedError, match="Not sent") as said:
        ops.web_search({"query": "tides"})
    assert not refused or said.value.category == refused


_CALLS: dict[str, tuple[dict[str, Any], str, str]] = {
    "time_now": ({"place": "Oslo"}, SAID["time"]["down"], SAID["time"]["down"]),
    "weather": ({}, SAID["weather"]["down"], SAID["weather"]["down"]),
    "web_search": ({"query": "x"}, SAID["search"]["down"], SAID["search"]["down"]),
    "web_read": ({"url": URL}, SAID["page"]["slow"], SAID["page"]["unread"]),
    "reddit_read": ({"post_id": "abc123"}, SAID["reddit"]["down"], SAID["reddit"]["down"]),
    "see_pictures": ({"images": ["i1"]}, SAID["page"]["slow"], SAID["page"]["unread"]),
}


@pytest.mark.parametrize("name", _CALLS)
def test_a_call_without_an_answer_fails_in_its_own_words(name: str) -> None:
    args, late, lost = _CALLS[name]
    for says, words in ((TimeoutError(), late), ({}, lost)):
        ops = WebOps(Config(), Answers(says=says))
        run = next(op.run for op in ops.operations() if op.name == name)
        with pytest.raises(OperationError) as said:
            run(args)
        assert words in str(said.value)


def test_each_search_says_which_engines_answered(caplog: pytest.LogCaptureFixture) -> None:
    engines = [{"answered": ["one"], "silent": []}, {"answered": [], "silent": ["two", "three"]}]
    with caplog.at_level("INFO"):
        WebOps(Config(), Answers(engines=engines)).web_search({"query": "marzipan"})
    assert "answered one; did not answer none" in caplog.text
    assert "answered none; did not answer two, three" in caplog.text
    assert "marzipan" not in caplog.text


def test_a_call_nobody_waits_for_is_left(program: Make) -> None:
    ops = WebOps(Config(), program("while True: hear()\n").link, stopped=lambda: True)
    began = time.monotonic()
    for name, (args, _, _) in _CALLS.items():
        run = next(op.run for op in ops.operations() if op.name == name)
        with pytest.raises(OperationStoppedError):
            run(args)
    assert time.monotonic() - began < 5


# --- the time and the weather ---------------------------------------------------------------------


@pytest.mark.parametrize("foreign", [False, True])
def test_the_weather_is_told_what_it_needs_of_the_owners_settings(*, foreign: bool) -> None:
    config = Config(weather=WeatherConfig(place="Berlin"))
    now = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
    weather = Answers(says={"ok": True, "text": "Sunny.", "spoken": None, "note": None})
    ops = WebOps(config, weather, clock=lambda: now, local_zone=UTC)

    with request_scope(foreign=foreign):
        said = ops.weather({"when": "now"})

    assert (said.text, said.spoken, said.note) == ("Sunny.", "", "")
    assert weather.told[0]["setting"] == {
        "now": round(now.timestamp() * 1_000_000),
        "ahead": 0,
        "twelve_hour": config.clock.twelve_hour,
        "home": {"place": "Berlin", "point": None},
        "temperature_unit": config.weather.temperature_unit,
        "wind_unit": config.weather.wind_unit,
        "outside": foreign,
    }


@pytest.mark.parametrize("refused", [False, True])
def test_a_time_that_is_not_told_says_why(*, refused: bool) -> None:
    said = {"ok": False, "text": "No such place.", "refused": refused}
    with pytest.raises(OperationError, match="No such place") as why:
        WebOps(Config(), Answers(says=said)).time({"place": "Nowhere"})
    assert isinstance(why.value, OperationRefusedError) is refused


# --- what the program asks ------------------------------------------------------------------------


def _fetched(text: str, kind: str = "text/plain") -> dict[str, Any]:
    data = base64.b64encode(text.encode()).decode()
    return {"about": "page", "url": URL, "data": data, "kind": kind, "content_type": kind}


def test_a_page_that_was_fetched_gets_its_words() -> None:
    page = "<html><head><title>Tides</title></head><body><p>High at noon.</p></body></html>"
    asks = Answers(_fetched(page, "text/html"))
    WebOps(Config(), asks).web_read({"url": URL})
    told = asks.heard[0]["page"]
    assert (told["title"], told["url"]) == ("Tides", URL)
    assert "High at noon." in told["text"]
    assert asks.heard[0]["more"] is None


def test_a_long_text_is_told_in_parts() -> None:
    long = "a" * PART + "b" * PART + "c"
    asks = Answers(
        _fetched(long),
        {"about": "more", "of": 1},
        {"about": "more", "of": 2},
        {"about": "more", "of": 2},
    )
    WebOps(Config(), asks).web_read({"url": URL})
    first, second, third, again = asks.heard
    assert first["page"]["text"] + second["text"] + third["text"] == long
    assert (first["more"], second["more"], third["more"]) == (1, 2, None)
    assert again == {"text": "", "more": None}  # none is kept longer than it is needed


@pytest.mark.parametrize(
    ("raised", "kind"),
    [
        (ChallengeError("no"), "challenge"),
        (NoTextError("no"), "no_text"),
        (NotSentError("no"), "not_sent"),
        (PageError("no", status=404), ""),
    ],
)
def test_a_page_without_words_says_what_it_was(raised: PageError, kind: str) -> None:
    def turn(_body: object) -> Page:
        raise raised

    asks = Answers(_fetched("x"))
    WebOps(Config(), asks, turn=turn).web_read({"url": URL})
    assert asks.heard == [
        {"unread": {"words": "no", "status": raised.status, "url": raised.url, "kind": kind}}
    ]


def test_a_site_with_encryption_the_program_does_not_speak_is_read_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused: list[bool] = []

    def read(_self: PageReader, url: str, *, refuse: Callable[[str], bool]) -> Page:
        refused.extend(
            refuse(one) for one in (url, "https://shut.example/", "https://open.example/")
        )
        return Page(url, "Tides", "Old, and public.")

    monkeypatch.setattr(PageReader, "read", read)
    found = Found()
    found.blocked.append("shut.example")
    asks = Answers({"about": "page", "url": URL, "data": None, "kind": "", "content_type": ""})
    WebOps(Config(), asks, found=found).web_read({"url": URL})
    assert asks.heard[0]["page"]["text"] == "Old, and public."
    assert refused == [False, True, False]


def test_a_page_is_read_in_the_browser_where_there_is_one(caplog: pytest.LogCaptureFixture) -> None:
    asks = Answers({"about": "browse", "url": URL})
    ops = WebOps(Config(), asks)
    ops.web_read({"url": URL})
    ops.browse = lambda url: Page(url, "Tides", "Drawn by its script.")
    ops.web_read({"url": URL})

    def shut(_url: str) -> Page:
        raise PageError("no", status=403)

    ops.browse = shut
    with caplog.at_level("INFO"):
        ops.web_read({"url": URL})
    without, there, refused = asks.heard
    assert without["unread"]["words"] == SAID["page"]["unread"]
    assert there["page"]["text"] == "Drawn by its script."
    assert refused["unread"]["status"] == 403
    assert "could not read a page either (403)" in caplog.text
    assert "tides.example" not in caplog.text


def _drawn(size: tuple[int, int] = (32, 12)) -> str:
    drawn = io.BytesIO()
    Image.new("RGB", size, "red").save(drawn, format="PNG")
    return base64.b64encode(drawn.getvalue()).decode()


def test_the_pictures_that_were_asked_for_are_seen_in_their_order() -> None:
    def see(number: int, data: str | None) -> dict[str, Any]:
        asked = {"about": "see", "number": number, "name": f"i{number}", "at_full_size": False}
        return {**asked, "url": URL, "data": data}

    broken = base64.b64encode(b"no picture").decode()
    asks = Answers(see(2, _drawn((8, 8))), see(1, _drawn()), see(3, broken))
    said = WebOps(Config(), asks).see_pictures({"images": ["i1", "i2", "i3"]})
    assert [(one.width, one.height) for one in said.looks] == [(32, 12), (8, 8)]
    assert asks.heard[:2] == [{"size": [8, 8]}, {"size": [32, 12]}]
    assert asks.heard[2]["why"]


def test_a_picture_the_program_cannot_fetch_is_fetched_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused: list[bool] = []

    def picture(_self: PageReader, url: str, *, refuse: Callable[[str], bool]) -> bytes:
        refused.append(refuse("https://shut.example/"))
        if url != URL:
            raise PageError("the site did not answer")
        return base64.b64decode(_drawn())

    monkeypatch.setattr(PageReader, "picture", picture)
    found = Found()
    found.blocked.append("shut.example")
    see = {"about": "see", "number": 1, "name": "i1", "at_full_size": True, "data": None}
    asks = Answers({**see, "url": URL}, {**see, "url": "https://gone.example/"})
    said = WebOps(Config(), asks, found=found).see_pictures({"images": ["i1"]})
    assert [(one.width, one.height) for one in said.looks] == [(32, 12)]
    assert asks.heard[1] == {"why": "the site did not answer"}
    assert refused == [True, True]


def test_a_picture_is_kept_for_the_chat_to_show(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    show = {"about": "show", "title": "Tides", "url": URL}
    broken = base64.b64encode(b"no picture").decode()
    asks = Answers({**show, "data": _drawn()}, {**show, "data": broken}, {**show, "data": None})
    asks.says = {**_PLAIN, "picture": "/a.png", "caption": "Tides"}

    def gone(*_: object, **_more: object) -> bytes:
        raise PageError("the site did not answer")

    monkeypatch.setattr(PageReader, "picture", gone)
    shown = PictureCache(tmp_path)
    said = WebOps(Config(), asks, shown=shown).show_image({"image_id": "i1"})
    assert (said.picture, said.caption) == ("/a.png", "Tides")
    kept, unfit, unfetched = asks.heard
    assert Path(kept["shown"]["path"]).is_file()
    assert (kept["shown"]["width"], kept["shown"]["height"]) == (32, 12)
    assert unfit["unfit"]
    assert unfetched == {"unfetched": "the site did not answer"}

    def full(_self: PictureCache, _picture: object) -> Path:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(PictureCache, "keep", full)
    asks.asks, asks.heard = asks.asks[:1], []
    WebOps(Config(), asks, shown=shown).show_image({"image_id": "i1"})
    assert asks.heard == [{"unkept": "No space left on device"}]


def test_a_channel_without_pictures_shows_none() -> None:
    asks = Answers()
    ops = WebOps(Config(), asks)
    with pytest.raises(OperationError, match=SAID["answers"]["only_chat"]):
        ops.show_image({"image_id": "i1"})
    assert asks.told == []
    assert not {"show_image", "image_search"} & {op.name for op in ops.operations()}


def test_the_program_hears_what_is_remembered_and_where_it_may_go(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reaches = {"about": "reaches", "addresses": [URL, "https://bad.example/"]}
    asks = Answers({"about": "memories", "query": "lock"}, reaches, {"about": "of a later version"})
    found = Found()
    ops = WebOps(Config(), asks, found=found, memories=lambda query: [f"{query} \ud83d code"])
    ops.web_search({"query": "x"})
    found.leaves = lambda addresses: ["bad" * ("bad" in one) for one in addresses]
    ops.web_search({"query": "x"})
    assert asks.heard[0] == {"kept": ["lock \ufffd code"]}  # half a character fits in no line
    assert asks.heard[1] == {"why": []}  # nobody is asked, so nobody minds
    assert asks.heard[4] == {"why": ["", "bad"]}
    assert asks.heard[2] == {}
    assert "something unknown (of a later version)" in caplog.text


# --- the links of a conversation ------------------------------------------------------------------


def _linked(found: Found, revision: int, *urls: str) -> dict[str, Any]:
    record = {**found.record(), "urls": list(urls)}
    return {**_PLAIN, "links": {"revision": revision, "record": record}}


def test_the_links_of_an_answer_are_known_here_and_an_older_one_changes_nothing() -> None:
    found, asks = Found(), Answers({"about": "links"})
    ops = WebOps(Config(), asks, found=found)
    for revision, url, known in ((3, "a", ["a"]), (2, "b", ["a"]), (4, "c", ["c"])):
        asks.says = _linked(found, revision, url)
        asks.asks = asks.asks if revision == 3 else ()
        ops.web_read({"url": URL})
        assert list(found.urls) == known
    assert asks.heard[0]["record"]["urls"] == []  # what a program that was just started is told
    assert [call["setting"]["links"]["seen"] for call in asks.told] == [0, 3, 3]


def test_a_new_conversation_forgets_and_takes_no_answer_of_the_one_before() -> None:
    found, asks = Found(), Answers()
    ops = WebOps(Config(), asks, found=found)
    asks.says = _linked(found, 1, "a")
    ops.web_read({"url": URL})

    class Late(Answers):
        """Answers once the conversation it was asked in is over."""

        @override
        def call(self, name: str, args: dict[str, Any], **given: Any) -> dict[str, Any] | None:
            ops.reset()
            return super().call(name, args, **given)

    ops.reset()
    assert not found.urls
    assert len(asks.forgotten) == 1
    late = Late(says=_linked(found, 9, "b"))
    ops = WebOps(Config(), late, found=(found := Found()))
    ops.web_read({"url": URL})
    assert not found.urls


def test_what_the_browser_met_is_told_until_the_program_heard_it() -> None:
    found, asks = Found(), Answers(says={})
    ops = WebOps(Config(), asks, found=found)
    found.challenge(URL)
    for _ in range(2):
        with pytest.raises(OperationError):
            ops.web_search({"query": "x"})
    asks.says = _PLAIN
    ops.web_search({"query": "x"})
    ops.web_search({"query": "x"})
    told = [call["setting"]["links"]["challenges"] for call in asks.told]
    assert [len(one) for one in told] == [1, 1, 1, 0]


def test_a_conversation_has_a_session_that_is_forgotten_with_its_tools(program: Make) -> None:
    script = program("while True:\n    call = hear()\n    if 'id' in call: answer(call, ok=True)\n")
    one, two = Talk(script.link), Talk(script.link)
    for talk in (one, two):
        talk.ask("x", {}, {}, within=5.0)
    first, second = (call["session"] for call in script.told[1:])
    assert first != second

    del one, talk
    two.ask("x", {}, {}, within=5.0)

    assert {"type": "forget", "session": first} in script.told
    assert {"type": "forget", "session": second} not in script.told
    two.forget()
    two.ask("x", {}, {}, within=5.0)
    assert {"type": "forget", "session": second} in script.told


# --- how a call is asked about --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "words"),
    [
        ({"url": URL}, SAID["does"]["web_read"].format(site="tides.example")),
        ({"result": 1}, SAID["does"]["web_read"].format(site="gulls.example")),
        ({"result": 1, "url": "https://gulls.example"}, "gulls.example"),
        ({"result": 1, "url": URL}, SAID["does"]["unnamed"]),
        ({"result": 7}, SAID["does"]["unnamed"]),
        ({"url": "https://[broken"}, SAID["does"]["unknown_site"]),
    ],
)
def test_a_question_about_a_page_names_its_site(args: dict[str, Any], words: str) -> None:
    found = Found()
    found.listed.items, found.listed.last = {1: "https://gulls.example/"}, 1
    ops = WebOps(Config(), Answers(), found=found)
    summary = next(op.spoken_summary for op in ops.operations() if op.name == "web_read")
    assert summary is not None
    assert words in summary(args)
