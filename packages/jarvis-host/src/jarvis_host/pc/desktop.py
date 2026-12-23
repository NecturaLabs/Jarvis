"""What the tools of the desktop have in common: how they ask `jarvis-tools`, and what it is told.

The Rust program does the work (ADR 0072): it asks Hyprland, reads which programs are installed, and
runs what takes a picture, changes the volume or tells a media player something. It is told with
each call where to look, and keeps nothing between two calls. Without it none of these tools works.
Python keeps what each operation is, whose request it is and what a request was shown.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from pydantic import BaseModel, TypeAdapter, ValidationError

from jarvis import contract
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

log = logging.getLogger(__name__)

WORKSPACES = tuple(str(number) for number in range(1, contract.DESKTOP["workspaces"] + 1))
BACKGROUND = "background"
SPECIAL: Final[str] = contract.DESKTOP["background"]  # a special workspace, shown only when toggled
_PLACE: Final[dict[str, str]] = contract.DESKTOP["said"]["place"]

SESSION: Final = "desktop"  # the program keeps nothing between two calls
# How long a program that hangs is waited for. What leaves something behind has less than that to
# begin it, so that the program says by itself that it is too late.
WITHIN_S: Final[dict[str, float]] = contract.DESKTOP["calls"]["within_s"]
BEGIN_S: Final[float] = contract.DESKTOP["calls"]["begin_s"]
LOST: Final[str] = contract.DESKTOP["calls"]["lost"]
# What the programs that take and copy a picture need to find the screen.
SCREEN: Final = ("PATH", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "TMPDIR")
# What those that talk to the sound server, the media players and systemd need to find them.
SOUND: Final = (
    "PATH",
    "XDG_RUNTIME_DIR",
    "PIPEWIRE_RUNTIME_DIR",
    "PIPEWIRE_REMOTE",
    "DBUS_SESSION_BUS_ADDRESS",
)
SESSION_BUS: Final = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")

type Identity = tuple[str, str, str, int]  # the fields of a `spawned.WindowId`


class Failed(BaseModel):
    """Why the program did not do it, and what it knew by then."""

    kind: Literal["operation", "refused", "stopped", "uncertain"]
    text: str
    note: str
    outside: bool  # `text` holds a program's own words
    open: list[Identity] | None  # every window, when they were read before it failed

    def error(
        self, whose: Origin = Origin.TOOL_STATUS
    ) -> OperationError | OperationStoppedError | UncertainOutcomeError:
        """Return the error for it. `whose` words the summary of the call has."""
        if self.kind == "stopped":
            return OperationStoppedError(self.text)
        if self.kind == "uncertain":
            return UncertainOutcomeError(self.text, origin=whose)
        kind = OperationRefusedError if self.kind == "refused" else OperationError
        origin = Origin.PROCESS if self.outside else Origin.TOOL_STATUS
        return kind(self.text, origin=origin, note=self.note)


class Call[T: BaseModel]:
    """One call to the program, by its name and the form that its answer has."""

    def __init__(self, name: str, form: type[T]) -> None:
        """Ask for `name`, and read the answer as a `form`."""
        super().__init__()
        self.name = name
        self._form: TypeAdapter[T] = TypeAdapter(form)

    def look(
        self, program: ToolProgram, args: dict[str, Any], setting: dict[str, Any], missing: str
    ) -> T | Failed:
        """Return what the program found, for a call that only reads.

        Raises:
            OperationError: `missing`, there is no answer that can be read.
        """
        said: object = None
        with contextlib.suppress(TimeoutError):
            said = program.call(
                self.name, args, session=SESSION, within=WITHIN_S[self.name], setting=setting
            )
        if (answer := self._read(said)) is None:
            raise OperationError(missing)
        return answer

    def act(
        self,
        program: ToolProgram,
        args: dict[str, Any],
        setting: dict[str, Any],
        missing: str,
        *,
        whose: Origin = Origin.TOOL_STATUS,
    ) -> T | Failed:
        """Return what came of a call that leaves something behind, unless the request ended.

        `whose` words the summary of the call has, for when nobody knows what came of it.

        Raises:
            OperationError: `missing`, the program never had the call.
            UncertainOutcomeError: it had the call, and gave no answer that can be read. It may have
                done it, so nobody does it again.
        """
        request = current_request()
        try:
            said = program.call(
                self.name,
                args,
                session=SESSION,
                within=WITHIN_S[self.name],
                setting={"until": until(BEGIN_S), **setting},
                stopped=None if request is None else request.cancelled,
            )
        except TimeoutError as exc:
            raise UncertainOutcomeError(LOST, origin=whose) from exc
        if said is None:
            raise OperationError(missing)
        if (answer := self._read(said)) is None:
            raise UncertainOutcomeError(LOST, origin=whose)
        return answer

    def _read(self, said: object) -> T | Failed | None:
        """Return the program's answer, or None for one in another form.

        What is wrong with it is not said: that may hold a window's title.
        """
        if not isinstance(said, dict):
            return None
        answer = cast("dict[str, object]", said)
        with contextlib.suppress(ValidationError):
            if "failed" in answer:
                return Failed.model_validate(answer["failed"])
            return self._form.validate_python(answer.get("done"))
        if answer:
            log.warning("an answer of jarvis-tools to %s has another form", self.name)
        return None


def found[T: BaseModel](answer: T | Failed, whose: Origin = Origin.TOOL_STATUS) -> T:
    """Return what the program did; what it did not do is raised.

    `whose` words the summary of the call has.
    """
    if isinstance(answer, Failed):
        raise answer.error(whose)
    return answer


def shared(tools: ToolsConfig) -> ToolProgram:
    """Return the program that the settings name."""
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools))


def where(workspace: str) -> str:
    """Return a workspace in words: "on workspace 2" or "in the background"."""
    if workspace in {SPECIAL, BACKGROUND}:
        return _PLACE["background"]
    return _PLACE["workspace"].format(workspace=workspace)


def unanswered(who: str) -> str:
    """Return what is said of the sound server or the players when the program was not there."""
    said = contract.DESKTOP["said"]["control"]
    return said["missing"].format(who=said[who])


def until(seconds: float) -> float:
    """Return when that is, by the clock that also runs while the PC sleeps."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) + seconds


