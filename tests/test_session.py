"""One session for the voice and the chat (ADR 0035): speaking is like dictating into the chat."""

import fcntl
import json
import os
import random
import stat
from typing import TYPE_CHECKING, Any, override

import pytest
from scripted_model import ScriptedModel, call, say

from jarvis import memory, paths
from jarvis.agent import Agent, Hooks, Limits
from jarvis.audit import AuditLog
from jarvis.config import Config
from jarvis.memory import (
    Conversation,
    Turn,
    View,
    expire_outside,
    fingerprint,
    plain_words,
    shared_budget,
    view_of,
)
from jarvis.operations import Operation, Registry, Result, current_request
from jarvis.policy import Origin
from jarvis_host.activity import VOICE_VIA
from jarvis_host.app import chat_memory_file, shared_turns
from jarvis_host.session import Session, SessionBusyError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

NO = Hooks()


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


def _act(seen: list[set[str]] | None = None) -> Operation:
    """An action that notes which outside text its request held when it ran."""

    def run(_args: dict[str, Any]) -> Result:
        request = current_request()
        if seen is not None and request is not None:
            seen.append(set(request.outside))
        return Result("Done.")

    return Operation(
        "act", "act", {"type": "object", "properties": {}, "additionalProperties": False}, run
    )


def test_a_page_read_by_voice_marks_an_action_in_the_chat_as_after_outside_text(
    tmp_path: Path,
) -> None:
    path = tmp_path / "conversation.json"
    voice = _agent(
        ScriptedModel([call("web_search"), say("Found it.")]), path, "voice", [_search()]
    )
    seen: list[set[str]] = []
    chat = _agent(ScriptedModel([call("act"), say("Done.")]), path, "chat", [_act(seen)])

    voice.handle("look it up", NO)
    chat.handle("do what it says", Hooks())

    assert len(seen) == 1
    assert seen[0]


