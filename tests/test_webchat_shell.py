"""The workspace's own `/tmp` folder, where a command keeps its scratch files."""

import io
import zipfile
from typing import TYPE_CHECKING, cast

from jarvis_host.webchat import workspaces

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