def caller() -> dict[str, Any] | None:
    """Return whose request this is. The program refuses by itself what is not the owner's."""
    request = current_request()
    if request is None:
        return None
    return {
        "foreign": request.foreign,
        "delegated": request.delegated,
        "sandboxed": request.sandboxed,
        "noted": request.noted,
        "scheduled": request.scheduled,
        "overlap": request.pc_overlap,
    }


def environment(names: tuple[str, ...]) -> dict[str, str]:
    """Return these of Jarvis's own variables, for a program that is run."""
    return {name: os.environ[name] for name in names if name in os.environ}


def hyprland_socket() -> str | None:
    """Return this session's Hyprland socket, None when Jarvis runs outside Hyprland."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if not runtime or not signature or "/" in signature or signature in {".", ".."}:
        return None
    return str(Path(runtime) / "hypr" / signature / ".socket.sock")


def application_dirs(environ: Mapping[str, str] = os.environ) -> list[Path]:
    """Return the folders desktop entries live in, the owner's own first (XDG Base Directory)."""
    home = Path(environ.get("HOME") or Path.home())
    data_home = Path(environ.get("XDG_DATA_HOME") or home / ".local/share")
    data_dirs = (environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    return [data_home / "applications", *(Path(d) / "applications" for d in data_dirs if d)]


def steam_roots(environ: Mapping[str, str] = os.environ) -> list[Path]:
    """Return where Steam keeps its files on Linux: its data folder, and the `~/.steam` link."""
    home = Path(environ.get("HOME") or Path.home())
    data_home = Path(environ.get("XDG_DATA_HOME") or home / ".local/share")
    return [data_home / "Steam", home / ".steam" / "steam"]


def folders() -> dict[str, list[str]]:
    """Return where installed programs and Steam's games are listed, for a call's setting."""
    return {
        "entries": [str(folder.absolute()) for folder in application_dirs()],
        "steam": [str(root.absolute()) for root in steam_roots()],
    }
