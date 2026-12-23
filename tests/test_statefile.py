"""Private JSON state files: one reader and writer, with versions and a place for bad files."""

import errno
import functools
import json
import logging
import operator
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import pytest

from jarvis import statefile
from jarvis.statefile import KEPT_BAD, NewerStateError, StateFile, set_aside_copies

if TYPE_CHECKING:
    from pathlib import Path


def _add_colour(data: dict[str, Any]) -> dict[str, Any]:
    return {**data, "colour": data.get("color", "none")}


def _drop_color(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k != "color"}


def _state(path: Path, version: int = 3) -> StateFile:
    steps = (_add_colour, _drop_color)[: version - 1]
    return StateFile(path, version, "the test notes", steps=steps)


def _put(path: Path, text: str, mode: int = 0o600) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def _aside(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.name}.bad-*"))


def test_a_missing_file_reads_as_nothing_and_logs_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert _state(tmp_path / "notes.json").read() is None
    assert not caplog.records


def test_a_written_file_is_private_carries_its_version_and_reads_back(tmp_path: Path) -> None:
    path = tmp_path / "state" / "notes.json"
    state = _state(path)

    state.write({"colour": "red"})

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text(encoding="utf-8")) == {"colour": "red", "version": 3}
    assert state.read() == {"colour": "red", "version": 3}
    assert not list(path.parent.glob(".*tmp"))


