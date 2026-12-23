"""The document tools of a web request through the Rust program `jarvis-tools` (ADR 0072).

It makes and changes PDF, Word and Excel files with the crate that the terminal client has too
(`cli-rs/documents`). Python keeps what each tool is, who may use it and where, and all of the
work for when there is no program.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.operations import OperationRefusedError, UncertainOutcomeError
from jarvis_host.webchat import workspaces

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

    type Maker = Callable[[str, dict[str, Any]], str | None]

SESSION: Final = "documents"  # the program keeps nothing between two calls
WITHIN_S: Final = 480.0  # for a program that hangs; ten pages of a PDF take some seconds
CHANGED: Final = "stale_revision: the file changed. Read it again before editing."


def maker(tools: ToolsConfig, workspace: Path, wanted: Callable[[], bool]) -> Maker | None:
    """Return what makes a document with the program, or None where Python does.

    `wanted` tells whether the request that asked still goes on.
    """
    if tools.documents != "rust":
        return None
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(tools))
    return lambda name, args: made(program, workspace, wanted, name, args)


def made(
    program: ToolProgram,
    workspace: Path,
    wanted: Callable[[], bool],
    name: str,
    args: dict[str, Any],
) -> str | None:
    """Have the program make one document and return what it says of it, or None for Python.

    Raises:
        OperationRefusedError: the request ended, or the file changed, before it was made.
        UncertainOutcomeError: the program ended or hung, and a file is there.
        ValueError: it cannot be made or checked.
    """
    try:
        plain = all(
            workspaces.saved_path(args[k]) == args[k] for k in ("path", "output") if k in args
        )
    except ValueError:
        plain = False
    if not plain:
        return None  # Python says what is wrong with it, or writes the name otherwise
    # The program makes nothing after this, long before nobody waits for its answer any more.
    # The clock is the one that runs on while the program is stopped.
    until = time.clock_gettime(time.CLOCK_BOOTTIME) + WITHIN_S / 2
    try:
        said = program.call(
            name,
            args,
            session=SESSION,
            within=WITHIN_S,
            setting={"workspace": str(workspace), "until": until},
            stopped=lambda: not wanted(),
        )
    except TimeoutError:
        said = {}
    if said is None:
        return None
    if "done" in said:
        return str(said["done"])
    if "failed" not in said:
        if (workspace / args["output"]).exists():
            raise UncertainOutcomeError(contract.FILES["written"]["uncertain"])
        return None  # nothing was made, so it is done again
    if said["failed"] == "cancelled":
        raise OperationRefusedError(CHANGED)
    raise ValueError(contract.TEXTS["document"]["unverified"])
