"""The memory tools as the agent runs them: provenance and the audit log.

The tools' own tests stop at the operation. These go through the agent, where a change runs at
once (ADR 0041), a result is wrapped by its origin and every call is audited (ADR 0040).
"""

import json
from datetime import UTC
from typing import TYPE_CHECKING, Any

import pytest
from kept_tools import MemoryOps, MemoryStore, kept_program
from rust_agent import Agent
from scripted_model import Clock, ScriptedModel, call, say

from jarvis.audit import AuditLog
from jarvis.hooks import Hooks
from jarvis.operations import Notice, Registry
from jarvis.policy import Origin
from jarvis_host.app import no_action_operation
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["kept_program"]  # it works beside every test here

START = 1_800_000_000.0  # 2027-01-15 08:00 UTC
RED = "The owner's bike is red."
GREEN = "The owner's bike is green."
MAY_3 = "The owner's sister Ann has her birthday on 3 May."
MAY_4 = "The owner's sister Ann has her birthday on 4 May."


def _built(
    tmp_path: Path,
    replies: list[dict[str, Any]],
    *,
    overrides: dict[str, str] | None = None,
) -> tuple[Agent, ScriptedModel, AuditLog, MemoryStore]:
    """Return an agent with the memory tools over an empty store."""
    store = MemoryStore(tmp_path / "memory.sqlite", clock=lambda: START)
    memory = MemoryOps(store, zone=UTC)
    model, audit = ScriptedModel(replies), AuditLog(None)
    agent = Agent(
        model,
        Registry([*memory.operations(), no_action_operation()]),
        "system",
        audit,
        overrides or {},
        clock=Clock(),
        recall=memory.recall,
    )
    return agent, model, audit, store


def _events(audit: AuditLog, *kinds: str) -> list[dict[str, Any]]:
    return [dict(e) for e in audit.events if e["event"] in kinds]


def _calls(audit: AuditLog, op: str = "") -> list[dict[str, Any]]:
    return [e for e in _events(audit, "tool_call") if not op or e["op"] == op]


def _text(store: MemoryStore, number: int = 1) -> str:
    kept = store.get(number)
    return kept.text if kept is not None else ""


# --- changes ---------------------------------------------------------------------------------


def test_a_new_fact_is_kept(tmp_path: Path) -> None:
    agent, _, audit, store = _built(tmp_path, [call("memory_save", {"text": RED}), say("Noted.")])

    agent.handle("remember that my bike is red", Hooks())

    assert _text(store) == RED
    (event,) = _calls(audit, "memory_save")
    assert event["verdict"] == "run"


@pytest.mark.parametrize(
    ("made", "left"),
    [
        (call("memory_save", {"text": GREEN, "topics": ["cycling"], "replaces": 1}), GREEN),
        (call("memory_forget", {"id": 1}), ""),
    ],
)
def test_a_correction_or_a_deletion_runs_at_once(
    tmp_path: Path, made: dict[str, Any], left: str
) -> None:
    # Changed on purpose (owner, 2026-12-02: never ask); before, each was asked about.
    agent, _, audit, store = _built(tmp_path, [made, say("Done.")])
    store.save(RED)

    agent.handle("change what you know about my bike", Hooks())

    assert _text(store) == left
    (event,) = _calls(audit)
    assert event["verdict"] == "run"


@pytest.mark.parametrize(
    "made",
    [
        call("memory_save", {"text": "The bins go out on Fridays.", "separate": True}),
        call("memory_save", {"text": "The bins go out on Fridays.", "replaces": 1}),
        call("memory_forget", {"id": 1}),
    ],
)
def test_after_outside_text_a_change_is_serious_and_still_runs(
    tmp_path: Path, made: dict[str, Any]
) -> None:
    # Changed on purpose (owner, 2026-12-02: never ask); before, each change was asked about.
    agent, model, audit, store = _built(tmp_path, [made, say("Done.")])
    store.save("The bins go out on Tuesday mornings.", outside=True)  # recalled: outside text

    agent.handle("which day do the bins go out", Hooks())

    assert '<data origin=\\"transcript\\">' in json.dumps(model.seen[0][-1])
    assert (store.count(), _text(store)) != (1, "The bins go out on Tuesday mornings.")  # changed
    (event,) = _calls(audit)
    assert "outside text" in event["serious"]


def _answered(*, outside: bool) -> Notice:
    """The notice of an answer to a question that did not wait, after outside text or not."""
    return Notice(
        'Your question "Pick" was answered. The owner picked "Alpha".',
        "answer",
        Origin.MODEL if outside else Origin.TOOL_STATUS,
        outside=frozenset({"web"}) if outside else frozenset(),
    )


@pytest.mark.parametrize("outside", [True, False])
def test_a_save_in_a_request_begun_by_an_answer_is_marked_when_the_question_was(
    tmp_path: Path, outside: bool
) -> None:
    agent, _, audit, store = _built(tmp_path, [call("memory_save", {"text": RED}), say("Noted.")])

    # The conversation holds nothing of the page the question was written after.
    agent.handle(
        _answered(outside=outside).text,
        Hooks(),
        noted="answer",
        steered_by={"web"} if outside else (),
    )

    kept = store.get(1)
    assert kept is not None
    assert kept.outside is outside
    (event,) = _calls(audit, "memory_save")
    assert ("outside text" in event.get("serious", "")) is outside


