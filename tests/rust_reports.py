"""Reports for the tests that are not about their pages (ADR 0085).

With `JARVIS_TOOLS_PROGRAM=<host-rs target>/release/jarvis-tools` the Rust program writes the
pages, as it does for Jarvis. Without it, a page is its fields.
"""

import hashlib
import json
import os
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest

from jarvis import contract
from jarvis.artifacts import ArtifactOps, NotBuiltError
from jarvis.operations import OperationError
from jarvis_host.reports import BuiltReports
from jarvis_host.rustartifacts import RustArtifacts
from jarvis_host.toolprogram import LONGEST_LINE, ToolProgram

if TYPE_CHECKING:
    from jarvis.artifacts import Reports
    from jarvis.operations import Operation

PROGRAM = os.environ.get("JARVIS_TOOLS_PROGRAM", "")
MOST: int = contract.LIMITS["report"]["all_bytes"]
_START = "<!doctype html>"
SIDE = {"now": "python"}


def _name(name: str) -> str:
    """Return the name of a section as the program writes it: on one line, without controls."""
    kept = [c for c in name if c in "\t\n\v\f\r\x85" or unicodedata.category(c) != "Cc"]
    return " ".join("".join(kept).split())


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
            name = _name(section["name"])
            sections[name] = {**sections.get(name, {}), **section, "name": name}
        kept = [section for section in sections.values() if section["content"]]
        return self.create({**fields, **changes, "sections": kept})


def reports() -> Reports:
    """Return what writes the pages in this run."""
    if not PROGRAM:
        return MadeReports()
    program = ToolProgram(Path(PROGRAM))
    return BuiltReports(lambda: program)


class Answering(ToolProgram):
    """The Rust program, which has to answer every call: Python would do it otherwise."""

    answered = 0

    @override
    def call(self, name: str, args: dict[str, Any], **given: Any) -> dict[str, Any] | None:
        said = super().call(name, args, **given)
        if not said and len(json.dumps(args)) > LONGEST_LINE:
            return said  # more than is ever sent: Python says that it is too long
        if not said:
            pytest.fail(f"{name} went unanswered")
        type(self).answered += 1
        return said


def both_sides() -> list[str]:
    """Return which sides can do the operations here: Rust only with its program."""
    return ["python", "rust"] if PROGRAM else ["python"]


def artifact_ops(workspace: Path, room: int = MOST, side: str = "") -> list[Operation]:
    """Return the artifact operations of `workspace`, for results of at most `room` characters.

    `side` does them, else the one that a test chose in `SIDE`.
    """
    if (side or SIDE["now"]) == "rust":
        return RustArtifacts(workspace, reports(), Answering(Path(PROGRAM)), room).operations()
    return ArtifactOps.operations_for(workspace, reports(), room)


def forged(page: str, shown: str) -> str:
    """Return `page`, one of ours, showing something else, but saying that our code built it so.

    Raises:
        ValueError: `page` is none of ours.
    """
    ours, comment = page.split("\n<!-- jarvis-report ")
    source = comment.partition('"report":')[2].removesuffix("} -->\n")
    known, now = (hashlib.sha256((text + source).encode()).hexdigest() for text in (ours, shown))
    start, was, rest = comment.partition(known)
    if not was:
        msg = "The page names its hash in another way."
        raise ValueError(msg)
    return f"{shown}\n<!-- jarvis-report {start}{now}{rest}"


def shown(page: str) -> str:
    """Return what a page of ours shows, without what it was made from."""
    return page.split("\n<!-- jarvis-report ", maxsplit=1)[0]
