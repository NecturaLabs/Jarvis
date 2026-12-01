"""One session for the voice and the chat (ADR 0035): speaking is like dictating into the chat."""

import fcntl
import json
import os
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
from jarvis.session import Session, SessionBusyError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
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


def test_a_turn_whose_write_failed_is_kept_and_written_with_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review: a failed save left a new revision in memory, so the next read took the file's
    # older conversation over the turn that was never written.
    path = tmp_path / "conversation.json"
    model = ScriptedModel([say("One."), say("Two."), say("Three.")])
    voice = _agent(model, path, "voice")
    voice.handle("one", NO)
    save = Conversation.save
    failed: list[bool] = []

    def full_disk(self: Conversation, target: Path, *, at: float | None = None) -> None:
        if not failed:
            failed.append(True)
            raise OSError(28, "No space left on device")
        save(self, target, at=at)

    monkeypatch.setattr(Conversation, "save", full_disk)
    voice.handle("two", NO)
    voice.handle("three", NO)

    assert [turn.request for turn in voice.memory.turns] == ["one", "two", "three"]
    assert [turn.request for turn in _read(path)] == ["one", "two", "three"]


def test_a_turn_not_written_while_the_file_was_busy_survives_the_other_sides_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "conversation.json"
    voice = _agent(ScriptedModel([say("One."), say("Two."), say("Four.")]), path, "voice")
    chat = _agent(ScriptedModel([say("Three.")]), path, "chat")
    voice.handle("first", NO)
    push = Session.push
    held: list[bool] = []

    def busy(self: Session, mine: Conversation, new: Sequence[Turn]) -> Conversation:
        if self.channel == "voice" and not held:
            held.append(True)
            raise SessionBusyError(11, "busy")
        return push(self, mine, new)

    monkeypatch.setattr(Session, "push", busy)
    voice.handle("second", NO)
    chat.handle("chat question", NO)
    voice.handle("fourth", NO)

    assert [turn.request for turn in _read(path)] == ["first", "chat question", "second", "fourth"]


def test_a_scheduled_request_is_kept_as_scheduled_not_as_said_by_the_owner(tmp_path: Path) -> None:
    # Review: a job's words are the model's, written when it was added, not the owner's speech.
    path = tmp_path / "conversation.json"
    voice = _agent(ScriptedModel([say("Time to stretch.")]), path, "voice")
    chat_model = ScriptedModel([say("A reminder ran.")])
    chat = _agent(chat_model, path, "chat")

    voice.handle("remind the owner to stretch", NO, scheduled=True)
    chat.handle("what just happened?", NO)

    seen = _said(chat_model)
    assert "(said aloud) remind the owner to stretch" not in seen
    assert "(a scheduled request ran) remind the owner to stretch" in seen


def test_a_file_that_cannot_be_read_does_not_empty_the_conversation(tmp_path: Path) -> None:
    # Review: the file set aside as unreadable left an empty conversation that was taken.
    path = tmp_path / "conversation.json"
    model = ScriptedModel([say("Hi, Sam."), say("Sam.")])
    voice = _agent(model, path, "voice")
    voice.handle("my name is Sam", NO)
    path.chmod(0o644)  # not private: read as damaged and set aside
    chat_model = ScriptedModel([say("Sam.")])

    voice.handle("what's my name?", NO)  # the side holding the session writes it back
    _agent(chat_model, path, "chat").handle("and my name?", NO)

    assert "my name is Sam" in _said(model)
    assert "my name is Sam" in _said(chat_model)


def _search() -> Operation:
    return Operation(
        "web_search",
        "search",
        {"type": "object", "properties": {}, "additionalProperties": False},
        lambda _args: Result("A page's words.", Origin.WEB),
        side_effect=False,
    )


def _act() -> Operation:
    return Operation(
        "act",
        "act",
        {"type": "object", "properties": {}, "additionalProperties": False},
        lambda _args: Result("Done."),
    )


