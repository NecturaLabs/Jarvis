"""What the model is told of commands in Jarvis Web, and the workspace's own `/tmp` folder."""

import io
import zipfile
from typing import TYPE_CHECKING, cast

import pytest

from jarvis.operations import OperationError
from jarvis_host.webchat import shell, workspaces

if TYPE_CHECKING:
    from pathlib import Path


def test_the_tmp_folder_is_not_shown_edited_or_downloaded_as_workspace_files(
    tmp_path: Path,
) -> None:
    tmp = tmp_path / workspaces.TMP_DIR
    tmp.mkdir()
    (tmp / "scratch.txt").write_text("scratch")
    (tmp_path / "notes.txt").write_text("notes")

    listed = cast("list[dict[str, object]]", workspaces.list_dir(tmp_path)["entries"])
    names = [entry["name"] for entry in listed]
    data = b"".join(workspaces.zip_download(tmp_path).pieces())
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archived = archive.namelist()

    assert names == ["notes.txt"]
    assert archived == ["notes.txt"]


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
