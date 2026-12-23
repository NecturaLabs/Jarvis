"""The file operations over the program, for tests (ADR 0080).

A test that has them do something needs the program
(`JARVIS_TOOLS_PROGRAM=<host-rs target>/release/jarvis-tools`) and is skipped without. A call that
gets no answer fails the test. A test module lists the fixture `kept_program` in its `__all__`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from kept_tools import at_work, kept_program

from jarvis_host.pc import files

if TYPE_CHECKING:
    from jarvis_host.pc.boundary import Boundary

__all__ = ["FileOps", "kept_program"]


class FileOps(files.FileOps):
    """The operations within a boundary, with the program that the test started."""

    def __init__(
        self, boundary: Boundary, *, max_chars: int, part_chars: int = files.MAX_CONTENT
    ) -> None:
        """Work within `boundary`."""
        super().__init__(boundary, at_work(), max_chars=max_chars, part_chars=part_chars)
