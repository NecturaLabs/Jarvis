"""The filters in front of what signed-in computers look up on the web (ADR 0079).

Searches and pages are stand-ins that keep what they were asked, so each test sees what would leave.
"""

import json
import logging
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import httpx
import pytest
from gateway_client import run_turn
from test_webchat_gateway import ACCOUNT, Served, Strata, allowed, judges, serving, signed_in
from waiting import wait_until
from webchat_engine import REFUSED, FilterProgram

from jarvis.config import ToolsConfig
from jarvis.web.page import Page, PageError, PageReader
from jarvis_host import toolprogram
from jarvis_host.web.searxng import Hit, Searched, Searxng
from jarvis_host.webchat import filterswitch, front, gateway_filter
from jarvis_host.webchat.gateway import COMPLETIONS
from jarvis_host.webchat.gateway_filter import KEPT_S, LookupFilter, Recent, request_words
from jarvis_host.webchat.webfilter import TEXTS

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

SEARCH = "/gateway/v1/web/search"
READ = "/gateway/v1/web/read"
LISTED = "https://tides.example/today"
CASES = json.loads(
    (Path(__file__).parent.parent / "contracts/cases/request_words.json").read_text(
        encoding="utf-8"
    )
)


@pytest.mark.parametrize("case", CASES["cases"], ids=itemgetter("name"))
def test_the_words_of_a_request_are_found_in_its_call(case: dict[str, Any]) -> None:
    messages, words = case["messages"], case.get("words")
    if repeat := case.get("repeat"):
        messages = [{**messages[0], "content": messages[0]["content"] * repeat}]
        words = (words or "") * repeat
    if case.get("shortened"):
        words = "é" * 2000 + "\n" + "é" * 2000
    assert request_words(messages) == words


def test_words_are_forgotten_in_minutes_even_when_nobody_asks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    recent = Recent(clock=lambda: now[0])
    recent.said("one", "When is high water?")
    now[0] = KEPT_S - 1
    recent.lists("two", [LISTED])
    assert recent.of("one") == ("When is high water?", frozenset())
    assert "water" not in repr(recent)
    now[0] = KEPT_S
    assert recent.of("one") == ("", frozenset())
    assert recent.of("two") == ("", frozenset({LISTED}))
    monkeypatch.setattr(gateway_filter, "KEPT_S", 0.05)
    short = Recent()
    short.said("one", "When is high water?")
    assert wait_until(lambda: not len(short))


