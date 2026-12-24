"""Two changes to one file: the second waits, looks again and says that the file changed.

The programs in Rust and Python wait for the same lock, on the folder of the file. Here another
process has it, which then ends without letting go of it.
"""

import errno
import hashlib
import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import rust_reports

from jarvis import files as locks
from jarvis.artifacts import SAID
from jarvis.config import FilesConfig
from jarvis.contract import FILES
from jarvis.operations import OperationError, Result
from jarvis_host.pc.boundary import Boundary
from jarvis_host.pc.files import FileOps
from jarvis_host.rustartifacts import ArtifactOps

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

_HOLDS = (
    "import fcntl, os, sys; fcntl.flock(os.open(sys.argv[1], os.O_RDONLY), fcntl.LOCK_EX);"
    " print('held', flush=True); sys.stdin.read()"
)
NOTE = "artifacts/notes/a.md"
_NEW = {"title": "a", "category": "notes", "kind": "markdown"}


@contextmanager
def _held(folder: Path) -> Generator[subprocess.Popen[str]]:
    """Have another process hold the lock of a folder until it is killed."""
    with subprocess.Popen(
        [sys.executable, "-c", _HOLDS, str(folder)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"
        try:
            yield holder
        finally:
            holder.kill()


def _second(file: Path, change: Callable[[], object]) -> str:
    """Begin a change while another is at work on `file`, and return what it said after that."""
    said: list[str] = []

    def go() -> None:
        try:
            said.append(f"done {change()}")
        except (OperationError, OSError) as exc:
            said.append(f"{type(exc).__name__} {exc}")

    with _held(file.parent) as holder:
        late = threading.Thread(target=go)
        late.start()
        late.join(0.4)
        assert late.is_alive(), said
        other = file.with_name("other")
        other.write_text("the first change")
        other.replace(file)
        holder.kill()
        late.join(10)
        assert not late.is_alive()
    assert file.read_text("utf-8") == "the first change"
    assert sorted(path.name for path in file.parent.iterdir()) == [file.name]
    return said[0]


def _artifacts(workspace: Path) -> ArtifactOps:
    if not rust_reports.PROGRAM:
        pytest.skip("needs the program")
    program = rust_reports.Answering(Path(rust_reports.PROGRAM))
    return ArtifactOps(workspace, program, rust_reports.MOST)


@pytest.fixture
def written(tmp_path: Path) -> tuple[Path, FileOps]:
    """A file of the user's, and what changes it."""
    file = tmp_path / "Documents/a.md"
    file.parent.mkdir()
    file.write_text("old")
    boundary = Boundary.of(FilesConfig(write_roots=["~/Documents"]), tmp_path)
    if not rust_reports.PROGRAM:
        pytest.skip("needs the program")
    program = rust_reports.Answering(Path(rust_reports.PROGRAM))
    return file, FileOps(boundary, program, max_chars=2000, part_chars=2000)


@pytest.fixture
def saved(tmp_path: Path) -> tuple[Path, ArtifactOps]:
    ops = _artifacts(tmp_path)
    ops.create({**_NEW, "content": "old"})
    return tmp_path / NOTE, ops


_OLD = hashlib.sha256(b"old").hexdigest()  # what tells one version of an artifact from another
_CHANGES: dict[str, Callable[[ArtifactOps], Result]] = {
    "update": lambda ops: ops.update({"path": NOTE, "content": "mine"}),
    "built": lambda ops: ops.update({"path": NOTE, "content": "mine", "built": _OLD}),
    "overwrite": lambda ops: ops.create({**_NEW, "content": "mine", "overwrite": True}),
    "delete": lambda ops: ops.delete({"path": NOTE}),
}
of_each_change = pytest.mark.parametrize("change", _CHANGES.values(), ids=_CHANGES)


@of_each_change
def test_a_change_to_an_artifact_waits_for_the_one_before(
    saved: tuple[Path, ArtifactOps], change: Callable[[ArtifactOps], Result]
) -> None:
    file, ops = saved
    assert SAID["changed"] in _second(file, lambda: change(ops).text)


def _meanwhile(folder: Path, change: Callable[[], Result], other: Callable[[], object]) -> str:
    """Begin a change while another holds the folder and does something, and return what it said."""
    with ThreadPoolExecutor(1) as pool, _held(folder) as holder:
        late = pool.submit(change)
        assert not wait([late], 0.4).done
        other()
        holder.kill()
        try:
            return f"done {late.result(10).text}"
        except OperationError as exc:
            return f"refused {exc}"


@of_each_change
def test_an_artifact_that_was_deleted_meanwhile_is_not_written_again(
    saved: tuple[Path, ArtifactOps], change: Callable[[ArtifactOps], Result]
) -> None:
    file, ops = saved
    assert _meanwhile(file.parent, lambda: change(ops), file.unlink).startswith("refused ")
    assert not list(file.parent.iterdir())


@pytest.mark.parametrize("is_link", [True, False], ids=["link", "folder"])
@of_each_change
def test_nothing_is_changed_in_a_folder_put_there_meanwhile(
    saved: tuple[Path, ArtifactOps], change: Callable[[ArtifactOps], Result], *, is_link: bool
) -> None:
    file, ops = saved
    other = file.parents[2] / "other"
    other.mkdir()
    (other / file.name).write_text("old")

    def swap() -> None:
        file.parent.rename(file.parents[2] / "away")
        if is_link:
            file.parent.symlink_to(other)
        else:
            other.rename(file.parent)

    # It goes on in the folder that it has open, wherever that is now.
    _meanwhile(file.parent, lambda: change(ops), swap)

    assert [(path.name, path.read_text("utf-8")) for path in file.parent.iterdir()] == [
        (file.name, "old")
    ]


@of_each_change
def test_nothing_is_changed_where_the_folder_was_deleted_meanwhile(
    saved: tuple[Path, ArtifactOps], change: Callable[[ArtifactOps], Result]
) -> None:
    file, ops = saved
    said = _meanwhile(file.parent, lambda: change(ops), lambda: shutil.rmtree(file.parent))
    assert said == f"refused {SAID['changed']}"
    assert not file.parent.exists()


@of_each_change
def test_an_artifact_is_missing_where_a_file_is_its_folder(
    saved: tuple[Path, ArtifactOps], change: Callable[[ArtifactOps], Result]
) -> None:
    file, ops = saved
    shutil.rmtree(file.parent)
    file.parent.write_text("a file")
    with pytest.raises(OperationError) as refused:
        change(ops)
    assert "not found" in str(refused.value) or "File exists" in str(refused.value)


def test_where_there_are_no_locks_changes_are_made_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def none(_fd: int, **_how: bool) -> None:
        raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))

    monkeypatch.setattr(locks, "flock_exclusive", none)
    ops = _artifacts(tmp_path)
    ops.create({**_NEW, "content": "old"})
    ops.update({"path": NOTE, "content": "new"})
    assert (tmp_path / NOTE).read_text("utf-8") == "new"


