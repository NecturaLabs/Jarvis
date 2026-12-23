"""The systemd user units behind `jarvisctl`: their state, `systemctl --user` and a restart."""

import subprocess
import sys

from jarvis_host.services import JARVIS_UNIT, STRATA_UNIT, said, voice_job
from jarvis_host.strataguard import UnitState

SYSTEMCTL_S = 120.0  # a start or stop; Strata takes up to 45 s to stop (TimeoutStopSec)
SYSTEMCTL_QUERY_S = 10.0  # is-active, show
RUNNING = {"active", "activating", "reloading"}


class StrataUnits:
    """The model server's unit, for a switch of modes (`modes.Units`)."""

    @staticmethod
    def active() -> bool:
        """Return whether the model server runs."""
        return unit_state(STRATA_UNIT) in RUNNING

    @staticmethod
    def turned_off() -> bool:
        """Return whether the model server was turned off, so that it does not come by itself."""
        state = unit_shown(STRATA_UNIT)
        return state is not None and _stopped(state)

    @staticmethod
    def silent() -> bool:
        """Return whether systemd does not say how the model server is."""
        return unit_state(STRATA_UNIT) == "unknown"

    @staticmethod
    def stopping() -> bool:
        """Return whether the model server is being stopped, which takes it up to 45 s."""
        return unit_state(STRATA_UNIT) == "deactivating"

    @staticmethod
    def restart() -> bool:
        """Reload the units and restart the model server; return whether systemd took it.

        A plain `restart` would start one that was turned off a moment ago or is still stopping:
        only one that surely ended by itself is started.
        """
        systemctl("daemon-reload")
        state = unit_shown(STRATA_UNIT)
        ended = state is not None and state.active in {"inactive", "failed"} and not _stopped(state)
        reset_failed(STRATA_UNIT)
        return systemctl("restart" if ended else "try-restart", STRATA_UNIT) == 0


def _stopped(state: UnitState) -> bool:
    """Whether somebody stopped the unit, or never started it.

    One that did not end in time when it was stopped was killed, and systemd calls it failed.
    """
    return state.turned_off or (state.active == "failed" and state.result == "timeout")


def systemctl(*args: str) -> int:
    """Run `systemctl --user` with `args`; a call that hangs is given up after SYSTEMCTL_S."""
    try:
        return subprocess.run(
            ["systemctl", "--user", *args], check=False, timeout=SYSTEMCTL_S
        ).returncode
    except subprocess.TimeoutExpired:
        slow = said("systemctl_slow", args=" ".join(args), seconds=f"{SYSTEMCTL_S:.0f}")
        print(f"jarvis: {slow}")
        return 1
    except OSError as exc:
        print(f"jarvis: {said('no_systemctl', why=exc)}", file=sys.stderr)
        return 1


def unit_state(unit: str) -> str:
    """Return a user unit's state from `systemctl --user is-active`; "unknown" when it has none."""
    try:
        done = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            check=False,
            timeout=SYSTEMCTL_QUERY_S,
        )
    except OSError, subprocess.TimeoutExpired:
        return "unknown"
    return done.stdout.strip() or "unknown"


def unit_shown(unit: str) -> UnitState | None:
    """Return what `systemctl --user show` says of `unit`, None when it says nothing useful.

    That is also so for a unit that is not there (a remote client, or before `jarvisctl setup`).
    """
    asked = "LoadState,ActiveState,Result,ConditionResult,ConditionTimestampMonotonic"
    try:
        done = subprocess.run(
            ["systemctl", "--user", "show", f"--property={asked}", unit],
            capture_output=True,
            text=True,
            check=False,
            timeout=SYSTEMCTL_QUERY_S,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    values = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    if done.returncode or "ActiveState" not in values or values.get("LoadState") != "loaded":
        return None
    # A unit nobody started, or that systemd forgot since, shows "no" too, checked at time 0.
    checked = values.get("ConditionTimestampMonotonic", "") != "0"
    skipped = checked and values.get("ConditionResult") == "no"
    return UnitState(values["ActiveState"], values.get("Result", ""), condition=not skipped)


def reset_failed(*units: str) -> None:
    """Clear the failed state (and start limit) of the units that are in it, before a start.

    A unit stopped by its start limit refuses to start until reset. Only a failed unit is reset:
    systemd unloads a stopped unit that nothing needs, and `reset-failed` on it prints an error.
    """
    failed = [unit for unit in units if unit_state(unit) == "failed"]
    if failed:
        systemctl("reset-failed", *failed)


RESTART_FAILED = said("voice_on_old_settings")


class RestartError(RuntimeError):
    """The voice service did not restart after a change, so it runs on the old settings."""


def restart_if_running(*, no_block: bool = False) -> bool:
    """Restart the voice service if it runs; return False when that restart failed.

    A model server that is off stays off (`voice_job`). With `no_block` the call returns once
    systemd has accepted the restart, which is what the voice service itself needs: the unit's own
    SIGTERM cannot then read as a failure.
    """
    if unit_state(JARVIS_UNIT) != "active":
        return True
    # A restart counts against the start limit (5 in 15 min): clear it first, so a few
    # config changes in a row do not leave the voice service stopped.
    systemctl("reset-failed", JARVIS_UNIT)
    job = voice_job("restart", model_runs=StrataUnits.active())
    if systemctl(*(["--no-block"] if no_block else []), *job) != 0:
        print(f"jarvis: {RESTART_FAILED}", file=sys.stderr)
        return False
    return True


class KeptUnit:
    """The model server's unit as `strataguard.Keeper` reads and starts it."""

    def __init__(self, unit: str) -> None:
        """Watch and start `unit`."""
        super().__init__()
        self._unit = unit

    def state(self) -> UnitState | None:
        """Return the unit's state from `systemctl --user show`, None when it cannot be read."""
        return unit_shown(self._unit)

    def start(self) -> bool:
        """Clear a failed state (and its start limit), then start the unit without waiting."""
        reset_failed(self._unit)
        return systemctl("start", "--no-block", self._unit) == 0
