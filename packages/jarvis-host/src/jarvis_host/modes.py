"""Coding mode: which mode Jarvis is in, what it changes, and the switch between the two.

In the normal mode Jarvis serves `strata.run_config` with the limits of `[agent]` and `[chat]`. In
coding mode it serves `strata.coding_run_config` (when one is set), with `[coding.chat]` laid over
`[chat]` and `[coding.voice]` over `[agent]`. The mode is kept in a small state file every Jarvis
process reads, so the voice service, a chat window and `jarvisctl model` agree on it.

One model server runs, with one profile, so one model is in memory at a time: a switch that
changes the profile restarts the server, which ends the old engine before the new one starts.
Every switch is audited, one taking a restart tells the owner first, and none is made while any
Jarvis process answers a request (`Answering`).
"""

import contextlib
import dataclasses
import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, Self, cast

from jarvis import contract, paths
from jarvis.config import EFFORTS, CodingChatConfig, ConfigError
from jarvis.posixutil import (
    O_CLOEXEC,
    O_NOFOLLOW,
    flock_exclusive,
    flock_shared,
    flock_unlock,
)
from jarvis.secretfile import private_folder
from jarvis.statefile import StateFile
from jarvis_host import services
from jarvis_host.choices import MODES, Mode

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis.config import Config, RequestConfig

log = logging.getLogger(__name__)

# What each mode is for, as a model list shows it under the model's name.
PURPOSE: dict[Mode, str] = contract.SERVICES["modes"]
type By = Literal["owner", "model", "idle"]

STATE_VERSION = 1  # mode.json: {"version", "mode", "by", "used", "load_s", "pending"}
READY_S: float = contract.SERVICES["server_ready_s"]  # for a restarted model server to answer
READY_POLL_S = 0.5
MEND_AGAIN_S = 60.0  # after a mend that failed; doubled after each further one
MEND_MOST_S = 900.0
LOCK_S: float = contract.SERVICES["mode_lock_s"]  # how long a command waits for a switch
LOCK_POLL_S = 0.05
BUSY = services.said("switch_answering")
_LIMITS = tuple(name for name in CodingChatConfig.model_fields if name != "auto")
# `[strata]` keys coding mode may set for itself; unset (None) keeps `[strata]`'s.
_STRATA_KEYS = ("kv_resident", "keep_in_ram", "pictures", "effort_position")


class ModeLockedError(ConfigError):
    """Another process holds the mode's lock and does not let it go."""


def state_file() -> Path:
    """Return where the mode is kept."""
    return paths.state_dir() / "mode.json"


def _state_file() -> StateFile:
    """Return the mode file's reader and writer (version 1; none before it)."""
    return StateFile(state_file(), STATE_VERSION, "the saved mode")


def _lock_file() -> Path:
    return paths.state_dir() / "mode.lock"


@dataclass(frozen=True, slots=True)
class State:
    """The mode, who set it, when coding mode was last used and how long each mode took to load.

    `used` is Unix time, so every process reads the same idle time. `load_s` holds the seconds the
    last switch into each mode waited for its model, for the line that tells the owner. `pending`
    is the mode a switch is being made to, noted before the model server's files are touched and
    cleared when the restarted server answers: one still there was left by a switch that was
    killed, so the files and the server may be either mode's.
    """

    mode: Mode = "normal"
    by: By = "owner"
    used: float = 0.0
    load_s: dict[str, float] = field(default_factory=dict[str, float])
    pending: Mode | None = None


def read_state() -> State:
    """Return the saved state; a missing or unreadable file is the normal mode."""
    data: dict[str, object] = _state_file().read() or {}
    used, loads = data.get("used"), data.get("load_s")
    said = data.get("by")
    by: By = "model" if said == "model" else "idle" if said == "idle" else "owner"
    half = data.get("pending")
    pending: Mode | None = "coding" if half == "coding" else "normal" if half == "normal" else None
    return State(
        "coding" if data.get("mode") == "coding" else "normal",
        by,
        _finite(used) or 0.0,
        {
            str(name): seconds
            for name, value in cast("dict[object, object]", loads).items()
            if (seconds := _finite(value)) is not None
        }
        if isinstance(loads, dict)
        else {},
        pending,
    )