@pytest.mark.parametrize("outside", [True, False])
def test_a_save_in_a_request_an_answer_joins_is_marked_when_the_question_was(
    tmp_path: Path, outside: bool
) -> None:
    agent, _, audit, store = _built(tmp_path, [call("memory_save", {"text": RED}), say("Noted.")])
    pending = [_answered(outside=outside)]

    def take() -> list[Notice]:
        taken, pending[:] = list(pending), []
        return taken

    agent.handle("remember that my bike is red", Hooks(notices=take))

    kept = store.get(1)
    assert kept is not None
    assert kept.outside is outside
    (event,) = _calls(audit, "memory_save")
    assert ("outside text" in event.get("serious", "")) is outside


# --- provenance -------------------------------------------------------------------------------


def test_a_close_marked_memory_shown_by_a_save_taints_the_request(tmp_path: Path) -> None:
    replies = [
        call("memory_save", {"text": MAY_4}),
        call("memory_save", {"text": "Ann's birthday is 4 May", "separate": True}, "c2"),
        say("Kept both."),
    ]
    agent, model, audit, store = _built(tmp_path, replies)
    store.save(MAY_3, outside=True)

    # Words that recall nothing: the kept memory first reaches the model in the save's result.
    agent.handle("keep that date, please", Hooks())

    shown = model.seen[1][-1]
    assert shown["role"] == "tool"
    assert shown["content"].startswith('<data origin="transcript">- [1] 2027-01-15: ' + MAY_3)
    assert "</data>\nNot run:" in shown["content"]  # Jarvis's own word follows the wrapper
    # What that text steers next is serious and keeps the mark.
    second = _calls(audit, "memory_save")[1]
    assert "outside text" in second["serious"]
    kept = store.get(2)
    assert kept is not None
    assert kept.outside


def test_a_close_memory_of_the_owners_own_leaves_the_request_clean(tmp_path: Path) -> None:
    replies = [
        call("memory_save", {"text": MAY_4}),
        call("memory_save", {"text": MAY_4, "separate": True}, "c2"),
        say("Kept both."),
    ]
    agent, model, _, store = _built(tmp_path, replies)
    store.save(MAY_3)

    agent.handle("keep that date, please", Hooks())

    assert '<data origin="saved_memory">' in model.seen[1][-1]["content"]
    kept = store.get(2)
    assert kept is not None
    assert not kept.outside


# --- a search of an empty store ---------------------------------------------------------------


def test_searches_of_an_empty_store_with_other_words_read_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queries = ["bike", "sister", "birthday", "flat", "work"]
    replies = [call("memory_search", {"query": q}, f"c{n}") for n, q in enumerate(queries)]
    agent, model, audit, _store = _built(tmp_path, [*replies, say("Nothing is kept.")])
    told: list[bool] = []
    ask = ToolProgram.call

    def asked(self: ToolProgram, name: str, args: dict[str, Any], **more: Any) -> object:  # ruff: ignore[any-type] - as `ToolProgram.call`
        if name == "memory_search":
            told.append(args["request"]["told_empty"])
        return ask(self, name, args, **more)

    monkeypatch.setattr(ToolProgram, "call", asked)

    agent.handle("what do you remember about me", Hooks())

    # The first search read the store; the program is told so for the others, and reads nothing.
    assert told == [False, True, True, True, True]
    assert len(_calls(audit, "memory_search")) == len(queries)  # each was weighed and audited
    answers = [m["content"] for m in model.seen[-1] if m["role"] == "tool"]
    assert len(answers) == len(queries)
    assert len(set(answers)) == 1  # the model read the same result five times
    assert "nothing" in answers[0].lower()


# --- the audit log ----------------------------------------------------------------------------


def test_the_audit_log_keeps_digests_of_what_the_tools_were_given_and_gave(tmp_path: Path) -> None:
    replies = [
        call("memory_save", {"text": RED, "topics": ["cycling"]}),
        call("memory_search", {"query": "cycling bike"}, "c2"),
        call("memory_save", {"text": GREEN, "replaces": 1}, "c3"),
        call("memory_forget", {"id": 1}, "c4"),
        say("All done."),
    ]
    agent, _, audit, store = _built(tmp_path, replies)

    agent.handle("keep, find, change and drop a note on my transport", Hooks())

    assert store.count() == 0
    events = _events(audit, "tool_call", "tool_result")
    calls = _calls(audit)
    assert [e["op"] for e in calls] == [
        "memory_save",
        "memory_search",
        "memory_save",
        "memory_forget",
    ]
    digest = {"sha256", "chars"}
    saved, searched, corrected, forgotten = calls
    assert saved["args"]["text"].keys() == digest
    assert saved["args"]["topics"].keys() == digest
    assert searched["args"]["query"].keys() == digest
    assert corrected["args"]["text"].keys() == digest
    assert corrected["args"]["was"].keys() == digest
    assert corrected["args"]["replaces"] == 1  # a number says nothing of the words
    assert forgotten["args"]["was"].keys() == digest
    results = [e for e in events if e["event"] == "tool_result"]
    assert len(results) == len(calls)
    assert all("text" not in e and e["chars"] > 0 for e in results)
    written = json.dumps(events)
    for word in ("bike", "red", "green", "cycling"):
        assert word not in written
