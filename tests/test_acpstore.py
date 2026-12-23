"""The files `jarvisctl acp` keeps its sessions in, and the window that deletes them."""

import os
import time
from typing import TYPE_CHECKING

import pytest

from jarvis_host import acpstore

if TYPE_CHECKING:
    from pathlib import Path


def test_forget_kept_deletes_only_the_sessions_files(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    for name in (
        "jarvis-0123456789ab.json",
        "jarvis-0123456789ab.chat.memory.json",
        "jarvis-ba9876543210.json",
        "notes.txt",
    ):
        (store / name).write_text("{}", encoding="utf-8")

    assert acpstore.forget_kept(store) == 2
    assert sorted(p.name for p in store.iterdir()) == [acpstore.FORGOTTEN, "notes.txt"]
    assert acpstore.forget_kept(tmp_path / "none") == 0


def _temp(store: Path, name: str, age_s: float = 0.0) -> Path:
    path = store / name
    path.write_text("{}", encoding="utf-8")
    then = time.time() - age_s
    os.utime(path, (then, then))
    return path


STORE_TEMPS = (
    ".forgotten.k3j_x9a2.tmp",
    ".jarvis-0123456789ab.json.k3j_x9a2.tmp",
    ".jarvis-0123456789ab.chat.memory.json.8dkf0q1z.tmp",
    ".jarvis-0123456789ab.json.0123456789abcdef.tmp",  # from the program in Rust
)
OTHER_TEMPS = (  # not what `write_atomic` makes for a session's file
    ".notes.txt.k3j_x9a2.tmp",
    ".jarvis-0123456789ab.json.tmp",
    ".jarvis-0123456789ab.json.0123456789ab.tmp",
    ".jarvis-0123456789ab.json.k3j_x9a2",
    ".jarvis-not-a-session.json.k3j_x9a2.tmp",
)


def test_forget_kept_removes_the_temp_files_a_crash_left_in_the_store(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    for name in (*STORE_TEMPS, *OTHER_TEMPS):
        _temp(store, name)

    acpstore.forget_kept(store)

    assert sorted(p.name for p in store.iterdir()) == sorted([*OTHER_TEMPS, acpstore.FORGOTTEN])


def test_prune_removes_only_temp_files_old_enough_not_to_be_a_writers(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    stale = [_temp(store, name, acpstore.STALE_TEMP_S + 60) for name in STORE_TEMPS]
    fresh = _temp(store, ".jarvis-ba9876543210.json.k3j_x9a2.tmp", acpstore.STALE_TEMP_S - 60)
    other = _temp(store, OTHER_TEMPS[0], acpstore.STALE_TEMP_S + 60)

    acpstore.prune(store)

    assert not any(path.exists() for path in stale)
    assert fresh.exists()
    assert other.exists()


def test_a_sweep_takes_files_alone_and_none_ends_it(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    age = acpstore.STALE_TEMP_S + 60
    mine = _temp(tmp_path, "mine.txt", age)
    stale = [_temp(store, name, age) for name in STORE_TEMPS]
    # No writer makes any of these, whatever its name.
    links = {
        "0": mine,
        "1": tmp_path / "none",
        "2": store / ".jarvis-ba9876543210.json.a222222b.tmp",
    }
    for digit, leads in links.items():
        (store / f".jarvis-ba9876543210.json.a{digit * 6}b.tmp").symlink_to(leads)
    folder = store / ".jarvis-ba9876543210.json.a333333b.tmp"
    folder.mkdir()
    then = time.time() - age
    os.utime(folder, (then, then))
    others = sorted({*store.iterdir()} - {*stale})

    acpstore.prune(store)
    assert sorted(store.iterdir()) == others

    _temp(store, STORE_TEMPS[0])
    acpstore.forget_kept(store)
    assert sorted(store.iterdir()) == sorted([*others, store / acpstore.FORGOTTEN])
    assert mine.exists()


def test_forget_kept_stamps_when_it_forgot_and_leaves_the_stamp_for_the_next_time(
    tmp_path: Path,
) -> None:
    store = tmp_path / "acp"
    assert not acpstore.forgotten_at(store)
    before = time.time()

    acpstore.forget_kept(store)  # nothing was kept, yet a running session must still know

    stamp = acpstore.forgotten_at(store)
    assert before <= stamp <= time.time()
    assert (store.stat().st_mode & 0o777) == 0o700
    assert ((store / acpstore.FORGOTTEN).stat().st_mode & 0o777) == 0o600
    acpstore.prune(store)
    assert acpstore.forgotten_at(store) == stamp


def test_a_forget_that_failed_leaves_the_earlier_stamp(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    acpstore.forget_kept(store)
    earlier = acpstore.forgotten_at(store)
    (store / "jarvis-0123456789ab.json").mkdir()  # a folder: it cannot be unlinked

    with pytest.raises(IsADirectoryError):
        acpstore.forget_kept(store)

    assert acpstore.forgotten_at(store) == earlier


def test_an_unreadable_stamp_is_no_forgetting(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    (store / acpstore.FORGOTTEN).write_text("not a time", encoding="utf-8")

    assert not acpstore.forgotten_at(store)


def test_a_first_forget_that_failed_leaves_no_stamp(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    (store / "jarvis-0123456789ab.json").mkdir(parents=True)

    with pytest.raises(IsADirectoryError):
        acpstore.forget_kept(store)

    assert not acpstore.forgotten_at(store)
    assert not (store / acpstore.FORGOTTEN).exists()


def test_forget_kept_deletes_the_copies_set_aside_as_unreadable(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    aside = store / "jarvis-0123456789ab.chat.memory.json.unreadable-20261130T101010"
    aside.write_text("{", encoding="utf-8")

    acpstore.forget_kept(store)

    assert not aside.exists()


def test_forget_kept_counts_a_session_whose_meta_file_was_set_aside(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    for name in (
        "jarvis-0123456789ab.json.bad-20261201T101010Z",
        "jarvis-0123456789ab.chat.memory.json",
        "jarvis-ba9876543210.chat.memory.json",
        "jarvis-cafe00000000.json",
        "jarvis-cafe00000000.chat.memory.json",
    ):
        (store / name).write_text("{}", encoding="utf-8")

    assert acpstore.forget_kept(store) == 3


def test_a_forget_that_failed_after_deleting_some_keeps_the_new_stamp_and_counts_them(
    tmp_path: Path,
) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    (store / "jarvis-0123456789ab.json").write_text("{}", encoding="utf-8")
    (store / "jarvis-ba9876543210.json").mkdir()  # a folder: it cannot be unlinked, and sorts last

    with pytest.raises(acpstore.ForgetError) as caught:
        acpstore.forget_kept(store)

    assert caught.value.gone == 1
    assert isinstance(caught.value.cause, IsADirectoryError)
    assert acpstore.forgotten_at(store)  # what was deleted stays forgotten


def _session(store: Path, session: str, age_s: float) -> None:
    """A kept session: its meta file `age_s` seconds old, and its conversation file."""
    for name in (f"{session}.json", f"{session}.chat.memory.json"):
        _temp(store, name, 0.0)
    then = time.time() - age_s
    os.utime(store / f"{session}.json", (then, then))


def test_expire_deletes_the_sessions_last_written_before_the_cutoff_and_no_others(
    tmp_path: Path,
) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    day = 86400.0
    _session(store, "jarvis-0123456789ab", 40 * day)
    _session(store, "jarvis-ba9876543210", 10 * day)
    (store / "notes.txt").write_text("mine", encoding="utf-8")

    assert acpstore.expire(store, time.time() - 30 * day) == 1

    assert sorted(p.name for p in store.iterdir()) == [
        "jarvis-ba9876543210.chat.memory.json",
        "jarvis-ba9876543210.json",
        "notes.txt",
    ]


def test_expire_leaves_a_session_written_exactly_at_the_cutoff(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    _session(store, "jarvis-0123456789ab", 0.0)
    cutoff = (store / "jarvis-0123456789ab.json").stat().st_mtime

    assert acpstore.expire(store, cutoff) == 0
    assert acpstore.expire(store, cutoff + 1) == 1


def test_expire_of_a_folder_that_is_not_there_is_nothing(tmp_path: Path) -> None:
    assert acpstore.expire(tmp_path / "none", time.time()) == 0


def test_expire_deletes_a_session_whose_meta_file_was_set_aside(tmp_path: Path) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    day = 86400.0
    old, used = "jarvis-0123456789ab", "jarvis-ba9876543210"
    _temp(store, f"{old}.json.bad-20261001T000000Z", 40 * day)
    _temp(store, f"{old}.chat.memory.json", 40 * day)
    _temp(store, f"{used}.json.bad-20261001T000000Z", 40 * day)
    _temp(store, f"{used}.chat.memory.json", 10 * day)  # its newest file says when it was used

    assert acpstore.expire(store, time.time() - 30 * day) == 1

    assert sorted(p.name.split(".", 1)[0] for p in store.iterdir()) == [used, used]


def test_prune_counts_a_session_with_no_meta_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "acp"
    store.mkdir()
    orphan, kept = "jarvis-0123456789ab", "jarvis-ba9876543210"
    _temp(store, f"{orphan}.chat.memory.json", 100.0)
    _session(store, kept, 10.0)
    monkeypatch.setattr(acpstore, "MAX_KEPT", 1)

    acpstore.prune(store)

    assert sorted(p.name for p in store.iterdir()) == [f"{kept}.chat.memory.json", f"{kept}.json"]
