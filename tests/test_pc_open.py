"""How a file is opened from `/` for Python: no link is followed, and only a file is read."""

import os
import re
from pathlib import Path

import pytest

from jarvis_host.pc.boundary import FileRefusalError
from jarvis_host.pc.files import open_regular


def _is(fd: int, path: Path) -> bool:
    """Close `fd`; whether it was `path`."""
    try:
        return os.path.samestat(os.fstat(fd), path.stat())
    finally:
        os.close(fd)


@pytest.mark.parametrize("single", [True, False])
def test_a_file_is_opened_for_reading(tmp_path: Path, *, single: bool) -> None:
    file = tmp_path / "a.md"
    file.write_text("words", encoding="utf-8")

    fd, info = open_regular(file, "~/a.md", single=single)

    assert os.read(fd, 9) == b"words"
    assert info.st_size == 5
    assert _is(fd, file)


@pytest.mark.parametrize("name", ["none.md", "none/a.md"])
def test_a_file_that_is_missing_is_said_to_be(tmp_path: Path, name: str) -> None:
    with pytest.raises(FileRefusalError, match=re.escape("~/none.md")):
        open_regular(tmp_path / name, "~/none.md", single=True)


def test_what_is_no_file_is_refused_without_waiting_for_it(tmp_path: Path) -> None:
    (tmp_path / "folder").mkdir()
    os.mkfifo(tmp_path / "pipe")  # to open one for reading waits for a writer

    for path, note in ((tmp_path / "folder", True), (Path("/"), True), (tmp_path / "pipe", False)):
        with pytest.raises(FileRefusalError) as refused:
            open_regular(path, "~/it", single=True)
        assert bool(refused.value.note) is note, path


def test_a_file_behind_a_link_is_refused(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real/a.md").write_text("words", encoding="utf-8")
    (tmp_path / "a.md").symlink_to(tmp_path / "real/a.md")
    (tmp_path / "link").symlink_to(tmp_path / "real")

    for name in ("a.md", "link/a.md"):
        with pytest.raises(FileRefusalError):
            open_regular(tmp_path / name, "~/a.md", single=False)


def test_a_file_with_two_names_is_refused_where_only_one_is_allowed(tmp_path: Path) -> None:
    file = tmp_path / "a.md"
    file.write_text("words", encoding="utf-8")
    (tmp_path / "b.md").hardlink_to(file)

    with pytest.raises(FileRefusalError):
        open_regular(file, "~/a.md", single=True)
    fd, info = open_regular(file, "~/a.md", single=False)

    assert info.st_nlink == 2
    assert _is(fd, file)
