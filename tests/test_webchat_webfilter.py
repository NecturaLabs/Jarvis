"""What each tool of Jarvis Web sends to the web, and the judge that is asked first (ADR 0079)."""

import contextlib
import json
from typing import TYPE_CHECKING, Any

import pytest
from webchat_engine import REFUSED, FilterProgram, ListModel, with_model

from jarvis.model import ModelCancelledError, ModelError
from jarvis.operations import Operation, Registry, Result
from jarvis_host.webchat import webfilter
from jarvis_host.webchat.webfilter import Judge, Leaving, Refusal, known, leaving

if TYPE_CHECKING:
    from collections.abc import Generator

PAGE = "https://tides.example/today"
HERONS = Leaving("search the web", "herons")
NO = Refusal(REFUSED, "blocked", judged=True)


@pytest.mark.parametrize(
    ("name", "args", "sent"),
    [
        ("web_search", {"query": "herons", "count": 5}, HERONS),
        ("web_read", {"result": 2, "find": "wings"}, None),  # an allowed search listed it
        ("web_read", {"url": PAGE}, None),
        ("web_read", {"url": f"{PAGE}?more"}, Leaving("open a web page", f"{PAGE}?more")),
        ("web_read", {"result": 2, "url": "https://b.example"}, "https://b.example"),
        ("web_read", {"url": ["https://b.example"]}, "['https://b.example']"),
        ("reddit_search", {"query": "herons", "subreddit": "birds"}, "herons birds"),
        ("reddit_read", {"post_id": "abc123"}, None),
        ("reddit_read", {"post_id": "zzz999"}, "zzz999"),
        ("web_search", {"query": PAGE}, PAGE),  # only an address is free, not a search for it
        ("see_pictures", {"image_ids": ["img_1"]}, None),
        ("workspace_download", {"url": "https://b.example/a.zip", "path": "a.zip"}, None),
        ("memory_save", {"text": "I like herons."}, None),
        ("new_tool", {"to": "somewhere"}, Leaving("use the tool new_tool", '{"to": "somewhere"}')),
    ],
)
def test_what_a_tool_sends(name: str, args: dict[str, Any], sent: Leaving | str | None) -> None:
    listed = known(
        json.dumps(
            {"results": [[2, PAGE], [3, "https://b.example/a.zip"]], "posts": [[1, "abc123"]]}
        )
    )
    found = leaving(name, args, listed)
    if isinstance(sent, str):
        assert found is not None
        assert found.sends == sent
    else:
        assert found == sent


@pytest.mark.parametrize("state", [None, "", "{", "[]", '{"results": 5}', '{"results": [[1]]}'])
def test_a_record_that_cannot_be_read_lists_nothing(state: str | None) -> None:
    assert known(state) == frozenset()


def test_one_request_has_only_so_many_questions(monkeypatch: pytest.MonkeyPatch) -> None:
    model = ListModel([])
    judge = _judge(monkeypatch, model)
    for number in range(webfilter.MOST_QUESTIONS):
        site = "www.tides.example" if number % 2 else "tides.example"
        assert judge.links([f"https://{site}/{number}"]) == [""]
    assert judge.links([PAGE]) == [webfilter.TOO_MANY.text]
    assert judge.contact("tides.example", "curl tides.example") == webfilter.TOO_MANY
    assert len(model.judged) == webfilter.MOST_QUESTIONS


def _bad(sent: list[str]) -> str:
    return "refuse" if any("bad" in text for text in sent) else "allow"


@pytest.mark.parametrize(
    ("asked", "first", "again"),
    [
        (["a"], 1, 0),
        (["a", "b", "c"], 1, 0),
        (["bad"], 1, 1),
        (["a", "bad", "c"], 4, 1),
        (["bad"] * 8, 9, 8),
    ],
)
def test_the_second_look_comes_only_after_a_refusal_and_each_look_counts(
    monkeypatch: pytest.MonkeyPatch, asked: list[str], first: int, again: int
) -> None:
    model = ListModel([], refuses=_bad)
    judge = _judge(monkeypatch, model)
    answers = judge.links([f"{PAGE}/{word}" for word in asked])
    assert [bool(why) for why in answers] == ["bad" in word for word in asked]
    assert (len(model.judged), len(model.looked_again)) == (first, again)
    assert judge.looks == first + again


def test_what_the_model_is_asked_has_an_end_within_one_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(webfilter, "MOST_QUESTIONS", 5)
    model = ListModel([], refuses=_bad, second=lambda _sent: "allow")
    judge = _judge(monkeypatch, model)
    # Together, then the first two alone and again: then nothing is left for the third.
    assert judge.links([f"{PAGE}/bad{n}" for n in range(3)]) == ["", "", webfilter.TOO_MANY.text]
    assert len(model.judged) + len(model.looked_again) == 5
    assert judge.refusal([HERONS]) == [None]  # what a call names is not among these


def test_a_refusal_holds_where_no_second_look_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webfilter, "MOST_QUESTIONS", 1)
    model = ListModel([], refuses=_bad, second=lambda _sent: "allow")
    assert _judge(monkeypatch, model).links([f"{PAGE}/bad"]) == [REFUSED]
    assert not model.looked_again


def test_addresses_without_a_site_count_each_on_their_own(monkeypatch: pytest.MonkeyPatch) -> None:
    judge = _judge(monkeypatch, ListModel([]))
    for number in range(webfilter.MOST_SITES):
        assert judge.links([f"blob:{number}"]) == [""]
    assert judge.links(["blob:more"]) == [webfilter.TOO_MANY.text]


