"""`open_app`: open one program the owner asked for, on the workspace the owner chose.

Jarvis never starts a program on its own: only `open_app` does, only one that `[apps]` lists or that
is installed, and only in a request of the owner's own (never one heard in PC audio). Where it opens
is the owner's to say, a workspace from 1 to 10 or the background (Hyprland's special workspace
`jarvis`, out of sight).

`jarvis-tools` finds the program, has Hyprland start it and looks at the windows until it sees it
there (`host-rs/tools-desktop/src/open.rs`). It opens nothing on a workspace that has a fullscreen
game, which can crash when a window joins it. Without it nothing is opened. Python keeps whose
request it is, what PC audio opened, and which refusal a request had already.

`open_url` hands one web address to the owner's default browser. It runs only in the owner's own
request, opens only an address the web tools would read (`WebOps.address`: an address, or a search
result by its number), and opens nothing while a workspace in sight has a fullscreen game, as the
browser's window could open there. Python says which addresses may be opened; the program looks at
the address once more.
"""

from __future__ import annotations

import itertools
import re
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from pydantic import BaseModel

from jarvis import contract
from jarvis.operations import (
    Operation,
    OperationNudgeError,
    OperationRefusedError,
    Request,
    Result,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.pc import desktop
from jarvis_host.pc.desktop import WORKSPACES, where
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.spawned import SPAWNS, CallerSpawns, WindowId

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.config import AppConfig
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

# Where a program opens when the owner named no place.
DEFAULT_WORKSPACE: Final[str] = contract.DESKTOP["default_workspace"]
_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["open"]
_PAGE: Final[dict[str, str]] = contract.DESKTOP["said"]["page"]
STEAM_ONCE: Final = "open_app:steam"  # the refusal that a request gets once
MAX_HOST: Final[int] = contract.DESKTOP["limits"]["site"]  # of a site's name, as it is said
_SITE = re.compile(r"[a-z0-9.-]+")  # a site's name as the question can say it, letter for letter


class _Nudge(BaseModel):
    text: str
    note: str


class _Checked(BaseModel):
    """The program may be opened, once the model has read the nudge, if there is one."""

    nudge: _Nudge | None


class _Opened(BaseModel):
    """What came of opening a program."""

    text: str
    note: str
    spoken: str
    ok: bool
    outside: bool
    opened: list[desktop.Identity]  # its windows, seen where they belong
    since: int  # when it was started, as the kernel counts it


class _Handed(BaseModel):
    text: str


_CHECKS: Final = desktop.Call("check_app", _Checked)
_OPENS: Final = desktop.Call("open_app", _Opened)
_HANDS: Final = desktop.Call("open_url", _Handed)


class AppOps:
    """`open_app`, whose program `jarvis-tools` finds, starts and sees open."""

    def __init__(
        self,
        program: ToolProgram,
        apps: Mapping[str, AppConfig],
        *,
        installed: bool = False,
        spawns: CallerSpawns = SPAWNS,
    ) -> None:
        """Open what `apps` lists, and with `installed` what is installed on this PC as well.

        What a request heard in PC audio opens is noted in `spawns`, so that the same call may
        close it later and nothing else.
        """
        super().__init__()
        self._program = program
        self._apps = dict(apps)
        self._installed = installed
        self._spawns = spawns

    @staticmethod
    def _allowed() -> Request:
        """Return the request, unless it may not open a program."""
        return refuse_unless_owner(
            current_request(), _SAID["action"], allow_delegated=True, allow_scheduled=True
        )

    def _setting(self, request: Request) -> dict[str, Any]:
        return {
            "caller": desktop.caller(),
            "socket": desktop.hyprland_socket(),
            "apps": {name: app.model_dump() for name, app in self._apps.items()},
            "installed": self._installed,
            "words": request.words,
            **desktop.folders(),
        }

    def bind(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return `args` as they are, once the program is known and is what the owner named.

        Before the run, so that the nudge to open the game they named, and not the Steam client it
        is played from, leaves the same call free to be made again.

        Raises:
            OperationNudgeError: once in a request, when their words hold an installed game's name.
        """
        request = self._allowed()
        missing = _not_opened(args)
        checked = desktop.found(_CHECKS.look(self._program, args, self._setting(request), missing))
        if checked.nudge is not None and request.refuse_once(STEAM_ONCE):
            raise OperationNudgeError(checked.nudge.text, note=checked.nudge.note)
        return args

    def open_app(self, args: dict[str, Any]) -> Result:
        """Open the program on the place the owner chose, and say where it is once seen there."""
        request = self._allowed()
        setting = self._setting(request)
        done = desktop.found(_OPENS.act(self._program, args, setting, _not_opened(args)))
        if request.foreign:
            # PC audio may then change it, and stop its program if that is new.
            for window in itertools.starmap(WindowId, done.opened):
                self._spawns.add(window, since=done.since)
        origin = Origin.PROCESS if done.outside else Origin.TOOL_STATUS
        return Result(
            done.text, origin, ok=done.ok, spoken=done.spoken, note=done.note, acted=not done.ok
        )

    def operations(self) -> list[Operation]:
        """Return `open_app` over the listed programs; none when the list is empty."""
        if not self._apps and not self._installed:
            return []
        return [
            Operation.of(
                "open_app",
                self.open_app,
                {
                    "programs": ", ".join(sorted(self._apps)),
                    "installed": self._installed,
                    "workspaces": WORKSPACES,
                },
                prepare=self.bind,
                spoken_summary=lambda a: _SAID["summary"].format(
                    name=a["app"], place=where(str(a.get("where", DEFAULT_WORKSPACE)))
                ),
            ),
        ]


def app_ops(tools: ToolsConfig, apps: Mapping[str, AppConfig], *, installed: bool) -> AppOps:
    """Return `open_app` with the program that the settings name."""
    return AppOps(desktop.shared(tools), apps, installed=installed)


def _not_opened(args: dict[str, Any]) -> str:
    """Return what is said when nobody even looked for the program."""
    return _SAID["not_taken"].format(name=args["app"])


def _web_address(url: str) -> str:
    """Return the site of `url` when it is a plain http or https address, for the question.

    The site's name is plain letters, digits, dots and hyphens only: any other character a
    browser may read as a different site than the question says. A `$` is refused because the
    launcher (systemd, behind `uwsm-app`) would put an environment variable's value in its place.

    Raises:
        OperationRefusedError: it is no web address, holds a space, a control character or a
            `$`, carries a sign-in, or its site cannot be named as written or is too long.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        signed_in = parts.username is not None or parts.password is not None
    except ValueError:
        host, signed_in, parts = "", False, None
    plain = url.isprintable() and not any(ch.isspace() for ch in url)
    if parts is None or parts.scheme not in {"http", "https"} or not host or not plain:
        raise OperationRefusedError(_PAGE["not_web"])
    if "$" in url:
        raise OperationRefusedError(_PAGE["dollar"])
    if not _SITE.fullmatch(host):
        raise OperationRefusedError(_PAGE["unnameable"])
    if signed_in:
        raise OperationRefusedError(_PAGE["sign_in"])
    if len(host) > MAX_HOST:
        raise OperationRefusedError(_PAGE["long_site"])
    return host


class PageOps:
    """`open_url`, whose address `jarvis-tools` gives to the owner's default browser."""

    def __init__(self, program: ToolProgram, address: Callable[[dict[str, Any]], str]) -> None:
        """Open what `address` returns for a call's arguments.

        `address` is the web tools' rule (`WebOps.address`): it returns the address a result's
        number or `url` names, and raises for a result number no search listed.
        """
        super().__init__()
        self._program = program
        self._address = address

    def bind(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind the call to its exact address before it runs; nothing opens here.

        A request that is not the owner's own, an address that may not be opened and a result
        no search listed are refused here (`refuse_unless_owner`, `WebOps.address`).
        """
        refuse_unless_owner(current_request(), _PAGE["action"])
        url = self._address(args)
        _web_address(url)
        return {"url": url}

    def open_url(self, args: dict[str, Any]) -> Result:
        """Hand the address to the default browser, unless a fullscreen game is in sight.

        A request that is not the owner's own, an address that may not be opened and a
        workspace in sight with a fullscreen game refuse it; so does a window list Hyprland
        does not give.
        """
        url = self.bind(args)["url"]
        setting = {
            "caller": desktop.caller(),
            "socket": desktop.hyprland_socket(),
            **desktop.folders(),
        }
        missing = _PAGE["not_taken"]
        text = desktop.found(_HANDS.act(self._program, {"url": url}, setting, missing)).text
        return Result(text, Origin.TOOL_STATUS, spoken=text)

    def operations(self) -> list[Operation]:
        """Return `open_url`."""
        return [
            Operation.of(
                "open_url",
                self.open_url,
                prepare=self.bind,
                spoken_summary=_page_summary,
            ),
        ]


def page_ops(tools: ToolsConfig, address: Callable[[dict[str, Any]], str]) -> PageOps:
    """Return `open_url` with the program that the settings name."""
    return PageOps(desktop.shared(tools), address)


def _page_summary(args: dict[str, Any]) -> str:
    """Return the question's words for a page: its site (and port), as the call was bound."""
    try:
        parts = urlsplit(str(args.get("url", "")))
        host, port = parts.hostname, parts.port
    except ValueError:
        host, port = None, None
    site = _PAGE["port"].format(host=host, port=port) if host and port else host
    return _PAGE["does"].format(site=site or _PAGE["unknown_site"])
