"""Read-only look-ups of one model message run side by side; everything else runs in turn."""

import json
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
from test_agent import Clock, ScriptedModel

from jarvis.agent import MAX_SIDE_BY_SIDE, Agent, Hooks, Limits
from jarvis.audit import AuditLog
from jarvis.operations import Operation, OperationError, Registry, Result, current_request
from jarvis.policy import Origin
from jarvis_host.app import no_action_operation

if TYPE_CHECKING:
    from jarvis.agent.hooks import CallShown

NO_HOOKS = Hooks()
WAIT_S = 5.0


def _agent(
    model: ScriptedModel,
    ops: list[Operation],
    *,
    overrides: dict[str, str] | None = None,
    limits: Limits | None = None,
) -> tuple[Agent, AuditLog]:
    audit = AuditLog(None)
    registry = Registry([*ops, no_action_operation()])
    agent = Agent(model, registry, "system", audit, overrides or {}, clock=Clock(), limits=limits)
    return agent, audit


def _say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _events(audit: AuditLog) -> list[object]:
    return [e["event"] for e in audit.events]


def _message(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    """One assistant message holding every call, each with its own id."""
    tool_calls = [
        {
            "id": f"c{i}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        for i, (name, args) in enumerate(calls)
    ]
    return {"role": "assistant", "content": "", "tool_calls": tool_calls}


@dataclass
class Board:
    """Records what runs, and how many look-ups are running at once."""

    log: list[str] = field(default_factory=list[str])
    running: int = 0
    most: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def enter(self, name: str) -> None:
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
            self.log.append(f"start {name}")

    def leave(self, name: str) -> None:
        with self.lock:
            self.running -= 1
            self.log.append(f"end {name}")


def _lookup(
    board: Board,
    name: str,
    *,
    concurrent: bool = True,
    meet: threading.Barrier | None = None,
    wait_for: threading.Event | None = None,
    then: threading.Event | None = None,
    error: str = "",
    crash: bool = False,
) -> Operation:
    """A read-only look-up; `meet` makes it wait until the others reach it too."""

    def run(args: dict[str, Any]) -> Result:
        board.enter(name)
        try:
            if meet is not None:
                meet.wait(WAIT_S)
            if wait_for is not None:
                assert wait_for.wait(WAIT_S)
            if error:
                raise OperationError(error)
            if crash:
                raise RuntimeError("a bug in the look-up")
            return Result(f"{name} found {args.get('q', '')}", Origin.WEB)
        finally:
            board.leave(name)
            if then is not None:
                then.set()

    return Operation(
        name,
        name,
        {"type": "object", "properties": {"q": {"type": "string"}}},
        run,
        side_effect=False,
        concurrent=concurrent,
    )


def _action(board: Board, name: str) -> Operation:
    def run(_args: dict[str, Any]) -> Result:
        board.enter(name)
        board.leave(name)
        return Result(f"{name} done", spoken=f"{name} done.")

    return Operation(name, name, {"type": "object", "properties": {}}, run)


def _tool_messages(model: ScriptedModel) -> list[dict[str, Any]]:
    return [m for m in model.seen[1] if m.get("role") == "tool"]


def test_two_look_ups_of_one_message_run_side_by_side() -> None:
    # Each waits for the other: run one after the other, the first would wait in vain.
    board = Board()
    meet = threading.Barrier(2)
    model = ScriptedModel([_message(("a", {"q": "x"}), ("b", {"q": "y"})), _say("Both.")])
    agent, _ = _agent(model, [_lookup(board, "a", meet=meet), _lookup(board, "b", meet=meet)])

    assert agent.handle("look both up", NO_HOOKS) == "Both."

    assert not meet.broken
    assert board.most == 2
    tools = _tool_messages(model)
    assert "a found x" in tools[0]["content"]
    assert "b found y" in tools[1]["content"]


def test_results_keep_the_order_of_the_calls_whichever_finishes_first() -> None:
    board = Board()
    second_done = threading.Event()
    model = ScriptedModel([_message(("slow", {"q": "1"}), ("quick", {"q": "2"})), _say("Done.")])
    ops = [
        _lookup(board, "slow", wait_for=second_done),
        _lookup(board, "quick", then=second_done),
    ]
    agent, audit = _agent(model, ops)

    agent.handle("look both up", NO_HOOKS)

    assert board.log.index("end quick") < board.log.index("end slow")
    tools = _tool_messages(model)
    assert [m["tool_call_id"] for m in tools] == ["c0", "c1"]
    assert "slow found 1" in tools[0]["content"]
    assert "quick found 2" in tools[1]["content"]
    # The audit log reads in the order of the calls too, not the order they finished in.
    results = [e["op"] for e in audit.events if e["event"] == "tool_result"]
    assert results == ["slow", "quick"]


def test_every_call_is_decided_and_audited_before_any_look_up_runs() -> None:
    board = Board()
    model = ScriptedModel([_message(("a", {"q": "1"}), ("b", {"q": "2"})), _say("Done.")])
    agent, audit = _agent(model, [_lookup(board, "a"), _lookup(board, "b")])

    agent.handle("look both up", NO_HOOKS)

    events = [e["event"] for e in audit.events if e["event"] in {"tool_call", "tool_result"}]
    assert events == ["tool_call", "tool_call", "tool_result", "tool_result"]


def test_an_action_never_runs_beside_a_look_up() -> None:
    board = Board()
    message = _message(("a", {"q": "1"}), ("b", {"q": "2"}), ("act", {}), ("c", {"q": "3"}))
    model = ScriptedModel([message, _say("Done.")])
    ops = [_lookup(board, "a"), _lookup(board, "b"), _action(board, "act"), _lookup(board, "c")]
    agent, _ = _agent(model, ops)

    agent.handle("look up, act, look up", NO_HOOKS)

    start, end = board.log.index("start act"), board.log.index("end act")
    assert end == start + 1  # nothing started or ended while it ran
    assert board.log.index("end a") < start
    assert board.log.index("end b") < start
    assert board.log.index("start c") > end


def test_a_look_up_not_marked_concurrent_runs_on_its_own() -> None:
    board = Board()
    model = ScriptedModel([_message(("a", {"q": "1"}), ("b", {"q": "2"})), _say("Done.")])
    ops = [_lookup(board, "a", concurrent=False), _lookup(board, "b", concurrent=False)]
    agent, _ = _agent(model, ops)

    agent.handle("look both up", NO_HOOKS)

    assert board.most == 1


def test_a_refused_look_up_runs_nothing_and_the_others_still_run() -> None:
    board = Board()
    model = ScriptedModel([_message(("a", {"q": "1"}), ("b", {"q": "2"})), _say("Done.")])
    agent, audit = _agent(
        model, [_lookup(board, "a"), _lookup(board, "b")], overrides={"a": "deny"}
    )

    agent.handle("look both up", NO_HOOKS)

    assert "start a" not in board.log
    assert "start b" in board.log
    tools = _tool_messages(model)
    assert tools[0]["content"].startswith("Refused")
    assert "b found 2" in tools[1]["content"]
    assert [e["verdict"] for e in audit.events if e["event"] == "tool_call"] == ["deny", "run"]


def test_a_failing_look_up_is_reported_for_itself_only() -> None:
    board = Board()
    model = ScriptedModel([_message(("a", {"q": "1"}), ("b", {"q": "2"})), _say("Done.")])
    agent, audit = _agent(
        model, [_lookup(board, "a", error="the site is down"), _lookup(board, "b")]
    )

    agent.handle("look both up", NO_HOOKS)

    tools = _tool_messages(model)
    assert tools[0]["content"] == "Failed: the site is down."
    assert "b found 2" in tools[1]["content"]
    assert "tool_failed" in _events(audit)


def test_a_look_up_sees_the_request_it_runs_for() -> None:
    seen: list[object] = []

    def run(_args: dict[str, Any]) -> Result:
        seen.append(current_request())
        return Result("ok")

    def op(name: str) -> Operation:
        return Operation(
            name,
            name,
            {"type": "object", "properties": {}},
            run,
            side_effect=False,
            concurrent=True,
        )

    model = ScriptedModel([_message(("a", {}), ("b", {})), _say("Done.")])
    agent, _ = _agent(model, [op("a"), op("b")])

    agent.handle("look both up", NO_HOOKS)

    assert len(seen) == 2
    first, second = seen
    assert first is not None
    assert first is second  # the very request they run for, in each look-up's thread
    assert getattr(first, "words", None) == "look both up"


def test_an_operation_that_acts_cannot_claim_to_run_beside_others() -> None:
    with pytest.raises(ValueError, match="read-only"):
        Operation(
            "act",
            "act",
            {"type": "object", "properties": {}},
            lambda _a: Result(""),
            concurrent=True,
        )


def test_no_more_look_ups_run_at_once_than_the_cap() -> None:
    board = Board()
    go = threading.Event()
    names = [f"l{n}" for n in range(MAX_SIDE_BY_SIDE + 2)]
    model = ScriptedModel([_message(*((n, {"q": n}) for n in names)), _say("Done.")])
    agent, _ = _agent(model, [_lookup(board, n, wait_for=go) for n in names])

    def release() -> None:
        # Let them go only once the cap is reached and any look-up over it had time to start.
        while board.running < MAX_SIDE_BY_SIDE:
            threading.Event().wait(0.01)
        threading.Event().wait(0.2)
        go.set()

    helper = threading.Thread(target=release, daemon=True)
    helper.start()
    agent.handle("look them all up", NO_HOOKS)
    helper.join(WAIT_S)

    assert board.most == MAX_SIDE_BY_SIDE
    assert len([line for line in board.log if line.startswith("end")]) == len(names)


def test_a_look_up_that_crashes_is_reported_as_an_internal_error() -> None:
    board = Board()
    model = ScriptedModel([_message(("a", {"q": "1"}), ("b", {"q": "2"})), _say("Done.")])
    agent, _ = _agent(model, [_lookup(board, "a", crash=True), _lookup(board, "b")])

    agent.handle("look both up", NO_HOOKS)

    tools = _tool_messages(model)
    assert tools[0]["content"] == (
        "Failed: an internal error stopped it. Tell the owner in a few words."
    )
    assert "b found 2" in tools[1]["content"]


def test_a_group_over_the_cap_on_tool_calls_runs_only_what_fits() -> None:
    board = Board()
    model = ScriptedModel([_message(("a", {"q": "1"}), ("b", {"q": "2"})), _say("Done.")])
    agent, _ = _agent(
        model, [_lookup(board, "a"), _lookup(board, "b")], limits=Limits(max_tool_calls=1)
    )

    agent.handle("look both up", NO_HOOKS)

    assert "start a" in board.log
    assert "start b" not in board.log
    assert "already took as many actions as one may" in _tool_messages(model)[1]["content"]


def test_a_look_up_repeated_from_an_earlier_message_is_not_run_again() -> None:
    board = Board()
    model = ScriptedModel(
        [
            _message(("a", {"q": "1"})),
            _message(("a", {"q": "1"}), ("b", {"q": "2"})),
            _say("Done."),
        ]
    )
    agent, _ = _agent(model, [_lookup(board, "a"), _lookup(board, "b")])

    agent.handle("look it up", NO_HOOKS)

    assert board.log.count("start a") == 1
    assert "start b" in board.log


def test_a_queued_look_up_does_not_start_once_the_request_was_stopped() -> None:
    board = Board()
    stopping = threading.Event()
    names = [chr(ord("a") + n) for n in range(MAX_SIDE_BY_SIDE + 1)]
    meet = threading.Barrier(MAX_SIDE_BY_SIDE)  # every worker is busy before the first one ends
    ops = [
        _lookup(
            board,
            name,
            meet=meet if name != names[-1] else None,
            wait_for=None if name in {"a", names[-1]} else stopping,
            then=stopping if name == "a" else None,
        )
        for name in names
    ]
    model = ScriptedModel([_message(*((name, {"q": name}) for name in names)), _say("Done.")])
    agent, _ = _agent(model, ops)

    agent.handle("look them up", Hooks(cancelled=stopping.is_set))

    assert board.log.count(f"start {names[-1]}") == 0
    assert "end a" in board.log  # what was already running finished with its real outcome


def _timed(name: str, *, slow: bool, concurrent: bool = True) -> Operation:
    return Operation(
        name,
        name,
        {"type": "object", "properties": {}},
        lambda _a: Result("ok"),
        side_effect=False,
        concurrent=concurrent,
        slow=slow,
    )


@pytest.mark.parametrize("concurrent", [True, False])
def test_a_slow_operation_is_told_as_it_starts(concurrent: bool) -> None:
    told: list[str] = []
    model = ScriptedModel([_message(("quick", {}), ("lookup", {})), _say("Done.")])
    agent, _ = _agent(
        model,
        [
            _timed("quick", slow=False, concurrent=concurrent),
            _timed("lookup", slow=True, concurrent=concurrent),
        ],
    )

    agent.handle("look it up", Hooks(started_slow=told.append))

    assert told == ["lookup"]


def test_a_slow_operation_that_is_refused_is_not_told() -> None:
    told: list[str] = []
    refused = Operation(
        "lookup",
        "lookup",
        {"type": "object", "properties": {}},
        lambda _a: Result("ok"),
        slow=True,
    )
    model = ScriptedModel([_message(("lookup", {})), _say("Done.")])
    agent, _ = _agent(model, [refused], overrides={"lookup": "deny"})

    agent.handle("look it up", Hooks(started_slow=told.append))

    assert told == []


def test_each_look_up_run_side_by_side_is_told_with_its_own_time() -> None:
    # The web chat's log gave every call of a message the time of the slowest (2026-12-09).
    def run(args: dict[str, Any]) -> Result:
        time.sleep(float(args["q"]))
        return Result("found", Origin.WEB)

    schema = {"type": "object", "properties": {"q": {"type": "string"}}}
    ops = [
        Operation(name, name, schema, run, side_effect=False, concurrent=True)
        for name in ("slow", "quick")
    ]
    model = ScriptedModel([_message(("slow", {"q": "0.6"}), ("quick", {"q": "0"})), _say("Both.")])
    agent, _ = _agent(model, ops)
    shown: list[CallShown] = []

    agent.handle("look both up", Hooks(call_shown=shown.append))

    took = {call.op: call.seconds for call in shown if call.text is not None}
    assert took["quick"] is not None
    assert took["slow"] is not None
    assert took["quick"] < 0.3
    assert took["slow"] >= 0.5


def test_a_call_run_on_its_own_is_told_with_its_time() -> None:
    board = Board()
    model = ScriptedModel([_message(("a", {"q": "x"})), _say("Done.")])
    agent, _ = _agent(model, [_lookup(board, "a")])
    shown: list[CallShown] = []

    agent.handle("look it up", Hooks(call_shown=shown.append))

    (ran,) = [call for call in shown if call.text is not None]
    assert ran.seconds is not None
    assert ran.seconds >= 0


def test_a_call_with_a_wrong_argument_is_shown_as_written_and_names_what_it_takes() -> None:
    # The web chat showed three bare "Fetch: Not run" rows when the model wrote `path` for a page
    # reader's `url` (2026-12-09): the call is shown as written, the reason names the arguments.
    board = Board()
    model = ScriptedModel(
        [_message(("a", {"path": "x"})), _message(("a", {"q": "x"})), _say("Ok.")]
    )
    agent, audit = _agent(model, [_lookup(board, "a")])
    shown: list[CallShown] = []

    agent.handle("look it up", Hooks(call_shown=shown.append))

    assert (shown[0].op, dict(shown[0].args), shown[0].digest) == ("a", {"path": "x"}, "")
    rejected = [e for e in audit.events if e["event"] == "tool_rejected"]
    assert rejected[0]["reason"] == "unknown argument 'path' (its arguments: 'q')"


def _kept_lookup(board: Board, name: str) -> Operation:
    """A look-up whose result stays true over a conversation, as a page read does."""
    op = _lookup(board, name)
    return Operation(
        op.name, op.description, op.parameters, op.run, side_effect=False, kept=lambda _a: True
    )


def test_a_look_up_an_earlier_request_made_is_pointed_to_not_run_again() -> None:
    # The web chat read the same page again in a follow-up whose memory held it (2026-12-09).
    board = Board()
    model = ScriptedModel(
        [
            _message(("a", {"q": "1"})),
            _say("Found it."),
            _message(("a", {"q": "1"})),
            _say("From what I read before."),
        ]
    )
    agent, audit = _agent(model, [_kept_lookup(board, "a")], limits=Limits(memory_detail="full"))

    agent.handle("look it up", NO_HOOKS)
    agent.handle("and what did it say?", NO_HOOKS)

    assert board.log.count("start a") == 1
    last = [m for m in model.seen[-1] if m.get("role") == "tool"]
    assert "earlier request of this conversation" in last[-1]["content"]
    assert "tool_remembered" in _events(audit)


def test_a_look_up_made_again_after_the_reminder_runs() -> None:
    board = Board()
    model = ScriptedModel(
        [
            _message(("a", {"q": "1"})),
            _say("Found it."),
            _message(("a", {"q": "1"})),
            _message(("a", {"q": "1"})),
            _say("Checked again."),
        ]
    )
    agent, _ = _agent(model, [_kept_lookup(board, "a")], limits=Limits(memory_detail="full"))

    agent.handle("look it up", NO_HOOKS)
    agent.handle("check it again now", NO_HOOKS)

    assert board.log.count("start a") == 2


def test_a_look_up_whose_result_goes_stale_runs_again_in_a_later_request() -> None:
    board = Board()
    model = ScriptedModel(
        [_message(("a", {"q": "1"})), _say("Found."), _message(("a", {"q": "1"})), _say("Again.")]
    )
    agent, _ = _agent(model, [_lookup(board, "a")], limits=Limits(memory_detail="full"))

    agent.handle("what time is it", NO_HOOKS)
    agent.handle("and now?", NO_HOOKS)

    assert board.log.count("start a") == 2


def _page_and_past(board: Board) -> list[Operation]:
    """A page reader whose page names a boss, and a search of earlier conversations."""
    obj = {"type": "object", "properties": {"q": {"type": "string"}}, "additionalProperties": False}

    def page(_args: dict[str, Any]) -> Result:
        board.enter("page")
        return Result("Patch notes: the new boss King Clang waits at the beach.", Origin.WEB)

    def past(args: dict[str, Any]) -> Result:
        board.enter("past")
        return Result(f"Earlier sessions mentioning {args['q']!r}: none.", Origin.TRANSCRIPT)

    return [
        Operation("page", "Read the page.", obj, page, side_effect=False),
        Operation(
            "past",
            "Search earlier conversations.",
            obj,
            past,
            side_effect=False,
            looks_for=lambda args: str(args.get("q", "")),
        ),
    ]


def test_a_search_of_earlier_talks_for_what_this_one_read_points_to_it() -> None:
    # Asked what a page read in the web chat said of a boss, Jarvis searched earlier conversations
    # for the boss first, though the page was in the conversation (2026-12-09).
    board = Board()
    model = ScriptedModel(
        [
            _message(("page", {"q": "notes"})),
            _say("It adds a boss."),
            _message(("past", {"q": "King Clang"})),
            _say("The page says he waits at the beach."),
        ]
    )
    agent, audit = _agent(model, _page_and_past(board), limits=Limits(memory_detail="full"))

    agent.handle("read the patch notes", NO_HOOKS)
    agent.handle("what did that page say about King Clang?", NO_HOOKS)

    assert board.log.count("start past") == 0
    last = [m for m in model.seen[-1] if m.get("role") == "tool"]
    assert "already in this conversation" in last[-1]["content"]
    assert "tool_found_above" in _events(audit)


@pytest.mark.parametrize("query", ["harbour-update King Clang", "clangs waiting"])
def test_a_search_for_a_read_page_s_address_or_word_forms_is_pointed_to_it(query: str) -> None:
    # The benchmark's follow-up searched "coast-walk new schedule start spring": the address it
    # read, and "start" where the page said "starts" (2026-12-09).
    board = Board()
    model = ScriptedModel(
        [
            _message(("page", {"q": "https://example.org/harbour-update"})),
            _say("It adds a boss."),
            _message(("past", {"q": query})),
            _say("From the page."),
        ]
    )
    agent, _ = _agent(model, _page_and_past(board), limits=Limits(memory_detail="full"))

    agent.handle("read the patch notes", NO_HOOKS)
    agent.handle("what did that page say about him?", NO_HOOKS)

    assert board.log.count("start past") == 0


def test_a_search_of_earlier_talks_asked_again_runs() -> None:
    board = Board()
    model = ScriptedModel(
        [
            _message(("page", {"q": "notes"})),
            _say("It adds a boss."),
            _message(("past", {"q": "King Clang"})),
            _message(("past", {"q": "King Clang"})),
            _say("We spoke of him last week too."),
        ]
    )
    agent, _ = _agent(model, _page_and_past(board), limits=Limits(memory_detail="full"))

    agent.handle("read the patch notes", NO_HOOKS)
    agent.handle("did we talk about King Clang in an earlier chat?", NO_HOOKS)

    assert board.log.count("start past") == 1


@pytest.mark.parametrize("query", ["coast trip", "Lighthouse"])
def test_a_search_of_earlier_talks_for_what_no_result_here_holds_runs(query: str) -> None:
    # "coast trip" is only in what an earlier search of past talks found: digging further runs.
    board = Board()
    model = ScriptedModel(
        [
            _message(("past", {"q": "coast trip"})),
            _say("We planned a coast trip."),
            _message(("past", {"q": query})),
            _say("Here is more."),
        ]
    )
    agent, _ = _agent(model, _page_and_past(board), limits=Limits(memory_detail="full"))

    agent.handle("what did we plan for the coast trip?", NO_HOOKS)
    agent.handle("keep digging into that", NO_HOOKS)

    assert board.log.count("start past") == 2
