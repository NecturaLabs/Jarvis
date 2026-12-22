"""The pages of reports and plans, which the Rust program `jarvis-tools` writes (ADR 0085).

Python has no second way to write one: without the program a report cannot be saved, and the model
is told so.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from jarvis.artifacts import NotBuiltError
from jarvis.operations import OperationError

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

SESSION: Final = "reports"  # the program keeps nothing between two calls
WITHIN_S: Final = 15.0  # for a program that hangs: a page takes milliseconds
MISSING: Final = (
    "There is no page: the program that builds reports and plans did not answer. Say so. The text "
    "can still be saved with kind markdown."
)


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
        return str(self._ask("report_create", fields)["page"])

    def read(self, page: str) -> dict[str, Any]:
        """Return the fields a page was made from."""
        fields: dict[str, Any] = self._ask("report_read", {"page": page})["report"]
        return fields

    def update(self, page: str, changes: dict[str, Any]) -> str:
        """Return the page with these changes in it."""
        return str(self._ask("report_update", {"page": page, "changes": changes})["page"])

    def _ask(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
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
