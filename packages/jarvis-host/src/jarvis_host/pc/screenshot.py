"""`pc_screenshot`: a picture of the screen, a workspace or one window, saved and copied.

`jarvis-tools` takes the picture with `grim` (`host-rs/tools-desktop/src/screenshot.rs`): the whole
screen as it shows now, or one window by its Hyprland id, which works for a window on a workspace
that is not on screen, so the owner's view never changes. No window is moved, resized or focused.
Only the owner's own request takes one, or a request heard in PC audio while the owner's grant is on
(`Request.may_act_for_owner`); without the grant it is refused.

The program saves the picture as a PNG where Omarchy saves screenshots, named as Omarchy names them,
and copies it to the clipboard. Python shows it in the chat. The model is told what was taken; where
it can see pictures the agent shows it the picture in the next message, as outside data
(`Result.look`), else the result says it cannot see it.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel

from jarvis import contract
from jarvis.operations import (
    Operation,
    OperationError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.pictures import SHOWN_SIDE, PictureError, prepare
from jarvis.policy import Origin
from jarvis_host.pc import desktop
from jarvis_host.pc.desktop import WORKSPACES, where
from jarvis_host.pc.ownerrequest import refuse_unless_owner

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.config_tools import ToolsConfig
    from jarvis.pictures import Picture, PictureCache
    from jarvis_host.pc.windows import WindowOps
    from jarvis_host.toolprogram import ToolProgram

_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["screenshot"]
MAX_PICTURE_BYTES = 64 * 1024 * 1024  # four 4K monitors as PNG fit well within this
BEGIN_S: Final = 30.0  # how long a picture may take to begin


class _Taken(BaseModel):
    """A screenshot that the program saved."""

    path: str
    what: str
    copied: bool
    open: list[desktop.Identity] | None  # every window, when a listed one was taken


_TAKES: Final = desktop.Call("pc_screenshot", _Taken)


def folders(home: Path, env: Mapping[str, str]) -> tuple[Path, ...]:
    """Return where Omarchy saves screenshots (its setting first), then the Pictures folder."""
    chosen = [env.get(name, "") for name in ("OMASNAP_SCREENSHOT_DIR", "OMARCHY_SCREENSHOT_DIR")]
    found = [Path(value).expanduser() for value in chosen if value]
    found = [path for path in found if path.is_absolute()]  # a relative one would follow the cwd
    found += [home / "Pictures" / "Screenshots", home / "Pictures"]
    return tuple(dict.fromkeys(found))


def save_folder(home: Path, env: Mapping[str, str]) -> Path:
    """Return the folder a new screenshot goes in: Omarchy's setting, else Pictures/Screenshots."""
    return folders(home, env)[0]


