"""`pc_power`: suspend, restart or shut down the PC, or log out, always with the owner's yes.

Every call is serious (ADR 0033): it is asked about even with consent bypassed, refused for a
request heard in PC audio or a scheduled one, and no answer is a no. The change runs ten seconds
after the yes, from a user timer (`systemd-run --user --on-active --collect`, so a change the
system refused leaves no failed unit behind), so Jarvis can answer first and the owner can still
call it off (`cancel`), which is never asked about: it only makes things safer, and a question
could outlast the ten seconds. Restart and shut down are `systemctl reboot` and
`systemctl poweroff`, suspend `systemctl suspend`, and log out `uwsm stop`, the way Omarchy's
own menu does them; logind decides whether the owner's session may.
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis import wording
from jarvis.operations import (
    Operation,
    OperationError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.pc.ownerrequest import refuse_unless_owner
from jarvis.policy import OpClass

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

log = logging.getLogger(__name__)

SYSTEMD_RUN = "/usr/bin/systemd-run"
SYSTEMCTL = "/usr/bin/systemctl"
UWSM = "/usr/bin/uwsm"
UNIT = "jarvis-power"
DELAY_S = 10
_SPOKEN_DELAY = "ten seconds"  # `DELAY_S` in words, for what is said aloud
RUN_WAIT_S = 15.0
ACTIONS = ("suspend", "restart", "shut_down", "log_out", "cancel")
_WORDS = {
    "suspend": "suspend the PC",
    "restart": "restart the PC",
    "shut_down": "shut the PC down",
    "log_out": "log you out",
    "cancel": "call off the power change that is waiting",
}
# What a set change does, for the model: the owner is "the owner", never "you".
_SET_WORDS = {"log_out": "log the owner out"}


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
            OperationError: this PC cannot log out.
        """
        refuse_unless_owner(current_request(), "change the PC's power")
        if args["action"] != "cancel" and not command_of(str(args["action"])):
            msg = "this PC cannot log the owner out from here. Tell the owner in a few words."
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
            "--collect",  # a refused change must not leave a failed unit that blocks the next
            f"--description=Jarvis: {_WORDS[action]}",
            "--",
            *command_of(action),
        ]
        ran = self._started(argv)
        if ran.status != 0:
            if "already" in ran.output or "exists" in ran.output:
                msg = "a power change is waiting already. Call it off first."
            else:
                log.warning("the power change could not be set: %s %s", ran.status, ran.output)
                msg = "the power change could not be set. Tell the owner in a few words."
            raise OperationError(msg)
        return Result(
            f"Set to {_SET_WORDS.get(action, _WORDS[action])} in {_SPOKEN_DELAY}. Tell the owner "
            "now that they can still call it off, and that the system may yet refuse it.",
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
            return Result("The power change was called off.", acted=True)
        if service.status == 0 and failed.status != 0:  # it was there and had not failed: running
            text = wording.line(
                wording.UNCERTAIN,
                "the power change had already begun; it was asked to stop, but it may be too late",
            )
            return Result(text, ok=False, acted=True)
        return Result("No power change was waiting, so nothing changed.")

    def _started(self, argv: list[str]) -> Ran:
        try:
            return self._launch(argv)
        except TimeoutError as exc:
            msg = f"the launcher did not answer in time, so the change may be armed: {exc}"
            raise UncertainOutcomeError(msg) from exc
        except OSError as exc:
            log.warning("the power change could not be set: %s", exc)
            msg = "the power change could not be set. Tell the owner in a few words."
            raise OperationError(msg) from exc

    @staticmethod
    def _serious(args: dict[str, Any]) -> str:
        return "" if args.get("action") == "cancel" else "it changes the PC's power"

    @staticmethod
    def _unasked(args: dict[str, Any]) -> str:
        """A cancel needs no question: it only calls a change off (`_set` does nothing else)."""
        return "it only calls off a waiting power change" if args.get("action") == "cancel" else ""

    def operations(self) -> list[Operation]:
        """Return `pc_power`."""
        return [
            Operation(
                "pc_power",
                "Suspend, restart or shut down the PC, or log the owner out, only when the "
                "owner asks; or cancel one that is waiting. The owner is always asked before a "
                "change; cancelling one runs without a question. "
                f"A change happens {_SPOKEN_DELAY} after the yes.",
                {
                    "type": "object",
                    "properties": {"action": {"type": "string", "enum": list(ACTIONS)}},
                    "required": ["action"],
                    "additionalProperties": False,
                },
                self._set,
                default_class=OpClass.CONFIRM,
                # Safe only so a cancel can run unasked (`unasked`): every change is serious,
                # so it is asked about whatever class the owner gives the operation.
                lowest_class=OpClass.SAFE,
                spoken_summary=lambda a: _WORDS.get(str(a.get("action")), "change the power"),
                prepare=self._owner_only,
                serious=self._serious,
                unasked=self._unasked,
            ),
        ]
