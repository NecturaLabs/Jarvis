"""Reports for the tests that are not about their pages (ADR 0085).

With `JARVIS_TOOLS_PROGRAM=<host-rs target>/release/jarvis-tools` the Rust program writes the
pages, as it does for Jarvis. Without it, a page is its fields.
"""

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis import contract
from jarvis.artifacts import ArtifactOps, NotBuiltError
from jarvis.operations import OperationError
from jarvis_host.reports import BuiltReports
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from jarvis.artifacts import Reports
    from jarvis.operations import Operation

PROGRAM = os.environ.get("JARVIS_TOOLS_PROGRAM", "")
MOST: int = contract.LIMITS["report"]["all_bytes"]
_START = "<!doctype html>"


class MadeReports:
    """Writes a page that holds the fields as JSON."""

    @staticmethod
    def create(fields: dict[str, Any]) -> str:
        """Return the page of these fields.

        Raises:
            OperationError: they are too long.
        """
        empty: dict[str, Any] = {"status": "", "facts": [], "sources": []}
        page = _START + json.dumps({**empty, **fields}, ensure_ascii=False)
        if len(page.encode()) > MOST:
            msg = f"The report is longer than {MOST} bytes."
            raise OperationError(msg)
        return page

    @staticmethod
    def read(page: str) -> dict[str, Any]:
        """Return the fields of a page of ours.

        Raises:
            NotBuiltError: it is another page.
        """
        try:
            fields: dict[str, Any] = json.loads(page.removeprefix(_START))
        except ValueError:
            raise NotBuiltError from None
        return fields

    def show(self, page: str) -> str:
        """Return the page built anew."""
        return self.create(self.read(page))

    def update(self, page: str, changes: dict[str, Any]) -> str:
        """Return the page with its fields changed and its sections replaced or added by name."""
        fields = self.read(page)
        sections = {section["name"]: section for section in fields["sections"]}
        for section in changes.get("sections", []):
            sections[section["name"]] = {**sections.get(section["name"], {}), **section}
        kept = [section for section in sections.values() if section["content"]]
        return self.create({**fields, **changes, "sections": kept})


def reports() -> Reports:
    """Return what writes the pages in this run."""
    if not PROGRAM:
        return MadeReports()
    program = ToolProgram(Path(PROGRAM))
    return BuiltReports(lambda: program)


def artifact_ops(workspace: Path, room: int = MOST) -> list[Operation]:
    """Return the artifact operations of `workspace`, for results of at most `room` characters."""
    return ArtifactOps.operations_for(workspace, reports(), room)