class ScreenshotOps:
    """`pc_screenshot`, whose picture the program takes, saves and copies."""

    def __init__(
        self,
        program: ToolProgram,
        windows: WindowOps,
        folder: Path,
        *,
        shown_pictures: PictureCache | None = None,
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    ) -> None:
        """Save into `folder`; show in the chat through `shown_pictures` when there is one."""
        super().__init__()
        self._program = program
        self._windows = windows
        self._folder = folder
        self._shown = shown_pictures
        self._now = now

    def screenshot(self, args: dict[str, Any]) -> Result:
        """Take the picture, save it, copy it and show it in the chat; say where it went.

        Raises:
            OperationError: the picture could not be taken or saved.
            UncertainOutcomeError: another picture than the one asked for was named.
        """
        request = current_request()
        refuse_unless_owner(request, _SAID["action"], allow_delegated=True, allow_scheduled=True)
        stamp = self._now().strftime("%Y-%m-%d_%H-%M-%S")  # as Omarchy names them
        folder = self._folder.absolute()
        setting = {
            "caller": desktop.caller(),
            "socket": desktop.hyprland_socket(),
            "folder": str(folder),
            "environment": desktop.environment(desktop.SCREEN),
            "largest": MAX_PICTURE_BYTES,
            "until": desktop.until(BEGIN_S),
        }
        missing = _SAID["failed"].format(why=_SAID["error"])
        done = _TAKES.act(self._program, self._asked(args, stamp), setting, missing)
        self._windows.keep_open(done.open)
        taken = desktop.found(done)
        path = Path(taken.path)
        if path.parent != folder or not _is_named(path.name, stamp):
            raise UncertainOutcomeError(desktop.LOST)
        try:
            data = _saved(path)
        except OSError as exc:
            raise OperationError(_SAID["unsaved"]) from exc
        # A program's own words are not Jarvis's, whatever else the answer says.
        place = _place(args)
        return self._shown_as(data, path, place or taken.what, named=not place, copied=taken.copied)

    def _asked(self, args: dict[str, Any], stamp: str) -> dict[str, Any]:
        """Return what to take, for the program: a window only when one is asked for, as listed."""
        asked = {name: value for name, value in args.items() if name != "window"}
        if args["of"] == "window" and args.get("window") is not None:
            listed = self._windows.listed(int(args["window"])).identity
            asked["window"] = [listed.address, listed.stable, listed.klass, listed.pid]
        return {**asked, "stamp": stamp}

    def _shown_as(self, data: bytes, path: Path, what: str, *, named: bool, copied: bool) -> Result:
        """Show the picture in the chat and to the model, and say where it went.

        `named`: `what` holds a program's own words.
        """
        look: Picture | None = None
        with contextlib.suppress(PictureError):  # saved and copied all the same
            look = prepare(data, path.name)
        picture = ""
        if self._shown is not None:
            with contextlib.suppress(PictureError, OSError):  # saved and copied all the same
                picture = str(self._shown.keep(prepare(data, path.name, max_side=SHOWN_SIDE)))
        also = _SAID["copied" if copied else "not_copied"]
        text = (
            _SAID["taken"].format(shown=what, also=also)
            + (_SAID["in_chat"] if picture else "")
            + ("" if look is not None else _SAID["not_attached"])
        )
        said = _SAID["copied_spoken" if copied else "taken_spoken"]
        return Result(
            text,
            Origin.PROCESS if named else Origin.TOOL_STATUS,
            spoken="" if named else said.format(shown=what, folder=path.parent.name),
            picture=picture,
            caption=_SAID["caption"].format(shown=what, name=path.name) if picture else "",
            look=look,
            note=_SAID["file"].format(path=path),
        )

    def operations(self) -> list[Operation]:
        """Return `pc_screenshot`."""
        return [
            Operation.of(
                "pc_screenshot",
                self.screenshot,
                {"workspaces": WORKSPACES},
            ),
        ]


def screenshot_ops(
    tools: ToolsConfig, windows: WindowOps, folder: Path, shown: PictureCache | None = None
) -> ScreenshotOps:
    """Return `pc_screenshot` with the program that the settings name."""
    return ScreenshotOps(desktop.shared(tools), windows, folder, shown_pictures=shown)


def _place(args: dict[str, Any]) -> str:
    """Return how a picture of the screen or a workspace is called, "" for one of a window."""
    if args["of"] == "screen":
        return _SAID["screen"]
    if args["of"] == "workspace" and args.get("workspace") is not None:
        return _SAID["windows"].format(place=where(str(args["workspace"])))
    return ""


def _is_named(name: str, stamp: str) -> bool:
    """Whether a file has the name of a picture taken at `stamp`."""
    return re.fullmatch(rf"screenshot-{re.escape(stamp)}(-[1-9][0-9]?)?\.png", name) is not None


def _saved(path: Path) -> bytes:
    """Return a saved picture. It waits for no pipe, follows no link and reads no endless file.

    Raises:
        OSError: it cannot be read, or is none of the program's.
    """
    file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(file, "rb") as picture:
        if not stat.S_ISREG(os.fstat(file).st_mode):
            msg = "no regular file"
            raise OSError(msg)
        data = picture.read(MAX_PICTURE_BYTES + 1)
    if len(data) > MAX_PICTURE_BYTES:
        msg = "too large"
        raise OSError(msg)
    return data
