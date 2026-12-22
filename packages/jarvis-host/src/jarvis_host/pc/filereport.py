"""Keep a file operation's displayed rows and structural references together."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from jarvis import contract
from jarvis.jsonutil import unbroken
from jarvis.operations import FileReference, Result, inert_chars
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path


_LISTED: dict[str, str] = contract.FILES["listed"]


class Row(NamedTuple):
    """Only the producer knows which part of a displayed line came from a file."""

    text: str
    ref: FileReference | None = None
    prose: str = ""


def _fit(rows: Iterable[Row], room: int) -> list[Row]:
    visible: list[Row] = []
    for row in rows:
        room -= inert_chars(row.text) + 1
        if visible and room < 0:
            break
        visible.append(row)
    return visible


@dataclass(frozen=True, slots=True)
class Reports:
    """File identity is local to one workspace, even when only a basename is displayed."""

    root: Path | None
    entries: int

    def reference(self, path: Path, source: str, spelling: str) -> FileReference:
        """Associate one spelling with the exact path the operation used."""
        if unbroken(str(path)) != str(path):
            # A replacement character can stand for many names. Keep only the outside label.
            return FileReference("", "", source, "", unbroken(spelling))
        return FileReference(str(path), "", source, str(self.root or ""), spelling)

    def page(self, path: Path, head: str, body: str, note: str) -> Result:
        """Separate the host's heading from every line of the delivered body."""
        prose = body.rstrip("\n")
        return Result(
            f"{head}\n{prose}",
            Origin.FILE,
            note=note,
            prose=prose,
            entries=(self.reference(path, "read_file", path.name),),
            file_report=str(path),
        )

    def directory(
        self,
        path: Path,
        head: str,
        rows: list[tuple[bool, str, str]],
        room: int,
        *,
        more: bool,
    ) -> Result:
        """Expose identities for exactly the directory entries included in the listing."""
        total = len(rows)
        visible = _fit(
            (
                Row(line, self.reference(path / name, "list_dir", name))
                for _, name, line in rows[: self.entries]
            ),
            room,
        )
        text = [head, *(row.text for row in visible)]
        if not visible:
            text.append(_LISTED["nothing"])
        if len(visible) < total:
            text.append(_LISTED["rest"].format(count=total - len(visible)))
        return Result(
            "\n".join(text),
            Origin.FILE,
            file_report=str(path),
            entries=tuple(row.ref for row in visible if row.ref),
            truncated=more or len(visible) < total,
        )


def matches(head: str, rows: list[Row], room: int, notes: list[str], *, incomplete: bool) -> Result:
    """Keep context lines as outside text and omit rows past the output limit."""
    visible = _fit(rows, room)
    if omitted := len(rows) - len(visible):
        notes.insert(0, contract.FILES["searched"]["hidden_lines"].format(count=omitted))
    return Result(
        "\n".join([head, *(row.text for row in visible)]),
        Origin.FILE,
        note=" ".join(notes),
        truncated=incomplete or bool(notes),
        entries=tuple(dict.fromkeys(row.ref for row in visible if row.ref)),
        prose="\n".join(row.prose for row in visible if row.prose),
    )
