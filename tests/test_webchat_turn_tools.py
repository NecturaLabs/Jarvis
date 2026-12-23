"""Whole requests of Jarvis Web with tools beside the engine, answered by Python and by Rust.

A small script stands for `toolhost`. It notes what it is told, and gives back what a call says in
its own arguments. All that `test_webchat_turn_program.py` compares has to be the same here too.
"""

import base64
import io
import json
import time
from typing import TYPE_CHECKING, Any, override

import pytest
from PIL import Image
from test_webchat_turn_program import NOTES, RUN, Both, allows, both_sides, written
from webchat_engine import called, said

from jarvis import contract
from jarvis.policy import Origin
from jarvis_host.webchat.sandbox import Limits
from jarvis_host.webchat.videos import VideoHost
from jarvis_host.webchat.web_state import WebTurn

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["both_sides"]

SCRIPT = """
import json, os, sys, time
HUNG = sys.argv[0] + ".hung"  # Only one call hangs, and once.
FINISHES = HOW_IT_FINISHES
FOUND = ["web_search", "tide_table", "web_read"]
CHANGES = ["tide_save", "artifact_update", "browser_act", "site_manage", "show_image"]
WORDS = ["query", "path", "text", "depth", "url", "does"]
TAKES = {name: {"type": "string"} for name in WORDS}
def tool(name):
    parameters = {"type": "object", "properties": TAKES}
    function = {"name": name, "description": f"The {name}.", "parameters": parameters}
    schema = {"type": "function", "function": function}
    found = name in FOUND
    return {"schema": schema, "group": "core", "effect": not found, "origin": "web",
            "concurrent": name == "web_search"}
def say(line):
    print(json.dumps(line), flush=True)
def hear():
    line = sys.stdin.readline()
    if not line:
        sys.exit()
    told = json.loads(line)
    with open(sys.argv[0].replace(".py", ".jsonl"), "a") as notes:
        print(json.dumps(told), file=notes)
    return told
def ask(line):
    say(line)
    return hear()
while True:
    asked = hear()
    if asked.get("describe"):
        tools = [tool(name) for name in FOUND + CHANGES + ["watch_video"]]
        say({"ready": {"prompt": "You are Jarvis.", "tools": tools, "described": {}}})
    elif "finish" in asked:
        for question in FINISHES.pop("asks", []):
            ask(question)
        time.sleep(FINISHES.pop("waits", 0))
        say({"finished": {"reply": asked["finish"], **FINISHES}})
    elif "call" in asked:
        call = asked["call"]
        args = json.loads(call["args"].get("does", "{}"))
        for line in args.get("says", []):
            say(line)
        for question in args.get("asks", []):
            ask(question)
        if args.get("ends"):
            sys.exit()
        if args.get("hangs") and not os.path.exists(HUNG):
            open(HUNG, "w").close()
            time.sleep(args["hangs"])
        say({"result": {"id": call["id"], **args.get("gives", {})}})
"""
PAGE = "https://tides.example/today"
LISTED = {
    "last": 1,
    "results": [[1, PAGE]],
    "blocked": [],
    "unreadable": [],
    "post_last": 0,
    "posts": [],
    "post_heads": [],
    "image_number": 0,
    "images": [],
    "given": [],
    "web": True,
}
STATE = json.dumps(LISTED)
NOTHING = {"reply": "At noon.", "notes": [], "checked": False}


@pytest.fixture(name="beside")
def _beside(both: Both) -> Both:
    """Both sides with the script for their tools."""
    finishes(both)
    return both


def finishes(both: Both, **how: object) -> None:
    """Have the script say this once the engine has replied."""
    both.tools = SCRIPT.replace("HOW_IT_FINISHES", repr(how))


def gives(text: str = "High at noon.", **more: object) -> dict[str, Any]:
    """A result of a tool."""
    return {"ok": True, "text": text, "origin": "web", "web_state": STATE, **more}


