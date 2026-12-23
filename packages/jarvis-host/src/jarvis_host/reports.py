"""The pages of reports and plans, which the Rust program `jarvis-tools` writes (ADR 0085).

Python has no second way to write one: without the program a report cannot be saved, and the model
is told so.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.artifacts import NotBuiltError
from jarvis.operations import OperationError

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

SESSION: Final = "reports"  # the program keeps nothing between two calls
LONGEST: Final[int] = contract.LIMITS["report"]["all_bytes"]
WITHIN_S: Final = 15.0  # for a program that hangs: a page takes milliseconds
TOO_LONG: Final = f"The report is longer than {LONGEST} bytes. Shorten it, or make two of it."
MISSING: Final = (
    "There is no page: the program that builds reports and plans did not answer. Say so. The text "
    "can still be saved with kind markdown."
)


def _check_readable(args: dict[str, Any]) -> None:
    """Refuse what the program could not read. Whoever sent it is told, not that nothing answers.

    Raises:
        OperationError: it holds such a value, or is too long.
    """
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    try:
        toolprogram.check(args)
    except toolprogram.UnsendableError as exc:
        msg = TOO_LONG if exc.why == "length" else f"The report was not saved. {exc}"
        raise OperationError(msg) from exc


def _check(fields: dict[str, Any]) -> None:
    """Refuse fields that the program could not read or would find too long.

    Raises:
        OperationError: they are no report.
    """
    _check_readable(fields)
    # Without spaces, as `host-rs/reports` measures them for the server in Rust.
    if len(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()) > LONGEST:
        raise OperationError(TOO_LONG)


class BuiltReports:
    """Asks the program for each page."""

    def __init__(self, program: Callable[[], ToolProgram]) -> None:
        """Use `program`, which is asked for with the first page."""
        super().__init__()
        self._program = program

    @classmethod
    def of(cls, tools: ToolsConfig) -> BuiltReports:
        """Use the program that the settings name, or the checkout's own."""

        def program() -> ToolProgram:
            from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

            return toolprogram.shared(toolprogram.chosen(tools))

        return cls(program)

    def create(self, fields: dict[str, Any]) -> str:
        """Return the page of these fields."""
        _check(fields)
        return str(self._ask("report_create", fields)["page"])

    def read(self, page: str) -> dict[str, Any]:
        """Return the fields a page was made from."""
        fields: dict[str, Any] = self._ask("report_read", {"page": page})["report"]
        return fields

    def show(self, page: str) -> str:
        """Return the page as others get it.

        Raises:
            NotBuiltError: the program did not build it.
        """
        shown = self._ask("report_show", {"page": page})["page"]
        if shown is None:
            raise NotBuiltError
        return str(shown)

    def update(self, page: str, changes: dict[str, Any]) -> str:
        """Return the page with these changes in it."""
        _check(changes)
        return str(self._ask("report_update", {"page": page, "changes": changes})["page"])

    def _ask(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        _check_readable(args)
        try:
            said = self._program().call(name, args, session=SESSION, within=WITHIN_S)
        except TimeoutError:
            said = None
        if not said:
            raise OperationError(MISSING)
        if (failed := said.get("failed")) is None:
            done: dict[str, Any] = said["done"]
            return done
        if failed["kind"] == "not_built":
            raise NotBuiltError
        raise OperationError(str(failed["text"]))
