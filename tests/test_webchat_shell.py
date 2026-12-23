"""What the model is told of commands in Jarvis Web, and the workspace's own `/tmp` folder."""

import io
import os
import time
import zipfile
from typing import TYPE_CHECKING, cast

import pytest

from jarvis.operations import OperationError
from jarvis_host.webchat import shell, workspaces

if TYPE_CHECKING:
    from pathlib import Path


def _tmp(root: Path) -> Path:
    os.close(workspaces.open_tmp(root))
    return root / workspaces.TMP_DIR


def _aged(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then), follow_symlinks=False)


def test_the_tmp_sweep_clears_only_what_went_unused_for_a_day(tmp_path: Path) -> None:
    tmp = _tmp(tmp_path)
    (tmp / "stale.txt").write_text("old")
    _aged(tmp / "stale.txt", 2 * 86_400)
    (tmp / "stale-build" / "out").mkdir(parents=True)
    (tmp / "stale-build" / "out" / "a.o").write_text("old")
    _aged(tmp / "stale-build" / "out" / "a.o", 2 * 86_400)
    _aged(tmp / "stale-build" / "out", 2 * 86_400)
    _aged(tmp / "stale-build", 2 * 86_400)
    (tmp / "busy-build").mkdir()
    (tmp / "busy-build" / "fresh.txt").write_text("new")
    _aged(tmp / "busy-build", 2 * 86_400)
    (tmp / "fresh.txt").write_text("new")

    workspaces.sweep_tmp(tmp_path, now=time.time())

    assert sorted(p.name for p in tmp.iterdir()) == ["busy-build", "fresh.txt"]


def test_tmp_over_its_cap_loses_its_oldest_entries_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(workspaces, "TMP_MAX_BYTES", 3 * 4096)
    tmp = _tmp(tmp_path)
    for age, name in ((300, "oldest"), (200, "older"), (100, "newer"), (0, "newest")):
        (tmp / name).write_bytes(b"x" * 4096)
        _aged(tmp / name, age)

    workspaces.sweep_tmp(tmp_path, now=time.time())

    assert sorted(p.name for p in tmp.iterdir()) == ["newer", "newest", "older"]


def test_the_tmp_sweep_never_follows_a_link(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("the tester's")
    _aged(outside / "keep.txt", 2 * 86_400)
    root = tmp_path / "workspace"
    root.mkdir()
    (root / workspaces.TMP_DIR).symlink_to(outside)

    tmp = _tmp(root)
    assert not tmp.is_symlink()
    assert tmp.is_dir()
    (tmp / "link").symlink_to(outside)
    _aged(tmp / "link", 2 * 86_400)
    workspaces.sweep_tmp(root, now=time.time())

    assert not (tmp / "link").is_symlink()
    assert (outside / "keep.txt").read_text() == "the tester's"


def test_the_tmp_folder_is_not_shown_edited_or_downloaded_as_workspace_files(
    tmp_path: Path,
) -> None:
    tmp = _tmp(tmp_path)
    (tmp / "scratch.txt").write_text("scratch")
    (tmp_path / "notes.txt").write_text("notes")

    listed = cast("list[dict[str, object]]", workspaces.list_dir(tmp_path)["entries"])
    names = [entry["name"] for entry in listed]
    data = b"".join(workspaces.zip_download(tmp_path).pieces())
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archived = archive.namelist()

    assert names == ["notes.txt"]
    assert archived == ["notes.txt"]


def test_command_proxy_uses_a_bounded_dependency_transfer_budget() -> None:
    assert shell.MAX_EGRESS_BYTES == 128 * 1024 * 1024


def test_the_note_about_refused_hosts_stays_short() -> None:
    hosts = [f"{'a' * 63}.{'b' * 63}.host{n}.example" for n in range(500)]
    said = shell.shut_note(hosts)
    assert "host0.example" in said
    assert "and 497 more" in said
    assert len(said) < 600


def test_a_tmp_a_command_locked_is_opened_again(tmp_path: Path) -> None:
    tmp = _tmp(tmp_path)
    (tmp / "kept.txt").write_text("kept")
    tmp.chmod(0)

    assert _tmp(tmp_path) == tmp
    assert (tmp / "kept.txt").read_text() == "kept"


def test_only_the_engine_runs_a_command() -> None:
    with pytest.raises(OperationError, match="Only the engine"):
        shell.operation().run({"command": "true"})


def test_the_shell_limit_is_the_servers_setting_and_the_commands_description_says_so() -> None:
    try:
        shell.set_limit(240)
        assert "240 seconds" in shell.operation().description
    finally:
        shell.set_limit(shell.LIMIT)
    assert "300 seconds" in shell.operation().description
