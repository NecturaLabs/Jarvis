"""Workspace preview encoding is chosen from bytes, not the file extension."""

from typing import TYPE_CHECKING, cast

import pytest

from jarvis_host.webchat.workspaces import MAX_PREVIEW_BYTES, list_dir, read_preview

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("encoding", "bom"), [("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")]
)
def test_bom_marked_markdown_previews_as_text(tmp_path: Path, encoding: str, bom: bytes) -> None:
    text = "# Notes\nRead café and 📝."
    (tmp_path / "notes.md").write_bytes(bom + text.encode(encoding))

    data = read_preview(tmp_path, "notes.md")

    assert data["binary"] is False
    assert data["content"] == text


def test_truncated_utf16_retains_text_when_limit_splits_a_surrogate(tmp_path: Path) -> None:
    prefix = "a" * ((MAX_PREVIEW_BYTES - 4) // 2)
    (tmp_path / "notes.md").write_bytes(b"\xff\xfe" + (prefix + "📝").encode("utf-16-le"))

    data = read_preview(tmp_path, "notes.md")

    assert data["binary"] is False
    assert data["truncated"] is True
    assert data["content"] == prefix


def test_utf8_bom_markdown_previews_as_clean_text(tmp_path: Path) -> None:
    text = "# Notes\nRead café and 📝.\n"
    (tmp_path / "notes.md").write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))

    data = read_preview(tmp_path, "notes.md")

    assert data["binary"] is False
    assert data["content"] == text


@pytest.mark.parametrize("raw", [b"header\x00\xff", b"\xff\xfeA", b"\xff\xfe\x00\x00A\x00\x00\x00"])
def test_binary_and_unsupported_text_are_not_previewed(tmp_path: Path, raw: bytes) -> None:
    (tmp_path / "notes.md").write_bytes(raw)

    data = read_preview(tmp_path, "notes.md")

    assert data["binary"] is True
    assert not data["content"]


def test_folder_revision_tracks_preview_even_for_equal_size_changes(tmp_path: Path) -> None:
    def listing() -> object:
        entries = cast("list[dict[str, object]]", list_dir(tmp_path)["entries"])
        return entries[0]["revision"]

    path = tmp_path / "sample.md"
    path.write_text("first", encoding="utf-8")
    before = read_preview(tmp_path, path.name)["revision"]
    assert listing() == before
    path.write_text("later", encoding="utf-8")
    after = listing()
    assert after != before
    assert after == read_preview(tmp_path, path.name)["revision"]


def test_permanent_artifacts_folder_cannot_be_removed_or_replaced(tmp_path: Path) -> None:
    from jarvis_host.webchat import workspaces  # ruff: ignore[import-outside-top-level]

    with pytest.raises(ValueError, match="reserved"):
        workspaces.create_file(tmp_path, "artifacts", b"collision")
    entry = workspaces.create_file(tmp_path, "report", b"draft")
    with pytest.raises(ValueError, match="reserved"):
        workspaces.rename_file(tmp_path, "report", "artifacts", str(entry["revision"]))
    workspaces.create_file(tmp_path, "artifacts/plans/test.md", b"plan")
    for name in ("artifacts", "artifacts/", "artifacts//"):
        with pytest.raises(ValueError, match="reserved"):
            workspaces.delete_file(tmp_path, name, recursive=True)
    assert read_preview(tmp_path, "artifacts/plans/test.md")["content"] == "plan"
    workspaces.delete_file(tmp_path, "artifacts/plans/test.md")
    with pytest.raises(ValueError, match="reserved"):
        workspaces.delete_file(tmp_path, "artifacts")


def test_folder_totals_cover_nested_and_empty_directories_without_following_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jarvis_host.webchat import workspaces  # ruff: ignore[import-outside-top-level]

    (tmp_path / "empty").mkdir()
    folder = tmp_path / "notes"
    (folder / "nested").mkdir(parents=True)
    (folder / "nested" / "empty").write_bytes(b"")
    (folder / "text").write_bytes(b"hello")
    (folder / "nested" / "more").write_bytes(b"world!")
    (folder / "outside").symlink_to(tmp_path)
    (folder / "duplicate").symlink_to(folder / "text")
    totals = workspaces.folder_totals(tmp_path, "")
    assert totals["empty"] == {"files": 0, "bytes": 0}
    assert totals["notes"] == {"files": 3, "bytes": 11}
    assert workspaces.folder_totals(tmp_path, "notes") == {"notes/nested": {"files": 2, "bytes": 6}}
    monkeypatch.setattr(workspaces, "MAX_TOTAL_ENTRIES", 1)
    assert "notes" not in workspaces.folder_totals(tmp_path, "")
