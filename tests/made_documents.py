"""Documents made, changed and redacted by the Rust program, for tests of what it leaves in them.

They need its test build: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed`.
"""

from __future__ import annotations

import itertools
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

# Read now, for it looks for its helpers on the PATH, which a test has another of.
import pypdf.filters  # ruff: ignore[unused-import] - as above
import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis.contract import TEXTS

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

# The tool that removes values from a document of each format.
REDACTS: Final = {"docx": "redact_docx", "xlsx": "redact_xlsx", "pdf": "redact_pdf"}
WITHIN_S: Final = 480.0  # ten pages of a PDF take some seconds
needs_program: Final = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")


@dataclass(slots=True)
class Documents:
    """The document tools, from bytes to bytes. What cannot be done is a `ValueError`."""

    relay: Relay[Any]
    folder: Path
    _numbers: Iterator[int] = field(default_factory=itertools.count)

    def ask(self, name: str, args: dict[str, Any]) -> str:
        """Have a tool make a file of `folder`, and return what is said of it.

        Raises:
            ValueError: it made none.
        """
        # The clock is the one that runs on while the program is stopped.
        until = time.clock_gettime(time.CLOCK_BOOTTIME) + WITHIN_S / 2
        setting = {"workspace": str(self.folder), "until": until}
        said = self.relay.program.call(
            name, args, session="documents", within=WITHIN_S, setting=setting
        )
        if said is None or "done" not in said:
            raise ValueError(TEXTS["document"]["unverified"])
        return str(said["done"])

    def _made(
        self, name: str, ext: str, data: bytes | None, args: dict[str, Any]
    ) -> tuple[bytes, str]:
        n = next(self._numbers)
        given = {**args, "output": f"out{n}.{ext}"}
        if data is not None:
            given["path"] = f"in{n}.{ext}"
            (self.folder / given["path"]).write_bytes(data)
        said = self.ask(name, given)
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