def _finite(value: object) -> float | None:
    """Return `value` when it is a finite number, else None (JSON also reads `Infinity`, `NaN`)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _write_state(state: State) -> None:
    data: dict[str, object] = {
        "mode": state.mode,
        "by": state.by,
        "used": state.used,
        "load_s": state.load_s,
    }
    if state.pending is not None:
        data["pending"] = state.pending
    _state_file().write(data)


def current() -> Mode:
    """Return the mode Jarvis is in."""
    return read_state().mode


def effective(config: Config, mode: Mode) -> Config:
    """Return the config as `mode` runs it: itself, or with `[coding]` laid over it.

    In coding mode `[coding.chat]` is laid over `[chat]` and `[coding.voice]` over `[agent]` (a
    limit unset there stays the channel's own), the model server takes its context and, where
    set, its run config, VRAM limits, memory, context cells in VRAM, swap, picture reader and
    effort position, the model its temperature and how long one call may take, and the files their
    extra write roots.
    """
    if mode != "coding":
        return config
    coding = config.coding
    strata: dict[str, object] = {
        "context": coding.context,
        "reasoning_budget_tokens": coding.reasoning_budget_tokens,
    }
    if config.strata.coding_run_config != Path():
        strata["run_config"] = config.strata.coding_run_config
    if coding.vram_reserve_mib:
        strata["vram_reserve_mib"] = coding.vram_reserve_mib
    if coding.expert_vram_gib is not None:
        strata["expert_vram_gib"] = coding.expert_vram_gib
    if coding.memory_max:
        strata["memory_max"] = coding.memory_max
    for name in _STRATA_KEYS:
        if (value := getattr(coding, name)) is not None:
            strata[name] = value
    model: dict[str, object] = {}
    if coding.temperature is not None:
        model["temperature"] = None if coding.temperature == "model" else coding.temperature
        model["thinking_temperature"] = coding.temperature
    if coding.request_timeout_s is not None:
        model["request_timeout_s"] = coding.request_timeout_s
    roots = list(dict.fromkeys([*config.files.write_roots, *coding.write_roots]))
    return config.model_copy(
        update={
            "agent": config.agent.model_copy(update=_overlay(config.agent, coding.voice)),
            "chat": config.chat.model_copy(update=_overlay(config.chat, coding.chat)),
            "strata": config.strata.model_copy(update=strata)
            if config.strata.mode == "local"
            else config.strata,
            "model": config.model.model_copy(update=model),
            "files": config.files.model_copy(update={"write_roots": roots}),
        }
    )


def _overlay(section: RequestConfig, over: CodingChatConfig) -> dict[str, object]:
    """Return the limits `over` sets, for laying over `section`; the ceiling never ends below."""
    limits: dict[str, object] = {
        name: value for name in _LIMITS if (value := getattr(over, name)) is not None
    }
    start = over.thinking or section.thinking
    ceiling = over.thinking_max or section.thinking_max
    if EFFORTS.index(ceiling) < EFFORTS.index(start):
        limits["thinking_max"] = start
    return limits


def own_model(config: Config) -> bool:
    """Whether coding mode serves a model of its own (`strata.coding_run_config`)."""
    strata = config.strata
    return (
        strata.mode == "local"
        and strata.coding_run_config != Path()
        and os.path.realpath(strata.coding_run_config) != os.path.realpath(strata.run_config)
    )


def model_name(config: Config, mode: Mode) -> str:
    """Return the name of the model `mode` serves, from its run config."""
    return services.model_name(effective(config, mode))


def list_name(config: Config, mode: Mode) -> str:
    """Return what a model list calls `mode`'s model, in a few words even when it is not ready."""
    return services.model_title(effective(config, mode)) or f"{mode.capitalize()} model not ready"


def model_titles(config: Config) -> dict[Mode, str]:
    """Return each mode's `list_name`, for a list that may show nothing else about the mode.

    When both come out the same, the mode goes first, so a name that is cut off still tells
    them apart.
    """
    names: dict[Mode, str] = {mode: list_name(config, mode) for mode in MODES}
    if len(set(names.values())) == len(names):
        return names
    return {mode: f"{mode.capitalize()} \N{MIDDLE DOT} {name}" for mode, name in names.items()}


def mark_used(now: float | None = None) -> None:
    """Note that coding mode was used now, so the idle time before going back starts again.

    It waits for a switch that holds the lock, so the time is never dropped: a return to the
    normal mode for idleness looks at it under that lock.
    """
    with _locked():
        state = read_state()
        if state.mode == "coding":
            stamp = time.time() if now is None else now
            _write_state(dataclasses.replace(state, used=stamp))


def idle_too_long(config: Config, now: float | None = None) -> bool:
    """Whether coding mode has gone unused for `coding.back_after_s` (never when that is 0)."""
    state = read_state()
    after = config.coding.back_after_s
    now = time.time() if now is None else now
    return state.mode == "coding" and after > 0 and now - state.used > after


@contextlib.contextmanager
def locked() -> Generator[None]:
    """Hold the mode's lock while the model server's files are written or it is restarted.

    `jarvisctl setup` and `jarvisctl restart` hold it, so neither writes the files in the middle of
    a switch, and no switch begins in the middle of theirs.

    Raises:
        ModeLockedError: another process still held it after `LOCK_S`.
    """
    deadline = time.monotonic() + LOCK_S
    while True:
        with _locked(wait=False) as free:
            if free:
                yield
                return
        if time.monotonic() >= deadline:
            raise ModeLockedError(services.said("mode_busy"))
        time.sleep(LOCK_POLL_S)


@contextlib.contextmanager
def locked_if_free() -> Generator[bool]:
    """Hold the mode's lock if nobody holds it; yield False, holding nothing, when somebody does.

    For the voice service starting a stopped model server (`strataguard`): never in the middle
    of a switch, which stops and restarts the server itself.
    """
    with _locked(wait=False) as free:
        yield free


@contextlib.contextmanager
def nobody_answering() -> Generator[bool]:
    """Keep requests from beginning while held; yield False when one is in flight already.

    For a restart of the model server outside a switch (`jarvisctl restart`), which would cut a
    request's model call like a switch does.
    """
    with _nobody_answering() as free:
        yield free


@contextlib.contextmanager
def _locked(*, wait: bool = True) -> Generator[bool]:
    """Hold the mode's lock: one process changes the mode or its state at a time.

    Without `wait`, a lock another process holds is not waited for: False is yielded instead.
    """
    fd = _open_lock(_lock_file())
    try:
        try:
            flock_exclusive(fd, nonblocking=not wait)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _answering_file() -> Path:
    return paths.state_dir() / "mode-answering.lock"


def _open_lock(path: Path) -> int:
    private_folder(path.parent)
    return os.open(path, os.O_RDWR | os.O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)


class Answering:
    """One process's mark that it is answering a request, for as long as it is held.

    A switch restarts the model server, which would cut the model call of a request in flight in
    any Jarvis process: the voice service, a chat window, `jarvisctl -p`. Each holds this mark (a
    shared lock on one small file) through its request, and a switch is made only while nobody
    holds one. A request that begins during a switch waits here until the model server is back.
    """

    def __init__(self) -> None:
        """Hold nothing yet."""
        super().__init__()
        self._fd: int | None = None
        self._depth = 0
        self._held = False  # whether the shared lock is held: `release` lets go, `hold` takes it
        self._own = threading.Lock()  # a summary or a prompt read ahead may run beside a request

    def __enter__(self) -> Self:
        """Hold the mark; a request inside a request keeps the one already held.

        A call that begins while the mark is let go (`release`: a switch is under way, or about to
        be) takes the lock itself, waiting for the switch to end, so it never counts as held
        without being so.
        """
        with self._own:
            if self._depth == 0:
                fd = _open_lock(_answering_file())
                try:
                    flock_shared(fd)
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
                self._held = True
            elif not self._held and self._fd is not None:
                flock_shared(self._fd)
                self._held = True
            self._depth += 1
        return self

    def __exit__(self, *_exc: object) -> None:
        """Let the mark go once the outermost request ends."""
        with self._own:
            self._depth -= 1
            if self._depth == 0 and self._fd is not None:
                os.close(self._fd)
                self._fd = None
                self._held = False

    def release(self) -> bool:
        """Let the mark go for a switch this request makes itself; return whether it was let go.

        `hold` takes it again. It stays held, and the switch is refused as busy, while another
        call of this process holds it too (a summary, the prompt read ahead): the switch would
        restart the model server under that call.
        """
        with self._own:
            if self._fd is None or self._depth != 1 or not self._held:
                return False
            flock_unlock(self._fd)
            self._held = False
            return True

    def hold(self) -> None:
        """Hold the mark again after `release` (nothing to do when no request is being answered).

        A switch calls it (`Switcher.switch`'s `rehold`) while it still keeps other switches out,
        so none is made between this request's own switch and the rest of the request.
        """
        with self._own:
            if self._fd is not None:
                flock_shared(self._fd)
                self._held = True


@contextlib.contextmanager
def _nobody_answering() -> Generator[bool]:
    with _try_lock(_answering_file(), exclusive=True) as free:
        yield free


@contextlib.contextmanager
def voice_request() -> Generator[bool]:
    """Mark the voice request from capture through playback, unless maintenance is underway."""
    with _try_lock(paths.state_dir() / "voice-request.lock", exclusive=False) as admitted:
        yield admitted


@contextlib.contextmanager
def voice_idle() -> Generator[bool]:
    """Keep voice requests out while applying an update; yield False if one was admitted."""
    with _try_lock(paths.state_dir() / "voice-request.lock", exclusive=True) as idle:
        yield idle


@contextlib.contextmanager
def _try_lock(path: Path, *, exclusive: bool) -> Generator[bool]:
    fd = _open_lock(path)
    try:
        try:
            if exclusive:
                flock_exclusive(fd, nonblocking=True)
            else:
                flock_shared(fd, nonblocking=True)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


class Units(Protocol):
    """The model server's systemd unit, as the switch needs it."""

    def active(self) -> bool:
        """Return whether the model server runs."""
        ...

    def restart(self) -> bool:
        """Restart the model server, after reloading its unit; return whether systemd took it.

        A server that somebody turned off is not started by it.
        """
        ...

    def turned_off(self) -> bool:
        """Return whether somebody turned the model server off, so that it stays off."""
        ...

    def stopping(self) -> bool:
        """Return whether the model server is being stopped."""
        ...

    def silent(self) -> bool:
        """Return whether systemd does not say how the model server is."""
        ...


class Server(Protocol):
    """The model server's client, as the switch needs it (`StrataModel`)."""

    def status(self) -> str | None:
        """Return the model's state, or None while the server does not answer."""
        ...

    def load(self) -> bool:
        """Load the model and wait for it; return whether the server accepted.

        A load still going on in the server when the request gave up counts as accepted: whether
        it finished is `status`'s to say.
        """
        ...


class Audit(Protocol):
    """Where a switch is recorded (`AuditLog`)."""

    def record(self, event: str, **fields: object) -> None:
        """Record one event."""
        ...


@dataclass(frozen=True, slots=True)
class Switched:
    """How a switch ended: the mode now, and `error` when it could not be made.

    `changed` is false when Jarvis already was in that mode; `restarted` says the model server
    was restarted, and `seconds` how long the switch took, the model's load included. `loaded`
    says the server reported the model loaded; `loading` that the load was asked for and had not
    finished when the switch ended (it carries on in the server). `stopped` says `only_if` refused
    the switch under the locks (the request was cancelled), so nothing was asked of the server and
    the mode shown is only the one that was in force. `off` says the model server is off: it was
    not started, and serves the new mode's model when somebody starts it.
    """

    mode: Mode
    changed: bool = False
    restarted: bool = False
    seconds: float = 0.0
    error: str = ""
    loaded: bool = False
    loading: bool = False
    stopped: bool = False
    off: bool = False


def _profile_changed(profile: dict[str, object], current_text: str | None) -> bool:
    """Return whether `profile` differs from `current_text` in any server-restarting field.

    `reasoning_budget_tokens` in the profile is only a fallback for requests that omit one; Jarvis
    sends a per-request cap on every thinking call, so changing it alone never warrants a restart.
    """
    if current_text is None:
        return True
    try:
        current: object = json.loads(current_text)
    except ValueError:
        return True
    if not isinstance(current, dict):
        return True
    strip = "reasoning_budget_tokens"
    return {k: v for k, v in profile.items() if k != strip} != {
        k: v for k, v in current.items() if k != strip
    }


def _texts() -> tuple[str | None, str | None]:
    """Return the model server's profile and unit as they are on disk."""
    found: list[str | None] = []
    for path in (services.strata_profile_file(), services.unit_dir() / services.STRATA_UNIT):
        try:
            found.append(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            found.append(None)
    return found[0], found[1]


def announcement(config: Config, to: Mode, *, restart: bool) -> str:
    """Return the line that tells the owner about a switch before it is made.

    When the model server restarts it says how long the model took to load the last time, once
    that is known.
    """
    if config.strata.mode == "remote":
        return services.said("switch_told_remote", to=to)
    if not restart:
        return services.said("switch_told", to=to)
    waited = read_state().load_s.get(to)
    title = services.model_title(effective(config, to))
    seconds = f"{max(5, round((waited or 0) / 5) * 5):.0f}"
    wait = (
        services.said("switch_waits_about", seconds=seconds)
        if waited
        else services.said("switch_waits_long")
    )
    return services.said(
        "switch_told_loads",
        name="coding" if to == "coding" else "usual",
        model=f", {title}" if title else "",
        wait=wait,
    )


class Switcher:
    """Switches the mode for one Jarvis process: the files, the model server, the state, the audit.

    `units` is the model server's unit, `server` makes the client of a config's model server, and
    `busy` says whether another request is in flight (a switch would cut its model call), and
    `ram_reason` says why the model of a mode's config must not load into the memory that is free
    now ("" when it may): a restart that would load it is then not made.
    """

    def __init__(  # ruff: ignore[too-many-parameters] - collaborators, each a test seam
        self,
        config: Config,
        units: Units,
        server: Callable[[Config], Server],
        audit: Audit,
        *,
        busy: Callable[[], bool] = lambda: False,
        ram_reason: Callable[[Config], str] = lambda _config: "",
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
    ) -> None:
        """Switch `config`'s Jarvis; `clock` and `sleep` time the wait, `now` stamps the state."""
        super().__init__()
        self.config = config
        self._units = units
        self._server = server
        self.audit = audit
        self.busy = busy
        self._ram_reason = ram_reason
        self._clock = clock
        self._sleep = sleep
        self._loaded = False  # whether the last restart ended with the model reported loaded
        self._loading = False  # whether it asked for a load that had not finished
        self._now = now
        self._mend_wait = 0.0  # after the last mend, which failed
        self._mend_at = -math.inf  # no mend by `mend_when_due` before this

    def needs_restart(self, to: Mode) -> bool:
        """Return whether switching to `to` changes what the model server runs.

        A coding mode with the same run config, context and limits as the normal one changes only
        Jarvis's own settings. Only the profile is compared: a mode that changes only the unit
        (`keep_in_ram`, `memory_max`) still restarts the server when `switch` writes it. A config
        that cannot be served counts as a change (`switch` says what is wrong with it).
        """
        if self.config.strata.mode != "local":
            return False
        try:
            profile = services.strata_profile(effective(self.config, to))
        except ConfigError:
            return True
        return _profile_changed(profile, _texts()[0])

    def switch(  # ruff: ignore[too-many-parameters] - the switch and how the caller shows it
        self,
        to: Mode,
        by: By,
        say: Callable[[str], None] = lambda _line: None,
        *,
        rehold: Callable[[], None] = lambda: None,
        only_if: Callable[[], bool] = lambda: True,
        waiting: Callable[[Mode], contextlib.AbstractContextManager[object]] = (
            lambda _to: contextlib.nullcontext()
        ),
    ) -> Switched:
        """Put Jarvis in mode `to`; `say` gets the line for the owner before a restart.

        `waiting` is held while the restarted server loads the model (a progress line).

        `rehold` is called once requests may begin again and before another switch can: a request
        that makes the switch itself takes its mark back there (`Answering.hold`), so it goes on
        in the mode it switched to. `only_if` is asked with every lock held and no request in
        flight; when it says no, nothing changes.

        Nothing changes when Jarvis is in that mode already (and the model server's files are that
        mode's), when a request is in flight in any
        Jarvis process (`busy`, `Answering`), or when the mode's run config cannot be served. When
        the restarted server does not come back, the files and the server go back to the mode
        before. A server that is off is not started, also when it is turned off during the switch:
        only its files and the mode change.
        """
        if self.config.strata.mode == "backend":
            return Switched(read_state().mode, error=services.said("switch_backend"))
        with _locked():
            try:
                state = read_state()
                if state.mode == to and not self._out_of_step(state):
                    return Switched(to)
                # Requests are held off first, then asked about: none begins between the two.
                with _nobody_answering() as free:
                    if not free or self.busy():
                        return Switched(state.mode, error=BUSY)
                    if not only_if():
                        return Switched(read_state().mode, stopped=True)
                    return self._switch(to, by, say, state, waiting)
            finally:
                rehold()

    def _out_of_step(self, state: State) -> bool:
        """Whether the model server may not be running the mode in force.

        A switch that was killed leaves its `pending` note, or files that are not the mode's;
        asking for the mode again then puts the files and the server right.
        """
        return self.config.strata.mode == "local" and (
            state.pending is not None
            or (_texts()[0] is not None and self.needs_restart(state.mode))
        )

    def _switch(
        self,
        to: Mode,
        by: By,
        say: Callable[[str], None],
        state: State,
        waiting: Callable[[Mode], contextlib.AbstractContextManager[object]],
    ) -> Switched:
        """Make the switch from `state` to `to`, with the lock held and no request in flight."""
        began = self._clock()
        if self.config.strata.mode == "remote":
            say(announcement(self.config, to, restart=False))
            return self._remember(to, by, state, began, restarted=False)
        before = _texts()
        try:
            served = effective(self.config, to)
            profile = services.strata_profile(served)  # refused before anything changes
            if why := self._why_not(to, state, served, before, profile):
                return Switched(state.mode, error=why)
            # Noted before the files change: a switch killed from here on is seen and made whole.
            _write_state(dataclasses.replace(state, pending=to))
            # After a killed switch the server may run either mode's files: it is restarted.
            restart = self._write(to, before) or (
                state.pending is not None and before[1] is not None
            )
        except (ConfigError, OSError) as exc:
            # The server was not restarted: with its files back it runs what it ran before.
            if self._write_back(state.mode, restart=False):
                self._settle(state)  # a note an earlier killed switch left stays
            return Switched(state.mode, error=services.said("switch_unserved", to=to, why=exc))
        # One that says nothing now is asked to restart, which starts no server that is off.
        running = restart and (self._units.active() or self._units.silent())
        off = restart and not running
        if running:
            say(announcement(self.config, to, restart=True))
            was_loaded = self._server(effective(self.config, state.mode)).status() == "loaded"
            with waiting(to):
                came = self._restart(to, by, state, was_loaded=was_loaded)
                back = came != "not" or self._put_back(to, state, was_loaded=was_loaded)
            if came == "not":
                return Switched(
                    state.mode, restarted=True, error=self._failed(to, state, back=back)
                )
            running, off = came == "back", came == "off"
        elif not restart:
            say(announcement(self.config, to, restart=False))
        return self._remember(to, by, state, began, restarted=running, off=off)

    def _why_not(
        self,
        to: Mode,
        state: State,
        served: Config,
        before: tuple[str | None, str | None],
        profile: dict[str, object],
    ) -> str:
        """Return why the server may not be restarted for this switch; "" when it may.

        Asked before a file is written: the server keeps its files, so nothing they say is newer
        than it, and nothing reloads its model for no reason later.
        """
        if before[1] is None or not (
            state.pending is not None or self._changes_files(profile, served, before)
        ):
            return ""
        if self._units.silent():
            # One that runs unseen would go on with the other mode's model.
            return services.said("switch_unknown", mode=state.mode)
        why = self._ram_reason(served) if self._units.active() else ""
        return services.said("switch_no_room", to=to, mode=state.mode, why=why) if why else ""

    @staticmethod
    def _changes_files(
        profile: dict[str, object], served: Config, before: tuple[str | None, str | None]
    ) -> bool:
        """Whether writing the model server's files for `served` changes either of them."""
        return (
            _profile_changed(profile, before[0])
            or services.strata_unit(served, paths.strata_key_file()) != before[1]
        )

    def _remember(  # ruff: ignore[too-many-parameters] - the switch and how it ended
        self,
        to: Mode,
        by: By,
        state: State,
        began: float,
        *,
        restarted: bool,
        off: bool = False,
    ) -> Switched:
        seconds = round(self._clock() - began, 1)
        # Only a switch that saw the model loaded measured how long a load takes.
        loaded = restarted and self._loaded
        loads = {**state.load_s, to: seconds} if loaded else state.load_s
        _write_state(State(to, by, self._now(), loads))
        self.audit.record(
            "mode_switched",
            to=to,
            was=state.mode,
            by=by,
            model=model_name(self.config, to),
            restarted=restarted,
            seconds=seconds,
        )
        return Switched(
            to,
            changed=True,
            restarted=restarted,
            seconds=seconds,
            loaded=loaded,
            loading=restarted and self._loading,
            off=off,
        )

    def mend(self) -> Switched | None:
        """Make a switch that was killed whole, in the mode in force; None when there is none.

        A switch under way holds the lock this waits for, and has ended then.
        """
        state = read_state()
        if state.pending is None or self.config.strata.mode != "local":
            return None
        # Never by the program (`rustswitching`), whoever had set the mode: no request asks for it.
        return Switcher.switch(
            self, state.mode, state.by, only_if=lambda: read_state().pending is not None
        )

    def mend_when_due(self) -> None:
        """Mend as the voice service does each minute, waiting ever longer after one that failed.

        A server that does not answer on the files of the mode in force either would else be
        restarted each minute, and no request begins meanwhile.
        """
        if self._clock() < self._mend_at:
            return
        done = self.mend()
        if done is None or done.error in {"", BUSY}:
            self._mend_wait = 0.0
            return
        self._mend_wait = min(max(2 * self._mend_wait, MEND_AGAIN_S), MEND_MOST_S)
        self._mend_at = self._clock() + self._mend_wait
        log.warning("a switch that was killed could not be mended: %s", done.error)

    def idle(self) -> bool:
        """Whether coding mode went unused too long, so `back_if_idle` would leave it."""
        return idle_too_long(self.config, self._now())

    def back_if_idle(
        self,
        say: Callable[[str], None] = lambda _line: None,
        *,
        rehold: Callable[[], None] = lambda: None,
    ) -> Switched | None:
        """Go back to the normal mode when coding mode went unused too long; else do nothing.

        `say` gets the line for the owner and `rehold` is called as in `switch`.
        """
        if not self.idle():
            return None
        # Asked again with the locks held: a request that ended meanwhile stamped its use.
        return self.switch(
            "normal",
            "idle",
            say,
            rehold=rehold,
            only_if=self.idle,
        )

    def _write(self, to: Mode, before: tuple[str | None, str | None]) -> bool:
        """Write the model server's profile and unit for `to`; return whether either changed.

        Before `jarvisctl setup` has written the unit there is no model server to change.
        """
        config = effective(self.config, to)
        profile = services.strata_profile(config)  # refuses a run config that cannot be served
        if before[1] is None:
            return False
        if not self._changes_files(profile, config, before):
            return False
        services.write_strata_profile(config)
        services.write_strata_unit(config, paths.strata_key_file())
        return _texts() != before

    def _write_back(self, mode: Mode, *, restart: bool) -> bool:
        """Put the files of `mode` back after a failed switch; return whether they are back.

        With `restart` the server is restarted on them too, and it counts.
        """
        try:
            self._write(mode, _texts())
        except ConfigError, OSError:
            return False
        return self._units.restart() if restart else True

    @staticmethod
    def _settle(state: State) -> None:
        """Note how a failed switch left things, once files and server are the old mode's again.

        Its note stays when they could not be put right: asking for a mode then restarts.
        """
        with contextlib.suppress(OSError):
            _write_state(state)

    def _restart(
        self, to: Mode, by: By, state: State, *, was_loaded: bool
    ) -> Literal["back", "off", "not"]:
        """Restart the model server on the new profile, save the mode and load its model.

        Return whether it is back; "off" for one that somebody turned off meanwhile, which stays
        off. The mode is saved as soon as the server answers, so a switch killed during the load,
        which can take minutes, leaves settings and server in one mode. The model is loaded again
        when it was in memory before, and always for coding mode, which is switched to for work
        that follows at once.
        """
        self._loaded = self._loading = False
        if not self._units.restart():
            return "not"
        server = self._server(effective(self.config, to))
        if (came := self._answers(server)) != "back":
            return came
        try:
            _write_state(State(to, by, self._now(), state.load_s))
        except OSError:
            return "not"
        if not (was_loaded or to == "coding"):
            return "back"  # only the server restarted: no load time was measured
        # The server's own word: a load that outlasted the request is still going on in it. A
        # server that no longer answers is serving no mode: the restart is not confirmed, the old
        # mode is put back, and the state is never left claiming a load that nothing carries on.
        loaded = server.status() if server.load() else None
        if loaded is None:
            return self._gone()
        self._loaded = loaded == "loaded"
        self._loading = not self._loaded
        return "back"

    def _gone(self) -> Literal["off", "not"]:
        """Return what became of a server that serves no longer. One being stopped takes a while."""
        deadline = self._clock() + READY_S
        while self._units.stopping() and self._clock() < deadline:
            self._sleep(READY_POLL_S)
        return "off" if self._units.turned_off() else "not"

    def _answers(self, server: Server) -> Literal["back", "off", "not"]:
        """Wait up to `READY_S` for the restarted server to answer, unless somebody turns it off."""
        deadline = self._clock() + READY_S
        while server.status() is None:
            if self._units.turned_off():
                return "off"
            if self._clock() > deadline:
                return "not"
            self._sleep(READY_POLL_S)
        return "back"

    def _put_back(self, to: Mode, state: State, *, was_loaded: bool) -> bool:
        """Put the old mode back after a restart that failed; return whether that is confirmed.

        Its files are written back, the server restarted on them and, when its model was in memory
        before the switch, that model loaded again. Only then is the note of the switch cleared:
        a restart systemd took can still leave the server down (the unit's start condition), and a
        note that stays has the next request for a mode make it whole.

        The note says the server runs the old files, not that its model is in memory: a load that
        is still going on counts (a note kept for it would have the next request restart the
        server and cut that load), a load the server did not accept, or a server that stopped
        answering after it, does not.
        """
        with contextlib.suppress(OSError):  # the new mode may be saved already
            _write_state(dataclasses.replace(state, pending=to))
        if not self._write_back(state.mode, restart=True):
            return False
        server = self._server(effective(self.config, state.mode))
        if (came := self._answers(server)) == "not":
            return False
        if came == "back" and was_loaded and not (server.load() and server.status() is not None):
            return False
        self._settle(dataclasses.replace(state, pending=None))
        return True

    def _failed(self, to: Mode, state: State, *, back: bool) -> str:
        self.audit.record("mode_switch_failed", to=to, was=state.mode)
        lines = [services.said("switch_failed", to=to, mode=state.mode)]
        if not back:
            lines.append(services.said("switch_not_back", mode=state.mode))
        return " ".join([*lines, services.said("switch_see_log")])
