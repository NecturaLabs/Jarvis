"""`pc_shell`: run one shell command the owner said, only when the owner turned it on.

Off unless `[shell] enabled` is set (ADR 0002): a shell cannot be bounded by command names, so
it is never part of what Jarvis can do by default, and `deny` in `[boundaries.classes]` still
switches it off. When on, a call runs at once, unasked (ADR 0041); a serious one
(`jarvis_host.pc.serious`) is refused when heard in PC audio or just after it. Only the owner's own
request, with no outside text in it, may run one: not PC audio, even under the owner's grant, and
not a scheduled job.

`jarvis-tools` runs it (ADR 0080): it starts the command in its scope, ends it and says how it went.
Without the program nothing runs. Python keeps whose request it is, the folder a command is bound
to and the name of its scope, which it ends itself when the program was lost with it.

Each command runs once, as the owner's user, under `systemd-run --user --scope` with memory,
swap, CPU, task and run-time limits, behind `setpriv --no-new-privs` (so `sudo` and every other
set-user-ID program cannot raise its rights) and with an environment of only `PATH`, `HOME`,
`LANG` and `TERM`. A scope limits resources only: the command can read and write whatever the
owner's user can, and reach the network. Its output is other programs' words, kept as data.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, TypeGuard

from jarvis import contract
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.serious import serious_command

if TYPE_CHECKING:
    from jarvis.config import ShellConfig
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

log = logging.getLogger(__name__)

SYSTEMD_RUN = "/usr/bin/systemd-run"
SYSTEMCTL = "/usr/bin/systemctl"
PATH: str = contract.SHELL["path"]
STOP_WAIT_S = 10.0
_SAID: dict[str, str] = contract.SHELL["said"]
STOPPED: str = contract.MEDIA["said"]["watch"]["stopped"]
SESSION: Final = "commands"  # the program keeps nothing between two calls
# To end a scope, see it gone and read what was left takes the program three times `STOP_WAIT_S`.
ENDING_S: Final = 4 * STOP_WAIT_S
# What the program says of a command that ran, and of one that did not.
DONE: Final[dict[str, type]] = {"text": str, "spoken": str, "ok": bool, "acted": bool}
FAILED: Final[dict[str, type]] = {"kind": str, "text": str, "note": str}


def launcher_environment() -> dict[str, str]:
    """Return the environment `systemd-run` gets: only what it needs to reach the user manager."""
    keep = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    return {"PATH": PATH} | {key: os.environ[key] for key in keep if key in os.environ}


def end_scope(unit: str) -> bool:
    """Kill scope `unit` and wait until it is gone (`_end_scope`); True once it is."""
    return _end_scope(unit)


def _end_scope(unit: str) -> bool:
    """Kill every process in the scope, then wait until the user manager no longer has it.

    It is stopped as well: one whose launcher was killed as it was made stays, with nothing in it.
    True once the manager answers that the scope is gone; False if it never does in time or
    cannot be asked, so the caller can say so.
    """
    import subprocess  # ruff: ignore[import-outside-top-level] - only a command run needs it; building the app must not load it

    scope = f"{unit}.scope"
    deadline = time.monotonic() + STOP_WAIT_S
    env = launcher_environment()
    try:
        for end in (["kill", "--signal=SIGKILL"], ["stop", "--no-block"]):
            subprocess.run(
                [SYSTEMCTL, "--user", *end, scope],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=STOP_WAIT_S,
                check=False,
                env=env,
            )
        while time.monotonic() < deadline:
            shown = subprocess.run(
                [SYSTEMCTL, "--user", "show", "--property=ActiveState", "--value", scope],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=STOP_WAIT_S,
                check=False,
                env=env,
            )
            if shown.returncode == 0 and shown.stdout.strip() in {"inactive", "failed"}:
                return True
            time.sleep(0.05)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("the shell command's scope %s could not be ended: %s", scope, exc)
        return False
    log.warning("the shell command's scope %s was still there after %s s", scope, STOP_WAIT_S)
    return False


def ended_by_program(  # ruff: ignore[too-many-parameters] - one command's own
    program: ToolProgram,
    name: str,
    args: dict[str, Any],
    *,
    unit: str,
    limit_s: float,
    setting: dict[str, Any],
) -> dict[str, Any]:
    """Return how a command ended that the program ran in the scope `unit`.

    What was not run is raised in the program's words.

    Raises:
        OperationError: there is no program, so nothing ran.
        OperationStoppedError: the request was stopped, and the command with it.
        UncertainOutcomeError: the program ended or hung with it, or said nothing that can be read:
            its scope is ended here. Or it was stopped, and its scope was not seen to be gone.
    """
    request = current_request()
    # Later the program does not start it: nobody would wait for it, or could end it. The clock
    # is the one that runs on while the program is stopped.
    until = time.clock_gettime(time.CLOCK_BOOTTIME) + ENDING_S / 4
    try:
        said = program.call(
            name,
            {**args, "unit": unit, "until": until},
            session=SESSION,
            within=limit_s + ENDING_S,
            setting=setting,
            stopped=request.cancelled if request is not None else None,
        )
    except TimeoutError:
        said = {}
    if said is None:
        raise OperationError(_SAID["not_started"])
    match said:
        case {"stopped": True, "ended": True}:
            raise OperationStoppedError(STOPPED)
        case {"stopped": True}:
            raise UncertainOutcomeError(contract.SHELL["said"]["left"])
        case {"failed": failed} if has(failed, FAILED):
            failure = not_run(failed)
            raise failure
        case {"done": done} if has(done, DONE):
            return done
        case _:  # it had the command and ended, so the command may still run
            end_scope(unit)
            raise UncertainOutcomeError(contract.SHELL["said"]["lost"])


def has(said: object, fields: dict[str, type]) -> TypeGuard[dict[str, Any]]:
    """Whether `said` is an object with these `fields`, each of its type."""
    return isinstance(said, dict) and all(
        isinstance(said.get(name), kind) for name, kind in fields.items()
    )


def not_run(failed: dict[str, Any]) -> OperationError:
    """Return what the program refused, or could not do, as an error."""
    kind = OperationRefusedError if failed["kind"] == "refused" else OperationError
    if failed.get("names_paths"):  # which anyone may have chosen
        return kind(failed["text"], origin=Origin.FILE, note=failed["note"])
    return kind(failed["text"], note=failed["note"])


def command_program(tools: ToolsConfig) -> ToolProgram:
    """Return the program that runs commands: one of its own.

    A file or a web call that hangs ends the program it was given to, and so what else that runs.
    """
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools), SESSION)


class ShellOps:
    """`pc_shell` over the owner's `[shell]` settings; nothing when it is off."""

    def __init__(
        self,
        config: ShellConfig,
        home: Path,
        program: ToolProgram,
        *,
        max_chars: int,
        workspace: Path | None = None,
    ) -> None:
        """Run commands as `config` limits them, keeping `max_chars` of output.

        A command's home is `home`; it starts in `workspace` (Jarvis's own folder) when there is
        one, so what it makes without a path lands there, else in `home`.
        """
        super().__init__()
        self._config = config
        self._home = home
        self._start = workspace or home
        self._program = program
        self._setting = {
            "home": str(home),
            "workspace": None if workspace is None else str(workspace),
            "room": max_chars,
            **config.model_dump(
                include={"timeout_s", "memory_max_mib", "cpu_percent", "tasks_max"}
            ),
        }

    def _where(self) -> Path:
        """Return the folder a command starts in: the workspace, or home if it is not a folder.

        The workspace counts only as itself: a folder that is a link now, or whose path leads
        through one, is not it.
        """
        start = self._start
        try:
            plain = (
                start.is_dir() and not start.is_symlink() and Path(os.path.realpath(start)) == start
            )
        except OSError:
            plain = False
        return start if plain else self._home

    def _shown(self, folder: Path) -> str:
        """Name a folder: home, the workspace, or its path."""
        if folder == self._home:
            return _SAID["home"]
        if folder == self._start:
            return _SAID["workspace"]
        if folder.is_relative_to(self._home):
            return _SAID["below_home"].format(path=folder.relative_to(self._home))
        return _SAID["elsewhere"].format(path=folder)

    def _summary(self, args: dict[str, Any]) -> str:
        """Say what a call does: the command and the folder it starts in."""
        where = Path(str(args["start"])) if args.get("start") else self._where()
        command = repr(str(args.get("command", "")))
        return _SAID["summary"].format(command=command, folder=self._shown(where))

    def _prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        """Check the request, then bind the folder the command will start in.

        The audit and the run both read it from the arguments, so they name the same folder.
        """
        return {**self._owner_request(args), "start": str(self._where())}

    @staticmethod
    def _owner_request(args: dict[str, Any]) -> dict[str, Any]:
        """Refuse unless the owner's own words, alone, asked for it.

        `refuse_unless_owner` raises `OperationError` for a request that is not the owner's (PC
        audio, under the owner's grant too, or a scheduled job) or that outside text came into.
        The grant hands PC audio the owner's tools, but never the shell: nothing asks first any
        more (ADR 0041), and a shell command the owner did not say is refused.
        """
        refuse_unless_owner(
            current_request(),
            _SAID["action"],
            allowed_outside=frozenset(),
            allow_overlap=False,
        )
        return args

    def run(self, args: dict[str, Any]) -> Result:
        """Run the command once and return its exit status and output.

        `OperationError` says that the request is not the owner's own, or that nothing ran.
        """
        self._owner_request(args)
        done = ended_by_program(
            self._program,
            "pc_shell",
            {"command": args["command"], "start": args.get("start")},
            unit=f"jarvis-shell-{secrets.token_hex(6)}",
            limit_s=self._config.timeout_s,
            setting=self._setting,
        )
        return Result(
            done["text"],
            Origin.SHELL,
            ok=done["ok"],
            spoken=done["spoken"],
            acted=not done["ok"],
        )

    def operations(self) -> list[Operation]:
        """Return `pc_shell` when `[shell] enabled` is set, else nothing."""
        if not self._config.enabled:
            return []
        return [
            Operation.of(
                "pc_shell",
                self.run,
                spoken_summary=self._summary,
                prepare=self._prepare,
                serious=lambda args: serious_command(str(args.get("command", ""))),
            ),
        ]


def shell_ops(
    tools: ToolsConfig,
    config: ShellConfig,
    home: Path,
    *,
    max_chars: int,
    workspace: Path | None = None,
) -> ShellOps:
    """Return `pc_shell` with the program that the settings name."""
    program = command_program(tools)
    return ShellOps(config, home, program, max_chars=max_chars, workspace=workspace)