@dataclass
class Web:
    """What left, and what the model was asked to judge."""

    left: list[str] = field(default_factory=list)
    judged: list[dict[str, Any]] = field(default_factory=list)
    again: int = 0  # how often it looked a second time
    says: Callable[[str], str | int] = lambda sent: "refuse" if "bad" in sent else "allow"

    def judge(self, request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        """Answer the filters' question, with a word or a status."""
        assert body["temperature"] == 0
        assert request.url.path.endswith("/chat/completions")
        asked = json.loads(body["messages"][0]["content"])
        if asked.pop("again", False):
            self.again += 1
        else:
            self.judged.append(asked)
        said = self.says(asked["requests"][0]["sends"])
        if isinstance(said, int):
            return httpx.Response(said, json={"error": {"message": "no"}})
        return allowed(said)


@dataclass
class JudgingStrata(Strata):
    """The model server, which judges apart from the calls it is sent."""

    web: Web = field(default_factory=Web)

    @override
    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer the filters' question, or a call as ever."""
        body = json.loads(request.content or b"{}")
        return self.web.judge(request, body) if judges(body) else super().__call__(request)


@pytest.fixture(name="web")
def _web(monkeypatch: pytest.MonkeyPatch) -> Web:
    web = Web()

    def find(_self: Searxng, query: str, **_more: object) -> Searched:
        web.left.append(query)
        return Searched([Hit("Tides", LISTED, "Today")], [])

    def read(_self: PageReader, url: str, **_more: object) -> Page:
        web.left.append(url)
        return Page(url, "Tides", "High water is at noon.")

    monkeypatch.setattr(Searxng, "find", find)
    monkeypatch.setattr(PageReader, "read", read)
    return web


@contextmanager
def _served(folder: Path, web: Web, program: FilterProgram | None = None) -> Generator[Served]:
    lookups = LookupFilter(program or FilterProgram())
    with serving(folder, strata=JudgingStrata(web=web), lookups=lookups) as served:
        yield served


@pytest.fixture(name="served")
def _serves(tmp_path: Path, web: Web) -> Generator[Served]:
    with _served(tmp_path, web) as served:
        yield served


def _says(served: Served, words: str) -> None:
    with served.cli() as cli:
        body = {"messages": [{"role": "user", "content": words}]}
        assert cli.post(COMPLETIONS, json=body).status_code == 200


def _asks(served: Served, route: str, **args: object) -> dict[str, Any]:
    with served.cli() as cli:
        answer = cli.post(route, json=args)
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_a_look_up_is_judged_with_the_users_words_before_it_leaves(
    served: Served, web: Web
) -> None:
    _says(served, "Which herons live here?")
    assert _asks(served, SEARCH, query="herons")["ok"]
    assert _asks(served, SEARCH, query="bad herons") == {"ok": False, "text": REFUSED}
    assert _asks(served, READ, url="https://bad.example/") == {"ok": False, "text": REFUSED}
    assert web.left == ["herons"]
    assert web.judged[0] == {
        "requests": [{"about_to": "search the web", "sends": "herons"}],
        "user": "Which herons live here?",
    }
    assert _asks(served, SEARCH, query="more herons")["ok"]  # the next one works as always


def test_where_a_page_sends_on_is_judged_before_it_is_reached(
    served: Served, web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read(
        _self: PageReader, url: str, *, refuse: Callable[[str], bool], **_more: object
    ) -> Page:
        web.left.append(url)
        for onward in (f"{url}/more", "https://gulls.example/", "https://bad.example/"):
            if refuse(onward):
                raise PageError
            web.left.append(onward)
        raise AssertionError

    monkeypatch.setattr(PageReader, "read", read)
    start = "https://tides.example/a"
    assert _asks(served, READ, url=start) == {"ok": False, "text": REFUSED}
    assert web.left == [start, f"{start}/more", "https://gulls.example/"]
    assert [asked["requests"][0]["sends"] for asked in web.judged] == [
        start,
        "https://gulls.example/",
        "https://bad.example/",
    ]


@pytest.mark.parametrize("says", ["maybe", 500])
def test_nothing_leaves_when_the_model_gives_no_answer(
    served: Served, web: Web, says: str | int
) -> None:
    web.says = lambda _sent: says
    answer = _asks(served, SEARCH, query="herons")
    assert answer == {"ok": False, "text": TEXTS["unchecked"]}
    assert web.judged
    assert not web.left


def test_nothing_leaves_without_the_program_that_holds_the_filters(
    tmp_path: Path, web: Web
) -> None:
    missing = ToolsConfig(program=str(tmp_path / "jarvis-tools"))
    lookups = LookupFilter.of(missing)
    assert lookups.program is toolprogram.shared(tmp_path / "jarvis-tools")
    with serving(tmp_path, strata=JudgingStrata(web=web), lookups=lookups) as served:
        assert _asks(served, SEARCH, query="herons")["text"] == TEXTS["unchecked"]
    assert not web.left


def test_the_owners_switch_holds_from_the_next_look_up(tmp_path: Path, web: Web) -> None:
    program = FilterProgram()
    with _served(tmp_path, web, program) as served:
        for on in (True, False, True):
            filterswitch.switch("violence", on=on)
            _asks(served, SEARCH, query="herons")
    asked = [args["off"] for name, args in program.told if name == "filter_question"]
    assert asked == [[], ["violence"], []]


def test_what_an_allowed_search_listed_is_opened_unasked(served: Served, web: Web) -> None:
    assert _asks(served, SEARCH, query="tides")["ok"]
    assert _asks(served, READ, url=LISTED, find="noon")["ok"]
    assert len(web.judged) == 1
    assert _asks(served, READ, url=f"{LISTED}?more")["ok"]
    assert web.judged[-1]["requests"] == [
        {"about_to": "open a web page", "sends": f"{LISTED}?more"}
    ]
    assert web.left == ["tides", LISTED, f"{LISTED}?more"]


def test_one_computer_never_speaks_or_searches_for_another(served: Served, web: Web) -> None:
    _says(served, "Which herons live here?")
    assert _asks(served, SEARCH, query="tides")["ok"]
    other = replace(served, access=signed_in(served.site.computers(), served.profile).access)
    assert _asks(other, READ, url=LISTED)["ok"]
    assert not web.judged[-1]["user"]
    assert len(web.judged) == 2


@pytest.mark.parametrize(("callers", "checks"), [(None, 0), (False, 0), (True, 1), ("no", 1)])
def test_the_owners_look_ups_are_judged_only_for_people_in_a_call(
    served: Served, web: Web, callers: object, checks: int
) -> None:
    served.store.allow_discord(ACCOUNT, permitted=True, owner=True)
    more = {} if callers is None else {"callers": callers}
    answer = _asks(served, SEARCH, query="bad herons", **more)
    assert answer["ok"] is not bool(checks)
    assert (len(web.judged), web.again) == (checks, checks)
    assert web.left == ([] if checks else ["bad herons"])


def test_what_an_unjudged_search_listed_is_judged_for_people_in_a_call(
    served: Served, web: Web
) -> None:
    served.store.allow_discord(ACCOUNT, permitted=True, owner=True)
    assert _asks(served, SEARCH, query="tides")["ok"]
    assert not web.judged
    assert _asks(served, READ, url=LISTED, callers=True)["ok"]
    assert len(web.judged) == 1
    # What was searched for them is theirs to open.
    assert _asks(served, SEARCH, query="tides", callers=True)["ok"]
    assert _asks(served, READ, url=LISTED, callers=True)["ok"]
    assert len(web.judged) == 2


def test_a_user_is_judged_whoever_they_say_asks(served: Served, web: Web) -> None:
    for callers in (True, False):
        assert not _asks(served, SEARCH, query="bad herons", callers=callers)["ok"]
    assert not web.left


def test_words_said_on_the_chat_socket_count_too(served: Served, web: Web) -> None:
    with served.computer().chat() as line:
        assert line.receive()["type"] == "ready"
        run_turn(line, 1, "Which herons live here?", stream=True)
    assert _asks(served, SEARCH, query="herons")["ok"]
    assert web.judged[0]["user"] == "Which herons live here?"


def test_look_ups_side_by_side_are_each_judged(served: Served, web: Web) -> None:
    queries = ["herons", "bad herons", "gulls", "terns"]
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda query: _asks(served, SEARCH, query=query)["ok"], queries))
    assert answers == [True, False, True, True]
    assert sorted(web.left) == ["gulls", "herons", "terns"]


def test_no_word_of_it_is_logged(
    served: Served, web: Web, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _says(served, "Which marzipan is best?")
    _asks(served, SEARCH, query="bad marzipan")
    web.says = lambda _sent: 500
    _asks(served, SEARCH, query="marzipan cake")
    assert "marzipan" not in caplog.text


def test_the_words_come_with_the_question_of_the_program_too(served: Served, web: Web) -> None:
    computer = next(iter(served.site.computers().computers(served.profile))).id
    here, there = socket.socketpair()
    question = {
        "profile": served.profile,
        "effort": None,
        "computer": computer,
        "words": "Which herons live here?",
    }
    turn = threading.Thread(target=front.HOLDS["model_turn"], args=(served.site, question, there))
    turn.start()
    with here:
        assert json.loads(here.recv(4096))["model"] == "owner-model"
    turn.join(10)
    assert _asks(served, SEARCH, query="herons")["ok"]
    assert web.judged[0]["user"] == "Which herons live here?"
