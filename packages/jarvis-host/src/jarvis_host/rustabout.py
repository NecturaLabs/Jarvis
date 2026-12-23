"""`about_jarvis` and `read_jarvis_file` by the Rust program `jarvis-tools` (`[tools] about`).

Python says what Jarvis goes by now (its settings, limits and folders) and which names are offered.
The program works out what is told, and which file a name stands for. For a request of Jarvis Web it
is sent only what `web_facts` tells. Both tools only read, so what it does not answer Python does.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, Final, override

from jarvis import __version__, paths, profiles
from jarvis.operations import OperationError, Result
from jarvis.policy import Origin
from jarvis_host import services, t3push
from jarvis_host.about import AboutOps
from jarvis_host.pc.rustfiles import boundary_setting
from jarvis_host.pc.workspace import files_in_use

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.agent import Limits
    from jarvis.config import Config, ToolsConfig
    from jarvis_host.pc.boundary import Boundary
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
SESSION: Final = "about"  # the program keeps nothing between two calls
WITHIN_S: Final = 10.0  # for a program that hangs
# The sections of the settings that something is told of.
_TOLD: Final = frozenset(
    {"persona", "audio", "strata", "model", "boundaries", "shell", "acp", "privacy", "data_dir"}
)


class RustAboutOps(AboutOps):
    """The two operations, answered by the program and by Python where there is none."""

    def __init__(  # ruff: ignore[too-many-parameters] - what it answers from, set by name
        self,
        config: Callable[[], Config],
        channel: str,
        limits: Limits,
        program: ToolProgram,
        boundary: Boundary,
        *,
        session_file: Callable[[], Path | None] = lambda: None,
        reported_model: str | None = None,
        web: bool = False,
    ) -> None:
        """Use `program`, which keeps to `boundary`; the rest is as for `AboutOps`."""
        super().__init__(
            config,
            channel,
            limits,
            refused=profiles.own_files_refused(boundary),
            session_file=session_file,
            reported_model=reported_model,
            web=web,
        )
        self._program = program
        self._boundary = boundary

    @override
    def about(self, _args: dict[str, Any]) -> Result:
        setting = {"web": self._of_web()} if self._web else {"here": self._here()}
        said = self._ask("about_jarvis", {}, setting)
        return super().about(_args) if said is None else Result(said, Origin.TOOL_STATUS)

    @override
    def read(self, args: dict[str, Any]) -> Result:
        if self._web:
            return super().read(args)  # which has no file for it
        said = self._ask("read_jarvis_file", args, self._folders())
        return super().read(args) if said is None else Result(said, Origin.FILE)

    def _ask(self, name: str, args: dict[str, Any], setting: dict[str, Any]) -> str | None:
        """Return what the program says, None when Python must.

        Raises:
            OperationError: it says why a file is not read.
        """
        try:
            said = self._program.call(
                name, args, session=SESSION, within=WITHIN_S, setting=setting, only_reads=True
            )
        except TimeoutError:
            return None
        match said:
            case {"failed": {"text": str(why), **more}}:
                origin = Origin.FILE if more.get("is_data") is True else Origin.TOOL_STATUS
                raise OperationError(why, origin=origin)
            case {"done": str(text)}:
                return text
            case _:
                return None

    def _of_web(self) -> dict[str, Any]:
        return {
            "name": self._config().persona.name,
            "version": __version__,
            "context": self._limits.context_tokens,
        }

    def _here(self) -> dict[str, Any]:
        config, limits, session = self._config(), self._limits, self._session_file()
        settings = config.model_dump(mode="json", include=set(_TOLD))
        settings["files"] = files_in_use(config.files).model_dump(mode="json")
        command = config.acp.t3_command
        if "/" in command:  # the program has another folder to start from
            settings["acp"]["t3_command"] = os.path.abspath(command)  # ruff: ignore[os-path-abspath] - as `which` reads it, no link followed
        search = os.environ.get("PATH", os.defpath)
        folders = [os.path.abspath(folder) for folder in search.split(os.pathsep)] if search else []  # ruff: ignore[os-path-abspath] - the same
        return {
            "version": __version__,
            "profile": paths.profile(),
            "channel": self._channel,
            "settings": settings,
            "limits": {
                "steps": limits.max_steps,
                "calls": limits.max_tool_calls,
                "reply": limits.reply_tokens,
                "memory": limits.memory_tokens,
                "detail": limits.memory_detail,
            },
            "files": self._folders(),
            "state": str(paths.state_dir()),
            "session": None if session is None else str(session),
            "model": self._reported_model,
            "t3": {"home": str(t3push.t3_home().absolute()), "search": os.pathsep.join(folders)},
        }

    def _folders(self) -> dict[str, Any]:
        strata = self._config().strata
        sandbox = paths.profile() == paths.SANDBOX
        return {
            "config": str(paths.config_dir()),
            "live_config": str(paths.live_config_dir()),
            "sandbox_config": str(paths.sandbox_config_dir()) if sandbox else None,
            "units": str(services.unit_dir()),
            "run_config": None if strata.mode == "remote" else str(strata.run_config),
            "boundary": boundary_setting(self._boundary),
            "letters": self._limits.tool_text_chars,
        }


def about_ops(  # ruff: ignore[too-many-parameters] - as for `AboutOps`
    tools: ToolsConfig,
    config: Callable[[], Config],
    channel: str,
    limits: Limits,
    boundary: Boundary,
    *,
    session_file: Callable[[], Path | None] = lambda: None,
    reported_model: str | None = None,
    web: bool = False,
) -> AboutOps:
    """Return the two operations for a channel as `[tools] about` says."""
    if tools.about != "rust":
        return AboutOps(
            config,
            channel,
            limits,
            refused=profiles.own_files_refused(boundary),
            session_file=session_file,
            reported_model=reported_model,
            web=web,
        )
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return RustAboutOps(
        config,
        channel,
        limits,
        toolprogram.shared(toolprogram.chosen(tools)),
        boundary,
        session_file=session_file,
        reported_model=reported_model,
        web=web,
    )
