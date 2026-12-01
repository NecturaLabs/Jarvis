"""The chat's archive: each conversation kept, listed, resumed with its provenance, capped."""

import json
import os
import stat
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from jarvis.acpstore import ForgetError
from jarvis.chat.archive import ChatArchive
from jarvis.memory import Conversation, Turn

if TYPE_CHECKING:
    from pathlib import Path


def _talk(archive: ChatArchive, request: str, *, outside: str = "") -> Conversation:
    memory = Conversation(budget=1000)
    archive.record({"event": "request", "text": request, "ts": "2026-11-25T21:44:03+00:00"})
    archive.record({"event": "tool_call", "op": "web_search", "args": {"query": request}})
    archive.record({"event": "reply", "text": "An answer.", "seconds": 1.2})
    memory.add(Turn(request, "An answer.", "web_search -> ok", outside, 1.0))
    return memory


def test_a_conversation_is_kept_whole_and_private(tmp_path: Path) -> None:
    folder = tmp_path / "chat-archive"
    archive = ChatArchive(folder, keep=10)
    archive.save(_talk(archive, "who wrote this song"))

    (kept,) = archive.listed()
    assert (kept.name, kept.requests, kept.named) == ("who wrote this song", 1, False)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    for path in folder.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    lines = (folder / f"{kept.id}.log.jsonl").read_text().splitlines()
    assert [json.loads(line)["event"] for line in lines] == ["request", "tool_call", "reply"]


def test_nothing_is_kept_for_an_empty_conversation(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "a", keep=10)
    archive.save(Conversation(budget=1000))
    assert archive.listed() == []


def test_a_resumed_conversation_keeps_its_provenance_and_name(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "a", keep=10)
    archive.save(_talk(archive, "read that page", outside="web"))
    archive.rename("Research")
    archive.save(_talk(archive, "and the next one", outside="web"))
    first = archive.current
    archive.start()
    archive.save(_talk(archive, "something else"))

    loaded = Conversation(budget=1000)
    assert archive.resume(first, loaded.load)

    assert loaded.holds_outside_text  # outside text from then is still data
    assert archive.current == first
    assert archive.name == "Research"
    archive.save(loaded)
    names = [a.name for a in archive.listed()]
    assert names.count("Research") == 1  # still one conversation, not a copy


def test_only_the_newest_conversations_are_kept(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "a", keep=2)
    for number in range(4):
        archive.save(_talk(archive, f"request {number}"))
        archive.start()

    assert [a.name for a in archive.listed()] == ["request 3", "request 2"]
    assert len(list((tmp_path / "a").iterdir())) == 6  # three files each


def test_forget_deletes_every_kept_conversation(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "a", keep=10)
    for number in range(3):
        archive.save(_talk(archive, f"request {number}"))
        archive.start()

    assert archive.forget() == 3
    assert archive.listed() == []
    assert not list((tmp_path / "a").iterdir())


def test_a_conversation_that_cannot_be_read_is_not_resumed(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "a", keep=10)
    archive.save(_talk(archive, "hello"))
    kept = archive.listed()[0].id
    archive.start()
    (tmp_path / "a" / f"{kept}.memory.json").unlink()

    assert not archive.resume(kept, Conversation(budget=1000).load)
    assert archive.current != kept


def test_a_conversation_opened_and_closed_with_nothing_new_is_not_copied(tmp_path: Path) -> None:
    folder = tmp_path / "a"
    archive = ChatArchive(folder, keep=10)
    memory = _talk(archive, "who wrote this song")
    archive.save(memory)

    for _ in range(3):  # the chat opens with the conversation it remembers, and closes again
        reopened = ChatArchive(folder, keep=10)
        reopened.save(memory)
        reopened.save(memory)

    assert [a.name for a in ChatArchive(folder, keep=10).listed()] == ["who wrote this song"]