def test_an_artifact_whose_folder_stays_held_is_left_alone(
    saved: tuple[Path, ArtifactOps], monkeypatch: pytest.MonkeyPatch
) -> None:
    file, ops = saved
    monkeypatch.setattr(locks, "FOLDER_WAIT_S", 0.2)
    with _held(file.parent), pytest.raises(OperationError) as refused:
        ops.update({"path": NOTE, "content": "mine"})
    assert str(refused.value) == SAID["late"].format(path=NOTE)
    assert file.read_text("utf-8") == "old"
    assert [path.name for path in file.parent.iterdir()] == ["a.md"]


def test_two_first_artifacts_at_once_are_both_saved(tmp_path: Path) -> None:
    # Each of the two has a program of its own, as two conversations do.
    for round_ in range(40):
        empty = tmp_path / str(round_)
        made = [_artifacts(empty), _artifacts(empty)]
        for ops in made:
            ops.listed({})  # the program runs before the two begin
        start = threading.Barrier(2)

        def save(ops: ArtifactOps, title: str, start: threading.Barrier = start) -> str:
            start.wait(10)
            note = {"title": title, "category": "notes", "kind": "markdown", "content": "x"}
            return ops.create(note).text

        with ThreadPoolExecutor(2) as pool:
            for saving in [pool.submit(save, ops, f"t{n}") for n, ops in enumerate(made)]:
                saving.result()


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
@pytest.mark.parametrize("closed", ["artifacts/notes", "artifacts"])
@pytest.mark.parametrize("rights", [0, 0o400], ids=["shut", "names only"])
@pytest.mark.parametrize("asked", [{}, {"category": "notes"}, {"path": NOTE}])
def test_a_folder_that_cannot_be_read_is_not_called_empty(
    saved: tuple[Path, ArtifactOps], closed: str, rights: int, asked: dict[str, str]
) -> None:
    file, ops = saved
    folder = file.parents[2] / closed
    folder.chmod(rights)
    try:
        with pytest.raises(OperationError, match="Permission denied"):
            ops.listed(asked)
    finally:
        folder.chmod(0o755)


@pytest.mark.parametrize("mode", ["replace", "edit"])
def test_a_change_to_a_file_waits_for_the_one_before(
    written: tuple[Path, FileOps], mode: str
) -> None:
    file, ops = written
    bound = ops.bind_write({"path": str(file), "content": "mine", "mode": mode, "find": "old"})
    assert "changed just before the write" in _second(file, lambda: ops.write_file(bound).text)


def test_what_is_added_goes_to_the_file_that_is_there(written: tuple[Path, FileOps]) -> None:
    file, ops = written
    bound = ops.bind_write({"path": str(file), "content": " and more", "mode": "append"})
    done: list[object] = []
    with _held(file.parent) as holder:
        late = threading.Thread(target=lambda: done.append(ops.write_file(bound)))
        late.start()
        late.join(0.4)
        other = file.with_name("other")
        other.write_text("the first change")
        other.replace(file)
        holder.kill()
        late.join(10)
    assert done
    assert file.read_text("utf-8") == "the first change and more"


def test_a_file_whose_folder_stays_held_is_not_written(
    written: tuple[Path, FileOps], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(locks, "FOLDER_WAIT_S", 0.2)
    file, ops = written
    bound = ops.bind_write({"path": str(file), "content": "mine", "mode": "replace"})
    with _held(file.parent), pytest.raises(OperationError) as refused:
        ops.write_file(bound)
    assert FILES["written"]["late"].partition("}")[2] in str(refused.value)
    assert file.read_text("utf-8") == "old"


def test_a_folder_that_another_write_makes_meanwhile_is_used(
    written: tuple[Path, FileOps], monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = written[1]
    file = written[0].parent / "new/a.md"
    bound = ops.bind_write({"path": str(file), "content": "mine"})
    make = os.mkdir

    def twice(name: str, mode: int, *, dir_fd: int) -> None:
        for _ in range(2):  # the first time by another
            make(name, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", twice)
    ops.write_file(bound)
    assert file.read_text("utf-8") == "mine\n"
