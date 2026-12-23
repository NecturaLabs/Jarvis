"""`open_app`: open one program the owner asked for, on the workspace the owner chose.

Jarvis never starts a program on its own: only `open_app` does, only for a program the owner's
`[apps]` lists, and only in a request of the owner's own (never one heard in PC audio). Where it
opens is the owner's to say, a workspace from 1 to 10 or the background (Hyprland's special
workspace `jarvis`, out of sight), so the operation takes no default and the model must have asked.

The program is started by Hyprland itself (`hl.exec_cmd` with a `[workspace N silent]` rule, sent
through its socket), so it opens there without taking focus. Jarvis then reads the windows back
until a new window of the program's (known by its class) shows, moves it if it landed elsewhere,
looks again a moment later (some programs replace a first window) and says where it is only once
it saw it there. A window that was open before is never moved, and nothing opens on a workspace
that has a fullscreen game, which can crash when a window joins it (`crashrisk`).

`open_url` hands one web address to the owner's default browser (`xdg-open`, started the same
way). It runs only in the owner's own request, opens only an address the web tools
would read (`WebOps.address`: an address, or a search result by its number), and opens nothing while
a workspace in sight has a fullscreen game, as the browser's window could open there.
"""

import difflib
import re
import secrets
import shlex
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Protocol
from urllib.parse import urlsplit