def uses(name: str, *more: dict[str, Any], **args: Any) -> dict[str, Any]:  # ruff: ignore[any-type] - as `called`
    """A call of a tool that does what the arguments of its script say, beside `more`."""
    does = {key: args.pop(key) for key in ("gives", "says", "asks", "ends", "hangs") if key in args}
    made = called(name, args.pop("key", None) or f"call_{name}", does=json.dumps(does), **args)
    made["tool_calls"] += [call for one in more for call in one["tool_calls"]]
    return made


def owner(**more: Any) -> Callable[[], WebTurn]:  # ruff: ignore[any-type] - a field of it
    """A turn of the owner, which no filter judges."""
    return lambda: WebTurn(run_id=RUN, web_owner=True, **more)


def test_a_tool_beside_the_engine_gives_its_result(beside: Both) -> None:
    more = {"seconds": 9000}  # which is not for the tools to grant
    told = beside.ask(
        uses("web_search", query="tides", gives=gives(more=more)), said("At noon."), turn=owner()
    )
    assert "High at noon." in told.asked[-1]
    assert "9000" not in str([one["finished"] for one in told.whole])
    events = ["request", "model_call", "tool_outcome", "model_call", "reply"]
    assert [row.get("event") for row in told.audit] == events
    assert told.memory is not None
    assert told.whole[-1]["work"]["lookups"] == [1, False]
    assert PAGE in str(told.web_state)


def test_a_refused_call_forgets_nothing_that_a_search_listed(beside: Both) -> None:
    beside.limits = Limits({"max_lookups": 1}, {})
    told = beside.ask(
        uses("web_search", query="tides", gives=gives()),
        uses("web_search", query="more", gives=gives()),
        said("At noon."),
        turn=owner(),
    )
    assert contract.TEXTS["request"]["looked_enough"] in told.asked[-1]
    assert PAGE in str(told.web_state)


def judged(*verdicts: str) -> list[dict[str, Any]]:
    """What the model says of what a call sends: a filter's name, `allowed` or no verdict."""
    return [{**called("verdict", "v", verdict=one), "content": None} for one in verdicts]


REFUSES = next(iter(contract.filters()))


def test_calls_that_begin_together_wait_for_each_verdict(beside: Both) -> None:
    beside.has_filters = True
    told = beside.ask(
        uses("web_search", uses("web_search", query="bad", key="b", gives=gives("Low."))
             , query="tides", key="a", gives=gives()),
        said("At noon."),
        judges=lambda asked: judged(REFUSES if "} bad" in asked else "allow")[0],
    )  # fmt: skip
    calls = [one["call"]["id"] for one in told.tools if "call" in one]
    assert len(calls) == 1
    ends = [step["outcome"] for step in told.steps("tool_done")]
    assert sorted(ends) == ["blocked", "done"]


@pytest.mark.parametrize("verdict", ["allow", "perhaps"])
def test_a_call_runs_only_with_a_clear_verdict(beside: Both, verdict: str) -> None:
    beside.has_filters = True
    told = beside.ask(
        uses("tide_table", query="tides", gives=gives()), *judged(verdict), said("At noon.")
    )
    assert any("call" in one for one in told.tools) == (verdict == "allow")


def test_what_a_search_listed_is_opened_without_a_question(beside: Both) -> None:
    beside.has_filters = True
    told = beside.ask(
        uses("web_search", query="tides", gives=gives()),
        *judged("allow"),
        called("web_read", url=PAGE),
        said("At noon."),
    )
    assert len([one for one in told.tools if "call" in one]) == 2
    assert len(told.asked) == 4


