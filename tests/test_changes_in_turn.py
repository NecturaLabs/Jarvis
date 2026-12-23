"""Two changes to one file: the second waits, looks again and says that the file changed.

The programs in Rust and Python wait for the same lock, on the folder of the file. Here another
process has it, which then ends without letting go of it.
"""

import contextlib
import errno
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
from jarvis.artifacts import SAID, ArtifactOps, LocalArtifactBackend, stamp
from jarvis.config import FilesConfig
from jarvis.contract import FILES
from jarvis.operations import OperationError, OperationRefusedError, Result
from jarvis_host.pc.boundary import Boundary
from jarvis_host.pc.files import FileOps
from jarvis_host.pc.rustfiles import RustFiles
from jarvis_host.rustartifacts import RustArtifacts
from jarvis_host.webchat import edits, workspaces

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
    ops.create({**_NEW, "content": "old"})
    return tmp_path / NOTE, ops


_CHANGES: dict[str, Callable[[ArtifactOps], Result]] = {
    "update": lambda ops: ops.update({"path": NOTE, "content": "mine"}),
    "built": lambda ops: ops.update({"path": NOTE, "content": "mine", "built": stamp("old")}),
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


def test_a_name_that_was_taken_meanwhile_is_not_written_over(tmp_path: Path) -> None:
    # Rust gives a new file its name at once, and only when nothing has it.
    ops = _in_python(tmp_path)
    ops.create({**_NEW, "title": "b", "content": "x"})
    file = tmp_path / NOTE
    new = {**_NEW, "content": "mine"}
    said = _meanwhile(file.parent, lambda: ops.create(new), lambda: file.write_text("another's"))
    assert said == f"refused {SAID['changed']}"
    assert file.read_text("utf-8") == "another's"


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

    # Rust goes on in the folder that it has open, wherever that is now.
    said = _meanwhile(file.parent, lambda: change(ops), swap)
    assert said.startswith("refused ") or isinstance(ops, RustArtifacts)
    assert [(path.name, path.read_text("utf-8")) for path in file.parent.iterdir()] == [
        (file.name, "old")
    ]


def test_a_new_artifact_is_not_saved_through_a_link_put_there_meanwhile(tmp_path: Path) -> None:
    ops = _in_python(tmp_path)
    ops.create({**_NEW, "title": "b", "content": "x"})
    folder, other = (tmp_path / NOTE).parent, tmp_path / "other"
    other.mkdir()

    def swap() -> None:
        folder.rename(tmp_path / "away")
        folder.symlink_to(other)

    said = _meanwhile(folder, lambda: ops.create({**_NEW, "content": "mine"}), swap)
    assert said == f"refused {SAID['folder_link']}"
    assert not list(other.iterdir())


@of_each_change
def test_nothing_is_changed_where_the_folder_was_deleted_meanwhile(
    saved: tuple[Path, ArtifactOps], change: Callable[[ArtifactOps], Result]
) -> None:
    file, ops = saved
    said = _meanwhile(file.parent, lambda: change(ops), lambda: shutil.rmtree(file.parent))
    assert said == f"refused {SAID['changed']}"
    assert not file.parent.exists()


def test_a_new_artifact_is_not_saved_where_its_folder_was_deleted_meanwhile(
    tmp_path: Path,
) -> None:
    # Whoever makes the folder anew would not wait for this one, and one of two would be lost.
    ops = _in_python(tmp_path)
    folder = (tmp_path / NOTE).parent
    folder.mkdir(parents=True)
    said = _meanwhile(folder, lambda: ops.create({**_NEW, "content": "mine"}), folder.rmdir)
    assert said == f"refused {SAID['changed']}"
    assert not folder.exists()


def test_a_change_waits_for_the_folder_that_is_there_after_the_wait(tmp_path: Path) -> None:
    ops = _in_python(tmp_path)
    folder = (tmp_path / NOTE).parent
    folder.mkdir(parents=True)
    with ThreadPoolExecutor(1) as pool, _held(folder) as before:
        late = pool.submit(ops.create, {**_NEW, "content": "mine"})
        assert not wait([late], 0.3).done
        folder.rename(tmp_path / "away")
        folder.mkdir()
        with _held(folder) as now:
            before.kill()
            assert not wait([late], 0.4).done
            now.kill()
            late.result(10)
    assert (tmp_path / NOTE).read_text("utf-8") == "mine"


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
    ops = _in_python(tmp_path)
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


def test_a_file_is_deleted_from_the_page_after_the_change_before(tmp_path: Path) -> None:
    file = tmp_path / "a.md"
    file.write_text("old")
    with ThreadPoolExecutor(1) as pool, _held(tmp_path) as holder:
        late = pool.submit(workspaces.delete_file, tmp_path, "a.md")
        assert not wait([late], 0.3).done
        holder.kill()
        late.result(10)
    assert not file.exists()


@pytest.mark.parametrize("held", ["notes", "notes/deeper"])
def test_a_folder_is_deleted_whole_after_the_change_in_it(tmp_path: Path, held: str) -> None:
    (tmp_path / "notes/deeper").mkdir(parents=True)
    (tmp_path / "notes/deeper/a.md").write_text("old")
    (tmp_path / "notes/away").symlink_to(tmp_path)
    with ThreadPoolExecutor(1) as pool, _held(tmp_path / held) as holder:
        late = pool.submit(workspaces.delete_file, tmp_path, "notes", recursive=True)
        assert not wait([late], 0.3).done
        assert (tmp_path / "notes/deeper/a.md").exists()
        holder.kill()
        late.result(10)
    assert not list(tmp_path.iterdir())


def test_a_folder_moved_away_from_one_that_is_deleted_keeps_its_files(tmp_path: Path) -> None:
    inside = tmp_path / "notes/deeper"
    inside.mkdir(parents=True)
    (inside / "a.md").write_text("old")
    with ThreadPoolExecutor(1) as pool, _held(inside) as holder:
        late = pool.submit(workspaces.delete_file, tmp_path, "notes", recursive=True)
        assert not wait([late], 0.3).done
        inside.rename(tmp_path / "kept")
        holder.kill()
        late.result(10)
    assert [path.name for path in tmp_path.iterdir()] == ["kept"]
    assert (tmp_path / "kept/a.md").read_text("utf-8") == "old"


def test_a_folder_is_deleted_whole_when_files_in_it_go_meanwhile(tmp_path: Path) -> None:
    folder = tmp_path / "notes"
    folder.mkdir()
    files = [folder / f"{at}" for at in range(100)]
    for file in files:
        if file.name == "50":  # a disk may list them in either order of their making
            (folder / "deeper").mkdir()
        file.touch()
    with ThreadPoolExecutor(1) as pool, _held(folder / "deeper") as holder:
        late = pool.submit(workspaces.delete_file, tmp_path, "notes", recursive=True)
        assert not wait([late], 0.3).done
        for file in files:  # some were deleted before the folder that is held, some come after it
            file.unlink(missing_ok=True)
        holder.kill()
        late.result(10)
    assert not folder.exists()


def test_a_delete_waits_no_longer_for_many_folders_than_for_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(locks, "FOLDER_WAIT_S", 1.0)
    folders = [tmp_path / "a", tmp_path / "a/b", tmp_path / "a/b/c"]
    folders[-1].mkdir(parents=True)
    with ThreadPoolExecutor(1) as pool, contextlib.ExitStack() as rest:
        holders = [rest.enter_context(_held(folder)) for folder in folders]
        late = pool.submit(workspaces.delete_file, tmp_path, "a", recursive=True)
        for holder in holders:  # each lets go before a wait of its own would be over
            wait([late], 0.7)
            holder.kill()
        with pytest.raises(locks.FolderBusyError):
            late.result(10)
    assert folders[1].exists()


def test_a_folder_of_any_depth_is_deleted_whole(tmp_path: Path) -> None:
    (tmp_path / "/".join(["deep"] * 300)).mkdir(parents=True)
    workspaces.delete_file(tmp_path, "deep", recursive=True)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("change", ["update", "save", "overwrite", "create"])
def test_what_a_change_on_the_page_tells_of_the_file_is_read_before_another_can_come(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    file = tmp_path / "a.md"
    if change != "create":
        file.write_text("old")
    old = workspaces.file_revision(file.lstat()) if file.exists() else ""
    seen: list[bool] = []

    def looked(name: str) -> None:
        look = getattr(workspaces, name)

        def held(*args: object, **more: object) -> object:
            monkeypatch.setattr(locks, "FOLDER_WAIT_S", 0)
            with pytest.raises(TimeoutError), locks.alone_in(tmp_path):
                pass
            seen.append(True)
            return look(*args, **more)

        monkeypatch.setattr(workspaces, name, held)

    looked("read_preview")
    looked("_file_meta")
    changes: dict[str, Callable[[], dict[str, object]]] = {
        "update": lambda: workspaces.update_file(tmp_path, "a.md", b"mine", revision=old),
        "save": lambda: workspaces.write_file(tmp_path, "a.md", "mine", old),
        "overwrite": lambda: workspaces.create_file(tmp_path, "a.md", b"mine", overwrite=True),
        "create": lambda: workspaces.create_file(tmp_path, "a.md", b"mine"),
    }
    told = changes[change]()["revision"]
    assert seen == [True]
    assert told == workspaces.file_revision(file.lstat())


def test_a_chat_says_that_nothing_was_changed_in_a_folder_that_stays_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _in_python(tmp_path)
    ops.create({**_NEW, "content": "old"})
    boundary = Boundary.of(FilesConfig(workspace=str(tmp_path)), tmp_path.parent)
    changes = edits.Edits(tmp_path, boundary)
    changes.reads[tmp_path / NOTE] = workspaces.file_revision((tmp_path / NOTE).lstat())
    delete = next(op for op in ops.operations() if op.name == "artifact_delete")
    monkeypatch.setattr(locks, "FOLDER_WAIT_S", 0.1)
    with (
        _held((tmp_path / NOTE).parent),
        pytest.raises(OperationRefusedError, match="Try again"),
    ):
        changes.write(delete, {"path": NOTE})
    assert (tmp_path / NOTE).read_text("utf-8") == "old"
