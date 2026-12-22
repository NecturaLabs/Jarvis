"""`pc_screenshot`: a picture of the screen, a workspace or one window, saved and copied.

`grim` takes the picture: the whole screen as it shows now, or one window by its Hyprland id
(`grim -T`), which works for a window on a workspace that is not on screen, so the owner's
view never changes. A workspace on screen is taken as its monitor shows it; one that is not
(or one a special workspace covers) is made from its windows, each captured on its own at full
resolution and laid where it sits (no wallpaper or bar). Capturing only reads frames: no window
is moved, resized or focused. Only the owner's own request takes one, or a request heard in PC
audio while the owner's grant is on (`Request.may_act_for_owner`); without the grant it is refused.

The picture is saved as a PNG where Omarchy saves screenshots, named as Omarchy names them, and
copied to the clipboard (`wl-copy`); the chat also shows it. The model is told what was taken;
where it can see pictures the agent shows it the picture in the next message, as outside data
(`Result.look`), else the result says it cannot see it.
"""

import contextlib
import io
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from PIL import Image, UnidentifiedImageError

from jarvis import contract
from jarvis.operations import Operation, OperationError, Result, current_request
from jarvis.pictures import SHOWN_SIDE, PictureError, prepare
from jarvis.policy import Origin
from jarvis_host.pc.apps import BACKGROUND, SPECIAL, WORKSPACES
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.windows import MAX_LISTED, STABLE_ID, Monitor, Win, WindowOps, shown, where

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.pictures import Picture, PictureCache

log = logging.getLogger(__name__)

_LIMITS: Final = contract.DESKTOP["limits"]
_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["screenshot"]
GRIM_TIMEOUT_S: Final[int] = _LIMITS["capture_s"]
COPY_TIMEOUT_S: Final[int] = _LIMITS["copy_s"]
MAX_PICTURE_BYTES = 64 * 1024 * 1024  # four 4K monitors as PNG fit well within this
MAX_PIXELS: Final[int] = _LIMITS["pixels"]
KINDS = ("screen", "workspace", "window", "active_window")
_BACKDROP: Final = tuple(contract.DESKTOP["backdrop"])


class CaptureError(Exception):
    """The picture could not be taken; the message says why in plain words."""