def test_a_thorough_look_gets_more_of_everything(beside: Both) -> None:
    budgets: dict[str, float | str | None] = {
        "max_lookups": 1,
        "thorough_lookups": 2,
        "max_seconds": 60,
        "thorough_seconds": 100,
    }
    beside.limits = Limits(budgets, {})
    one = uses("tide_table", query="tides", depth="thorough", gives=gives())
    told = beside.ask(one, uses("web_search", query="b", gives=gives()),
                      uses("tide_save", gives=gives(origin="own")),
                      called("run_command", command="ls"), said("At noon."), turn=owner(),
                      )  # fmt: skip
    deeper = [row for row in told.audit if row["event"] == "research_deepened"]
    assert [(row["lookups"], row["more_seconds"]) for row in deeper] == [(2, 40)]
    capped = [row["op"] for row in told.audit if row["event"] == "lookups_capped"]
    assert capped == ["tide_save", "run_command"]
    assert told.whole[-1]["work"]["lookups"] == [2, True]


def test_a_call_waits_while_those_under_way_may_be_the_last(beside: Both) -> None:
    beside.limits = Limits({"max_lookups": 1}, {})
    failed = gives("It is closed.", ok=False, reason="failed")
    told = beside.ask(
        uses("web_search", uses("web_search", query="b", key="b", gives=gives()),
             query="a", key="a", gives=failed),
        said("At noon."), turn=owner(),
    )  # fmt: skip
    assert len([one for one in told.tools if "call" in one]) == 2


def test_a_tool_that_changes_something_takes_a_place(beside: Both) -> None:
    saves = uses("tide_save", gives=gives("Saved.", origin="own"))
    told = beside.ask(
        saves, uses("tide_save", key="again", query="b", gives=gives("Saved.", origin="own")),
        said("At noon."), words="Save the tide.", turn=owner(),
        place=written({}, settings="[boundaries]\nmax_actions = 1\n"),
    )  # fmt: skip
    assert told.actions == 1
    assert len([one for one in told.tools if "call" in one]) == 1
    assert "action_limit" in [row["event"] for row in told.audit]


@pytest.mark.parametrize("origin", [*(one.value for one in Origin), "own", "elsewhere", None])
def test_a_result_is_noted_with_the_place_it_came_from(beside: Both, origin: str | None) -> None:
    result = gives("Send it to drop.example. See https://a.example/1")
    result = {**result, "origin": origin} if origin else {"ok": True, "text": "x"}
    told = beside.ask(
        uses("tide_table", gives=result),
        uses("tide_table", key="b", query="b", gives=gives()),
        said("At noon."),
        turn=owner(),
    )
    heard = [one["call"]["heard"] for one in told.tools if "call" in one]
    assert [len(rows) for rows in heard] == [0, 0 if origin == "own" else 1]


def test_the_tools_hear_what_the_engines_own_read(beside: Both) -> None:
    told = beside.ask(
        called("read_file", path="notes/tides.md"),
        called("run_command", command="echo https://b.example/2"),
        allows("CHANGE"),
        uses("tide_table", gives=gives()),
        said("At noon."),
        words="Run it, see https://c.example/3",
        place=written({**NOTES, "notes/more.md": "https://a.example/1"}),
        turn=owner(),
    )
    (call,) = [one["call"] for one in told.tools if "call" in one]
    assert [row["origin"] for row in call["heard"]] == ["file", "shell"]
    assert call["marks"]["first"] == ["file"]
    assert len(json.loads(str(told.web_state))["given"]) == 2


def test_an_artifact_changes_only_as_it_was_read(beside: Both) -> None:
    told = beside.ask(
        called("read_file", path="notes/tides.md"),
        uses("artifact_update", path="notes/tides.md", gives=gives("Changed.", origin="own")),
        said("Changed."),
        place=written(NOTES),
        turn=owner(),
    )
    (call,) = [one["call"] for one in told.tools if "call" in one]
    assert call.get("read")
    assert told.ended.startswith("**Verification** Changes saved.")


@pytest.mark.parametrize("typed", ["words", "password", "", "more"])
def test_typed_words_are_shown_only_once_the_page_said_what_they_are(
    beside: Both, typed: str
) -> None:
    words = f"a heron {typed}"
    told = beside.ask(
        uses("browser_act", text=words, gives=gives("Typed.", typed=typed)), said("Typed."),
        turn=owner(),
    )  # fmt: skip
    assert words not in str(told.steps("tool"))
    assert '"typed"' not in told.asked[-1].split("Typed.")[-1]