from jarvis import contract
from jarvis.operations import (
    Operation,
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.pc import hyprland
from jarvis_host.pc.crashrisk import marked_game, may_be_game
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.spawned import MARK, SPAWNS, CallerSpawns, WindowId, carries
from jarvis_host.pc.steamgames import GAME_LINK

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from jarvis.config import AppConfig
    from jarvis.operations import Request

WORKSPACES = tuple(str(number) for number in range(1, contract.DESKTOP["workspaces"] + 1))
BACKGROUND = "background"
SPECIAL: Final[str] = contract.DESKTOP["background"]  # a special workspace, shown only when toggled
# Where a program opens when the owner named no place.
DEFAULT_WORKSPACE: Final[str] = contract.DESKTOP["default_workspace"]
_LIMITS: Final = contract.DESKTOP["limits"]
_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["open"]
_PAGE: Final[dict[str, str]] = contract.DESKTOP["said"]["page"]
OPEN_WAIT_S: Final[float] = _LIMITS["open_s"]
SETTLE_S: Final[float] = _LIMITS["settle_s"]
POLL_S: Final[float] = _LIMITS["poll_s"]
ALIKE: Final[float] = _LIMITS["alike"]  # a name less like it than this is not offered
SURE_MATCH: Final[float] = _LIMITS["sure"]  # a lone close name this alike is the one meant
UNREADABLE: Final = _SAID["unreadable"]
MAX_CLASS: Final[int] = _LIMITS["app"]
SOUNDS_LIKE: Final[float] = _LIMITS["sounds_like"]  # a stretch of the owner's words and a game
# Characters of the owner's words compared, the newest: each costs time per game.
MAX_SAID: Final[int] = _LIMITS["heard"]
MIN_NAME: Final[int] = _LIMITS["letters"]  # a shorter name is in too many words to be heard
STEAM_ONLY: Final = _SAID["steam_only"]
STEAM_ONCE: Final = "open_app:steam"  # the refusal that a request gets once
ALL_REFUSED: Final = _SAID["in_sight"]
MAX_URL = 2000
MAX_HOST: Final[int] = _LIMITS["site"]  # of a site's name, which the question to the owner says
PAGE_LAUNCHER: Final = tuple(contract.DESKTOP["page_launcher"])
_STEAM: Final = frozenset(contract.DESKTOP["steam"])
_SITE = re.compile(r"[a-z0-9.-]+")  # a site's name as the question can say it, letter for letter


@dataclass(frozen=True, slots=True)
class Placed:
    """One window as Hyprland lists it: its address, workspace name, class and title."""

    address: str
    workspace: str
    klass: str
    title: str
    fullscreen: bool = False
    game: bool = False  # Hyprland lists it as one (`crashrisk.marked_game`)
    pid: int = 0
    stable: str = ""  # Hyprland's stable id, "" when it gave none

    @property
    def identity(self) -> WindowId:
        """What tells this window apart from a later one at the same address."""
        return WindowId(self.address, self.stable, self.klass, self.pid)


class Compositor(Protocol):
    """What `open_app` needs of the compositor."""

    def windows(self) -> list[Placed]:
        """Return the windows now open; raise `OperationError` when they cannot be read."""
        ...

    def showing(self) -> set[str]:
        """Return the workspaces the monitors show now; raise `OperationError` if unknown."""
        ...

    def run(self, lua: str) -> bool:
        """Run one Lua statement; True when the compositor took it."""
        ...

    def start(self, command: str) -> bool:
        """Start a command line; True when it was taken. Raise `NoAnswerError` if unknown."""
        ...


class HyprlandCompositor:
    """Hyprland, through its socket (`pc/hyprland.py`)."""

    @staticmethod
    def windows() -> list[Placed]:
        """Return Hyprland's windows.

        Raises:
            OperationError: Hyprland did not answer, so what is open is unknown.
        """
        clients = hyprland.listing(b"j/clients")
        if clients is None:
            raise OperationError(UNREADABLE)
        placed: list[Placed] = []
        for client in clients:
            address, klass, title = client.get("address"), client.get("class"), client.get("title")
            stable = client.get("stableId")
            full = [client.get(key) for key in ("fullscreen", "fullscreenClient")]
            # An odd field takes a harmless default: a fullscreen window is never missed.
            placed.append(
                Placed(
                    address if isinstance(address, str) else "",
                    hyprland.workspace_of(client.get("workspace")) or "",
                    klass if isinstance(klass, str) else "",
                    title if isinstance(title, str) else "",
                    fullscreen=any(isinstance(f, int) and f > 0 for f in full),
                    game=marked_game(client),
                    pid=pid if isinstance(pid := client.get("pid"), int) else 0,
                    stable=stable
                    if isinstance(stable, str) and hyprland.STABLE_ID.fullmatch(stable)
                    else "",
                )
            )
        return placed

    @staticmethod
    def showing() -> set[str]:
        """Return the workspaces Hyprland's monitors show now, special ones included.

        Raises:
            OperationError: Hyprland did not answer.
        """
        monitors = hyprland.listing(b"j/monitors")
        if not monitors:
            raise OperationError(UNREADABLE)
        shown: set[str] = set()
        for monitor in monitors:
            for key in ("activeWorkspace", "specialWorkspace"):
                if workspace := hyprland.workspace_of(monitor.get(key)):
                    shown.add(workspace)
        return shown

    @staticmethod
    def run(lua: str) -> bool:
        """Run `lua` through `hyprctl eval`'s socket request."""
        return hyprland.run_lua(lua)

    @staticmethod
    def start(command: str) -> bool:
        """Start `command`, and wait longer for the answer than for a list."""
        return hyprland.start(command)


def _start(compositor: Compositor, command: str, said: Mapping[str, str]) -> bool:
    """Have `command` started; True when the desktop took it, False when nothing was opened.

    Raises:
        OperationStoppedError: the request ended before this, so nothing was opened.
        UncertainOutcomeError: it was told to, and did not answer, so nobody tries again.
    """
    request = current_request()
    if request is not None and request.cancelled():
        raise OperationStoppedError(said["stopped"])
    try:
        return compositor.start(command)
    except hyprland.NoAnswerError as exc:
        raise UncertainOutcomeError(said["unanswered"]) from exc


def _game_on(windows: list[Placed], workspace: str) -> Placed | None:
    """Return the fullscreen window on `workspace` that may be a game's, if any."""
    return next(
        (w for w in windows if w.workspace == workspace and w.fullscreen and may_be_game(w)),
        None,
    )


def _spare_fullscreen(
    windows: list[Placed], workspace: str, outcome: str, *, in_sight: bool = False
) -> None:
    """Refuse to put a window on a workspace with a fullscreen game, which can crash.

    With `in_sight` the window could land there wherever it is sent, so no other workspace helps.

    Raises:
        OperationRefusedError: `workspace` has one.
    """
    game = _game_on(windows, workspace)
    if game is not None:
        klass = " ".join(game.klass.split())[:MAX_CLASS] or _SAID["program"]
        where = _where(_place_named(workspace))
        msg = _SAID["beside"].format(app=klass, place=where, outcome=outcome)
        # The program's class is its own word: it comes as process data, the step beside it.
        note = ALL_REFUSED if in_sight else _SAID["elsewhere"]
        raise OperationRefusedError(msg, origin=Origin.PROCESS, note=note)


def _already_open(  # ruff: ignore[too-many-parameters] - the program, where, and two flags
    name: str, place: str, already: list[Placed], origin: Origin, *, foreign: bool, named: bool
) -> Result:
    """Say where the open program is; offer to move it when it is not where the owner asked.

    A second window could not be told from the first by class, so none is opened. A request
    heard in PC audio cannot move the owner's window, so it is not offered the move, nor is one
    that named no place (`named`): the program is open, which is all the owner asked.
    """
    workspace = SPECIAL if place == BACKGROUND else place
    where = _where(_place_named(already[0].workspace))
    note = ""
    if named and not foreign and all(w.workspace != workspace for w in already):
        note = _SAID["move"].format(place=_where(place))
    text = _SAID["already_open"].format(name=name, place=where)
    return Result(text, origin, spoken=_SAID["already"].format(name=name, place=where), note=note)


def _opened(name: str, place: str, origin: Origin, *, note: str) -> Result:
    """Say that the program is open where it was sent."""
    text = _SAID["opened"].format(name=name, place=_where(place))
    return Result(text, origin, spoken=text, note=note)


def _not_shown(name: str, origin: Origin, *, cut_short: bool) -> Result:
    """Say the program was started but its window was not seen, nor how it went."""
    how = "cut_short" if cut_short else "not_shown"
    text = _SAID[how].format(name=name, seconds=f"{OPEN_WAIT_S:g}")
    return Result(text, origin, ok=False, acted=True)


def _astray(
    name: str, windows: list[Placed], workspace: str, origin: Origin, *, left: bool
) -> Result:
    """Say where the program's windows are, some of which are not on `workspace`.

    `left`: none was moved, as one may be the owner's own.
    """
    places = ", ".join(sorted({_where(_place_named(w.workspace)) for w in windows}))
    text = _SAID["several" if left else "stayed"].format(
        name=name, places=places, place=_where(_place_named(workspace))
    )
    return Result(text, origin, ok=False, acted=True)


def _where(place: str) -> str:
    return "in the background" if place == BACKGROUND else f"on workspace {place}"


def _place_named(workspace: str) -> str:
    """Return how the owner names a Hyprland workspace: its number, or the background."""
    return BACKGROUND if workspace == SPECIAL else workspace


def _is_steam(app: AppConfig) -> bool:
    """Whether `app` is the Steam client itself."""
    return app.command[-1].removesuffix(".desktop") in _STEAM


def _is_game(app: AppConfig) -> bool:
    return app.command[-1].startswith(GAME_LINK)


def said_name(words: str, names: Iterable[str]) -> str | None:
    """Return the one of `names` that a stretch of `words` sounds most like, or None.

    Both are compared as letters and digits alone, run together. The name with the most letters
    heard, less those that were not, wins: "Portal 2" over "Portal" when the 2 was said.
    """
    heard = _squeezed(words[-MAX_SAID:])
    best = (0, "")
    for name in names:
        wanted = _squeezed(name)
        if len(wanted) < MIN_NAME:
            continue
        matcher = difflib.SequenceMatcher(None, b=wanted, autojunk=False)
        for start in range(max(1, len(heard) - len(wanted) + 1)):
            matcher.set_seq1(heard[start : start + len(wanted)])
            if matcher.quick_ratio() < SOUNDS_LIKE or matcher.ratio() < SOUNDS_LIKE:
                continue
            same = sum(block.size for block in matcher.get_matching_blocks())
            best = max(best, (2 * same - len(wanted), name))
    return best[1] or None


def _plain(name: str) -> bool:
    """Whether `name` holds no markup and no hidden character, so Jarvis's own text may hold it.

    `said_name` compares letters and digits alone, so the rest of a game's name is its maker's.
    """
    return name.isprintable() and not set(name) & set("<>[]{}`\\")


def _squeezed(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


class AppOps:
    """Builds `open_app` over the owner's `[apps]` list and the compositor."""

    def __init__(  # ruff: ignore[too-many-parameters] - the readers, each replaceable in tests
        self,
        apps: Mapping[str, AppConfig],
        compositor: Compositor | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        spawns: CallerSpawns = SPAWNS,
        installed: Callable[[], Mapping[str, AppConfig]] | None = None,
    ) -> None:
        """Open only what `apps` lists, through `compositor` (Hyprland by default).

        What a request heard in PC audio opens is noted in `spawns`, so that the same call may
        close it later and nothing else.
        """
        super().__init__()
        self.spawns = spawns
        self.apps = dict(apps)
        self._installed = installed
        self._found: dict[str, AppConfig] | None = None
        self._compositor = compositor or HyprlandCompositor()
        self._clock = clock
        self._sleep = sleep

    @staticmethod
    def _mine(app: AppConfig) -> Callable[[Placed], bool]:
        pattern = re.compile(app.window, re.IGNORECASE)
        return lambda w: bool(pattern.search(w.klass))

    def _resolve(self, said: str) -> tuple[str, AppConfig, bool]:
        """Return the program the owner named: a listed one first, else an installed one.

        The last value says the name is an installed program's own word (a close match, which
        the owner did not say), so it is outside text.

        Raises:
            OperationError: no listed or installed program has that name; the closest names
                are given so the model can ask which one was meant.
        """
        key = " ".join(said.split()).lower()
        if key in self.apps:
            return key, self.apps[key], False
        installed = self._installed_apps()
        if key in installed:
            return key, installed[key], False
        names = sorted({*self.apps, *installed})
        close = difflib.get_close_matches(key, names, n=_LIMITS["closest"], cutoff=ALIKE)
        if len(close) == 1 and difflib.SequenceMatcher(None, key, close[0]).ratio() >= SURE_MATCH:
            name = close[0]
            return name, self.apps.get(name) or installed[name], name not in self.apps
        msg = _SAID["unknown"].format(name=key)
        if not close:
            raise OperationError(f"{msg} {_SAID['tell']}")
        # The close names are installed programs' own words: process data, the step beside it.
        raise OperationError(
            f"{msg} {_SAID['closest'].format(names=', '.join(close))}",
            origin=Origin.PROCESS,
            note=_SAID["ask_which"],
        )

    def _spare_steam(self, app: AppConfig, request: Request) -> None:
        """Have the model open the game the owner named, not the Steam client it is played from.

        The names are compared with the owner's words as sounds run together ("OpenMapperStory"),
        since speech-to-text joins and misspells a game's name.

        Raises:
            OperationNudgeError: once in a request, when their words hold an installed game's name.
        """
        if not _is_steam(app):
            return
        games = [
            name
            for name, found in self._installed_apps().items()
            if _is_game(found) and _plain(name)
        ]
        named = said_name(request.words, games)
        if named is None or not request.refuse_once(STEAM_ONCE):
            return
        # Not outside text: the name is given only as it sounds like what the owner said, and as a
        # program's own words it would have the very call asked for here refused (ADR 0042).
        raise OperationNudgeError(_SAID["game_meant"].format(name=named), note=_SAID["game_step"])

    def _installed_apps(self) -> dict[str, AppConfig]:
        if self._found is None:
            self._found = dict(self._installed()) if self._installed is not None else {}
        return self._found

    def bind(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return `args` as they are, once the program is known and is what the owner named.

        Before the run, so that a nudge (`_spare_steam`) leaves the same call free to be made again.
        """
        request = self.allowed()
        _, app, _ = self._resolve(str(args["app"]))
        self._spare_steam(app, request)
        return args

    @staticmethod
    def allowed() -> Request:
        """Return the request, unless it may not open a program."""
        return refuse_unless_owner(
            current_request(), _SAID["action"], allow_delegated=True, allow_scheduled=True
        )

    def open_app(self, args: dict[str, Any]) -> Result:
        """Open the program on the place the owner chose, and say where it is once seen there.

        Raises:
            OperationError: the program is unknown, a workspace has a fullscreen game, or the
                desktop did not take the command.
        """
        request = self.allowed()
        name, app, outside = self._resolve(str(args["app"]))
        origin = Origin.PROCESS if outside else Origin.TOOL_STATUS
        place = str(args.get("where", DEFAULT_WORKSPACE))
        mine = self._mine(app)
        showing = self._showing()
        windows = self._compositor.windows()  # last: as fresh as can be when it is started
        already = [w for w in windows if mine(w)]
        workspace = SPECIAL if place == BACKGROUND else place
        if already:  # by class: a browser tab named after the program is not the program
            return _already_open(
                name, place, already, origin, foreign=request.foreign, named="where" in args
            )
        self._spare_games(windows, showing, workspace, name)
        since = self.spawns.moment()  # a program running before this is not the call's
        ours = self._launch(app, workspace, marked=request.foreign)
        if ours is None:
            raise OperationError(
                _SAID["not_taken"].format(name=name), origin=origin, note=_SAID["tell"]
            )
        # None of its windows was open, so one that shows is the new program's or the owner's own.
        if self._wait(mine, request.cancelled) is None:
            return _not_shown(name, origin, cut_short=request.cancelled())
        self._gather(mine, workspace, ours)
        self._sleep(SETTLE_S)
        shown = self._gather(mine, workspace, ours)
        if shown is None:
            return Result(_SAID["lost"].format(name=name), origin, ok=False, acted=True)
        known = len(shown) == 1 and ours(shown[0])
        if any(w.workspace != workspace for w in shown):
            return _astray(name, shown, workspace, origin, left=not known)
        if request.foreign and known:
            # PC audio may then change it, and stop its program if that is new.
            self.spawns.add(shown[0].identity, since=since)
        return _opened(name, place, origin, note=STEAM_ONLY if _is_steam(app) else "")

    def _launch(
        self, app: AppConfig, workspace: str, *, marked: bool
    ) -> Callable[[Placed], bool] | None:
        """Start the program, and return what tells whether a window may be of it, or None.

        The owner may open the same program just now. With `marked`, for a request heard in PC
        audio, only a window of what was started here will do.
        """
        command = shlex.join(app.command)
        mark = secrets.token_hex(16) if marked else ""
        if marked:
            command = f"{MARK}={mark} {command}"
        if not _start(self._compositor, f"[workspace {workspace} silent] {command}", _SAID):
            return None
        return lambda window: not marked or carries(window.pid, mark)

    def _showing(self) -> set[str] | None:
        """Return the workspaces on screen, None when Hyprland does not say."""
        try:
            return self._compositor.showing()
        except OperationError:
            return None

    @staticmethod
    def _spare_games(
        windows: list[Placed], showing: set[str] | None, workspace: str, name: str
    ) -> None:
        """Refuse to open `name` where, or in sight of where, a fullscreen game could crash.

        Raises:
            OperationError: Hyprland did not say what is on screen.
        """
        _spare_fullscreen(windows, workspace, _SAID["not_opened"].format(name=name))
        if showing is None:
            raise OperationError(UNREADABLE)
        # A program can ignore where it was sent and open where the owner is looking.
        for shown in sorted(showing):
            outcome = _SAID["not_opened_there"].format(name=name)
            _spare_fullscreen(windows, shown, outcome, in_sight=True)

    def _wait(self, mine: Callable[[Placed], bool], cancelled: Callable[[], bool]) -> Placed | None:
        """Return the program's first window once it shows.

        None after `OPEN_WAIT_S`, or as soon as the request is cut short (`cancelled`).
        """
        deadline = self._clock() + OPEN_WAIT_S
        while True:
            found = [w for w in self._read() if mine(w) and not w.fullscreen]
            if found:
                return found[0]
            if self._clock() >= deadline or cancelled():
                return None
            self._sleep(POLL_S)

    def _read(self) -> list[Placed]:
        """Return the windows, [] while Hyprland does not answer (the program was started)."""
        try:
            return self._compositor.windows()
        except OperationError:
            return []

    def _gather(
        self, mine: Callable[[Placed], bool], workspace: str, ours: Callable[[Placed], bool]
    ) -> list[Placed] | None:
        """Move the program's window to `workspace` if it is elsewhere; return them all then.

        Only the one window that shows is moved, and only if it is `ours`: of several, one may be
        the owner's own. A fullscreen window, and any window beside a fullscreen game, is never
        moved, and nothing is moved onto a workspace that has such a game now. None: Hyprland did
        not answer.
        """
        target = hyprland.lua_string(workspace) if workspace == SPECIAL else workspace
        windows = self._read()
        held = {w.workspace for w in windows if w.fullscreen and may_be_game(w)}
        found = [w for w in windows if mine(w)]
        for window in found if len(found) == 1 and ours(found[0]) else []:
            moving = window.workspace != workspace and not window.fullscreen
            if moving and window.workspace not in held and workspace not in held:
                address = hyprland.lua_string(f"address:{window.address}")
                self._compositor.run(
                    "hl.dispatch(hl.dsp.window.move({ workspace = "
                    f"{target}, follow = false, window = {address} }}))"
                )
        try:
            after = self._compositor.windows()
        except OperationError:
            return None
        return [w for w in after if mine(w)]

    def operations(self) -> list[Operation]:
        """Return `open_app` over the listed programs; none when the list is empty."""
        if not self.apps and self._installed is None:
            return []
        return [
            Operation(
                "open_app",
                "Open a program, only when the owner asked to open it in this request; never to "
                "do something else (if Spotify is closed, say so and ask first). `where` is the "
                "workspace the owner named, or background (running, out of sight); leave it out "
                "when they named none, and it opens on workspace 1.",
                {
                    "type": "object",
                    "properties": {
                        "app": {
                            "type": "string",
                            "maxLength": 80,
                            "description": (
                                f"The program's name: {', '.join(sorted(self.apps))}"
                                + (
                                    ", or any installed program or Steam game by its name"
                                    if self._installed is not None
                                    else ""
                                )
                            ),
                        },
                        "where": {"type": "string", "enum": [*WORKSPACES, BACKGROUND]},
                    },
                    "required": ["app"],
                    "additionalProperties": False,
                },
                self.open_app,
                prepare=self.bind,
                spoken_summary=lambda a: (
                    f"open {a.get('app', 'a program')} "
                    f"{_where(str(a.get('where', DEFAULT_WORKSPACE)))}"
                ),
            ),
        ]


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
    """Builds `open_url`: one web address handed to the owner's default browser."""

    def __init__(
        self, address: Callable[[dict[str, Any]], str], compositor: Compositor | None = None
    ) -> None:
        """Open what `address` returns for a call's arguments, through `compositor`.

        `address` is the web tools' rule (`WebOps.address`): it returns the address a result's
        number or `url` names, and raises for a result number no search listed.
        """
        super().__init__()
        self._address = address
        self._compositor = compositor or HyprlandCompositor()

    def bind(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bind the call to its exact address before the owner is asked; nothing opens here.

        A request that is not the owner's own, an address that may not be opened and a result
        no search listed are refused here (`refuse_unless_owner`, `WebOps.address`), so no
        question is asked about them.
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
        refuse_unless_owner(current_request(), _PAGE["action"])
        url = self._address(args)
        _web_address(url)
        text = self.hand_over(url)
        return Result(text, Origin.TOOL_STATUS, spoken=text)

    def hand_over(self, url: str) -> str:
        """Give an address that may be opened to the browser, and return what to say.

        Raises:
            OperationError: Hyprland did not answer, or did not take the command.
        """
        showing = self._compositor.showing()
        windows = self._compositor.windows()  # last: as fresh as can be when it is started
        if not showing:
            raise OperationError(_PAGE["unreadable"])
        # The browser picks where its window opens: often where the owner is looking.
        for shown in sorted(showing):
            _spare_fullscreen(windows, shown, _PAGE["not_opened_there"], in_sight=True)
        if not _start(self._compositor, shlex.join([*PAGE_LAUNCHER, url]), _PAGE):
            raise OperationError(_PAGE["not_taken"], note=_SAID["tell"])
        return _PAGE["opened"]

    def operations(self) -> list[Operation]:
        """Return `open_url`."""
        return [
            Operation(
                "open_url",
                "Open a web page in the owner's own browser, only when they ask for that: a "
                "web_search result by its number, or its address.",
                {
                    "type": "object",
                    "properties": {
                        "result": {"type": "integer", "minimum": 1},
                        "url": {"type": "string", "minLength": 1, "maxLength": MAX_URL},
                    },
                    "additionalProperties": False,
                },
                self.open_url,
                prepare=self.bind,
                spoken_summary=_page_summary,
            ),
        ]


def _page_summary(args: dict[str, Any]) -> str:
    """Return the question's words for a page: its site (and port), as the call was bound."""
    try:
        parts = urlsplit(str(args.get("url", "")))
        host, port = parts.hostname, parts.port
    except ValueError:
        host, port = None, None
    site = f"{host} port {port}" if host and port else host
    return f"open {site or 'a page'} in your browser"
