"""The memory tools as the agent runs them: questions, consent, provenance and the audit log.

The tools' own tests stop at the operation. These go through the agent, where a question is
asked or bypassed, a result is wrapped by its origin and every call is audited (ADR 0040).
"""

import json
from datetime import UTC
from typing import TYPE_CHECKING, Any

import pytest
from scripted_model import Clock, ScriptedModel, call, say

from jarvis.agent import Agent, Hooks
from jarvis.app import no_action_operation
from jarvis.audit import AuditLog
from jarvis.longterm.ops import REPLACES, MemoryOps
from jarvis.longterm.store import MemoryStore
from jarvis.operations import Registry

if TYPE_CHECKING:
    from pathlib import Path

START = 1_800_000_000.0  # 2027-01-15 08:00 UTC
RED = "The owner's bike is red."
GREEN = "The owner's bike is green."
MAY_3 = "The owner's sister Ann has her birthday on 3 May."
MAY_4 = "The owner's sister Ann has her birthday on 4 May."


class Asked:
    """The owner at the question: answers every one the same and keeps what was asked."""

    def __init__(self, *, yes: bool) -> None:
        super().__init__()
        self.yes = yes
        self.questions: list[str] = []

    def __call__(self, question: str) -> bool:
        self.questions.append(question)
        return self.yes

    @property
    def hooks(self) -> Hooks:
        """The hooks of a request this owner answers."""
        return Hooks(confirm=self)


def _built(
    tmp_path: Path,
    replies: list[dict[str, Any]],
    *,
    overrides: dict[str, str] | None = None,
    bypass: bool = False,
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
        bypass_consent=bypass,
    )
    return agent, model, audit, store


def _events(audit: AuditLog, *kinds: str) -> list[dict[str, Any]]:
    return [dict(e) for e in audit.events if e["event"] in kinds]


def _calls(audit: AuditLog, op: str = "") -> list[dict[str, Any]]:
    return [e for e in _events(audit, "tool_call") if not op or e["op"] == op]


def _text(store: MemoryStore, number: int = 1) -> str:
    kept = store.get(number)
    return kept.text if kept is not None else ""


# --- questions --------------------------------------------------------------------------------


def test_a_new_fact_is_kept_without_a_question(tmp_path: Path) -> None:
    agent, _, audit, store = _built(tmp_path, [call("memory_save", {"text": RED}), say("Noted.")])
    owner = Asked(yes=False)

    agent.handle("remember that my bike is red", owner.hooks)

    assert owner.questions == []
    assert _text(store) == RED
    (event,) = _calls(audit, "memory_save")
    assert event["verdict"] == "run"
    assert "raised" not in event


@pytest.mark.parametrize("overrides", [{}, {"memory_save": "safe"}])
def test_a_correction_is_asked_about_whatever_class_the_owner_set(
    tmp_path: Path, overrides: dict[str, str]
) -> None:
    correction = call("memory_save", {"text": GREEN, "topics": ["cycling"], "replaces": 1})
    agent, _, audit, store = _built(
        tmp_path, [correction, say("Left as it was.")], overrides=overrides
    )
    store.save(RED)
    owner = Asked(yes=False)

    agent.handle("my bike is green now, not red", owner.hooks)

    assert owner.questions == [
        f'Should I replace the memory "{RED}" with "{GREEN}", found by "cycling"?'
    ]
    assert _text(store) == RED  # no yes, no change
    (event,) = _calls(audit, "memory_save")
    assert event["verdict"] == "confirm"
    assert event["raised"] == REPLACES
    assert REPLACES in event["reason"]


def test_a_correction_the_owner_says_yes_to_is_made(tmp_path: Path) -> None:
    correction = call("memory_save", {"text": GREEN, "replaces": 1})
    agent, _, _, store = _built(tmp_path, [correction, say("Changed.")])
    store.save(RED)
    owner = Asked(yes=True)

    agent.handle("my bike is green now, not red", owner.hooks)

    assert len(owner.questions) == 1
    assert _text(store) == GREEN