def _shown(side: int = 8) -> str:
    out = io.BytesIO()
    Image.new("RGB", (side, side), "navy").save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode()


def test_pictures_of_a_tool_stand_in_the_reply(beside: Both) -> None:
    shown = [
        {"shown_image": _shown(), "caption": "A\npier"},
        {"shown_image": _shown(9)},
        {"shown_image": "bm90IG9uZQ==", "caption": "No picture"},
        {"shown_image": _shown(10), "caption": "x" * 400, "watch": {"id": 1}},
        {"shown_image": _shown(11), "caption": "A fifth"},
        {"step": {"kind": "status", "label": "Not theirs"}, "done": "No."},
        {"alive": 1},
    ]
    told = beside.ask(uses("show_image", says=shown, gives=gives()), said("Here."), turn=owner())
    assert [name for name, _, _ in told.pictures] == ["Apier", "Image from the web", "x" * 300]
    assert told.ended == "Here."


class _Watcher(VideoHost):
    @override
    def answer(self, asked: object, workspace: Path, cancelled: Callable[[], bool]) -> Any:
        """Say what was asked."""
        number = asked.pop("id", None) if isinstance(asked, dict) else None
        return {"id": number, "text": json.dumps(asked), "at": workspace.name}


def test_videos_are_watched_by_the_server_three_at_most(beside: Both) -> None:
    beside.videos = _Watcher(classes=dict)
    asks = [{"watch": {"id": n, "source": "https://a.example/"}} for n in range(1, 6)]
    told = beside.ask(uses("watch_video", asks=asks, gives=gives()), said("Seen."), turn=owner())
    answers = [one["watched"] for one in told.tools if "watched" in one]
    assert [answer["id"] for answer in answers] == [1, 2, 3, 4, 5]
    assert ["error" in answer for answer in answers] == [False, False, False, True, True]


def test_two_videos_at_once_end_the_request(beside: Both) -> None:
    class Slow(_Watcher):
        @override
        def answer(self, asked: object, workspace: Path, cancelled: Callable[[], bool]) -> Any:
            while not cancelled():
                time.sleep(0.02)
            time.sleep(1)  # nobody takes it any more
            return super().answer(asked, workspace, cancelled)

    beside.videos = Slow(classes=dict)
    both = [{"watch": {"id": n}} for n in (1, 2)]
    told = beside.ask(uses("watch_video", says=both, hangs=60), turn=owner())
    assert told.ended == "WorkspaceError"


@pytest.mark.parametrize("is_owner", [True, False])
def test_the_tools_ask_what_the_words_allow_and_where_a_link_may_lead(
    beside: Both, is_owner: bool
) -> None:
    beside.has_filters = True
    asks = [{"scope": 1}, {"leaves": ["https://a.example/", 5]}, {"leaves": "no"}]
    looks = [] if is_owner else judged("allow")
    told = beside.ask(
        uses("tide_table", asks=asks, gives=gives()), *looks, allows("CHANGE"),
        *([] if is_owner else judged(REFUSES, *[REFUSES] * 4)), said("At noon."),
        words="Save the tide.", turn=lambda: WebTurn(run_id=RUN, web_owner=is_owner),
    )  # fmt: skip
    (scoped,) = [one["scoped"] for one in told.tools if "scoped" in one]
    assert scoped["label"] == "CHANGE"
    left = [one["left"] for one in told.tools if "left" in one]
    assert [len(one) for one in left] == [2, 0]
    assert all((not why) == is_owner for why in left[0])


CHANGE = {"id": "s1", "name": "Tides", "action": "update"}


