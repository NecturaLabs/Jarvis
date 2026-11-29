"""`pc_power`: suspend, restart or shut down the PC, or log out, always with the owner's yes.

Every call is serious (ADR 0033): it is asked about even with consent bypassed, refused for a
request heard in PC audio or a scheduled one, and no answer is a no. The change runs ten seconds
after the yes, from a user timer (`systemd-run --user --on-active`), so Jarvis can answer first
and the owner can still call it off (`cancel`). Restart and shut down are `systemctl reboot` and
`systemctl poweroff`, suspend `systemctl suspend`, and log out `uwsm stop`, the way Omarchy's
own menu does them; logind decides whether the owner's session may.
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis.operations import Operation, OperationError, Result, current_request
from jarvis.policy import OpClass

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

log = logging.getLogger(__name__)

SYSTEMD_RUN = "/usr/bin/systemd-run"
SYSTEMCTL = "/usr/bin/systemctl"
UWSM = "/usr/bin/uwsm"
UNIT = "jarvis-power"
DELAY_S = 10
RUN_WAIT_S = 15.0
ACTIONS = ("suspend", "restart", "shut_down", "log_out", "cancel")
_WORDS = {
    "suspend": "suspend the PC",
    "restart": "restart the PC",
    "shut_down": "shut the PC down",
    "log_out": "log you out",
    "cancel": "call off the power change that is waiting",
}


@dataclass(frozen=True, slots=True)
class Ran:
    """How one launcher command ended: its exit status and what it said."""

    status: int
    output: str


def run(argv: Sequence[str]) -> Ran:
    """Run one fixed launcher command and return how it ended.

    An `OSError` from `subprocess.run` (the command could not start) passes through.

    Raises:
        TimeoutError: it did not end in time; it is an `OSError` too.
    """
    import subprocess  # ruff: ignore[import-outside-top-level] - only a power change needs it; building the app must not load it

    try:
        done = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=RUN_WAIT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        msg = f"{argv[0]} did not answer in {RUN_WAIT_S:g} s"
        raise TimeoutError(msg) from exc
    return Ran(done.returncode, (done.stderr or done.stdout).strip())


def command_of(action: str) -> list[str]:
    """Return the command that does `action`, or [] where this PC has none (no uwsm)."""
    commands = {
        "suspend": [SYSTEMCTL, "suspend"],
        "restart": [SYSTEMCTL, "reboot", "--no-wall"],
        "shut_down": [SYSTEMCTL, "poweroff", "--no-wall"],
        "log_out": [UWSM, "stop"] if Path(UWSM).is_file() else [],
    }
    return commands.get(action, [])


class PowerOps:
    """`pc_power`, over a launcher that runs fixed commands (`run` by default)."""

    def __init__(self, launch: Callable[[Sequence[str]], Ran] = run) -> None:
        """Start the timer and stop it through `launch`."""
        super().__init__()
        self._launch = launch

    @staticmethod
    def _owner_only(args: dict[str, Any]) -> dict[str, Any]:
        """Refuse before any question unless the owner asked directly, now.

        Raises:
            OperationError: a request heard in PC audio, a scheduled one, or none.
        """
        request = current_request()
        if request is None or not request.owner_asked or request.scheduled:
            msg = "only the owner's own request, now, can change the PC's power"
            raise OperationError(msg)
        if args["action"] != "cancel" and not command_of(str(args["action"])):
            msg = "logging out needs uwsm, which this PC does not have"
            raise OperationError(msg)
        return args

    def _set(self, args: dict[str, Any]) -> Result:
        self._owner_only(args)
        action = str(args["action"])
        if action == "cancel":
            return self._cancel()
        argv = [
            SYSTEMD_RUN,
            "--user",
            f"--unit={UNIT}",
            f"--on-active={DELAY_S}",
            "--timer-property=AccuracySec=1s",
            f"--description=Jarvis: {_WORDS[action]}",
            "--",
            *command_of(action),
        ]
        ran = self._started(argv)
        if ran.status != 0:
            msg = (
                "a power change is waiting already; call it off first"
                if "already" in ran.output or "exists" in ran.output
                else f"the power change could not be set: {ran.output or ran.status}"
            )
            raise OperationError(msg)
        return Result(
            f"In {DELAY_S} seconds Jarvis will {_WORDS[action]}. Say so now: the owner can "
            "still call it off.",
            acted=True,
        )

    def _cancel(self) -> Result:
        ran = self._started([SYSTEMCTL, "--user", "stop", f"{UNIT}.timer", f"{UNIT}.service"])
        if ran.status != 0:
            return Result("No power change was waiting, so nothing changed.")
        return Result("The power change was called off.", acted=True)

    def _started(self, argv: list[str]) -> Ran:
        try:
            return self._launch(argv)
        except OSError as exc:
            msg = f"the power change could not be set: {exc}"
            raise OperationError(msg) from exc

    @staticmethod
    def _serious(args: dict[str, Any]) -> str:
        return "" if args.get("action") == "cancel" else "it changes the PC's power"

    def operations(self) -> list[Operation]:
        """Return `pc_power`."""
        return [
            Operation(
                "pc_power",
                "Suspend, restart or shut down the PC, or log the owner out, only when the "
                "owner asks; or cancel one that is waiting. The owner is always asked first, "
                f"and it happens {DELAY_S} s after the yes.",
                {
                    "type": "object",
                    "properties": {"action": {"type": "string", "enum": list(ACTIONS)}},
                    "required": ["action"],
                    "additionalProperties": False,
                },
                self._set,
                default_class=OpClass.CONFIRM,
                lowest_class=OpClass.CONFIRM,
                spoken_summary=lambda a: _WORDS.get(str(a.get("action")), "change the power"),
                prepare=self._owner_only,
                serious=self._serious,
            ),
        ]