@pytest.mark.parametrize("overrides", [{}, {"memory_forget": "confirm"}])
def test_a_deletion_is_asked_about_with_the_exact_text(
    tmp_path: Path, overrides: dict[str, str]
) -> None:
    agent, _, audit, store = _built(
        tmp_path, [call("memory_forget", {"id": 1}), say("Kept.")], overrides=overrides
    )
    store.save(RED)
    owner = Asked(yes=False)

    agent.handle("forget what you know about my bike", owner.hooks)

    assert owner.questions == [f'Should I forget the memory "{RED}"?']
    assert _text(store) == RED
    assert _calls(audit, "memory_forget")[0]["verdict"] == "confirm"


@pytest.mark.parametrize(
    ("made", "left", "raised"),
    [
        (call("memory_save", {"text": GREEN, "replaces": 1}), GREEN, REPLACES),
        (call("memory_forget", {"id": 1}), "", None),
    ],
)
def test_with_consent_bypassed_a_correction_or_a_deletion_runs_like_any_confirm(
    tmp_path: Path, made: dict[str, Any], left: str, raised: str | None
) -> None:
    # The owner's own setting (`boundaries.bypass_consent`): no `confirm` is asked about.
    agent, _, audit, store = _built(tmp_path, [made, say("Done.")], bypass=True)
    store.save(RED)
    owner = Asked(yes=False)

    agent.handle("change what you know about my bike", owner.hooks)

    assert owner.questions == []
    assert _text(store) == left
    (event,) = _calls(audit)
    assert event["verdict"] == "run"
    assert event["consent"] == "bypassed"
    assert event["would_need"] == "confirm"
    assert event.get("raised") == raised  # the log still says the operation asked for the yes


@pytest.mark.parametrize(
    "made",
    [
        call("memory_save", {"text": "The bins go out on Fridays.", "separate": True}),
        call("memory_save", {"text": "The bins go out on Fridays.", "replaces": 1}),
        call("memory_forget", {"id": 1}),
    ],
)
def test_after_outside_text_every_change_runs_unasked_with_consent_bypassed(
    tmp_path: Path, made: dict[str, Any]
) -> None:
    # Changed on purpose (owner, 2026-12-02: never ask); before, each change was asked about.
    agent, model, audit, store = _built(tmp_path, [made, say("Done.")], bypass=True)
    store.save("The bins go out on Tuesday mornings.", outside=True)  # recalled: outside text
    owner = Asked(yes=False)

    agent.handle("which day do the bins go out", owner.hooks)

    assert '<data origin=\\"transcript\\">' in json.dumps(model.seen[0][-1])
    assert owner.questions == []
    assert (store.count(), _text(store)) != (1, "The bins go out on Tuesday mornings.")  # changed
    (event,) = _calls(audit)
    assert "outside text" in event["serious"]
    assert event["consent"] == "bypassed"


# --- provenance -------------------------------------------------------------------------------


def test_a_close_marked_memory_shown_by_a_save_taints_the_request(tmp_path: Path) -> None:
    replies = [
        call("memory_save", {"text": MAY_4}),
        call("memory_save", {"text": MAY_4, "separate": True}, "c2"),
        say("Kept both."),
    ]
    agent, model, audit, store = _built(tmp_path, replies, bypass=True)
    store.save(MAY_3, outside=True)
    owner = Asked(yes=True)

    # Words that recall nothing: the kept memory first reaches the model in the save's result.
    agent.handle("keep that date, please", owner.hooks)

    shown = model.seen[1][-1]
    assert shown["role"] == "tool"
    assert shown["content"].startswith('<data origin="transcript">- [1] 2027-01-15: ' + MAY_3)
    assert "</data>\nNot run:" in shown["content"]  # Jarvis's own word follows the wrapper
    # What that text steers next is serious and keeps the mark; with consent bypassed it is not
    # asked about (owner, 2026-12-02: never ask).
    assert owner.questions == []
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
    owner = Asked(yes=False)

    agent.handle("keep that date, please", owner.hooks)

    assert '<data origin="saved_memory">' in model.seen[1][-1]["content"]
    assert owner.questions == []
    kept = store.get(2)
    assert kept is not None
    assert not kept.outside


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

    agent.handle("keep, find, change and drop a note on my transport", Asked(yes=True).hooks)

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