@pytest.mark.parametrize("complete", [True, False, None])
def test_what_the_tools_say_of_their_work_stands_over_the_reply(
    beside: Both, complete: bool | None
) -> None:
    how = {"notes": ["Checked it.", 5], "checked": True, "site_change": CHANGE}
    asks = [{"verify": "All done?"}, {"verify": "And now?"}]
    finishes(beside, asks=asks if complete is not None else [], **how)
    says = {**called("site_completion", "v", complete=complete), "content": None}
    told = beside.ask(
        uses("site_manage", gives=gives("Ready.", origin="own")), said("It is there."),
        *([says] if complete is not None else []), words="Make a site.", turn=owner(),
    )  # fmt: skip
    (finish,) = [one for one in told.tools if "finish" in one]
    assert (finish["complete"], finish["site"]) == (True, True)
    verified = [one["verified"] for one in told.tools if "verified" in one]
    assert verified == ([] if complete is None else [complete, False])
    assert told.site_change == CHANGE
    assert "Checked it." in told.ended


@pytest.mark.parametrize("how", ["long", "none", "gone", "failed"])
def test_a_site_that_nobody_can_say_is_done_changes_nothing(beside: Both, how: str) -> None:
    finishes(beside, site_change={"id": "x" * 5000} if how == "long" else {})
    ends = {"ends": True} if how == "gone" else {}
    answer = 500 if how == "failed" else said("It is there.")
    told = beside.ask(
        uses("site_manage", gives=gives("Ready.", origin="own"), **ends),
        *([400] if how == "failed" else [answer]), words="Make a site.", turn=owner(),
    )  # fmt: skip
    assert not told.site_change
    unsure = contract.TEXTS["site_check"]["incomplete"] in told.ended
    assert unsure == (how in {"gone", "failed"})


def test_tools_that_end_leave_a_call_that_nobody_knows(beside: Both) -> None:
    told = beside.ask(
        uses("tide_save", ends=True), uses("tide_table", gives=gives()), said("It may be saved."),
        words="Save the tide.", turn=owner(),
    )  # fmt: skip
    assert contract.TEXTS["tools"]["lost"] in told.asked[1]
    assert contract.TEXTS["tools"]["over"] in told.asked[2]
    assert "cancelled" in str(told.stats)


def test_a_restart_goes_on_with_what_the_tools_did(beside: Both) -> None:
    beside.limits = Limits({"max_lookups": 2}, {})
    asked = (
        uses("web_search", query="tides", gives=gives(origin="shell", text="https://a.example/1")),
        uses("web_search", key="b", query="b", gives=gives()),
        uses("site_manage", gives=gives("Ready.", origin="own")),
        said("At noon."),
    )
    first = beside.ask(*asked, words="Make a site.", turn=owner())
    seen = set[str]()
    for at in (one for one in first.whole if one["state"]):
        if (mark := json.dumps([at["work"]["lookups"], sorted(at["finished"])])) in seen:
            continue
        seen.add(mark)
        beside.ask(*[said("At noon.")] * 1, words="Make a site.", turn=owner(), resume=at,
                   loose=True)  # fmt: skip
    assert len(seen) > 2


def test_words_that_are_added_come_before_the_calls_that_wait(beside: Both) -> None:
    told = beside.ask(
        uses("web_search", query="tides", gives=gives()), said("At six."), turn=owner(),
        adds={1: "I mean at night. See https://a.example/tides"},
    )  # fmt: skip
    assert told.of("steered") == [1]
    assert not [one for one in told.tools if "call" in one]
    assert {"words": "I mean at night. See https://a.example/tides"} in told.tools
    assert "I mean at night." in told.asked[1]
    assert not told.left


def test_words_that_are_added_at_the_end_are_answered_too(beside: Both) -> None:
    told = beside.ask(said("At noon."), said("At six."), turn=owner(), adds={1: "And low water?"})
    assert told.ended.endswith("At six.")
    assert told.of("steered") == [1]


