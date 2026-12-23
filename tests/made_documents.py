"""Documents made, changed and redacted by the Rust program, for tests of what it leaves in them.

They need its test build: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed`.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

# Read now, for it looks for its helpers on the PATH, which a test has another of.
import pypdf.filters  # ruff: ignore[unused-import] - as above
import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis.client.documents import REDACTS
from jarvis_host import rustdocuments

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

needs_program: Final = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")


@dataclass(slots=True)
class Documents:
    """The document tools, from bytes to bytes. What cannot be done is a `ValueError`."""

    relay: Relay[Any]
    folder: Path
    _numbers: Iterator[int] = field(default_factory=itertools.count)

    def _made(
        self, name: str, ext: str, data: bytes | None, args: dict[str, Any]
    ) -> tuple[bytes, str]:
        n = next(self._numbers)
        given = {**args, "output": f"out{n}.{ext}"}
        if data is not None:
            given["path"] = f"in{n}.{ext}"
            (self.folder / given["path"]).write_bytes(data)
        said = rustdocuments.made(self.relay.program, self.folder, lambda: True, name, given)
        return (self.folder / given["output"]).read_bytes(), said

    def create(self, ext: str, args: dict[str, Any]) -> bytes:
        """Return a new form."""
        return self._made("create_document", ext, None, args)[0]

    def edit(self, ext: str, data: bytes, changes: list[dict[str, Any]]) -> bytes:
        """Return a copy with these changes."""
        return self._made("edit_document", ext, data, {"changes": changes})[0]

    def redact(self, ext: str, data: bytes, fields: set[str]) -> tuple[bytes, int, dict[str, int]]:
        """Return a copy without these fields, its parts, and how many of each were taken out."""
        made, said = self._made(REDACTS[ext], ext, data, {"fields": sorted(fields)})
        counts = {name: int(n) for name, n in re.findall(r"(\w+) (\d+)(?=[,.])", said)}
        return made, int(said.split(" ", 1)[0]), counts


@pytest.fixture(name="made")
def made_documents(tmp_path: Path) -> Iterator[Documents]:
    """Yield the tools at work in a folder of the test."""
    for name in ("rust", "files"):
        (tmp_path / name).mkdir()
    relay = Relay(Nowhere(), tmp_path / "rust")
    yield Documents(relay, tmp_path / "files")
    relay.close()
