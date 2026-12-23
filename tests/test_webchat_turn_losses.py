"""What is left of a request of Jarvis Web when its engine or its server is lost, in both languages.

At each step the server is lost: the program in Rust is killed, and what Python holds is copied.
Both have to leave the same, and each goes on with what the other left. Work that changes something
is never done twice.
"""

import json
import time
from typing import TYPE_CHECKING, Any

import pytest
from test_webchat_turn_program import RUN, Both, Told, allows, both_sides, picture, settle
from test_webchat_turn_tools import (
    finishes,
    gives,
    has_begun,
    is_asked,
    judged,
    owner,
    uses,
    was_called,
)
from webchat_engine import called, said

from jarvis import contract
from jarvis_host.webchat.proof import INTERRUPTED
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.wire import ENGINE_CHECKPOINT

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["both_sides"]
WORDS = "Make it so."
MOMENT_S = 0.5


@pytest.fixture(name="beside")
def _beside(both: Both) -> Both:
    """Both sides with the script for their tools."""
    finishes(both)
    return both


def _calls(told: Told) -> list[str]:
    return [one["call"]["name"] for one in told.tools if "call" in one]


SEARCH = uses("web_search", query="tides", gives=gives())
SLOW = uses("web_search", query="tides", hangs=60, gives=gives())
SAVES = uses("tide_save", hangs=60, gives=gives("Saved.", origin="own"))
SITE = uses("site_manage", gives=gives("Ready.", origin="own"))
TOUCH = called("run_command", command="echo once >> began; sleep 60")
# By the step: the answers before the loss, when it comes, and the answers after it.
LOSSES: dict[str, tuple[list[Any], object, list[Any]]] = {
    "the first answer": ([], 1, [said("At noon.")]),
    "a later answer": ([SEARCH], 2, [said("At noon.")]),
    "a look-up": ([SLOW], was_called, [said("At noon.")]),
    "a tool that changes something": ([SAVES], was_called, [said("It may be saved.")]),
    "two tools": (
        [uses("web_search", uses("web_search", key="b", query="b", gives=gives()), query="tides",
              hangs=60, gives=gives())],
        was_called, [said("At noon.")],
    ),
    "a verdict": ([SEARCH], 2, [*judged("allow"), said("At noon.")]),
    "what the words allow": (
        [called("run_command", command="echo once >> began")], 2,
        [said("It may be done.")],
    ),
    "a command": ([TOUCH, allows("CHANGE")], has_begun, [said("It may be done.")]),
    "the end of a site": ([SITE, said("It is there.")], is_asked, [said("It is there.")]),
}  # fmt: skip


@pytest.mark.parametrize("whose", ["its own", "the other's"])
@pytest.mark.parametrize("step", LOSSES)
def test_a_request_goes_on_after_its_server_was_lost_at_every_step(
    beside: Both, step: str, whose: str
) -> None:
    beside.has_filters = is_judged = step == "a verdict"
    turn = (lambda: WebTurn(run_id=RUN)) if is_judged else owner()
    before, at, after = LOSSES[step]
    beside.ask(*before, words=WORDS, turn=turn, stops=at, by="server")
    python, rust = beside.last
    left = (python, rust) if whose == "its own" else (rust, python)
    told = beside.ask(*after, words=WORDS, turn=turn, goes_on=left)
    assert said_last(after) in told.ended
    calls = _calls(told)
    assert calls.count("tide_save") == (step == "a tool that changes something")
    is_ready = step == "the end of a site"
    assert calls.count("site_manage") == is_ready
    # The tools of the server that goes on know nothing of a change that was ready.
    assert (contract.TEXTS["site_check"]["incomplete"] in told.ended) == is_ready
    if "began" in told.files:
        assert told.files["began"] == b"once\n"


def soon_after(comes: Callable[[Path], bool]) -> Callable[[Path], bool]:
    """Say so a moment later, when what else begins with it is on its way."""
    since: dict[Path, float] = {}

    def is_there(workspace: Path) -> bool:
        if workspace not in since and comes(workspace):
            since[workspace] = time.monotonic()
        return workspace in since and time.monotonic() - since[workspace] > MOMENT_S

    return is_there


def said_last(answers: list[Any]) -> str:
    """The words of the last of these answers."""
    return str(answers[-1]["content"])


@pytest.mark.parametrize("step", [step for step in LOSSES if step != "the end of a site"])
def test_a_request_whose_engine_is_lost_ends_at_every_step(beside: Both, step: str) -> None:
    beside.has_filters = is_judged = step == "a verdict"
    turn = (lambda: WebTurn(run_id=RUN)) if is_judged else owner()
    before, at, _ = LOSSES[step]
    told = beside.ask(*before, words=WORDS, turn=turn, stops=at, by="engine")
    assert told.ended == "ModelError"
    assert len(told.asked) == len(before) + isinstance(at, int)


def test_a_request_goes_on_as_the_one_that_began(beside: Both) -> None:
    more: dict[str, Any] = {
        "words": WORDS,
        "turn": owner(),
        "vision": True,
        "pictures": [picture()],
    }
    beside.ask(SEARCH, stops=2, by="server", **more)
    python, rust = beside.last
    began = [one.whole[-1]["work"]["began"] for one in beside.last]
    time.sleep(max(max(began) + 1 - time.time(), 0))
    beside.ask(said("At noon."), goes_on=(rust, python), **more)
    for was, goes_on in zip((rust, python), beside.last, strict=True):
        assert was.whole[-1]["work"]["began"] == goes_on.whole[-1]["work"]["began"]
        assert goes_on.asked[0] == was.asked[1]  # with the names of its pictures


