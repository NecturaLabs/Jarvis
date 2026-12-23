"""What Jarvis Web's requests are answered with: the Rust engine, its tools and the workspaces.

`jarvis-web` runs a request (`turn_front.py`, ADR 0073). Without it, or without an engine that can
be used, no request is answered: the chat then says that Jarvis is under maintenance.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NoReturn

from jarvis import config
from jarvis.model import ModelError
from jarvis_host import enginelink, hostprogram, toolprogram

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis_host.webchat.sandbox import Sandbox
    from jarvis_host.webchat.workspaces import Workspaces

log = logging.getLogger(__name__)


@dataclass(slots=True)
class _Program:
    """The engine's file as it was last looked at, if it was, and why it cannot be used, or ""."""

    file: tuple[int, ...] = ()
    why: str = ""


@dataclass(frozen=True, slots=True)
class EngineSandbox:
    """The engine at `program`, in the workspaces and with the settings of `setup`."""

    setup: Sandbox
    program: Path
    tools: config.ToolsConfig = field(default_factory=config.ToolsConfig.without_program)
    looked: _Program = field(default_factory=_Program, init=False)

    @property
    def workspaces(self) -> Workspaces:
        """The workspaces of the profiles, as the chat service asks for them."""
        return self.setup.workspaces

    @staticmethod
    def reply(*_asked: object, **_more: object) -> NoReturn:
        """Answer nothing: only `jarvis-web` runs a request, and it does not run.

        Raises:
            ModelError: always.
        """
        msg = "Jarvis Web's front program does not run."
        raise ModelError(msg)

    def tool_program(self) -> Path | None:
        """Return the program for the tools, or None when there is none that can be used.

        Pages of reports need it whatever the settings say. It is checked here, for its sandbox has
        no sources to compare it with.
        """
        path = toolprogram.chosen(self.tools)
        if why := toolprogram.problem(path):
            shown = hostprogram.nameless(why, path)
            log.warning("Jarvis Web's tools have no Rust program: %s.", shown)
            return None
        return path

    def usable(self) -> bool:
        """Whether the engine can be started. Nothing else decides it, at the start or later.

        One that fits is looked at again when its file has changed, any other each time.
        """
        file = hostprogram.as_it_is(self.program)
        if not file or self.looked.why or file != self.looked.file:
            why = enginelink.problem(self.program)
            if why and why != self.looked.why:
                shown = hostprogram.nameless(why, self.program)
                log.error("Jarvis Web answers nobody: %s.", shown)
            self.looked.file, self.looked.why = file, why
        return not self.looked.why