def test_a_page_read_by_voice_makes_an_action_in_the_chat_ask_first(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    voice = _agent(
        ScriptedModel([call("web_search"), say("Found it.")]), path, "voice", [_search()]
    )
    chat = _agent(ScriptedModel([call("act"), say("Not done.")]), path, "chat", [_act()])
    asked: list[str] = []

    voice.handle("look it up", NO)
    chat.handle("do what it says", Hooks(confirm=lambda q: asked.append(q) or False))

    assert asked


def test_a_request_is_answered_while_the_other_side_holds_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis.session.LOCK_WAIT_S", 0.05)
    path = tmp_path / "conversation.json"
    voice = _agent(ScriptedModel([say("Hi."), say("Again.")]), path, "voice")
    fd = os.open(tmp_path / "conversation.json.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert voice.handle("hello", NO) == "Hi."
    finally:
        os.close(fd)

    voice.handle("again", NO)

    assert [turn.request for turn in _read(path)] == ["hello", "again"]


def test_the_chats_conversation_is_carried_over_privately_and_not_left_behind() -> None:
    chat_file = chat_memory_file()
    chat_file.parent.mkdir(parents=True, exist_ok=True)
    Conversation(100_000, turns=[Turn("earlier", "Earlier reply.")]).save(chat_file)

    session = shared_turns(Config(), "chat", "s1")

    assert session is not None
    assert stat.S_IMODE(session.path.stat().st_mode) == 0o600
    assert not chat_file.exists()


def test_an_agent_on_the_carried_over_conversation_remembers_it() -> None:
    # Review: the chat's file had no revision, like a fresh agent, so it was never read and the
    # first write replaced it.
    chat_file = chat_memory_file()
    chat_file.parent.mkdir(parents=True, exist_ok=True)
    Conversation(100_000, turns=[Turn("my name is Sam", "Hi, Sam.")]).save(chat_file)
    session = shared_turns(Config(), VOICE_VIA, "")
    assert session is not None
    model = ScriptedModel([say("Sam.")])
    agent = Agent(model, Registry([]), "system", AuditLog(None), {}, shared=session)

    agent.handle("what's my name?", NO)

    assert "my name is Sam" in _said(model)
    assert [turn.request for turn in _read(session.path)] == ["my name is Sam", "what's my name?"]


def test_a_damaged_file_is_set_aside_by_a_side_that_holds_none_of_it(tmp_path: Path) -> None:
    # Review: neither side had read the session (both just started), so neither wrote again.
    path = tmp_path / "conversation.json"
    path.write_text("{not json", encoding="utf-8")
    path.chmod(0o600)

    _agent(ScriptedModel([say("Hi.")]), path, "voice").handle("hello", NO)

    assert [turn.request for turn in _read(path)] == ["hello"]
    assert list(tmp_path.glob("conversation.json.unreadable-*"))


def test_the_old_turns_file_goes_even_when_the_chats_file_cannot_be_carried_over() -> None:
    chat_file = chat_memory_file()
    chat_file.parent.mkdir(parents=True, exist_ok=True)
    chat_file.write_text("{}", encoding="utf-8")
    chat_file.chmod(0o644)  # not private: not carried over
    old = paths.shared_turns_file()
    old.write_text("{}\n", encoding="utf-8")

    shared_turns(Config(), "chat", "s1")

    assert not old.exists()


def _page() -> Operation:
    return Operation(
        "web_read",
        "read a page",
        {"type": "object", "properties": {}, "additionalProperties": False},
        lambda _args: Result("A page's words.", Origin.WEB),
        side_effect=False,
    )


def _timed(
    path: Path, model: ScriptedModel, clock: list[float], channel: str = "voice"
) -> tuple[Agent, AuditLog]:
    session = Session(
        path, "voice" if channel == "voice" else "chat", outside_idle_s=900, wall=lambda: clock[0]
    )
    audit = AuditLog(None)
    agent = Agent(
        model,
        Registry([_page(), _act()]),
        "system",
        audit,
        {},
        shared=session,
        clock=lambda: clock[0],
    )
    return agent, audit


def test_after_a_long_pause_the_session_forgets_what_came_from_outside_but_keeps_the_owner(
    tmp_path: Path,
) -> None:
    # Audit A-08: with no idle reset, one page read made every later action ask for a yes.
    path = tmp_path / "conversation.json"
    clock = [1000.0]
    model = ScriptedModel(
        [say("Hi, Sam."), call("web_read"), say("Read it."), call("act"), say("Done.")]
    )
    voice, audit = _timed(path, model, clock)
    asked: list[str] = []
    voice.handle("my name is Sam", NO)
    voice.handle("read that page", NO)

    clock[0] += 901
    voice.handle("do it", Hooks(confirm=lambda q: asked.append(q) or False))

    assert asked == []
    assert [turn.request for turn in _read(path)] == ["my name is Sam", "do it"]
    assert [e["turns"] for e in audit.events if e["event"] == "outside_expired"] == [1]


def test_within_the_pause_the_outside_mark_still_asks_for_a_yes(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    clock = [1000.0]
    model = ScriptedModel([call("web_read"), say("Read it."), call("act"), say("Not done.")])
    voice, _ = _timed(path, model, clock)
    asked: list[str] = []
    voice.handle("read that page", NO)

    clock[0] += 899
    voice.handle("do it", Hooks(confirm=lambda q: asked.append(q) or False))

    assert asked


def test_the_pause_counts_from_the_last_use_by_either_side(tmp_path: Path) -> None:
    # Review: each process judged its own copy, and a read made old turns look fresh.
    path = tmp_path / "conversation.json"
    clock = [1000.0]
    voice, _ = _timed(path, ScriptedModel([call("web_read"), say("Read it.")]), clock)
    chat, _ = _timed(path, ScriptedModel([say("Hi."), say("Hello.")]), clock, "chat")
    voice.handle("read that page", NO)
    clock[0] += 100
    chat.handle("hello", NO)  # the session was used: the page's turn is still recent

    clock[0] += 850  # 950 s after the page, 850 s after the session's last use
    soon, _ = _timed(path, ScriptedModel([call("act"), say("Not done.")]), clock)  # a restart
    asked: list[str] = []
    soon.handle("do it", Hooks(confirm=lambda q: asked.append(q) or False))
    assert asked  # the page's mark still holds

    clock[0] += 1800
    later, _ = _timed(path, ScriptedModel([call("act"), say("Done.")]), clock)
    asked.clear()
    later.handle("do it now", Hooks(confirm=lambda q: asked.append(q) or False))

    assert asked == []
    assert [turn.request for turn in _read(path)] == ["do it now"]


def test_a_conversation_last_written_before_the_cutoff_is_deleted_under_the_lock(
    tmp_path: Path,
) -> None:
    path = tmp_path / "conversation.json"
    session = Session(path, "voice")
    conversation = Conversation(budget=1000)
    conversation.add(Turn("hello", "hi", "", "", 1.0))
    session.replace(conversation)
    written = path.stat().st_mtime

    assert not session.expire(written)  # written exactly at the cutoff: kept
    assert path.exists()
    assert session.expire(written + 1)
    assert not path.exists()
    assert not session.expire(written + 1)  # nothing there: nothing deleted


def test_expiring_the_conversation_makes_no_folder_for_one_that_is_not_there(
    tmp_path: Path,
) -> None:
    assert not Session(tmp_path / "state" / "conversation.json", "chat").expire(1e12)

    assert not (tmp_path / "state").exists()