def test_the_tools_of_a_profile_end_with_their_server(both: Both) -> None:
    both.has_own_tools = True
    both.ask(called("list_files"), words="When is high water?", place=settle, stops=2, by="server")
    python, rust = both.last
    both.ask(said("At noon."), words="When is high water?", goes_on=(rust, python))
    for was, goes_on in zip((rust, python), both.last, strict=True):
        assert "in metres" in was.asked[1]  # which the memory holds
        assert goes_on.asked[0] == was.asked[1]


def test_a_server_that_is_lost_twice_does_nothing_again(beside: Both) -> None:
    beside.ask(SAVES, words=WORDS, turn=owner(), stops=was_called, by="server")
    python, rust = beside.last
    beside.ask(words=WORDS, turn=owner(), goes_on=(rust, python), stops=1, by="server")
    python, rust = beside.last
    told = beside.ask(said("It may be saved."), words=WORDS, turn=owner(), goes_on=(rust, python))
    assert _calls(told) == ["tide_save"]
    assert "its result is unknown" in told.asked[0]


ADDED = "And low water?"


def test_words_that_were_taken_before_a_loss_are_answered_after_it(beside: Both) -> None:
    beside.ask(SEARCH, words=WORDS, turn=owner(), adds={1: ADDED}, stops=2, by="server")
    python, rust = beside.last
    assert rust.whole[-1]["steers"] == [ADDED]
    told = beside.ask(said("At six."), words=WORDS, turn=owner(), goes_on=(rust, python))
    assert told.asked[0].count(ADDED) == 1


def test_words_that_were_not_taken_before_a_loss_stay_with_their_queue(beside: Both) -> None:
    beside.ask(
        SLOW, words=WORDS, turn=owner(), says=(was_called, ADDED), stops=soon_after(was_called),
        by="server",
    )  # fmt: skip
    assert not beside.last[1].whole[-1]["steers"]


# By the step: the answers, when the user writes more, and whether that comes too late.
MESSAGES: dict[str, tuple[list[Any], Callable[[Path], bool], bool]] = {
    "a look-up": ([uses("web_search", query="tides", hangs=1.5, gives=gives())], was_called, False),
    "a tool that changes something": (
        [uses("tide_save", hangs=1.5, gives=gives("Saved.", origin="own"))], was_called, False,
    ),
    "a command": (
        [called("run_command", command="touch began; sleep 1.5"), allows("CHANGE")],
        has_begun, False,
    ),
    "the end of a site": ([SITE], is_asked, True),
}  # fmt: skip


@pytest.mark.parametrize("step", MESSAGES)
def test_words_can_be_added_at_every_step(beside: Both, step: str) -> None:
    finishes(beside, waits=1)
    before, at, is_late = MESSAGES[step]
    told = beside.ask(*before, said("At noon."), words=WORDS, turn=owner(), says=(at, ADDED))
    assert told.ended.endswith("At noon.")
    assert told.of("steered") == ([] if is_late else [1])
    assert told.left == ((ADDED,) if is_late else ())
    assert [ADDED in one for one in told.asked][-1] != is_late


# What a server of an older or a later version may have left out or written in another way.
ODD: dict[str, dict[str, Any]] = {
    "no more than it needs": {"work": None, "heard": None, "beside": None},
    "rows of another kind": {
        "provenance": {"outside": ["web", 1], "private": 1, "lost": ["web", 2]},
        "work": {"began": "x", "lookups": [1], "asked": [], "receipts": [], "read": [], "open": []},
        "heard": [1, {}, ["web", "x"]],
        "beside": ["In metres.", 1],
    },
    "values of another kind": {
        "work": {
            "began": True,
            "lookups": [True, 1],
            "asked": {"a": 1},
            "receipts": {"edits": [], "commands": {"ls": "x"}, "flags": 1},
            "open": {"c1": ["run_command", 1], "c2": "x", "c3": ["read_file", "{"]},
        },
        "heard": {"a": 1},
        "beside": "x",
    },
}


def _changed(kept: dict[str, Any], parts: dict[str, Any]) -> dict[str, Any]:
    whole = kept | parts
    return {name: value for name, value in whole.items() if value is not None or name == "state"}


@pytest.mark.parametrize("how", ODD)
def test_an_odd_checkpoint_is_read_the_same(beside: Both, how: str) -> None:
    first = beside.ask(SEARCH, said("At noon."), words=WORDS, turn=owner())
    kept = next(one for one in reversed(first.whole) if one["state"])
    told = beside.ask(
        said("At noon."), words=WORDS, turn=owner(), resume=_changed(kept, ODD[how]), loose=True
    )
    assert told.ended.endswith("At noon."), told.ended


DAMAGED: list[dict[str, Any]] = [
    {"version": 2},
    {"version": None},
    {"run": "cd" * 16},
    {"run": 1},
    {"state": "x"},
    {"finished": None},
    {"finished": {"q1": "x"}},
    {"steers": None},
    {"steers": ["In metres.", 1]},
    {"steers": ["x"] * 17},
    {"steers": ["x" * 10_001]},
    {"provenance": None},
    {"provenance": ["web"]},
    {"work": "x"},
    {"work": {"a": json.loads("[" * 14 + "]" * 14)}},
]


def test_nobody_goes_on_from_a_damaged_checkpoint(beside: Both) -> None:
    kept = {
        "version": ENGINE_CHECKPOINT, "run": RUN, "state": None, "finished": {}, "steers": [],
        "provenance": {}, "work": {},
    }  # fmt: skip
    assert beside.ask(said("At noon."), resume=kept).ended == "At noon."
    most = {"steers": ["x" * 10_000, *["x"] * 15]}
    assert beside.ask(said("At noon."), resume=kept | most).ended == "At noon."
    for parts in DAMAGED:
        told = beside.ask(resume=_changed(kept, parts))
        assert told.ended == INTERRUPTED, parts
        assert not told.asked
