"""`run_command`: run a shell command in a project folder, in a sandbox, for coding work.

Offered only in coding mode (ADR 0033), so the model can do what a
developer does at a terminal: `git`, `bun`, tests, linters, a build. Each command runs once, as
the owner's user, inside `bwrap` (bubblewrap) inside the same limited user scope `pc_shell` uses
(`systemd-run --user --scope` with memory, CPU, task and run-time limits, behind `setpriv
--no-new-privs`). In the sandbox:

- the system (`/usr`, `/etc`) is read-only, and the tools `[coding.shell] tool_paths` names (bun
  and node installs) are read-only and on `PATH`;
- the project folder is the only place it can write, besides its own empty `/tmp` and home,
  which go when it ends; the owner's home, keys and other projects are not there at all. Inside
  it, git's own executable configuration is read-only: the repository's `config` and
  `config.worktree`, its `hooks` and `info` (and the same for its submodules and worktrees), so a
  command can commit and fetch but cannot plant a hook, an alias or `core.fsmonitor` for the
  owner's next `git status` outside the sandbox. It can still lead git
  to configuration of its own: with a repository it makes, with the `.git` file of a submodule or
  worktree inside the project, or with a new `.git/commondir`;
- it reaches the network, so `bun add` and `git clone` work, but connects only to TCP ports 53, 80
  and 443 (Landlock, applied by the system's `python3` before the command starts), so it cannot
  open a TCP connection to this PC's own services on other ports (a browser's debugging
  port, a model server); it cannot reach other processes' abstract sockets or signal them
  either. The fence is by port, not by address: the home network and the tailnet are reachable
  on those three ports, which the web tools refuse. A kernel without Landlock's network rules
  (ABI 6, Linux 6.12) runs nothing;
- every process it started is killed when it ends: nothing is left running.

`jarvis-tools` judges the project folder, opens it, builds that sandbox and runs the command there
(ADR 0080), also one that goes on in the background (`background`, `stop_command`): a dev server or
a watcher, in a scope of its own, which must listen on this PC only and ends with its time, the
conversation, coding mode or Jarvis. Without the program nothing runs.

The folder must be one the file operations may write (`Boundary.writable`), never a write root
itself or the workspace root. A command runs at once (ADR 0041), a serious one
(`jarvis_host.pc.serious`) included, and is refused for a request PC audio played over. Its
output is
other programs' words, kept as data (`Origin.SHELL`).
"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis import contract, wording
from jarvis.operations import (
    Operation,
    OperationError,
    OperationStoppedError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.policy import ON_THE_PC, Origin
from jarvis_host.pc import shell
from jarvis_host.pc.files import boundary_setting
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.serious import serious_command
from jarvis_host.pc.shell import (
    DONE,
    ENDING_S,
    FAILED,
    SESSION,
    command_program,
    ended_by_program,
    has,
    not_run,
)

if TYPE_CHECKING:
    from jarvis.config import CodingShellConfig
    from jarvis.config_tools import ToolsConfig
    from jarvis_host.pc.boundary import Boundary
    from jarvis_host.toolprogram import ToolProgram

_SAID: dict[str, str] = contract.CODING["said"]
_KEPT: dict[str, Any] = contract.CODING["background"]  # commands that go on in the background
START_WAIT_S: float = _KEPT["settle_s"]  # how long a start waits for the command to listen or end
BWRAP = "/usr/bin/bwrap"
OUTSIDE_TEXT = _SAID["outside_text"]
# Outside text that does not make a command serious: the PC's own (the owner's files, command
# output, listings, skills), now or remembered (the owner's choice, 2026-12-02, ADR 0033).
OWN_TEXT = frozenset(
    {origin.value for origin in ON_THE_PC} | set(contract.GATE["origins"]["remembered_on_the_pc"])
)


class CodingShell:
    """`run_command` over `[coding.shell]` and the file operations' boundary."""

    def __init__(  # ruff: ignore[too-many-parameters] - the settings, the program and where it works
        self,
        config: CodingShellConfig,
        boundary: Boundary,
        program: ToolProgram,
        *,
        max_chars: int,
        author: str = "Jarvis",
        bwrap: str = BWRAP,
    ) -> None:
        """Run commands as `config` limits them, within `boundary`, keeping `max_chars` of output.

        `author` names the commits a command makes (`git commit`).
        """
        super().__init__()
        self._config = config
        self._bwrap = bwrap
        self._program = program
        self._setting = {
            "boundary": boundary_setting(boundary),
            "tools": [str(Path(path).expanduser()) for path in config.tool_paths],
            "author": author,
            "bwrap": bwrap,
            "room": max_chars,
            **config.model_dump(
                include={
                    "timeout_s",
                    "memory_max_mib",
                    "cpu_percent",
                    "tasks_max",
                    "background_max_s",
                    "max_background",
                }
            ),
        }
        self._whose = secrets.token_hex(6)  # what tells this conversation's commands apart
        # What the program was asked to keep running, by id: the scope and the command.
        self._kept: dict[str, tuple[str, str]] = {}

    def _ask(self, name: str, args: dict[str, Any], *, only_reads: bool = False) -> dict[str, Any]:
        """Return what the program says, nothing when it is not there, ended or hung.

        A call that `only_reads` is left when the request is stopped (`ToolProgram.call`).
        """
        request = current_request()
        try:
            said = self._program.call(
                name,
                args,
                session=SESSION,
                within=ENDING_S,
                setting=self._setting,
                stopped=request.cancelled if only_reads and request is not None else None,
                only_reads=only_reads,
            )
        except TimeoutError:
            return {}
        return said if isinstance(said, dict) else {}

    def folder(self, raw: str) -> Path:
        """Return the project folder a command may write, resolved.

        Raises:
            OperationError: it is outside the folders Jarvis may write, not a folder, or there is
                no answer.
        """
        said = self._ask("bind_project", {"folder": raw}, only_reads=True)
        match said:
            case {"failed": failed} if has(failed, FAILED):
                failure = not_run(failed)
                raise failure
            case {"done": str(done)}:
                return Path(done)
            case _:
                raise OperationError(contract.SHELL["said"]["not_started"])

    @staticmethod
    def _owner_request(args: dict[str, Any]) -> dict[str, Any]:
        """Refuse a command for a request that is not the owner's own.

        That is PC audio (under the owner's grant too), a schedule, or a microphone request PC
        audio played over (#86): nothing asks first (ADR 0041), and a quiet upload is not serious.
        """
        refuse_unless_owner(current_request(), _SAID["action"], allow_overlap=False)
        return args

    def _prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        """Check the request and bind the resolved folder, so the audit and the run agree."""
        self._owner_request(args)
        return {**args, "folder": str(self.folder(str(args["folder"])))}

    @staticmethod
    def _summary(args: dict[str, Any]) -> str:
        """Word the action for an uncertain outcome: the command as written, the folder by name.

        It is offered only where questions are read, not heard (the chat), so the
        command is not spelled out as `pc_shell`'s spoken question is.
        """
        folder = Path(str(args.get("folder", "")))
        return _SAID["summary"].format(name=folder.name, command=args.get("command", ""))

    @staticmethod
    def serious(args: dict[str, Any]) -> str:
        """Return why this command is serious (`jarvis_host.pc.serious`), or "".

        A command in a request that text from off the PC came into, or whose remembered
        conversation holds such text, is serious whatever it says: the text may have asked for
        it. The PC's own text (the owner's files, command output, skills) does not count.
        """
        request = current_request()
        if request is not None and request.outside - OWN_TEXT:
            return OUTSIDE_TEXT
        return serious_command(str(args.get("command", "")))

    def run(self, args: dict[str, Any]) -> Result:
        """Run the command once in its sandbox; return its exit status and output.

        With `background` it goes on, and what is returned is how it began.
        """
        self._owner_request(args)
        asked = {"command": args["command"], "folder": args["folder"]}
        unit = f"jarvis-coding-{secrets.token_hex(6)}"
        limit_s, name, job = self._config.timeout_s, "run_command", ""
        if args.get("background"):
            limit_s, name, job = START_WAIT_S, "start_command", secrets.token_hex(3)
            asked |= {"id": job, "whose": self._whose}
        done = ended_by_program(
            self._program, name, asked, unit=unit, limit_s=limit_s, setting=self._setting
        )
        if job and done["ok"]:
            self._kept[job] = (unit, str(args["command"]))
            request = current_request()
            if request is not None and request.cancelled():
                self._end_unheard(job)
        return Result(
            done["text"],
            Origin.SHELL,
            ok=done["ok"],
            spoken=done["spoken"],
            acted=done["acted"],
        )

    def _end_unheard(self, job: str) -> None:
        """End a command that the program let run just before it was told of the stop.

        Raises:
            OperationStoppedError: it ended.
            UncertainOutcomeError: it was not seen to end.
        """
        said = self._ask("stop_command", {"id": job, "whose": self._whose})
        unit, _ = self._kept.pop(job)
        if has(done := said.get("done"), DONE):
            ended = done["ok"] or not done["acted"]  # neither: it had ended by itself
        else:  # the program ended, and the command with it, or hung
            ended = shell.end_scope(unit)
        if not ended:
            raise UncertainOutcomeError(contract.SHELL["said"]["left"])
        raise OperationStoppedError(shell.STOPPED)

    def stop(self, args: dict[str, Any]) -> Result:
        """Stop one background command by its id."""
        job = str(args["id"])
        said = self._ask("stop_command", {"id": job, "whose": self._whose})
        unit, command = self._kept.pop(job, ("", ""))
        if has(done := said.get("done"), DONE):
            return Result(done["text"], ok=done["ok"], acted=done["acted"])
        if not unit:
            unknown = _KEPT["unknown"].format(id=job, running=", ".join(self._kept) or "none")
            return Result(wording.line(wording.NOT_RUN, unknown), ok=False)
        # The program that kept it has ended, and the command with it. If that hung instead, its
        # scope is ended here.
        shell.end_scope(unit)
        lost = _KEPT["lost"].format(id=job, command=command[:60])
        return Result(wording.line(wording.NOT_RUN, lost), ok=False)

    def reset(self) -> None:
        """End every background command: the conversation they served is gone."""
        if self._kept and not self._ask("stop_commands", {"whose": self._whose}):
            for unit, _ in self._kept.values():
                shell.end_scope(unit)
        self._kept.clear()

    def operations(self) -> list[Operation]:
        """Return `run_command` when `[coding.shell] enabled` is set and bwrap is there."""
        if not self._config.enabled or not Path(self._bwrap).is_file():
            return []
        keeps = self._config.max_background > 0
        return [
            Operation.of(
                "run_command",
                self.run,
                {"seconds": f"{self._config.timeout_s:g}", "keeps": keeps},
                spoken_summary=self._summary,
                prepare=self._prepare,
                serious=self.serious,
            ),
            *(
                [
                    Operation.of(
                        "stop_command",
                        self.stop,
                    )
                ]
                if keeps
                else []
            ),
        ]


def coding_shell(
    tools: ToolsConfig,
    config: CodingShellConfig,
    boundary: Boundary,
    *,
    max_chars: int,
    author: str,
) -> CodingShell:
    """Return `run_command` with the program that the settings name."""
    program = command_program(tools)
    return CodingShell(config, boundary, program, max_chars=max_chars, author=author)
