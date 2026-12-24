"""What long-term memory adds to a request before the model reads it (ADR 0040)."""

import json
from datetime import UTC
from typing import TYPE_CHECKING, Any

import pytest
from kept_tools import MemoryOps, MemoryStore, kept_program
from rust_agent import Agent
from scripted_model import Clock, ScriptedModel, call, say
from test_agent import Counter

from jarvis.audit import AuditLog
from jarvis.hooks import Hooks
from jarvis.operations import Registry
from jarvis.policy import Origin
from jarvis_host import rustmemory
from jarvis_host.app import no_action_operation

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.longterm.ops import Recalled
    from jarvis.operations import Operation

__all__ = ["kept_program"]  # it works beside every test here
pytestmark = pytest.mark.usefixtures("patient")

START = 1_800_000_000.0  # 2027-01-15 08:00 UTC
DENTIST = "The owner's dentist is Dr. Okafor on Mill Lane."
NO = Hooks()


@pytest.fixture(name="patient")
def _patient(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wait for the program longer than a request does: a busy computer is not what this tests."""
    monkeypatch.setattr(rustmemory, "RECALL_S", 10.0)


def _built(
    tmp_path: Path,
    replies: list[dict[str, Any]],
    *,
    ops: tuple[Operation, ...] = (),
    tools: bool = True,
    outside: bool = False,
    recall: Callable[[str], Recalled] | None = None,
    pictures: bool = False,
    authorized: bool = False,
) -> tuple[Agent, ScriptedModel, AuditLog]:
    """Return an agent over a long-term memory that holds the dentist, saved as `outside` says."""
    store = MemoryStore(tmp_path / "memory.sqlite", clock=lambda: START)
    store.save(DENTIST, outside=outside)
    memory = MemoryOps(store, zone=UTC)
    model, audit = ScriptedModel(replies), AuditLog(None)
    registry = Registry([*(memory.operations() if tools else ()), *ops, no_action_operation()])
    agent = Agent(
        model,
        registry,
        "system",
        audit,
        {},
        clock=Clock(),
        recall=recall or memory.recall,
        pictures=pictures,
        audio_authorized=lambda _at: authorized,
    )
    return agent, model, audit


def _read(model: ScriptedModel, request: int = 0) -> str:
    """Return everything the model was given in one call, as text."""
    return json.dumps(model.seen[request])


def _recalls(audit: AuditLog) -> list[dict[str, Any]]:
    return [e for e in audit.events if e["event"] == "memory_recall"]


def test_a_request_nothing_bears_on_is_sent_as_it_is(tmp_path: Path) -> None:
    agent, model, audit = _built(tmp_path, [say("Half past two.")])

    agent.handle("what time is it", NO)

    assert model.seen[0][-1]["content"] == "what time is it"
    assert _recalls(audit) == []


@pytest.mark.parametrize("authorized", [False, True])
def test_a_request_heard_in_pc_audio_recalls_nothing(tmp_path: Path, authorized: bool) -> None:
    # Not even under the owner's authority: whoever spoke would hear the answer.
    agent, model, audit = _built(tmp_path, [say("I can't say.")], authorized=authorized)

    agent.handle("who is my dentist", NO, origin=Origin.PC_AUDIO)

    assert "Okafor" not in _read(model)
    assert _recalls(audit) == []


def test_a_scheduled_request_recalls_nothing(tmp_path: Path) -> None:
    agent, model, audit = _built(tmp_path, [say("Done.")])

    agent.handle("who is my dentist", NO, scheduled=True)

    assert "Okafor" not in _read(model)
    assert _recalls(audit) == []


def test_a_request_jarvis_began_itself_recalls_nothing(tmp_path: Path) -> None:
    agent, model, audit = _built(tmp_path, [say("Going on.")])

    agent.handle("no answer came about my dentist", NO, noted="timed_out")

    assert "Okafor" not in _read(model)
    assert _recalls(audit) == []


def test_without_the_search_tool_nothing_is_recalled(tmp_path: Path) -> None:
    # Switched off in `boundaries.classes`, the tools are not in the registry: memory is off.
    agent, model, audit = _built(tmp_path, [say("I don't know.")], tools=False)

    agent.handle("who is my dentist", NO)

    assert model.seen[0][-1]["content"] == "who is my dentist"
    assert _recalls(audit) == []


def test_a_memory_of_the_owners_own_leaves_the_request_trusted(tmp_path: Path) -> None:
    counter, asked = Counter(), list[str]()
    agent, _, _ = _built(
        tmp_path, [call("ring", {"q": "dentist"}), say("Ringing.")], ops=(counter.op("ring"),)
    )

    agent.handle("call my dentist", Hooks())

    assert asked == []
    assert len(counter.runs) == 1


def test_a_lookup_that_fails_does_not_fail_the_request(tmp_path: Path) -> None:
    def broken(_words: str) -> Recalled:
        raise RuntimeError("the file is gone")

    agent, model, audit = _built(tmp_path, [say("I don't know.")], recall=broken)

    assert agent.handle("who is my dentist", NO) == "I don't know."

    assert model.seen[0][-1]["content"] == "who is my dentist"
    assert _recalls(audit) == []
