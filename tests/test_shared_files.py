"""Where the user's folders are, and how a private file is written: the same as in Rust.

The Rust tests of `contracts/cases/folders.json` and `private_files.json` are in
`cli-rs/local/src/folders.rs`, `cli-rs/src/profile.rs` and `host-rs/system/src/file.rs`.
"""

import json
import operator
import os
import stat
import sys
from pathlib import Path, PosixPath
from typing import Any

import pytest

from jarvis import paths
from jarvis.contract import TEXTS
from jarvis.secretfile import read_private, write_private

FOLDERS = json.loads(Path("contracts/cases/folders.json").read_text(encoding="utf-8"))
FILES = json.loads(Path("contracts/cases/private_files.json").read_text(encoding="utf-8"))
VARIABLES = ("CONFIG", "STATE", "DATA", "CACHE")


def test_folders_are_where_the_shared_cases_say(monkeypatch: pytest.MonkeyPatch) -> None:
    names = [f"XDG_{name}_HOME" for name in VARIABLES] + ["APPDATA", "LOCALAPPDATA"]
    for case in FOLDERS["cases"]:
        with monkeypatch.context() as system:
            system.setenv("HOME", FOLDERS["home"])
            for name in names:
                system.delenv(name, raising=False)
            for name, value in case["given"].items():
                system.setenv(name, value)
            system.setattr(sys, "platform", "darwin" if case["os"] == "macos" else "linux")
            system.setattr(paths, "Path", PosixPath)  # `Path` itself goes by the system's name
            system.setattr(os, "name", "nt" if case["os"] == "windows" else "posix")
            found = {
                "config": paths.xdg_config_home(),
                "state": paths.xdg_state_home(),
                "data": paths.xdg_data_home(),
                "cache": paths.xdg_cache_home(),
            }
        assert {name: str(folder) for name, folder in found.items()} == {
            name: case[name] for name in found
        }, case


def _make(root: Path, before: dict[str, str]) -> None:
    for name, kind in before.items():
        target = root / name
        if kind.startswith("-> "):
            target.symlink_to(root / kind[3:])
            continue
        target.mkdir() if name.endswith("/") else target.write_text("old")
        target.chmod(int(kind, 8))


@pytest.mark.parametrize("case", FILES["reads"], ids=operator.itemgetter("what"))
def test_a_private_file_is_read_as_the_shared_cases_say(
    tmp_path: Path, case: dict[str, Any]
) -> None:
    _make(tmp_path, case["before"])
    path = tmp_path / case["path"]
    if "read" in case:
        assert read_private(path) == case["read"]
        return
    with pytest.raises(PermissionError) as refused:
        read_private(path)
    assert str(refused.value) == TEXTS["private_file"][case["refused"]].format(path=path)


@pytest.mark.parametrize("case", FILES["cases"], ids=operator.itemgetter("what"))
def test_a_private_file_is_written_as_the_shared_cases_say(
    tmp_path: Path, case: dict[str, Any]
) -> None:
    _make(tmp_path, case["before"])
    if case.get("refused"):
        with pytest.raises(IsADirectoryError):
            write_private(tmp_path / case["path"], "new")
    else:
        write_private(tmp_path / case["path"], "new")
        assert (tmp_path / case["path"]).read_text() == "new"

    after = {
        str(found.relative_to(tmp_path)): f"{stat.S_IMODE(found.lstat().st_mode):04o}"
        for found in tmp_path.rglob("*")
    }
    assert after == case["after"]
    if "other" in after:
        assert (tmp_path / "other").read_text() == "old"