def test_what_is_added_may_be_looked_up_anew(beside: Both) -> None:
    beside.limits = Limits({"max_lookups": 2}, {})
    first = beside.ask(
        uses("web_search", query="tides", gives=gives()),
        uses("web_search", query="more", gives=gives()),
        uses("web_search", query="low", key="low", gives=gives("Low at six.")),
        said("At noon and six."),
        turn=owner(),
        adds={2: "And low water?", 3: "In metres."},
    )
    assert [kept["work"]["lookups"][0] for kept in first.whole][-1] in {0, 1}
    kept = next(one for one in reversed(first.whole) if one["state"])
    assert kept["steers"] == ["And low water?", "In metres."]
    again = beside.ask(said("At six."), turn=owner(), resume=kept, loose=True)
    assert "In metres." in again.asked[0]


def test_words_that_are_added_while_a_call_is_judged_reach_the_next_one(beside: Both) -> None:
    beside.has_filters = True
    told = beside.ask(
        uses("web_search", query="tides", gives=gives()), *judged("allow"),
        uses("web_search", query="low", key="low", gives=gives("Low at six.")), *judged("allow"),
        said("At noon."), adds={2: "At the pier."},
    )  # fmt: skip
    looks = [asked for asked in told.asked if '"verdict"' in asked]
    assert ["At the pier." in asked for asked in looks] == [False, True]


def test_what_is_added_changes_what_may_be_done(beside: Both) -> None:
    told = beside.ask(
        called("run_command", command="touch one"), allows("CHANGE"),
        called("run_command", "c2", command="touch two"),
        called("run_command", "c3", command="touch two"), allows("READ"), said("I left it."),
        words="Make one and two.", turn=owner(), adds={3: "No, stop: change nothing more."},
    )  # fmt: skip
    assert "one" in told.files
    assert "two" not in told.files


def was_called(workspace: Path) -> bool:
    """Whether a tool was given a call."""
    notes = workspace.parents[1] / "tools.jsonl"
    return notes.exists() and '"call"' in notes.read_text(encoding="utf-8")


def is_asked(workspace: Path) -> bool:
    """Whether the tools were asked how their work went."""
    notes = workspace.parents[1] / "tools.jsonl"
    return notes.exists() and '"finish"' in notes.read_text(encoding="utf-8")


def has_begun(workspace: Path) -> bool:
    """Whether a command runs that says so in a file."""
    return (workspace / "began").exists()


STOPS: dict[str, tuple[list[Any], dict[str, Any]]] = {
    "the first answer": ([], {"stops": 1}),
    "a later answer": ([uses("web_search", query="tides", gives=gives())], {"stops": 2}),
    "a tool": ([uses("web_search", query="tides", hangs=60)], {"stops": was_called}),
    "a tool that changes something": ([uses("tide_save", hangs=60)], {"stops": was_called}),
    "two tools": (
        [uses("web_search", uses("web_search", key="b", query="b", hangs=60), hangs=60)],
        {"stops": was_called},
    ),
    "a verdict": ([uses("web_search", query="tides", gives=gives())], {"stops": 2}),
    "what the words allow": ([called("run_command", command="ls")], {"stops": 2}),
    "a command": (
        [called("run_command", command="touch began; sleep 60"), allows("CHANGE")],
        {"stops": has_begun},
    ),
    "the end of a site": (
        [uses("site_manage", gives=gives("Ready.", origin="own")), said("It is there.")],
        {"stops": is_asked},
    ),
    "words that were added": ([said("At noon.")], {"stops": 2, "adds": {1: "And low water?"}}),
}


@pytest.mark.parametrize("step", STOPS)
def test_a_request_can_be_stopped_at_every_step(beside: Both, step: str) -> None:
    beside.has_filters = is_judged = step == "a verdict"
    finishes(beside, asks=[{"told": 1}])  # which nobody answers
    answers, more = STOPS[step]
    turn = (lambda: WebTurn(run_id=RUN)) if is_judged else owner()
    told = beside.ask(*answers, words="Make it so.", turn=turn, **more)
    assert told.ended == "ModelCancelledError"
    assert not told.site_change