def test_a_resumed_conversation_is_written_again_only_when_it_changes(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "a", keep=10)
    archive.save(_talk(archive, "hello"))
    first = archive.current
    archive.start()
    loaded = Conversation(budget=1000)
    assert archive.resume(first, loaded.load)
    (before,) = archive.listed()

    archive.save(loaded)

    assert archive.listed() == [before]
    archive.rename("Greetings")
    archive.save(loaded)
    assert [a.name for a in archive.listed()] == ["Greetings"]


def test_the_list_and_the_cap_read_no_log(tmp_path: Path) -> None:
    folder = tmp_path / "a"
    archive = ChatArchive(folder, keep=10)
    memory = _talk(archive, "read the whole site")
    for _ in range(200):
        archive.record({"event": "tool_result", "text": "x" * 2000})
    archive.save(memory)
    kept = archive.current

    meta = folder / f"{kept}.json"
    assert meta.stat().st_size < 1000  # the log is not in the file the list reads
    (folder / f"{kept}.log.jsonl").write_text("[" * 100_000)  # a log that cannot be read
    (listed,) = archive.listed()
    assert (listed.name, listed.requests) == ("read the whole site", 1)


def test_the_log_is_added_to_not_rewritten(tmp_path: Path) -> None:
    folder = tmp_path / "a"
    archive = ChatArchive(folder, keep=10)
    memory = _talk(archive, "first")
    archive.save(memory)
    archive.record({"event": "request", "text": "second"})
    archive.save(memory)

    lines = (folder / f"{archive.current}.log.jsonl").read_text().splitlines()
    assert [json.loads(line)["event"] for line in lines] == [
        "request",
        "tool_call",
        "reply",
        "request",
    ]
    assert stat.S_IMODE((folder / f"{archive.current}.log.jsonl").stat().st_mode) == 0o600
    assert archive.listed()[0].requests == 2


