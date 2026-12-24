"""`calculate` through the Rust program `jarvis-tools`.

The program works the sum out, with the calculator of the terminal client (`cli-rs/local`). Python
keeps what the operation is, whether anyone gave the model the numbers and how an answer is written.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from jarvis import calc, contract
from jarvis.operations import OperationError

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import FormatConfig, ToolsConfig
    from jarvis.operations import Operation
    from jarvis_host.toolprogram import ToolProgram

NAME: Final = "calculate"
WITHIN_S: Final = 10.0  # for a program that hangs: the longest sum takes about a second


def worked_out(program: ToolProgram) -> Callable[[str], str]:
    """Return what works a sum out with `program`."""

    def work_out(expression: str) -> str:
        try:
            said = program.call(NAME, {"expression": expression}, session=NAME, within=WITHIN_S)
        except TimeoutError:
            said = None
        match said:
            case {"answer": str(answer)}:
                return answer
            case {"why": str(why), "unreadable": bool(unreadable)}:
                raise (calc.UnreadableError if unreadable else calc.CalcError)(why)
            case _:
                raise OperationError(contract.CALCULATOR["said"]["no_answer"])

    return work_out


def calculator(tools: ToolsConfig, written: FormatConfig | None = None) -> list[Operation]:
    """Return `calculate`, writing answers as `written` says."""
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(tools))
    return calc.operations(written, work_out=worked_out(program))