def test_garbage_is_set_aside_privately_and_the_caller_starts_empty(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "notes.json"
    _put(path, "{not json")

    with caplog.at_level(logging.WARNING):
        assert _state(path).read() is None

    assert not path.exists()
    (kept,) = _aside(path)
    assert kept.read_text(encoding="utf-8") == "{not json"
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert any("could not be used" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "text", ["[1, 2]", '"text"', '{"version": "two"}', '{"version": true}', '{"version": 0}']
)
def test_a_file_that_is_no_versioned_object_is_set_aside(tmp_path: Path, text: str) -> None:
    path = tmp_path / "notes.json"
    _put(path, text)

    assert _state(path).read() is None
    assert len(_aside(path)) == 1


def test_a_newer_version_is_set_aside_not_overwritten_in_place(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    _put(path, '{"version": 4, "colour": "blue"}')

    assert _state(path).read() is None

    (kept,) = _aside(path)
    assert json.loads(kept.read_text(encoding="utf-8"))["version"] == 4


def test_an_older_version_is_brought_up_by_each_step_in_turn(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    _put(path, '{"version": 1, "color": "green"}')

    assert _state(path).read() == {"colour": "green", "version": 3}
    assert path.exists()  # migrated in memory; the next write stores it
    assert not _aside(path)


def test_a_file_without_a_version_is_read_as_the_first(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    _put(path, '{"color": "green"}')

    assert _state(path).read() == {"colour": "green", "version": 3}


def test_a_version_key_under_another_name_is_read(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    _put(path, '{"format": 1, "a": 1}')

    assert StateFile(path, 1, "x", key="format").read() == {"format": 1, "a": 1}


def test_a_step_that_fails_sets_the_file_aside(tmp_path: Path) -> None:
    broken = operator.itemgetter("missing")  # a step that fails on a file it does not fit
    path = tmp_path / "notes.json"
    _put(path, '{"version": 1}')

    assert StateFile(path, 2, "x", steps=(broken,)).read() is None
    assert len(_aside(path)) == 1


def test_a_symbolic_link_is_not_followed_read_or_moved(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "elsewhere.json"
    _put(target, '{"version": 3, "colour": "red"}')
    path = tmp_path / "notes.json"
    path.symlink_to(target)

    with caplog.at_level(logging.WARNING):
        assert _state(path).read() is None

    assert path.is_symlink()
    assert not _aside(path)
    assert any("could not be read" in r.getMessage() for r in caplog.records)


def test_a_file_others_can_read_is_refused_and_left_in_place(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    _put(path, '{"version": 3}', mode=0o644)

    assert _state(path).read() is None
    assert path.exists()
    assert not _aside(path)


def test_a_file_over_the_cap_is_set_aside(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    _put(path, json.dumps({"version": 3, "pad": "x" * 100}))

    assert StateFile(path, 3, "x", steps=(_add_colour, _drop_color), max_bytes=50).read() is None
    assert len(_aside(path)) == 1


def test_only_the_newest_bad_copies_are_kept(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    for n in range(KEPT_BAD + 2):
        (tmp_path / f"notes.json.bad-2026010{n}T000000Z").write_text("old", encoding="utf-8")
    _put(path, "garbage")

    assert _state(path).read() is None

    kept = _aside(path)
    assert len(kept) == KEPT_BAD
    assert "garbage" in {p.read_text(encoding="utf-8") for p in kept}
    assert not (tmp_path / "notes.json.bad-20260100T000000Z").exists()


def test_two_bad_files_in_the_same_second_are_both_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = statefile.time.gmtime(0)
    monkeypatch.setattr(statefile.time, "gmtime", lambda: second)
    path = tmp_path / "notes.json"
    state = _state(path)
    _put(path, "first")
    state.read()
    _put(path, "second")
    state.read()

    assert {p.read_text(encoding="utf-8") for p in _aside(path)} == {"first", "second"}


def test_steps_must_match_the_versions_they_bridge(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="2 steps needed"):
        StateFile(tmp_path / "x.json", 3, "x", steps=(_add_colour,))


def test_parse_says_why_a_text_cannot_be_used(tmp_path: Path) -> None:
    with pytest.raises(NewerStateError, match="newer Jarvis"):
        _state(tmp_path / "x.json").parse('{"version": 9}')


def test_a_strict_read_leaves_a_newer_file_in_place_and_says_so(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    _put(path, '{"version": 4}')

    with pytest.raises(NewerStateError):
        _state(path).read_strict()

    assert path.exists()
    assert not _aside(path)


def test_a_strict_read_raises_for_a_file_it_may_not_read(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    _put(path, '{"version": 3}', mode=0o640)

    with pytest.raises(PermissionError):
        _state(path).read_strict()


def test_a_strict_read_still_sets_a_damaged_file_aside(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    _put(path, "garbage")

    assert _state(path).read_strict() is None
    assert len(_aside(path)) == 1


def test_a_file_that_cannot_be_moved_aside_is_logged_and_replaced_by_the_next_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise PermissionError("read-only")

    path = tmp_path / "notes.json"
    _put(path, "garbage")
    state = _state(path)

    with monkeypatch.context() as patched, caplog.at_level(logging.WARNING):
        patched.setattr(os, "replace", refuse)
        assert state.read() is None
    assert any("could not be set aside" in r.getMessage() for r in caplog.records)
    assert not _aside(path)  # no empty copy is left behind

    state.write({"colour": "red"})
    assert state.read() == {"colour": "red", "version": 3}


def test_a_link_set_aside_stays_a_link_and_its_target_is_untouched(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    _put(target, "{}", mode=0o644)
    path = tmp_path / "notes.json"
    path.symlink_to(target)

    (kept,) = [_state(path).set_aside()]

    assert kept is not None
    assert kept.is_symlink()
    assert not path.exists()
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def _unreadable(path: Path, how: str) -> bytes:
    """Put a file at `path` that cannot be read in the way `how` names; return its bytes."""
    kept = '{"version": 3, "colour": "kept"}'
    if how == "not UTF-8":
        path.write_bytes(b'{"version": 3, "colour": "k\xffpt"}')
        path.chmod(0o600)
    elif how == "UTF-16":
        path.write_bytes(kept.encode("utf-16"))
        path.chmod(0o600)
    else:
        _put(path, kept, mode={"no permission": 0o000, "readable by others": 0o644}[how])
    path.chmod(0o600 if how in {"not UTF-8", "UTF-16"} else stat.S_IMODE(path.stat().st_mode))
    mode = stat.S_IMODE(path.stat().st_mode)
    path.chmod(0o600)
    data = path.read_bytes()
    path.chmod(mode)
    return data


_UNREADABLE = ["not UTF-8", "UTF-16", "no permission", "readable by others"]


@pytest.mark.parametrize("how", _UNREADABLE)
def test_a_file_that_cannot_be_read_is_set_aside_before_it_is_written_over(
    tmp_path: Path, how: str
) -> None:
    path = tmp_path / "notes.json"
    data = _unreadable(path, how)
    state = _state(path)
    assert state.read() is None
    assert path.exists()  # a read moves nothing

    state.write({"colour": "red"})

    (kept,) = _aside(path)
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert kept.read_bytes() == data
    assert state.read() == {"colour": "red", "version": 3}


@pytest.mark.parametrize("how", _UNREADABLE)
def test_a_file_that_cannot_be_read_is_set_aside_before_it_is_removed(
    tmp_path: Path, how: str
) -> None:
    path = tmp_path / "notes.json"
    data = _unreadable(path, how)

    _state(path).remove()

    assert not path.exists()
    (kept,) = _aside(path)
    assert kept.read_bytes() == data


def test_a_file_that_can_be_read_is_written_over_and_removed_without_a_copy(
    tmp_path: Path,
) -> None:
    path = tmp_path / "notes.json"
    state = _state(path)
    state.remove()  # nothing there: nothing to do
    state.write({"colour": "red"})
    state.write({"colour": "blue"})
    state.remove()

    assert list(tmp_path.iterdir()) == []


def test_a_link_in_the_way_of_a_write_is_moved_aside_and_its_target_untouched(
    tmp_path: Path,
) -> None:
    target = tmp_path / "elsewhere.json"
    _put(target, '{"version": 3, "colour": "theirs"}')
    path = tmp_path / "notes.json"
    path.symlink_to(target)

    _state(path).write({"colour": "red"})

    assert not path.is_symlink()
    (kept,) = _aside(path)
    assert kept.is_symlink()
    assert "theirs" in target.read_text(encoding="utf-8")


@pytest.mark.parametrize("action", ["write", "remove"])
def test_a_file_that_cannot_be_read_or_moved_is_never_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    def not_moved(_state: StateFile) -> None:
        return None

    path = tmp_path / "notes.json"
    _put(path, '{"version": 3, "colour": "kept"}', mode=0o644)
    state = _state(path)
    change = (
        functools.partial(state.write, {"colour": "red"}) if action == "write" else state.remove
    )

    with monkeypatch.context() as patched:
        patched.setattr(statefile.StateFile, "set_aside", not_moved)
        with pytest.raises(OSError, match="not replaced"):
            change()

    assert "kept" in path.read_text(encoding="utf-8")


def test_a_second_set_aside_of_the_same_file_is_quiet_and_keeps_the_copy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "notes.json"
    _put(path, "garbage")
    first, second = _state(path), _state(path)  # two processes that both found it damaged

    assert first.set_aside() is not None
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert second.set_aside() is None

    assert not caplog.records
    assert [p.read_text(encoding="utf-8") for p in _aside(path)] == ["garbage"]


def test_a_file_written_while_the_old_one_is_set_aside_is_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "notes.json"
    _put(path, "garbage")

    def another_process_writes(moved: Path) -> None:  # slips in where the copy is narrowed
        _state(path).write({"colour": "new"})
        moved.chmod(0o600)

    monkeypatch.setattr(statefile, "_narrow", another_process_writes)

    _state(path).set_aside()

    kept = [p.read_text(encoding="utf-8") for p in tmp_path.glob("notes.json*")]
    assert "garbage" in kept
    assert any('"new"' in text for text in kept)


def test_set_asides_at_once_neither_raise_nor_lose_the_file(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    for _round in range(20):
        _put(path, "garbage")
        start = threading.Barrier(4)

        def move(start: threading.Barrier) -> Path | None:
            start.wait(timeout=5)
            return _state(path).set_aside()

        with ThreadPoolExecutor(4) as pool:
            moved = [m for m in pool.map(move, [start] * 4) if m is not None]
        assert len(moved) == 1
        assert moved[0].read_text(encoding="utf-8") == "garbage"
        moved[0].unlink()
        assert list(tmp_path.iterdir()) == []


def test_every_copy_set_aside_is_found_under_this_name_and_the_earlier_ones(
    tmp_path: Path,
) -> None:
    path = tmp_path / "notes.json"
    names = [
        "notes.json.bad-20261201T000000Z",
        "notes.json.unreadable-20261130T000000",
        "notes.json.damaged",
    ]
    for name in (*names, "notes.json", "notes.json.lock", "other.json.bad-1"):
        _put(tmp_path / name, "{}")

    assert sorted(p.name for p in statefile.set_aside_copies(path)) == sorted(names)
    assert statefile.set_aside_copies(tmp_path / "none" / "x.json") == []


def test_the_warnings_say_where_an_unreadable_file_goes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "notes.json"
    _put(path, '{"version": 3}', mode=0o644)

    with caplog.at_level(logging.WARNING):
        _state(path).read()
        _state(path).write({})

    said = [r.getMessage() for r in caplog.records]
    assert "set aside before anything replaces it" in said[0]
    assert said[-1].startswith("the file holding the test notes was kept as notes.json.bad-")


@pytest.mark.parametrize("text", ["{not json", '{"version": 9}', "[]"])
def test_a_damaged_or_newer_file_nothing_read_is_set_aside_before_it_is_written_over(
    tmp_path: Path, text: str
) -> None:
    path = tmp_path / "notes.json"
    _put(path, text)

    _state(path).write({"colour": "new"})

    assert [p.read_text(encoding="utf-8") for p in _aside(path)] == [text]
    assert '"new"' in path.read_text(encoding="utf-8")


def test_a_copy_leaves_the_file_and_only_the_newest_copies_are_kept(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    file = StateFile(path, 1, "the state")
    file.write({"a": 1})

    copies = [file.keep_copy() for _ in range(KEPT_BAD + 2)]

    assert json.loads(path.read_text(encoding="utf-8"))["a"] == 1
    assert set_aside_copies(path) == copies[2:]


@pytest.mark.parametrize("failing", [1, 2])
def test_a_change_never_starts_from_nothing_while_a_good_file_is_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: int
) -> None:
    """A reading may fail for a moment, as with too many open files."""
    file = _state(tmp_path / "notes.json", 1)
    file.write({"a": 1})
    read, errors = statefile.read_private, iter([OSError(errno.EMFILE, "too many")] * failing)

    def fails(path: Path) -> str | None:
        for error in errors:
            raise error
        return read(path)

    monkeypatch.setattr(statefile, "read_private", fails)

    found = file.begin()

    assert (found is None) == (failing > 1)
    kept = [file.path] if found else set_aside_copies(file.path)
    assert [json.loads(one.read_text()) for one in kept] == [{"a": 1, "version": 1}]
    assert file.path.exists() == (found is not None)


@pytest.mark.parametrize("text", ["{", '{"version": 2}'])
def test_a_change_starts_from_nothing_with_an_unusable_file_out_of_the_way(
    tmp_path: Path, text: str
) -> None:
    file = _state(tmp_path / "notes.json", 1)
    assert file.begin() is None
    _put(file.path, text)

    assert file.begin() is None

    assert [copy.read_text() for copy in set_aside_copies(file.path)] == [text]
    assert not file.path.exists()