def test_a_conversation_kept_in_the_first_format_is_listed_resumed_and_carried_on(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "a"
    folder.mkdir(mode=0o700)
    old = "20261125-214403-abcdef"
    entries = [{"event": "request", "text": "hello"}, {"event": "reply", "text": "Hi."}]
    meta = {
        "version": 1,
        "id": old,
        "name": "hello",
        "named": False,
        "created": "2026-11-25T21:44:03+00:00",
        "updated": "2026-11-25T21:44:09+00:00",
        "log": entries,
    }
    for path, text in (
        (folder / f"{old}.json", json.dumps(meta)),
        (folder / f"{old}.memory.json", ""),
    ):
        path.write_text(text)
        path.chmod(0o600)
    memory = Conversation(budget=1000)
    memory.add(Turn("hello", "Hi.", "", "", 1.0))
    memory.save(folder / f"{old}.memory.json")
    archive = ChatArchive(folder, keep=10)

    (listed,) = archive.listed()
    assert (listed.id, listed.name, listed.requests) == (old, "hello", 1)
    assert archive.resume(old, Conversation(budget=1000).load)
    archive.record({"event": "request", "text": "again"})
    archive.save(memory)

    lines = (folder / f"{old}.log.jsonl").read_text().splitlines()
    assert [json.loads(line)["text"] for line in lines] == ["hello", "Hi.", "again"]
    assert archive.listed()[0].requests == 2


def test_a_file_nested_too_deep_to_read_is_skipped(tmp_path: Path) -> None:
    folder = tmp_path / "a"
    archive = ChatArchive(folder, keep=10)
    archive.save(_talk(archive, "hello"))
    kept = archive.current
    archive.start()
    deep = folder / "20261125-000000-000000.json"
    deep.write_text("[" * 100_000)
    deep.chmod(0o600)
    (folder / f"{kept}.memory.json").write_text("[" * 100_000)

    assert [a.id for a in archive.listed()] == [kept]
    assert not archive.resume(kept, Conversation(budget=1000).load)


def _first_format(folder: Path, conversation: str) -> None:
    folder.mkdir(mode=0o700, exist_ok=True)
    meta = {
        "version": 1,
        "id": conversation,
        "name": "hello",
        "named": False,
        "created": "2026-11-25T21:44:03+00:00",
        "updated": "2026-11-25T21:44:09+00:00",
        "log": [{"event": "request", "text": "hello"}, {"event": "reply", "text": "Hi."}],
    }
    (folder / f"{conversation}.json").write_text(json.dumps(meta))
    (folder / f"{conversation}.json").chmod(0o600)
    memory = Conversation(budget=1000)
    memory.add(Turn("hello", "Hi.", "", "", 1.0))
    memory.save(folder / f"{conversation}.memory.json")


def test_a_move_to_the_new_format_that_was_cut_short_is_made_again(tmp_path: Path) -> None:
    folder, old = tmp_path / "a", "20261125-214403-abcdef"
    _first_format(folder, old)
    (folder / f"{old}.log.jsonl").write_text("")  # created, then the write never happened

    ChatArchive(folder, keep=10).listed()

    log = (folder / f"{old}.log.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["event"] for line in log] == ["request", "reply"]
    assert (folder / f"{old}.log.jsonl").stat().st_mode & 0o777 == 0o600


def test_an_entry_after_half_a_line_starts_on_its_own_line(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "a", keep=10)
    memory = Conversation(budget=1000)
    memory.add(Turn("one", "Yes.", "", "", 1.0))
    archive.record({"event": "request", "text": "one"})
    archive.save(memory)
    log = tmp_path / "a" / f"{archive.current}.log.jsonl"
    with log.open("a", encoding="utf-8") as handle:
        handle.write('{"event": "rep')  # a write cut short

    archive.record({"event": "request", "text": "two"})
    archive.save(memory)

    assert json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["text"] == "two"


def test_files_no_conversation_owns_are_deleted_once_they_are_old(tmp_path: Path) -> None:
    folder = tmp_path / "a"
    folder.mkdir(mode=0o700)
    stale, fresh = folder / "20260101-000000-aaaaaa.memory.json", folder / "x.log.jsonl"
    stale.write_text("{}")
    fresh.write_text("")  # another window may be writing this one now
    os.utime(stale, (0, 0))
    archive = ChatArchive(folder, keep=10)
    memory = Conversation(budget=1000)
    memory.add(Turn("one", "Yes.", "", "", 1.0))
    archive.record({"event": "request", "text": "one"})

    archive.save(memory)

    assert not stale.exists()
    assert fresh.exists()
    assert len(archive.listed()) == 1


def test_forget_deletes_the_copies_of_conversations_that_could_not_be_read(tmp_path: Path) -> None:
    archive = ChatArchive(tmp_path / "a", keep=10)
    archive.save(_talk(archive, "request"))
    archive.start()
    for name in (
        "abc.memory.json.unreadable-20261130T101010",
        "abc.json.unreadable-20261130T1",
        "abc.memory.json.bad-20261201T101010Z",
    ):
        (tmp_path / "a" / name).write_text("{", encoding="utf-8")

    archive.forget()

    assert list((tmp_path / "a").iterdir()) == []


def test_a_forget_that_fails_part_way_says_how_many_conversations_it_deleted(
    tmp_path: Path,
) -> None:
    archive = ChatArchive(tmp_path / "a", keep=10)
    for number in range(2):
        archive.save(_talk(archive, f"request {number}"))
        archive.start()
    (tmp_path / "a" / "zzz.json").mkdir()  # a folder: it cannot be unlinked

    with pytest.raises(ForgetError) as caught:
        archive.forget()

    assert caught.value.gone == 2


class _Clock:
    """A clock the test moves."""

    def __init__(self) -> None:
        super().__init__()
        self.now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def days(self, count: float) -> None:
        self.now += timedelta(days=count)


def _kept_names(archive: ChatArchive) -> list[str]:
    return sorted(a.name for a in archive.listed())


def test_a_conversation_last_written_more_than_the_days_kept_ago_is_deleted(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    archive = ChatArchive(tmp_path / "a", keep=50, keep_days=30, clock=clock)
    for name in ("day 0", "day 10", "day 20"):
        archive.save(_talk(archive, name))
        archive.start()
        clock.days(10)  # day 30 now
    clock.days(5)  # day 35: day 0 is 35 days old, day 10 is 25

    assert archive.expire() == 1

    assert _kept_names(archive) == ["day 10", "day 20"]
    assert len(list((tmp_path / "a").iterdir())) == 6  # three files for each of the two left


def test_a_conversation_goes_once_it_is_a_second_older_than_the_days_kept(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    archive = ChatArchive(tmp_path / "a", keep=50, keep_days=7, clock=clock)
    archive.save(_talk(archive, "old"))
    archive.start()

    clock.days(7)
    assert archive.expire() == 0
    clock.now += timedelta(seconds=1)

    assert archive.expire() == 1
    assert archive.listed() == []


def test_the_conversation_being_written_is_never_expired(tmp_path: Path) -> None:
    clock = _Clock()
    archive = ChatArchive(tmp_path / "a", keep=50, keep_days=30, clock=clock)
    archive.save(_talk(archive, "still open"))
    clock.days(40)  # the window stayed open for 40 days with nothing said

    assert archive.expire() == 0
    assert _kept_names(archive) == ["still open"]
    archive.start()
    assert archive.expire() == 1


def test_no_days_kept_expires_nothing(tmp_path: Path) -> None:
    clock = _Clock()
    archive = ChatArchive(tmp_path / "a", keep=50, clock=clock)
    archive.save(_talk(archive, "ancient"))
    archive.start()
    clock.days(3650)

    assert archive.expire() == 0
    assert _kept_names(archive) == ["ancient"]


def test_another_process_expires_what_it_did_not_write(tmp_path: Path) -> None:
    # The voice service and `jarvis ask` apply the days kept when they start, to a folder only
    # the chat wrote.
    clock = _Clock()
    chat = ChatArchive(tmp_path / "a", keep=50, keep_days=30, clock=clock)
    chat.save(_talk(chat, "from the chat"))
    clock.days(31)

    assert ChatArchive(tmp_path / "a", keep=50, keep_days=30, clock=clock).expire() == 1
    assert chat.listed() == []
    assert list((tmp_path / "a").iterdir()) == []


def test_saving_a_conversation_expires_the_old_ones_too(tmp_path: Path) -> None:
    clock = _Clock()
    archive = ChatArchive(tmp_path / "a", keep=50, keep_days=30, clock=clock)
    archive.save(_talk(archive, "old"))
    archive.start()
    clock.days(31)

    archive.save(_talk(archive, "new"))

    assert _kept_names(archive) == ["new"]


def test_a_copy_set_aside_as_unreadable_expires_by_its_files_age(tmp_path: Path) -> None:
    clock = _Clock()
    folder = tmp_path / "a"
    archive = ChatArchive(folder, keep=50, keep_days=30, clock=clock)
    archive.save(_talk(archive, "kept"))
    old, recent = folder / "x.json.unreadable-1", folder / "y.json.unreadable-2"
    old_bad, recent_bad = folder / "x.json.bad-1", folder / "y.json.bad-2"
    for path, age in ((old, 31), (recent, 29), (old_bad, 31), (recent_bad, 29)):
        path.write_text("{", encoding="utf-8")
        stamp = (clock.now - timedelta(days=age)).timestamp()
        os.utime(path, (stamp, stamp))

    archive.expire()

    assert not old.exists()
    assert recent.exists()
    assert not old_bad.exists()
    assert recent_bad.exists()


def test_a_conversation_a_newer_jarvis_kept_is_skipped_and_left_as_it_is(tmp_path: Path) -> None:
    folder = tmp_path / "a"
    folder.mkdir(mode=0o700)
    newer = folder / "20261125-214403-abcdef.json"
    newer.write_text('{"version": 3, "id": "20261125-214403-abcdef"}')
    newer.chmod(0o600)

    assert ChatArchive(folder, keep=10).listed() == []
    assert newer.exists()


def test_a_damaged_conversation_is_set_aside_and_not_listed(tmp_path: Path) -> None:
    folder = tmp_path / "a"
    folder.mkdir(mode=0o700)
    damaged = folder / "20261125-214403-abcdef.json"
    damaged.write_text("{cut")
    damaged.chmod(0o600)

    assert ChatArchive(folder, keep=10).listed() == []
    assert [p.read_text() for p in folder.glob("*.json.bad-*")] == ["{cut"]


def _left(folder: Path, conversation: str, meta: str | None, *, age_days: float = 1) -> list[Path]:
    """The three files of a conversation, `meta` its meta file's text, last written long ago."""
    folder.mkdir(mode=0o700, exist_ok=True)
    texts = {
        ".json": meta,
        ".memory.json": '{"version": 1}',
        ".log.jsonl": '{"event": "request", "text": "precious"}\n',
    }
    made: list[Path] = []
    then = (datetime.now(UTC) - timedelta(days=age_days)).timestamp()
    for suffix, text in texts.items():
        if text is not None:
            path = folder / f"{conversation}{suffix}"
            path.write_text(text, encoding="utf-8")
            path.chmod(0o600)
            os.utime(path, (then, then))
            made.append(path)
    return made


_NOT_LISTED = {
    "newer": '{"version": 3, "id": "20261125-214403-abcdef"}',
    "damaged": "{cut",
    "no times": '{"version": 2, "name": "x"}',
    "not private": '{"version": 2}',
}


def _skipped(folder: Path, how: str, *, age_days: float = 1) -> list[Path]:
    made = _left(folder, "20261125-214403-abcdef", _NOT_LISTED[how], age_days=age_days)
    if how == "not private":
        made[0].chmod(0o644)
    return made


@pytest.mark.parametrize("how", list(_NOT_LISTED))
def test_a_save_keeps_the_memory_and_log_of_a_conversation_it_cannot_list(
    tmp_path: Path, how: str
) -> None:
    folder = tmp_path / "a"
    _, memory, log = _skipped(folder, how)
    archive = ChatArchive(folder, keep=1)

    archive.save(_talk(archive, "one"))
    archive.save(_talk(archive, "two"))  # a damaged one is set aside by now

    assert memory.exists()
    assert log.exists()
    assert [p.name for p in folder.glob("20261125-214403-abcdef.json*")]


def test_the_cap_deletes_the_set_aside_copies_of_a_conversation_it_retires(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "a"
    archive = ChatArchive(folder, keep=1)
    archive.save(_talk(archive, "old"))
    old = archive.current
    copy = folder / f"{old}.memory.json.bad-20261125T000000Z"
    copy.write_text("{", encoding="utf-8")
    archive.start()

    archive.save(_talk(archive, "new"))

    assert not list(folder.glob(f"{old}*"))


@pytest.mark.parametrize("how", list(_NOT_LISTED))
def test_a_conversation_it_cannot_list_goes_once_its_files_are_past_the_days_kept(
    tmp_path: Path, how: str
) -> None:
    folder = tmp_path / "a"
    _skipped(folder, how, age_days=31)

    ChatArchive(folder, keep=10, keep_days=30).expire()

    assert list(folder.iterdir()) == []


def test_a_conversation_it_cannot_list_stays_while_any_of_its_files_is_recent(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "a"
    meta, memory, log = _skipped(folder, "newer", age_days=31)
    os.utime(log)

    ChatArchive(folder, keep=10, keep_days=30).expire()

    assert meta.exists()
    assert memory.exists()
    assert log.exists()


@pytest.mark.parametrize("held", [{}, {"log": []}], ids=["no log", "an empty log"])
def test_an_entry_without_a_version_never_overwrites_the_log(
    tmp_path: Path, held: dict[str, object]
) -> None:
    folder, conversation = tmp_path / "a", "20261126-000000-abcdef"
    meta = {
        "id": conversation,
        "name": "hello",
        "created": "2026-11-26T00:00:00+00:00",
        "updated": "2026-11-26T00:00:00+00:00",
        "requests": 1,
        **held,
    }
    *_, log = _left(folder, conversation, json.dumps(meta))
    before = log.read_text(encoding="utf-8")

    (listed,) = ChatArchive(folder, keep=10).listed()

    assert log.read_text(encoding="utf-8") == before
    assert listed.requests == (0 if held else 1)
