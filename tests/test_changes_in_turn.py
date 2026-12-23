"""Two changes to one file: the second waits, looks again and says that the file changed.

The programs in Rust and Python wait for the same lock, on the folder of the file. Here another
process has it, which then ends without letting go of it.
"""

import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import rust_reports

from jarvis import files as locks
from jarvis.artifacts import SAID, ArtifactOps, LocalArtifactBackend, stamp
from jarvis.config import FilesConfig
from jarvis.contract import FILES
from jarvis.operations import OperationError
from jarvis_host.pc.boundary import Boundary
from jarvis_host.pc.files import FileOps
from jarvis_host.pc.rustfiles import RustFiles
from jarvis_host.rustartifacts import RustArtifacts
from jarvis_host.webchat import workspaces

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

_HOLDS = (
    "import fcntl, os, sys; fcntl.flock(os.open(sys.argv[1], os.O_RDONLY), fcntl.LOCK_EX);"
    " print('held', flush=True); sys.stdin.read()"
)
NOTE = "artifacts/notes/a.md"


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
        except (OperationError, workspaces.WorkspaceStaleError, OSError) as exc:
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


def _in_rust(workspace: Path) -> ArtifactOps:
    program = rust_reports.Answering(Path(rust_reports.PROGRAM))
    return RustArtifacts(workspace, rust_reports.reports(), program, rust_reports.MOST)


def _in_python(workspace: Path) -> ArtifactOps:
    return ArtifactOps(LocalArtifactBackend(workspace), rust_reports.reports())


@pytest.fixture(params=rust_reports.both_sides())
def written(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Path, FileOps]:
    """A file of the user's, and what changes it."""
    file = tmp_path / "Documents/a.md"
    file.parent.mkdir()
    file.write_text("old")
    boundary = Boundary.of(FilesConfig(write_roots=["~/Documents"]), tmp_path)
    if request.param == "python":
        return file, FileOps(boundary, max_chars=2000)
    program = rust_reports.Answering(Path(rust_reports.PROGRAM))
    return file, RustFiles(boundary, program, max_chars=2000, part_chars=2000)


@pytest.fixture(params=rust_reports.both_sides())
def saved(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Path, ArtifactOps]:
    ops = (_in_rust if request.param == "rust" else _in_python)(tmp_path)
    ops.create({"title": "a", "category": "notes", "kind": "markdown", "content": "old"})
    return tmp_path / NOTE, ops


def test_a_change_to_an_artifact_waits_for_the_one_before(saved: tuple[Path, ArtifactOps]) -> None:
    file, ops = saved
    change = {"path": NOTE, "content": "mine", "built": stamp("old")}
    assert SAID["changed"] in _second(file, lambda: ops.update(change).text)


@pytest.mark.skipif(not rust_reports.PROGRAM, reason="JARVIS_TOOLS_PROGRAM names no jarvis-tools")
def test_rust_deletes_no_artifact_that_changed_meanwhile(tmp_path: Path) -> None:
    ops = _in_rust(tmp_path)
    ops.create({"title": "a", "category": "notes", "kind": "markdown", "content": "old"})
    said = _second(tmp_path / NOTE, lambda: ops.delete({"path": NOTE}).text)
    assert SAID["changed"] in said


def test_a_delete_waits_for_a_change(tmp_path: Path) -> None:
    store = LocalArtifactBackend(tmp_path)
    store.create(NOTE, b"old", overwrite=False)
    done: list[str] = []
    with _held((tmp_path / NOTE).parent):
        late = threading.Thread(target=lambda: done.append(store.delete(NOTE)))
        late.start()
        late.join(0.3)
        assert (tmp_path / NOTE).exists()
    late.join(10)
    assert done == [NOTE]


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


@pytest.mark.parametrize("side", rust_reports.both_sides())
def test_two_first_artifacts_at_once_are_both_saved(tmp_path: Path, side: str) -> None:
    # In Rust each of the two has a program of its own, as two conversations do.
    for round_ in range(40):
        empty = tmp_path / str(round_)
        made = [_in_rust(empty), _in_rust(empty)] if side == "rust" else [_in_python(empty)] * 2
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
@pytest.mark.parametrize("asked", [{}, {"category": "notes"}])
def test_a_folder_that_cannot_be_read_is_not_called_empty(
    saved: tuple[Path, ArtifactOps], closed: str, asked: dict[str, str]
) -> None:
    file, ops = saved
    folder = file.parents[2] / closed
    folder.chmod(0)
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


@pytest.mark.parametrize("change", ["update", "save", "delete", "rename", "overwrite"])
def test_a_change_on_the_page_waits_for_the_one_before(tmp_path: Path, change: str) -> None:
    file = tmp_path / "notes/a.md"
    file.parent.mkdir()
    file.write_text("old")
    old = workspaces.file_revision(file.lstat())
    changes: dict[str, Callable[[], object]] = {
        "update": lambda: workspaces.update_file(tmp_path, "notes/a.md", b"mine", revision=old),
        "save": lambda: workspaces.write_file(tmp_path, "notes/a.md", "mine", old),
        "delete": lambda: workspaces.delete_file(tmp_path, "notes/a.md", revision=old),
        "rename": lambda: workspaces.rename_file(tmp_path, "notes/a.md", "b.md", old),
        "overwrite": lambda: workspaces.create_file(tmp_path, "notes/a.md", b"x", overwrite=True),
    }
    assert _second(file, changes[change]).startswith("WorkspaceStaleError")
