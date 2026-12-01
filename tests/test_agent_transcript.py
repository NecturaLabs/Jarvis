# SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""What the agent keeps in the session transcripts (ADR 0036): which session, which records."""

from typing import TYPE_CHECKING

from scripted_model import ScriptedModel, say
from test_agent import Clock

from jarvis.agent import PICTURES_OFF, Agent, Hooks, Limits
from jarvis.app import no_action_operation
from jarvis.audit import AuditLog
from jarvis.operations import Registry
from jarvis.pictures import Picture
from jarvis.session import Session
from jarvis.transcript import Transcript

if TYPE_CHECKING:
    from pathlib import Path

NO = Hooks(confirm=lambda _q: False)


def _replies(kept: Transcript) -> list[tuple[str, str]]:
    return [(r["sessionId"], r["content"]) for r in kept.records if r.get("subtype") == "reply"]


def _shared(path: Path, channel: str, model: ScriptedModel, kept: Transcript) -> Agent:
    session = Session(path, "voice" if channel == "voice" else "chat")
    return Agent(model, Registry([]), "system", AuditLog(None), {}, shared=session, transcript=kept)


def test_the_first_request_after_the_idle_time_is_kept_whole_in_the_new_session() -> None:
    clock = Clock()
    kept = Transcript(None, "voice")
    model = ScriptedModel([say("One."), say("Two.")])
    registry = Registry([no_action_operation()])
    limits = Limits(memory_idle_s=60.0)
    agent = Agent(
        model, registry, "system", AuditLog(None), {}, clock=clock, limits=limits, transcript=kept
    )

    agent.handle("first", NO)
    first = agent.memory.session
    clock.now += 10_000
    agent.handle("second, after a long pause", NO)

    second = agent.memory.session
    assert second not in {"", first}
    assert _replies(kept) == [(first, "One."), (second, "Two.")]
    requests = [r["sessionId"] for r in kept.records if r["type"] == "user"]
    assert requests == [first, second]


def test_a_request_after_the_other_channel_spoke_first_is_kept_in_its_session(
    tmp_path: Path,
) -> None:
    path = tmp_path / "conversation.json"
    said, typed = Transcript(None, "voice"), Transcript(None, "chat")
    voice = _shared(path, "voice", ScriptedModel([say("Hi Sam.")]), said)
    chat = _shared(path, "chat", ScriptedModel([say("Sam.")]), typed)

    voice.handle("my name is Sam", NO)
    chat.handle("what is my name", NO)

    assert {r["sessionId"] for r in typed.records} == {voice.memory.session}


def test_a_request_after_the_other_channel_forgot_starts_a_session_and_keeps_its_reply(
    tmp_path: Path,
) -> None:
    path = tmp_path / "conversation.json"
    said, typed = Transcript(None, "voice"), Transcript(None, "chat")
    voice = _shared(path, "voice", ScriptedModel([say("V1."), say("V2.")]), said)
    chat = _shared(path, "chat", ScriptedModel([say("C1.")]), typed)

    voice.handle("one", NO)
    first = voice.memory.session
    chat.handle("two", NO)
    chat.forget()
    voice.handle("three, after the chat forgot", NO)

    second = voice.memory.session
    assert second not in {"", first}
    assert _replies(said) == [(first, "V1."), (second, "V2.")]


def test_a_picture_the_model_cannot_see_keeps_the_request_and_the_reply() -> None:
    kept = Transcript(None, "chat")
    agent = Agent(ScriptedModel([]), Registry([]), "system", AuditLog(None), {}, transcript=kept)
    shot = Picture("shot.png", "image/png", b"\x89PNG", 1, 1)

    assert agent.handle("what is this?", NO, pictures=[shot]) == PICTURES_OFF

    kinds = [(r["type"], r.get("subtype")) for r in kept.records]
    assert kinds == [("user", None), ("system", "reply")]
    assert kept.records[-1]["content"] == PICTURES_OFF
    assert {r["sessionId"] for r in kept.records} == {agent.memory.session}
