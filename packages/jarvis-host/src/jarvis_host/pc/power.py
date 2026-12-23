"""`pc_power`: suspend, restart or shut down the PC, or log out, when the owner asks.

Every change is serious (ADR 0033): it is refused for a request heard in PC audio, one PC audio
played over, or a scheduled one; nothing asks first (ADR 0041). The change runs ten seconds
after the call, from a user timer (`systemd-run --user --on-active --collect`, so a change the
system refused leaves no failed unit behind), so Jarvis can answer first and the owner can still
call it off (`cancel`). Restart and shut down are `systemctl reboot` and
`systemctl poweroff`, suspend `systemctl suspend`, and log out `uwsm stop`, the way Omarchy's
own menu does them; logind decides whether the owner's session may.
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.operations import (
    Operation,
    OperationError,
    OperationStoppedError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis_host.pc.ownerrequest import refuse_unless_owner

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

log = logging.getLogger(__name__)

SYSTEMD_RUN = "/usr/bin/systemd-run"
SYSTEMCTL = "/usr/bin/systemctl"
UWSM = "/usr/bin/uwsm"
UNIT: Final[str] = contract.DESKTOP["power"]["unit"]
DELAY_S: Final[int] = contract.DESKTOP["power"]["delay_s"]
_SPOKEN_DELAY = "ten seconds"  # `DELAY_S` in words, for what is said aloud
RUN_WAIT_S: Final[float] = contract.DESKTOP["limits"]["power_s"]
ACTIONS = ("suspend", "restart", "shut_down", "log_out", "cancel")
_SAID: Final[dict[str, str]] = contract.DESKTOP["said"]["power"]
_WORDS = {action: _SAID[action] for action in ACTIONS}
# What a set change does, for the model: the owner is "the owner", never "you".
_SET_WORDS = {"log_out": _SAID["log_out_owner"]}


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
        msg = _SAID["slow"].format(program=argv[0], seconds=f"{RUN_WAIT_S:g}")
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
    def asked_by_owner() -> None:
        """Refuse unless the owner asked directly, now."""
        refuse_unless_owner(current_request(), _SAID["action"])

    def allowed(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the call, unless the owner did not ask for it or this PC cannot do it.

        Raises:
            OperationError: this PC cannot log out.
        """
        self.asked_by_owner()
        if args["action"] != "cancel" and not command_of(str(args["action"])):
            raise OperationError(_SAID["no_log_out"])
        return args

    def set_change(self, args: dict[str, Any]) -> Result:
        """Set or call off the change.

        Raises:
            OperationStoppedError: the request ended before, so nothing was changed.
            OperationError: it could not be set, or another one waits.
        """
        self.allowed(args)
        action = str(args["action"])
        request = current_request()
        if request is not None and request.cancelled():
            raise OperationStoppedError(_SAID["stopped"])
        if action == "cancel":
            return self._cancel()
        argv = [
            SYSTEMD_RUN,
            "--user",
            f"--unit={UNIT}",
            f"--on-active={DELAY_S}",
            "--timer-property=AccuracySec=1s",
            "--collect",  # a refused change must not leave a failed unit that blocks the next
            f"--description=Jarvis: {_WORDS[action]}",
            "--",
            *command_of(action),
        ]
        ran = self._started(argv)
        if ran.status != 0:
            if "already" in ran.output or "exists" in ran.output:
                msg = _SAID["waits"]
            else:
                log.warning("the power change could not be set: exit %s", ran.status)
                msg = _SAID["unset"]
            raise OperationError(msg)
        return Result(
            _SAID["set"].format(what=_SET_WORDS.get(action, _WORDS[action])),
            acted=True,
        )

    def _cancel(self) -> Result:
        """Stop the timer, then the service, each on its own, and clear a failed service.

        One `stop` of both fails whole when the timer is gone, which left a failed service (from
        a change the system refused) in place for good.
        """
        timer = self._started([SYSTEMCTL, "--user", "stop", f"{UNIT}.timer"])
        service = self._started([SYSTEMCTL, "--user", "stop", f"{UNIT}.service"])
        failed = self._started([SYSTEMCTL, "--user", "reset-failed", f"{UNIT}.service"])
        if timer.status == 0:
            return Result(_SAID["called_off"], acted=True)
        if service.status == 0 and failed.status != 0:  # it was there and had not failed: running
            return Result(_SAID["begun"], ok=False, acted=True)
        return Result(_SAID["nothing_waits"])

    def _started(self, argv: list[str]) -> Ran:
        try:
            return self._launch(argv)
        except TimeoutError as exc:
            msg = _SAID["unanswered"].format(why=exc)
            raise UncertainOutcomeError(msg) from exc
        except OSError as exc:
            log.warning("the power change could not be set: %s", exc)
            raise OperationError(_SAID["unset"]) from exc

    @staticmethod
    def _serious(args: dict[str, Any]) -> str:
        return "" if args.get("action") == "cancel" else "it changes the PC's power"

    def operations(self) -> list[Operation]:
        """Return `pc_power`."""
        return [
            Operation(
                "pc_power",
                "Suspend, restart or shut down the PC, or log the owner out, only when the "
                "owner asks; or cancel one that is waiting. "
                f"A change happens {_SPOKEN_DELAY} later.",
                {
                    "type": "object",
                    "properties": {"action": {"type": "string", "enum": list(ACTIONS)}},
                    "required": ["action"],
                    "additionalProperties": False,
                },
                self.set_change,
                spoken_summary=lambda a: _WORDS.get(str(a.get("action")), "change the power"),
                prepare=self.allowed,
                serious=self._serious,
            ),
        ]