def grim(args: list[str]) -> bytes:
    """Return the PNG `grim` writes with `args` (fixed options only).

    Raises:
        CaptureError: grim is missing, failed or did not finish in time.
    """
    import subprocess  # ruff: ignore[import-outside-top-level] - only a capture needs it; building the app must not load it

    try:
        done = subprocess.run(
            ["grim", "-t", "png", *args, "-"],
            capture_output=True,
            timeout=GRIM_TIMEOUT_S,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CaptureError(_SAID["missing"]) from exc
    except subprocess.TimeoutExpired as exc:
        raise CaptureError(_SAID["slow"].format(seconds=GRIM_TIMEOUT_S)) from exc
    if done.returncode != 0 or not done.stdout:
        log.warning("grim failed: exit %s, %d bytes", done.returncode, len(done.stdout))
        raise CaptureError(_SAID["error"])
    if len(done.stdout) > MAX_PICTURE_BYTES:
        raise CaptureError(_SAID["large"])
    return done.stdout


def wl_copy(data: bytes) -> bool:
    """Put the PNG `data` on the clipboard with `wl-copy`; True when it took it."""
    import subprocess  # ruff: ignore[import-outside-top-level] - only a copy needs it; building the app must not load it

    try:
        done = subprocess.run(
            ["wl-copy", "--type", "image/png"],
            input=data,
            stdout=subprocess.DEVNULL,  # wl-copy stays behind to serve the clipboard: no pipes
            stderr=subprocess.DEVNULL,
            timeout=COPY_TIMEOUT_S,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return done.returncode == 0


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


def _refuse_large(width: int, height: int) -> None:
    """Refuse a picture of more pixels, or a longer side, than one may have.

    Raises:
        CaptureError: it is too large.
    """
    if max(width, height) > _LIMITS["side"] or width * height > MAX_PIXELS:
        raise CaptureError(_SAID["large"])


def _decoded(data: bytes) -> Image.Image:
    """Return grim's PNG, decoded after its size was checked.

    Raises:
        CaptureError: not a PNG, too many pixels, or broken.
    """
    unreadable = _SAID["unreadable"]
    try:
        image = Image.open(io.BytesIO(data), formats=["PNG"])
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise CaptureError(unreadable) from exc
    width, height = image.size
    _refuse_large(width, height)
    try:
        image.load()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise CaptureError(unreadable) from exc
    return image


@dataclass(frozen=True, slots=True)
class Taken:
    """A screenshot that was saved, and whether it was copied too."""

    path: Path
    what: str
    names_program: bool  # `what` holds a program's own words
    copied: bool
    data: bytes


class ScreenshotOps:
    """Builds `pc_screenshot` over the window tools, grim and the clipboard."""

    def __init__(  # ruff: ignore[too-many-parameters] - the readers and writers, each replaceable in tests
        self,
        windows: WindowOps,
        folder: Path,
        *,
        shown_pictures: PictureCache | None = None,
        capture: Callable[[list[str]], bytes] = grim,
        copy: Callable[[bytes], bool] = wl_copy,
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    ) -> None:
        """Save into `folder`; show in the chat through `shown_pictures` when there is one."""
        super().__init__()
        self._windows = windows
        self._folder = folder
        self._shown = shown_pictures
        self._capture = capture
        self._copy = copy
        self._now = now

    def _window(self, window: Win) -> bytes:
        if not STABLE_ID.fullmatch(window.stable):
            raise CaptureError(_SAID["no_window"])
        return self._capture(["-T", window.stable])

    def _workspace(self, workspace: str, monitors: list[Monitor], windows: list[Win]) -> bytes:
        """Return the workspace as its monitor shows it, or made from its windows.

        Raises:
            CaptureError: no window is open there, its monitor is unknown, or grim failed.
        """
        on = [w for w in windows if w.workspace == workspace]
        # As shown: its own special workspace, or a regular one no special workspace covers.
        showing = next(
            (
                m
                for m in monitors
                if workspace == m.special or (workspace == m.workspace and not m.special)
            ),
            None,
        )
        if showing is not None:
            return self._capture(["-o", showing.name])
        if not on:
            raise CaptureError(_SAID["empty"].format(place=where(workspace)))
        screen = next((m for m in monitors if m.id == on[0].monitor), None)
        if screen is None:
            raise CaptureError(_SAID["no_screen"])
        scale = screen.scale  # windows are captured in pixels, laid out in layout units
        width, height = round(screen.width * scale), round(screen.height * scale)
        _refuse_large(width, height)
        canvas = Image.new("RGB", (width, height), _BACKDROP)
        # Tiled windows first, floating ones over them, a fullscreen one over everything.
        for window in sorted(on, key=lambda w: (w.fullscreen, w.floating)):
            picture = _decoded(self._window(window)).convert("RGB")
            size = (max(round(window.width * scale), 1), max(round(window.height * scale), 1))
            _refuse_large(*size)
            at = (round((window.x - screen.x) * scale), round((window.y - screen.y) * scale))
            canvas.paste(picture.resize(size), at)
        buffer = io.BytesIO()
        canvas.save(buffer, "PNG")
        return buffer.getvalue()

    @staticmethod
    def place(args: dict[str, Any]) -> str:
        """Return how a picture of the screen or a workspace is called."""
        if args["of"] == "screen":
            return _SAID["screen"]
        named = args["workspace"]
        return _SAID["windows"].format(place=where(SPECIAL if named == BACKGROUND else str(named)))

    def _take(self, args: dict[str, Any]) -> tuple[bytes, str, bool]:
        """Return the picture, what it is of in words, and whether those words name a program.

        Raises:
            OperationError: no workspace or window named, or the window is not one listed.
        """
        kind = str(args["of"])
        if kind == "screen":
            return self._capture([]), self.place(args), False
        desktop = self._windows.desktop
        if kind == "workspace":
            wanted = args.get("workspace")
            if wanted is None:
                raise OperationError(_SAID["which_workspace"])
            workspace = SPECIAL if wanted == BACKGROUND else str(wanted)
            data = self._workspace(workspace, desktop.monitors(), desktop.windows())
            return data, self.place(args), False
        if kind == "window":
            if args.get("window") is None:
                raise OperationError(_SAID["which_window"])
            window, _ = self._windows.now(self._windows.listed(int(args["window"])))
        else:
            window = next((w for w in desktop.windows() if w.focused), None)
            if window is None:
                raise OperationError(_SAID["no_focus"])
        visible = "" if shown(window, desktop.monitors()) else f", {where(window.workspace)}"
        return self._window(window), _SAID["window"].format(app=window.app, place=visible), True

    def capture(self, kind: str, *, workspace: str = "", window: Win | None = None) -> bytes:
        """Return the raw PNG of the screen, a workspace or one window for a watch to hash.

        The same capture as `pc_screenshot`, for a screen watch: only `grim` reads frames (a
        window by `-T`, a monitor by `-o`), so nothing is focused, moved or resized.

        Raises:
            CaptureError: nothing to capture, or `grim` failed.
        """
        if kind == "window":
            if window is None:
                msg = "no window to capture"
                raise CaptureError(msg)
            data = self._window(window)
        elif kind == "workspace":
            desktop = self._windows.desktop
            data = self._workspace(workspace, desktop.monitors(), desktop.windows())
        else:
            data = self._capture([])
        return data

    def _save(self, data: bytes) -> Path:
        self._folder.mkdir(parents=True, exist_ok=True)
        stamp = self.stamp()
        for n in range(1, _LIMITS["names"] + 1):
            path = self._folder / f"screenshot-{stamp}{'' if n == 1 else f'-{n}'}.png"
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            return path
        raise OperationError(_SAID["too_many"])

    def stamp(self) -> str:
        """Return the time a new picture is named after, as Omarchy names them."""
        return self._now().strftime("%Y-%m-%d_%H-%M-%S")

    def screenshot(self, args: dict[str, Any]) -> Result:
        """Take the picture, save it, copy it and show it in the chat; say where it went."""
        request = current_request()
        refuse_unless_owner(request, _SAID["action"], allow_delegated=True, allow_scheduled=True)
        return self._shown_result(self.take(args))

    def take(self, args: dict[str, Any]) -> Taken:
        """Take the picture, save it and copy it.

        Raises:
            OperationError: the picture could not be taken, read or saved.
        """
        try:
            data, what, names_program = self._take(args)
            _decoded(data)
        except CaptureError as exc:
            raise OperationError(_SAID["failed"].format(why=exc)) from exc
        try:
            path = self._save(data)
        except OSError as exc:
            log.warning("the screenshot could not be saved: %s", exc)
            raise OperationError(_SAID["unsaved"]) from exc
        return Taken(path, what, names_program, self._copy(data), data)

    def _shown_result(self, taken: Taken) -> Result:
        """Show the picture in the chat and to the model, and say where it went."""
        data, path, what = taken.data, taken.path, taken.what
        look: Picture | None = None
        with contextlib.suppress(PictureError):  # saved and copied all the same
            look = prepare(data, path.name)
        picture = ""
        if self._shown is not None:
            with contextlib.suppress(PictureError, OSError):  # saved and copied all the same
                picture = str(self._shown.keep(prepare(data, path.name, max_side=SHOWN_SIDE)))
        also = "saved and copied to the clipboard" if taken.copied else "saved, but not copied"
        text = (
            f"Took a screenshot of {what}: {also}."
            + (" It shows in the chat." if picture else "")
            + ("" if look is not None else " The picture could not be attached for you.")
        )
        spoken = (
            ""
            if taken.names_program
            else f"Took a screenshot of {what}; it's in {path.parent.name}"
            + (" and on the clipboard." if taken.copied else ".")
        )
        return Result(
            text,
            Origin.PROCESS if taken.names_program else Origin.TOOL_STATUS,
            spoken=spoken,
            picture=picture,
            caption=f"{what} · {path.name}" if picture else "",
            look=look,
            note=f"The file is {path}: for tools only, never read it out.",
        )

    def operations(self) -> list[Operation]:
        """Return `pc_screenshot`."""
        return [
            Operation(
                "pc_screenshot",
                "Take a screenshot: the screen, a workspace (even off screen), a window "
                "pc_windows listed, or the focused one. It is saved and copied to the clipboard.",
                {
                    "type": "object",
                    "properties": {
                        "of": {
                            "type": "string",
                            "enum": list(KINDS),
                            "description": "What to take: the whole screen, one workspace, one "
                            "window from pc_windows, or the focused window.",
                        },
                        "workspace": {
                            "type": "string",
                            "enum": [*WORKSPACES, BACKGROUND],
                            "description": "The workspace to take; only for of=workspace.",
                        },
                        "window": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_LISTED,
                            "description": "A number pc_windows listed in this request; only "
                            "for of=window.",
                        },
                    },
                    "required": ["of"],
                    "additionalProperties": False,
                },
                self.screenshot,
                spoken_summary=lambda a: f"take a screenshot of the {a.get('of', 'screen')}",
            ),
        ]
