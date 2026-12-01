"""One session for the voice and the chat (ADR 0035): speaking is like dictating into the chat."""

import json
import stat
from typing import TYPE_CHECKING, Any, override

import pytest
from scripted_model import ScriptedModel, call, say

from jarvis import paths
from jarvis.activity import VOICE_VIA
from jarvis.agent import Agent, Hooks
from jarvis.app import chat_memory_file, shared_turns
from jarvis.audit import AuditLog
from jarvis.config import Config
from jarvis.memory import Conversation, Turn, plain_words
from jarvis.operations import Operation, Registry, Result
from jarvis.policy import Origin
from jarvis.session import Session

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

NO = Hooks(confirm=lambda _q: False)


def _agent(
    model: ScriptedModel, path: Path, channel: str, ops: list[Operation] | None = None
) -> Agent:
    session = Session(path, "voice" if channel == "voice" else "chat")
    return Agent(model, Registry(ops or []), "system", AuditLog(None), {}, shared=session)


def _said(model: ScriptedModel, call_number: int = -1) -> str:
    return json.dumps(model.seen[call_number], ensure_ascii=False)


def test_what_is_said_aloud_is_in_the_chats_conversation_as_said_aloud(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    voice = _agent(ScriptedModel([say("Nice to meet you, Sam.")]), path, "voice")
    chat_model = ScriptedModel([say("Your name is Sam.")])
    chat = _agent(chat_model, path, "chat")

    voice.handle("my name is Sam", NO)
    chat.handle("what's my name?", NO)

    seen = _said(chat_model)
    assert "(said aloud) my name is Sam" in seen
    assert "(answered aloud) Nice to meet you, Sam." in seen
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_chat_reply_reaches_the_voice_as_plain_words(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    chat = _agent(ScriptedModel([say("**Paris** is the [capital](https://x).")]), path, "chat")
    voice_model = ScriptedModel([say("Paris.")])
    voice = _agent(voice_model, path, "voice")

    chat.handle("capital of France?", NO)
    voice.handle("say that again", NO)

    seen = _said(voice_model)
    assert "(typed in the chat) capital of France?" in seen
    assert "(answered in the chat) Paris is the capital." in seen
    assert "**" not in seen


def test_the_voice_remembers_the_conversation_after_a_restart(tmp_path: Path) -> None:
    # Owner, 2026-12-01: "say my name is X and 4 prompts later he won't remember"; a restart
    # (a new voice, an update) emptied the voice's conversation.
    path = tmp_path / "conversation.json"
    _agent(ScriptedModel([say("Hi, Sam.")]), path, "voice").handle("my name is Sam", NO)
    model = ScriptedModel([say("Sam.")])

    _agent(model, path, "voice").handle("what's my name?", NO)

    assert "my name is Sam" in _said(model)


def test_the_shared_conversation_never_expires_on_its_own(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    clock = [1000.0]
    model = ScriptedModel([say("Hi."), say("Still here.")])
    session = Session(path, "voice")
    agent = Agent(
        model, Registry([]), "system", AuditLog(None), {}, shared=session, clock=lambda: clock[0]
    )

    agent.handle("my name is Sam", NO)
    clock[0] += 10 * 3600
    agent.handle("what's my name?", NO)

    assert "my name is Sam" in _said(model)


class _Meanwhile(ScriptedModel):
    """A model that lets another request run while it writes its own answer."""

    def __init__(self, replies: list[dict[str, Any]], meanwhile: Callable[[], object]) -> None:
        super().__init__(replies)
        self._meanwhile: Callable[[], object] | None = meanwhile

    @override
    def chat(self, *args: Any, **kwargs: Any) -> Any:
        if self._meanwhile is not None:
            run, self._meanwhile = self._meanwhile, None
            run()
        return super().chat(*args, **kwargs)


def test_two_requests_answered_at_once_both_stay(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    _agent(ScriptedModel([say("One.")]), path, "voice").handle("first", NO)
    chat = _agent(ScriptedModel([say("Two.")]), path, "chat")
    # The voice has read the file when the chat writes its own request, then the voice writes.
    model = _Meanwhile([say("Three.")], lambda: chat.handle("second", NO))

    _agent(model, path, "voice").handle("third", NO)

    assert [turn.request for turn in _read(path)] == ["first", "second", "third"]


def test_forgetting_in_the_chat_forgets_for_the_voice_too(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    voice = _agent(ScriptedModel([say("Hi, Sam."), say("I don't know.")]), path, "voice")
    chat = _agent(ScriptedModel([]), path, "chat")
    voice.handle("my name is Sam", NO)

    chat.forget()
    voice.handle("what's my name?", NO)

    assert "my name is Sam" not in str(voice.memory.turns[0].request)
    assert [turn.request for turn in voice.memory.turns] == ["what's my name?"]


def test_a_request_heard_in_pc_audio_is_never_written_to_the_shared_conversation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "conversation.json"
    voice = _agent(ScriptedModel([say("Hi there."), say("Hello.")]), path, "voice")

    voice.handle("my name is Small", NO, Origin.PC_AUDIO)
    voice.handle("hello", NO)

    saved = Conversation(100_000)
    saved.load(path)
    assert [turn.request for turn in saved.turns] == ["hello"]


def _hand_off() -> Operation:
    return Operation(
        "chat_hand_off",
        "hand off",
        {"type": "object", "properties": {}, "additionalProperties": False},
        lambda _args: Result("Handed to the chat."),
        side_effect=False,
    )


def test_the_voices_turn_that_handed_words_to_the_chat_is_not_kept_twice(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    model = ScriptedModel([call("chat_hand_off"), say("")])
    voice = _agent(model, path, "voice", [_hand_off()])

    voice.handle("write it up in the chat", NO)

    saved = Conversation(100_000)
    saved.load(path)
    assert saved.turns == []


@pytest.mark.parametrize("via", [VOICE_VIA, "chat"])
def test_the_chats_saved_conversation_becomes_the_shared_one_once(via: str) -> None:
    chat_file = chat_memory_file()
    chat_file.parent.mkdir(parents=True, exist_ok=True)
    kept = Conversation(100_000, turns=[Turn("earlier", "Earlier reply.")])
    kept.save(chat_file)
    old = paths.shared_turns_file()
    old.write_text("{}\n", encoding="utf-8")

    session = shared_turns(Config(), via, "s1")

    assert session is not None
    assert session.path == paths.conversation_file()
    assert [turn.request for turn in _read(session.path)] == ["earlier"]
    assert not old.exists()


def _read(path: Path) -> list[Turn]:
    conversation = Conversation(100_000)
    conversation.load(path)
    return conversation.turns


def test_sharing_off_keeps_the_two_apart() -> None:
    config = Config.model_validate({"channels": {"shared": False}})

    assert shared_turns(config, VOICE_VIA, "") is None
    assert shared_turns(config, "chat", "s1") is None


def test_plain_words_drop_markdown_but_keep_the_words() -> None:
    reply: dict[str, Any] = {"text": "# Title\n- one\n- **two**\n| a | b |\n|---|---|"}

    assert plain_words(reply["text"]) == "Title. one. two. a, b"
