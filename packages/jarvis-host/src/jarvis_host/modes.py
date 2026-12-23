"""Coding mode: which mode Jarvis is in and what it changes (`switching.py` has the switch).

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
import math
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self, cast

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
from jarvis_host.choices import MODES as MODES  # ruff: ignore[useless-import-alias] - re-export

if TYPE_CHECKING:
    from collections.abc import Generator

    from jarvis.config import Config, RequestConfig
    from jarvis_host.choices import Mode

# What each mode is for, as a model list shows it under the model's name.
PURPOSE: dict[Mode, str] = contract.SERVICES["modes"]
type By = Literal["owner", "model", "idle"]

STATE_VERSION = 1  # mode.json: {"version", "mode", "by", "used", "load_s", "pending"}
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
    with _try_lock(_answering_file(), exclusive=True) as free:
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
        _let_go(fd)


def _let_go(fd: int) -> None:
    """Give up a lock and close its file.

    Closed alone, the lock would last while a program that another thread starts still has a copy of
    the file.
    """
    try:
        flock_unlock(fd)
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
                _let_go(self._fd)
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
        _let_go(fd)
