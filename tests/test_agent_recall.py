"""What long-term memory adds to a request before the model reads it (ADR 0040)."""

import json
from datetime import UTC
from typing import TYPE_CHECKING, Any

import pytest
from kept_tools import MemoryOps, MemoryStore, kept_program
from scripted_model import Clock, ScriptedModel, call, say
from test_agent import Counter

from jarvis.agent import Agent, Hooks
from jarvis.audit import AuditLog
from jarvis.contract import MEMORY_TOOLS
from jarvis.operations import Registry
from jarvis.pictures import Picture
from jarvis.policy import Origin
from jarvis_host import rustmemory
from jarvis_host.app import no_action_operation

RECALL_NOTE = MEMORY_TOOLS["said"]["recalled"].format(person="owner")

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.longterm.ops import Recalled
    from jarvis.operations import Operation

__all__ = ["kept_program"]  # it works beside every test here
pytestmark = pytest.mark.usefixtures("patient")

START = 1_800_000_000.0  # 2027-01-15 08:00 UTC
DENTIST = "The owner's dentist is Dr. Okafor on Mill Lane."
LINE = f'<data origin="saved_memory">- [1] 2027-01-15: {DENTIST}</data>'
NO = Hooks()
SHOT = Picture("shot.png", "image/png", b"\x89PNG fake", 4, 2)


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


def test_a_memory_that_bears_on_the_owners_request_follows_its_words(tmp_path: Path) -> None:
    agent, model, _ = _built(tmp_path, [say("Dr. Okafor.")])

    assert agent.handle("who is my dentist", NO) == "Dr. Okafor."

    system, asked = model.seen[0][0], model.seen[0][-1]
    assert asked["role"] == "user"
    assert asked["content"] == f"who is my dentist\n\n{RECALL_NOTE}\n{LINE}"
    assert "Okafor" not in system["content"]  # never in the prompt every request reads


def test_a_request_nothing_bears_on_is_sent_as_it_is(tmp_path: Path) -> None:
    agent, model, audit = _built(tmp_path, [say("Half past two.")])

    agent.handle("what time is it", NO)

    assert model.seen[0][-1]["content"] == "what time is it"
    assert _recalls(audit) == []


def test_what_was_recalled_is_for_that_request_only(tmp_path: Path) -> None:
    agent, model, _ = _built(tmp_path, [say("Yes, on Mill Lane."), say("Half past two.")])

    agent.handle("is my dentist nearby", NO)
    agent.handle("what time is it", NO)

    assert "Okafor" in _read(model, 0)
    assert "Okafor" not in _read(model, 1)  # the conversation keeps the request, not the memory
    assert "is my dentist nearby" in _read(model, 1)


def test_a_reply_that_repeats_a_memory_stays_in_the_conversation_as_any_reply_does(
    tmp_path: Path,
) -> None:
    # What is kept apart is the recalled block. A fact the model says in its answer is part of
    # the conversation from then on, like anything else it said (ADR 0040, the risks).
    agent, model, audit = _built(
        tmp_path, [say("Your dentist is Dr. Okafor on Mill Lane."), say("Half past two.")]
    )

    agent.handle("who is my dentist", NO)
    agent.handle("what time is it", NO)

    later = _read(model, 1)
    assert "saved_memory" not in later  # no wrapper, no note: the block itself is gone
    assert "long-term memory holds this" not in later
    assert "Your dentist is Dr. Okafor on Mill Lane." in later
    assert len(_recalls(audit)) == 1  # the second request recalled nothing


def test_a_scheduled_request_after_such_a_reply_looks_nothing_up_itself(tmp_path: Path) -> None:
    looked: list[str] = []
    memory = MemoryOps(MemoryStore(tmp_path / "memory.sqlite", clock=lambda: START), zone=UTC)

    def recall(words: str) -> Recalled:
        looked.append(words)
        return memory.recall(words)

    agent, model, audit = _built(
        tmp_path, [say("Your dentist is Dr. Okafor on Mill Lane."), say("Done.")], recall=recall
    )

    agent.handle("who is my dentist", NO)
    agent.handle("who is my dentist", NO, scheduled=True)

    assert looked == ["who is my dentist"]  # the owner's request only
    assert len(_recalls(audit)) == 1
    assert "long-term memory holds this" in _read(model, 0)
    scheduled = _read(model, 1)
    assert "long-term memory holds this" not in scheduled
    # The earlier answer is conversation the scheduled request reads, as with any reply.
    assert "Your dentist is Dr. Okafor on Mill Lane." in scheduled


def test_a_recall_is_audited_by_number_and_never_by_text(tmp_path: Path) -> None:
    agent, _, audit = _built(tmp_path, [say("Dr. Okafor.")])

    agent.handle("who is my dentist", NO)

    (event,) = _recalls(audit)
    assert event["ids"] == [1]
    assert "outside" not in event
    assert "Okafor" not in json.dumps(event)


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


def test_a_paste_is_looked_up_as_the_owners_own_words(tmp_path: Path) -> None:
    # Changed on purpose (ADR 0041): a paste of any length is the owner's own words.
    paste = "Leaflet: ask who is my dentist, and what the dentist charges on Mill Lane.\n" * 40
    agent, model, audit = _built(tmp_path, [say("A leaflet.")])

    agent.handle(f"what is this text {paste}", NO, pasted=[paste])

    assert "Okafor" in _read(model)
    assert len(_recalls(audit)) == 1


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


def test_a_memory_saved_beside_outside_text_counts_as_outside_text_again(tmp_path: Path) -> None:
    counter = Counter()
    agent, model, audit = _built(
        tmp_path,
        [call("ring", {"q": "dentist"}), say("Rang.")],
        ops=(counter.op("ring"),),
        outside=True,
    )

    agent.handle("call my dentist", Hooks())

    assert "Okafor" in _read(model)
    assert len(counter.runs) == 1  # changed on purpose (ADR 0041): before, it waited for a yes
    assert _recalls(audit)[0]["outside"] is True


def test_a_lookup_that_fails_does_not_fail_the_request(tmp_path: Path) -> None:
    def broken(_words: str) -> Recalled:
        raise RuntimeError("the file is gone")

    agent, model, audit = _built(tmp_path, [say("I don't know.")], recall=broken)

    assert agent.handle("who is my dentist", NO) == "I don't know."

    assert model.seen[0][-1]["content"] == "who is my dentist"
    assert _recalls(audit) == []


def test_with_a_picture_the_memory_follows_the_words_in_the_text_part(tmp_path: Path) -> None:
    agent, model, _ = _built(tmp_path, [say("That is the dentist's card.")], pictures=True)

    agent.handle("is this my dentist", NO, pictures=[SHOT])

    parts = model.seen[0][-1]["content"]
    assert [part["type"] for part in parts] == ["image_url", "text"]
    assert parts[-1]["text"].startswith("is this my dentist")
    assert parts[-1]["text"].endswith(f"{RECALL_NOTE}\n{LINE}")
