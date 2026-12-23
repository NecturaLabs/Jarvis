"""Private files: mode 0600, atomic writes, and a refusal to read anything less private."""

import errno
import os
import stat
from typing import TYPE_CHECKING

import open_files
import pytest

from jarvis.secretfile import (
    ensure_api_key,
    ensure_private_file,
    private_folder,
    read_api_key,
    read_private,
    write_private,
    write_private_json,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_a_written_secret_is_private_in_a_private_folder(tmp_path: Path) -> None:
    path = tmp_path / "state" / "token.json"

    write_private_json(path, {"a": 1})

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert read_private(path) == '{\n "a": 1\n}'


def test_a_rewrite_replaces_the_file_and_leaves_no_temporary_file(tmp_path: Path) -> None:
    path = tmp_path / "key"
    write_private(path, "one")

    write_private(path, "two")

    assert read_private(path) == "two"
    assert [p.name for p in tmp_path.iterdir()] == ["key"]


def test_every_folder_made_for_a_secret_is_private(tmp_path: Path) -> None:
    """Regression: only the last folder was 0700; the ones above it got the default mode."""
    previous = os.umask(0o022)
    try:
        write_private(tmp_path / "one" / "two" / "token", "secret")
    finally:
        os.umask(previous)

    for folder in (tmp_path / "one", tmp_path / "one" / "two"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_a_folder_that_was_there_is_left_as_it_is(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir(mode=0o755)
    (tmp_path / "state").chmod(0o755)

    write_private(tmp_path / "state" / "deeper" / "token", "secret")

    assert stat.S_IMODE((tmp_path / "state").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "state" / "deeper").stat().st_mode) == 0o700


def test_a_secret_that_is_not_text_is_an_error_of_the_documented_kind(tmp_path: Path) -> None:
    """Regression: a UnicodeDecodeError escaped a function documented to raise OSError."""
    path = tmp_path / "token"
    write_private(path, "secret")
    path.write_bytes(b"\xff\xfe not utf-8")

    with pytest.raises(OSError, match="not text"):
        read_private(path)


def test_a_folder_in_a_secrets_place_is_refused_and_leaves_nothing_open(tmp_path: Path) -> None:
    folder = tmp_path / "token"
    folder.mkdir(mode=0o700)
    before = open_files.count()

    for _ in range(5):
        with pytest.raises(PermissionError, match="regular file"):
            read_private(folder)

    assert open_files.count() == before


def test_a_missing_secret_reads_as_none(tmp_path: Path) -> None:
    assert read_private(tmp_path / "nothing") is None


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660])
def test_a_secret_others_can_read_is_refused(tmp_path: Path, mode: int) -> None:
    path = tmp_path / "token"
    write_private(path, "secret")
    path.chmod(mode)

    with pytest.raises(PermissionError):
        read_private(path)


def test_a_symlinked_secret_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    write_private(real, "secret")
    link = tmp_path / "link"
    link.symlink_to(real)

    with pytest.raises(PermissionError):
        read_private(link)


def test_a_secret_owned_by_someone_else_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "token"
    write_private(path, "secret")
    monkeypatch.setattr(os, "getuid", lambda: path.stat().st_uid + 1)

    with pytest.raises(PermissionError):
        read_private(path)


def test_the_api_key_is_created_once_and_read_back(tmp_path: Path) -> None:
    path = tmp_path / "strata.env"

    key = ensure_api_key(path)

    assert key
    assert ensure_api_key(path) == key
    assert read_api_key(path) == key


def test_adding_the_api_key_keeps_the_files_other_settings(tmp_path: Path) -> None:
    path = tmp_path / "strata.env"
    write_private(path, "# owner's notes\nOTHER=1\n")

    key = ensure_api_key(path)

    text = read_private(path) or ""
    assert "OTHER=1" in text.splitlines()
    assert "# owner's notes" in text.splitlines()
    assert read_api_key(path) == key


@pytest.mark.parametrize(
    ("line", "key"),
    [
        ('STRATA_API_KEY="abc123"', "abc123"),
        ("STRATA_API_KEY='abc123'", "abc123"),
        ("STRATA_API_KEY=abc123", "abc123"),
        ('STRATA_API_KEY= "abc123" ', "abc123"),
    ],
)
def test_the_api_key_is_read_as_systemd_reads_it(tmp_path: Path, line: str, key: str) -> None:
    path = tmp_path / "strata.env"
    write_private(path, f"{line}\n")

    assert read_api_key(path) == key


def test_a_wide_folder_is_narrowed_and_a_new_one_is_made_private(tmp_path: Path) -> None:
    wide = tmp_path / "wide"
    wide.mkdir()
    wide.chmod(0o755)

    private_folder(wide)
    private_folder(tmp_path / "new" / "deeper")

    assert stat.S_IMODE(wide.stat().st_mode) == 0o700
    for folder in (tmp_path / "new", tmp_path / "new" / "deeper"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_a_private_file_is_made_and_a_wide_one_narrowed(tmp_path: Path) -> None:
    old = os.umask(0)
    try:
        ensure_private_file(tmp_path / "new.log")
    finally:
        os.umask(old)
    wide = tmp_path / "wide.log"
    wide.write_text("kept\n", encoding="utf-8")
    wide.chmod(0o644)

    ensure_private_file(wide)

    assert stat.S_IMODE((tmp_path / "new.log").stat().st_mode) == 0o600
    assert (tmp_path / "new.log").read_bytes() == b""
    assert stat.S_IMODE(wide.stat().st_mode) == 0o600
    assert wide.read_text(encoding="utf-8") == "kept\n"


def test_a_private_file_is_never_made_through_a_link(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("mine\n", encoding="utf-8")
    target.chmod(0o644)
    (tmp_path / "link").symlink_to(target)

    with pytest.raises(OSError, match=r"link") as refused:
        ensure_private_file(tmp_path / "link")

    assert refused.value.errno == errno.ELOOP
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
