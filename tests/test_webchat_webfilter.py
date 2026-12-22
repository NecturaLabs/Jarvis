"""What each tool of Jarvis Web sends to the web, and the judge that is asked first (ADR 0079)."""

import contextlib
import json
from typing import TYPE_CHECKING, Any

import pytest
from webchat_engine import REFUSED, FilterProgram, ListModel, with_model

from jarvis.model import ModelCancelledError
from jarvis_host.webchat import webfilter
from jarvis_host.webchat.webfilter import Judge, Leaving, Refusal, known, leaving

if TYPE_CHECKING:
    from collections.abc import Generator

PAGE = "https://tides.example/today"
HERONS = Leaving("search the web", "herons")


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
    assert judge.refusal([HERONS, bad]) == [None, Refusal(REFUSED, "blocked")]
    assert model.judged[0] == {
        "requests": [{"about_to": "search the web", "sends": "herons"}],
        "user": user,
    }
    assert all(args["off"] == ["tides"] for _, args in program.told)
    judge.turn = _over
    assert judge.refusal([HERONS, bad]) == [webfilter.STOPPED] * 2


def test_a_program_that_hangs_is_no_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    program = FilterProgram()

    def hangs(*_args: object, **_more: object) -> None:
        raise TimeoutError

    monkeypatch.setattr(program, "call", hangs)
    judge = Judge(
        program, with_model(monkeypatch, ListModel([])), contextlib.nullcontext, lambda: ""
    )
    assert judge.refusal([HERONS]) == [webfilter.UNCHECKED]