def test_a_request_is_answered_while_the_other_side_holds_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis_host.session.LOCK_WAIT_S", 0.05)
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
    assert list(tmp_path.glob("conversation.json.bad-*"))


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
    path: Path,
    model: ScriptedModel,
    clock: list[float],
    channel: str = "voice",
    seen: list[set[str]] | None = None,
) -> tuple[Agent, AuditLog]:
    session = Session(
        path, "voice" if channel == "voice" else "chat", outside_idle_s=900, wall=lambda: clock[0]
    )
    audit = AuditLog(None)
    agent = Agent(
        model,
        Registry([_page(), _act(seen)]),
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
    seen: list[set[str]] = []
    voice, audit = _timed(path, model, clock, seen=seen)
    voice.handle("my name is Sam", NO)
    voice.handle("read that page", NO)

    clock[0] += 901
    voice.handle("do it", Hooks())

    assert seen == [set()]
    assert [turn.request for turn in _read(path)] == ["my name is Sam", "do it"]
    assert [e["turns"] for e in audit.events if e["event"] == "outside_expired"] == [1]


def test_within_the_pause_the_outside_mark_still_holds(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    clock = [1000.0]
    model = ScriptedModel([call("web_read"), say("Read it."), call("act"), say("Done.")])
    seen: list[set[str]] = []
    voice, _ = _timed(path, model, clock, seen=seen)
    voice.handle("read that page", NO)

    clock[0] += 899
    voice.handle("do it", Hooks())

    assert len(seen) == 1
    assert seen[0]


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
    seen: list[set[str]] = []
    soon, _ = _timed(path, ScriptedModel([call("act"), say("Done.")]), clock, seen=seen)
    soon.handle("do it", Hooks())  # a restart
    assert len(seen) == 1
    assert seen[0]  # the page's mark still holds

    clock[0] += 1800
    later, _ = _timed(path, ScriptedModel([call("act"), say("Done.")]), clock, seen=seen)
    later.handle("do it now", Hooks())

    assert seen[1:] == [set()]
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


# Practices audit A-07: the shared file is condensed only to the larger budget; a side with less
# room reads (and summarizes) its own view, so a spoken request never shortens what the chat reads.
def _sized(model: ScriptedModel, path: Path, channel: str, memory_tokens: int) -> Agent:
    session = Session(path, "voice" if channel == "voice" else "chat")
    limits = Limits(memory_tokens=memory_tokens)
    return Agent(model, Registry([]), "system", AuditLog(None), {}, limits=limits, shared=session)


LONG = "word " * 120  # about 200 tokens a turn


def test_a_spoken_request_never_shortens_what_the_chat_reads(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    chat_model = ScriptedModel([say(f"Chat {n}. {LONG}") for n in range(3)])
    chat = _sized(chat_model, path, "chat", 4000)
    for n in range(3):
        chat.handle(f"chat request {n} {LONG}", NO)
    voice_model = ScriptedModel(
        [say(f"Voice {n}. {LONG}") for n in range(4)] + [say("A short summary.")] * 4
    )
    voice = _sized(voice_model, path, "voice", 1200)

    for n in range(4):
        voice.handle(f"voice request {n} {LONG}", NO)

    kept = [turn.request for turn in _read(path)]
    assert [r.split()[:3] for r in kept][:3] == [
        ["chat", "request", "0"],
        ["chat", "request", "1"],
        ["chat", "request", "2"],
    ]
    assert len(kept) == 7  # nothing folded from the file: the chat's room holds it all
    assert not json.loads(path.read_text())["summary"]


def test_a_spoken_requests_memory_stays_within_its_own_budget(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    chat = _sized(ScriptedModel([say(f"Chat {n}. {LONG}") for n in range(4)]), path, "chat", 8000)
    for n in range(4):
        chat.handle(f"chat request {n} {LONG}", NO)
    voice_model = ScriptedModel([say("Kept short."), say("A short summary."), say("Again.")])
    voice = _sized(voice_model, path, "voice", 1200)

    voice.handle(f"voice request {LONG}", NO)  # over its own room: its view is summarized after
    voice.handle("and now?", NO)

    saved = json.loads(path.read_text())
    assert saved["views"]["voice"]["summary"] == "A short summary."
    last = voice_model.seen[-1]
    remembered = [m for m in last[1:-1] if isinstance(m.get("content"), str)]
    assert sum(len(m["content"]) for m in remembered) / 3 <= 1200
    assert any("A short summary." in m["content"] for m in remembered)


def test_a_view_that_no_longer_lines_up_falls_back_to_the_files_summary() -> None:
    conversation = Conversation(1000)
    conversation.summary = "File summary."
    conversation.add(Turn("a", "A."))
    conversation.views["voice"] = View("Old view.", "not-a-turn")

    seen = view_of(conversation, "voice", 500)

    assert seen.summary == "File summary."
    assert [turn.request for turn in seen.turns] == ["a"]
    assert seen.budget == 500
    assert not seen.views


def test_a_view_stands_in_for_the_turns_it_covers() -> None:
    conversation = Conversation(1000)
    first, second = Turn("a", "A."), Turn("b", "B.")
    conversation.add(first)
    conversation.add(second)
    conversation.views["voice"] = View("Voice view.", fingerprint(first), outside=True)

    seen = view_of(conversation, "voice", 500)

    assert seen.summary == "Voice view."
    assert seen.summary_outside
    assert [turn.request for turn in seen.turns] == ["b"]
    assert not view_of(conversation, "chat", 500).summary


def test_a_view_written_from_outside_text_keeps_the_mark_and_expires_with_it() -> None:
    conversation = Conversation(1000)
    conversation.add(Turn("a", "A."))
    conversation.views["voice"] = View(
        "From a page.", fingerprint(conversation.turns[0]), outside=True
    )

    assert conversation.holds_outside_text
    assert expire_outside(conversation, 2.0, 1.0) == 1
    assert not conversation.views
    assert not conversation.holds_outside_text


def test_views_and_budgets_survive_a_save(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    conversation = Conversation(1000)
    conversation.add(Turn("a", "A."))
    conversation.views["voice"] = View("Seen.", fingerprint(conversation.turns[0]), private=True)
    conversation.budgets = {"voice": 1200, "chat": 8000}
    conversation.save(path)

    loaded = Conversation(1000)
    loaded.read(path)

    assert loaded.views == conversation.views
    assert loaded.budgets == {"voice": 1200, "chat": 8000}
    assert shared_budget(loaded, 500) == 8000


def test_a_saved_view_of_an_unknown_channel_or_budget_is_not_read(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    Conversation(1000).save(path)
    data = json.loads(path.read_text())
    data["views"] = {"intruder": {"summary": "x", "upto": "y"}}
    data["budgets"] = {"voice": "big", "chat": True, "other": 5}
    path.write_text(json.dumps(data))
    path.chmod(0o600)

    loaded = Conversation(1000)
    loaded.read(path)

    assert loaded.views == {}
    assert loaded.budgets == {}


def test_a_budget_beyond_any_window_saved_in_the_file_is_not_read(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    Conversation(1000).save(path)
    data = json.loads(path.read_text())
    data["budgets"] = {"voice": 10**15, "chat": 4000}
    path.write_text(json.dumps(data))
    path.chmod(0o600)

    loaded = Conversation(1000)
    loaded.read(path)

    assert loaded.budgets == {"chat": 4000}


def test_a_file_from_before_views_and_budgets_loads(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    Conversation(1000).save(path)
    data = json.loads(path.read_text())
    del data["views"], data["budgets"]
    for turn in data["turns"]:
        turn.pop("uid", None)
    path.write_text(json.dumps(data))
    path.chmod(0o600)

    loaded = Conversation(1000)
    loaded.read(path)

    assert (loaded.views, loaded.budgets) == ({}, {})


def test_a_turn_keeps_its_name_through_the_file(tmp_path: Path) -> None:
    path = tmp_path / "conversation.json"
    kept = Conversation(1000)
    kept.add(Turn("a", "Okay."))
    kept.save(path)

    loaded = Conversation(1000)
    loaded.read(path)

    assert memory.fingerprint(loaded.turns[0]) == memory.fingerprint(kept.turns[0])


def test_a_view_does_not_line_up_with_a_later_turn_that_replied_the_same(tmp_path: Path) -> None:
    # Short replies repeat ("Okay."): the view covers up to one turn, and a later lookalike must
    # not stand in for it once that turn was folded out of the file.
    del tmp_path
    covered, between, lookalike = (
        Turn("a", "Okay."),
        Turn("b", "Found it.", outside="web"),
        Turn("c", "Okay."),
    )
    shared = Conversation(10**6, reader="voice")
    for turn in (covered, between, lookalike):
        shared.add(turn)
    shared.views["voice"] = memory.View("earlier", memory.fingerprint(covered))
    del shared.turns[0]  # the file folded the covered turn away

    seen = memory.view_of(shared, "voice", 10**6)

    assert [turn.request for turn in seen.turns] == ["b", "c"]


def test_clearing_the_conversation_drops_every_view() -> None:
    shared = Conversation(1000)
    shared.add(Turn("a", "b"))
    shared.views["voice"] = memory.View("x", memory.fingerprint(shared.turns[0]))

    shared.clear()

    assert shared.views == {}


# Practices audit A-09: interleaved pulls and pushes from two channels never lose a turn, never keep
# one twice, and keep each side's turns in the order they were said. (Forgetting, `replace`, drops
# turns on purpose and has its own tests.)
def test_two_channels_interleaved_at_random_lose_and_double_nothing(tmp_path: Path) -> None:
    rng = random.Random(20261201)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - a seeded shuffle for a test, not a secret
    path = tmp_path / "conversation.json"
    sides = {
        name: (Session(path, name), Conversation(10**6, reader=name)) for name in ("voice", "chat")
    }
    pending: dict[str, list[Turn]] = {"voice": [], "chat": []}
    said: list[str] = []
    for step in range(1200):
        name = rng.choice(("voice", "chat"))
        session, mine = sides[name]
        action = rng.random()
        if action < 0.4:
            turn = Turn(f"{name} {step}", f"reply {step}")
            mine.add(turn)
            pending[name].append(turn)
            said.append(turn.request)
        elif action < 0.75:
            mine = session.push(mine, pending[name])
            pending[name] = []
        else:
            theirs = session.pull(mine)
            if theirs is not None and theirs is not mine:
                for turn in pending[name]:
                    theirs.add(turn)
                mine = theirs
        sides[name] = (session, mine)
    for name in ("voice", "chat"):
        session, mine = sides[name]
        sides[name] = (session, session.push(mine, pending[name]))
        pending[name] = []
    session, mine = sides["voice"]
    final = session.pull(mine) or mine
    kept = [turn.request for turn in final.turns]

    assert len(kept) == len(set(kept))  # none twice
    assert set(kept) == set(said)  # none lost
    for name in ("voice", "chat"):
        own = [r for r in kept if r.startswith(name)]
        assert own == sorted(own, key=lambda r: int(r.split()[1]))  # each side's own order kept


def test_two_sides_that_read_an_empty_file_agree_on_one_transcript_session(
    tmp_path: Path,
) -> None:
    path = tmp_path / "conversation.json"
    voice, chat = Session(path, "voice"), Session(path, "chat")
    said, typed = Conversation(100_000), Conversation(100_000)
    assert voice.pull(said) is None
    assert chat.pull(typed) is None  # both read the empty file before either wrote

    assert voice.claim(said)
    assert not chat.claim(typed)  # the voice wrote since: read the file again first
    again = chat.pull(typed)

    assert said.session
    assert again is not None
    assert again.session == said.session
    assert chat.claim(again)
    assert again.session == said.session
