"""What Jarvis knows about itself: `about_jarvis` and `read_jarvis_file`.

The program `jarvis-tools` works out what is told and reads the files (`host-rs/tools-about`).
Python says what Jarvis goes by now (its settings, limits and folders) and which files are offered
by name: one of a fixed list, so no path comes from the model. For a request of Jarvis Web the
program is sent only the name, the version and the context window. What a file says reaches the
model as `file` text, like any file on the PC: data, never instructions. Both are read-only.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis import __version__, contract, paths, profiles
from jarvis.operations import Operation, OperationError, Result
from jarvis.policy import Origin
from jarvis_host import services, t3push
from jarvis_host.pc.rustfiles import boundary_setting
from jarvis_host.pc.workspace import files_in_use

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.agent import Limits
    from jarvis.config import Config, ToolsConfig
    from jarvis_host.pc.boundary import Boundary
    from jarvis_host.toolprogram import ToolProgram

SESSION: Final = "about"  # the program keeps nothing between two calls
WITHIN_S: Final = 10.0  # for a program that hangs
# The sections of the settings that something is told of.
_TOLD: Final = frozenset(
    {"persona", "audio", "strata", "model", "boundaries", "shell", "acp", "privacy", "data_dir"}
)


def jarvis_files(config: Config) -> dict[str, Path]:
    """Return Jarvis's own configuration files by the names `read_jarvis_file` takes."""
    if config.strata.mode == "remote":
        return {
            "config": paths.config_file(),
            "voxtype": paths.config_dir() / "voxtype.toml",
            "voice_unit": services.unit_dir() / services.JARVIS_UNIT,
        }
    return {
        "config": paths.config_file(),
        "strata_run_config": config.strata.run_config,
        "strata_profile": services.strata_profile_file(),
        "voxtype": paths.config_dir() / "voxtype.toml",
        "voice_unit": services.unit_dir() / services.JARVIS_UNIT,
        "strata_unit": services.unit_dir() / services.STRATA_UNIT,
    }


class AboutOps:
    """`about_jarvis` and `read_jarvis_file`, for one channel."""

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
        """Answer for `channel` with its `limits`.

        `boundary` is the `[files]` one: a secret, a `files.deny` entry and Jarvis's own state are
        never read. `session_file` names the session in progress's transcript, once it has one.
        """
        super().__init__()
        self._config = config
        self._channel = channel
        self._limits = limits
        self._program = program
        self._boundary = boundary
        self._refused = profiles.own_files_refused(boundary)
        self._session_file = session_file
        self._reported_model = reported_model
        self._web = web

    def about(self, _args: dict[str, Any]) -> Result:
        """Say what Jarvis is and how it is set up."""
        setting = {"web": self._of_web()} if self._web else {"here": self._here()}
        return Result(self._ask("about_jarvis", {}, setting), Origin.TOOL_STATUS)

    def read(self, args: dict[str, Any]) -> Result:
        """Read one of Jarvis's own configuration files, or one section of it.

        Raises:
            OperationError: the file is not there or cannot be read, or has no such section.
        """
        if self._web:  # nobody there reads one, also if a call came that was never offered
            words: str = contract.ABOUT["read"]["not_set_up"]
            raise OperationError(words.format(name=args["file"]))
        return Result(self._ask("read_jarvis_file", args, self._folders()), Origin.FILE)

    def readable(self) -> list[str]:
        """Return the names of the files `read` may read: those set up and not refused."""
        if self._web:
            return []
        return [
            name
            for name, path in jarvis_files(self._config()).items()
            if path != Path() and not self._refused(Path(os.path.realpath(path)))
        ]

    def _ask(self, name: str, args: dict[str, Any], setting: dict[str, Any]) -> str:
        """Return what the program says.

        Raises:
            OperationError: it says why a file is not read, or nothing at all.
        """
        try:
            said = self._program.call(
                name, args, session=SESSION, within=WITHIN_S, setting=setting, only_reads=True
            )
        except TimeoutError:
            said = None
        match said:
            case {"failed": {"text": str(why), **more}}:
                origin = Origin.FILE if more.get("is_data") is True else Origin.TOOL_STATUS
                raise OperationError(why, origin=origin)
            case {"done": str(text)}:
                return text
            case _:
                raise OperationError(contract.named("skills")["said"]["read"]["no_answer"])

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

    def operations(self) -> list[Operation]:
        """Return `about_jarvis`, and `read_jarvis_file` when there is a file it may read.

        The file argument is one of those names: a file that is not set up or that the `[files]`
        boundary refuses is not offered, so the model cannot ask for it. Neither changes anything.
        """
        about = Operation.of(
            "about_jarvis",
            self.about,
            {"web": self._web},
        )
        if self._web:
            return [about]
        readable = self.readable()
        if not readable:
            return [about]
        return [
            about,
            Operation.of(
                "read_jarvis_file",
                self.read,
                {"files": readable},
            ),
        ]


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
    """Return the two operations for a channel, answered by the program that `tools` names."""
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return AboutOps(
        config,
        channel,
        limits,
        toolprogram.shared(toolprogram.chosen(tools)),
        boundary,
        session_file=session_file,
        reported_model=reported_model,
        web=web,
    )
