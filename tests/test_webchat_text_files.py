"""Workspace preview encoding is chosen from bytes, not the file extension."""

from typing import TYPE_CHECKING

import pytest

from jarvis_host.webchat.workspaces import MAX_PREVIEW_BYTES, read_preview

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
