"""The look-ups of the terminal client in `jarvis-reader`, with a stand-in for the Rust program."""

from typing import TYPE_CHECKING, Any, cast

import pytest
from test_web_talk import Answers

from jarvis import contract
from jarvis.web.page import Body, Page
from jarvis_host.reader.lookups import LookUps
from jarvis_host.web import online
from jarvis_host.web.ops import WebOps

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import Config
    from jarvis_host.reader.pages import Pages

SAID, FAILED = contract.TEXTS["look_up"], contract.TEXTS["web_failure"]
URL = "https://tides.example/today"


class _Pages:
    """In place of the sandbox for pages."""

    started = 0

    def start(self) -> None:
        self.started += 1

    @staticmethod
    def page(body: Body, stopped: Callable[[], bool]) -> Page:
        assert not stopped()
        return Page(body.url, "", body.data.decode())


@pytest.fixture(name="asks")
def _asks(monkeypatch: pytest.MonkeyPatch) -> Callable[..., tuple[LookUps, Answers]]:
    def make(*asked: dict[str, Any], denied: frozenset[str] = frozenset(), **says: object) -> Any:  # ruff: ignore[any-type] - a pair
        program = Answers(*asked, **says)

        def ops(config: Config, _program: object, **more: Any) -> WebOps:  # ruff: ignore[any-type] - `WebOps`' own
            return WebOps(config, program, **more)

        monkeypatch.setattr(online, "WebOps", ops)
        return LookUps(cast("Pages", _Pages()), denied=denied), program

    return make


def _look_up(ups: LookUps, name: str, args: dict[str, object], **more: Any) -> dict[str, object]:  # ruff: ignore[any-type] - `look_up`'s own
    return ups.look_up(name, args, more.get("leaves"), lambda: False)


def test_a_page_is_read_apart_and_told(asks: Callable[..., tuple[LookUps, Answers]]) -> None:
    page = {"about": "page", "url": URL, "data": "SGlnaA==", "kind": "text/plain"}
    ups, program = asks({**page, "content_type": "text/plain"}, text="High at noon.", origin="web")
    said = _look_up(ups, "web_read", {"url": URL})
    assert said == {"ok": True, "text": "High at noon.", "listed": []}
    assert program.heard[0]["page"]["text"] == "High"
    assert cast("_Pages", ups.pages).started == 1
    web = program.told[0]["setting"]["web"]
    assert (web["checks_sources"], web["knows_given"], web["asks"]) == (True, False, False)
    assert (web["read_ahead"], web["read_first"]) == (0, 0)  # the client asks for what it wants


def test_the_program_is_told_that_somebody_judges_where_a_page_leads(
    asks: Callable[..., tuple[LookUps, Answers]],
) -> None:
    ups, program = asks({"about": "reaches", "addresses": [URL]})
    _look_up(ups, "web_read", {"url": URL}, leaves=lambda addresses: ["no" for _ in addresses])
    assert program.told[0]["setting"]["web"]["asks"] is True
    assert program.heard == [{"why": ["no"]}]


@pytest.mark.parametrize(
    ("cause", "words"),
    [
        ("not_sent", "It failed."),
        (
            "challenge",
            "A browser challenge replaced this page. It was not read. Use another source.",
        ),
        ("no_text", FAILED["no_text"]),
        ("search", FAILED["search"]),
        ("reddit", FAILED["reddit"]),
        ({"busy": 40}, "Reddit archive is busy. Try again in 40 seconds."),
        ({"page": 403}, FAILED["refused"]),
        ({"page": 410}, "The page returned HTTP 410."),
        ({"page": 0}, "The page could not be opened. Check that it is a public web address."),
        ("", FAILED["lookup"]),
    ],
)
def test_a_failure_is_told_in_fixed_words(
    asks: Callable[..., tuple[LookUps, Answers]], cause: object, words: str
) -> None:
    ups, _ = asks(ok=False, text="It failed.", cause=cause)
    said = _look_up(ups, "web_read", {"url": URL})
    assert (said["ok"], said["text"], said["listed"]) == (False, words, [])
    assert said.get("reason") == ("challenge" if cause == "challenge" else None)


def test_a_thread_that_is_not_there_is_told_as_that(
    asks: Callable[..., tuple[LookUps, Answers]],
) -> None:
    ups, _ = asks(ok=False, text=contract.WEB["said"]["answers"]["no_thread"])
    assert _look_up(ups, "reddit_read", {"post_id": "abc123"})["text"] == FAILED["reddit_thread"]


def test_what_may_not_be_asked_is_refused_before_the_program(
    asks: Callable[..., tuple[LookUps, Answers]],
) -> None:
    ups, program = asks(denied=frozenset({"reddit_read"}))
    thread = "https://old.reddit.com/r/Coffee/comments/abc123/post/"
    assert _look_up(ups, "web_search", {"query": " "}) == {"status": 400, "why": SAID["invalid"]}
    refused = {"status": 403, "why": SAID["reddit_disabled"]}
    assert _look_up(ups, "web_read", {"url": thread}) == refused
    assert program.told == []


def test_only_so_many_run_at_once(asks: Callable[..., tuple[LookUps, Answers]]) -> None:
    ups, program = asks()
    for _ in range(contract.LIMITS["look_up"]["at_once"]):
        assert ups._places.acquire(blocking=False)
    busy = {"status": 503, "why": SAID["busy"]}
    assert _look_up(ups, "web_search", {"query": "x"}) == busy
    ups._places.release()
    assert _look_up(ups, "web_search", {"query": "x"})["ok"]
    assert len(program.told) == 1