def test_every_road_is_shut_where_nobody_judges() -> None:
    ran: list[str] = []

    def op(name: str) -> Operation:
        return Operation(name, name, {}, lambda _args: Result(ran.append(name) or "Done."))

    names = [*webfilter.ROADS, "memory_save"]
    shut = webfilter.without_web(Registry(map(op, names)))
    for name in names:
        found = shut.get(name)
        assert found is not None
        result = found.run({})
        blocked = Result(webfilter.NO_WEB, ok=False, category="blocked")
        assert result == (blocked if name in webfilter.ROADS else Result("Done."))
    assert ran == ["memory_save"]


@contextlib.contextmanager
def _over() -> Generator[None]:
    raise ModelCancelledError
    yield


def test_the_judge_asks_as_the_program_says(monkeypatch: pytest.MonkeyPatch) -> None:
    program = FilterProgram()
    model = ListModel([], refuses=lambda sent: "refuse" if "bad" in sent else "allow")
    user = "Where do they live?"
    judge = Judge(
        program,
        with_model(monkeypatch, model),
        contextlib.nullcontext,
        lambda: user,
        lambda: ["tides"],
    )
    bad = Leaving("search the web", "bad")
    assert judge.refusal([HERONS]) == [None]
    assert judge.refusal([HERONS, bad]) == [None, NO]
    assert model.judged[0] == {
        "requests": [{"about_to": "search the web", "sends": "herons"}],
        "user": user,
    }
    assert all(args["off"] == ["tides"] for _, args in program.told)
    for asked in model.limits:
        assert asked["max_tokens"] == 64  # as the program says
        assert asked["timeout_s"] == webfilter.CHECK_S
        assert asked["cancelled"] is judge.cancelled
        assert asked["temperature"] == 0
    judge.turn = _over
    assert judge.refusal([HERONS, bad]) == [webfilter.STOPPED] * 2


def _judge(monkeypatch: pytest.MonkeyPatch, model: ListModel) -> Judge:
    return Judge(FilterProgram(), with_model(monkeypatch, model), contextlib.nullcontext, str)


@pytest.mark.parametrize(
    ("second", "holds"),
    [
        ("allow", None),  # one word with two meanings
        ("refuse", NO),
        ("maybe", NO),  # without a second verdict the first one holds
        (ModelError("The server did not answer."), NO),
        (ModelCancelledError(), webfilter.STOPPED),
    ],
)
def test_what_is_refused_is_looked_at_a_second_time(
    monkeypatch: pytest.MonkeyPatch, second: str | Exception, holds: Refusal | None
) -> None:
    model = ListModel([], refuses=lambda _sent: "refuse", second=lambda _sent: second)
    assert _judge(monkeypatch, model).refusal([HERONS]) == [holds]
    assert model.looked_again == model.judged
    assert len(model.judged) == 1


def test_only_what_is_refused_alone_is_looked_at_again(monkeypatch: pytest.MonkeyPatch) -> None:
    model = ListModel(
        [],
        refuses=lambda sent: "refuse" if any("two" in text for text in sent) else "allow",
        second=lambda _sent: "allow",
    )
    two = Leaving("search the web", "two meanings")
    assert _judge(monkeypatch, model).refusal([HERONS, two]) == [None, None]
    assert [len(asked["requests"]) for asked in model.judged] == [2, 1, 1]
    assert [asked["requests"][0]["sends"] for asked in model.looked_again] == ["two meanings"]


@pytest.mark.parametrize("first", ["maybe", ModelError("The server did not answer.")])
def test_what_nobody_judged_is_not_looked_at_again(
    monkeypatch: pytest.MonkeyPatch, first: str | Exception
) -> None:
    model = ListModel([], refuses=lambda _sent: first, second=lambda _sent: "allow")
    assert _judge(monkeypatch, model).refusal([HERONS]) == [webfilter.UNCHECKED]
    assert not model.looked_again


def test_whatever_goes_wrong_is_no_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    def breaks(_sent: list[str]) -> str:
        raise RuntimeError

    judge = _judge(monkeypatch, ListModel([], refuses=breaks))
    assert judge.several([HERONS, HERONS]) == [webfilter.UNCHECKED] * 2
    assert judge.links([PAGE]) == [webfilter.UNCHECKED.text]
    assert judge.contact("tides.example", "curl tides.example") == webfilter.UNCHECKED


def test_one_request_has_only_so_many_new_sites_judged(monkeypatch: pytest.MonkeyPatch) -> None:
    model = ListModel([])
    judge = _judge(monkeypatch, model)
    for number in range(webfilter.MOST_SITES - 1):
        assert judge.contact(f"s{number}.example", "./many.sh") is None
    assert judge.links([PAGE]) == [""]
    assert len(model.judged) == webfilter.MOST_SITES
    assert judge.contact("more.example", "./many.sh") == webfilter.TOO_MANY
    assert judge.links([PAGE, "https://more.example/"]) == [webfilter.TOO_MANY.text] * 2
    assert len(model.judged) == webfilter.MOST_SITES  # nobody was asked about these
    assert judge.contact("s0.example", "./again.sh") is None  # an old one goes on
    assert judge.links([f"{PAGE}?more"]) == [""]


def test_a_program_that_hangs_is_no_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    program = FilterProgram()

    def hangs(*_args: object, **_more: object) -> None:
        raise TimeoutError

    monkeypatch.setattr(program, "call", hangs)
    judge = Judge(
        program, with_model(monkeypatch, ListModel([])), contextlib.nullcontext, lambda: ""
    )
    assert judge.refusal([HERONS]) == [webfilter.UNCHECKED]
