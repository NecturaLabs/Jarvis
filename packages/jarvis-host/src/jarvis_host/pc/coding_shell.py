"""`run_command`: run a shell command in a project folder, in a sandbox, for coding work.

Offered only in coding mode (the chat and T3 Code, ADR 0033), so the model can do what a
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
  open a TCP connection to this PC's own services on other ports (T3 Code, a browser's debugging
  port, a model server); it cannot reach other processes' abstract sockets or signal them
  either. The fence is by port, not by address: the home network and the tailnet are reachable
  on those three ports, which the web tools refuse. A kernel without Landlock's network rules
  (ABI 6, Linux 6.12) runs nothing;
- every process it started is killed when it ends: nothing is left running.

The folder must be one the file operations may write (`Boundary.writable`), never a write root
itself or the workspace root. A command runs at once (ADR 0041), a serious one
(`jarvis_host.pc.serious`) included, and is refused for a request PC audio played over. Its
output is
other programs' words, kept as data (`Origin.SHELL`).
"""

import contextlib
import errno
import logging
import math
import os
import secrets
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from jarvis import wording
from jarvis.operations import (
    REMEMBERED_LISTING,
    REMEMBERED_OWN,
    REMEMBERED_PRIVATE,
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
    cut_inert,
)
from jarvis.policy import ON_THE_PC, Origin
from jarvis_host.pc.background import Background, Process, free_port
from jarvis_host.pc.files import FileRefusalError, open_folder
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.serious import serious_command
from jarvis_host.pc.shell import (
    DESCRIPTION,
    HEADROOM,
    MAX_COMMAND,
    SETPRIV,
    SYSTEMD_RUN,
    OpenRunner,
    end_scope,
    run_in_scope,
    start_in_scope,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis.config import CodingShellConfig
    from jarvis_host.pc.files import Boundary

log = logging.getLogger(__name__)

BWRAP = "/usr/bin/bwrap"
PATH = "/usr/local/bin:/usr/bin"
# Inside the sandbox: an empty home on its own tmpfs, gone when the command ends; never the
# PC's /tmp.
SANDBOX_HOME = "/tmp/home"  # ruff: ignore[hardcoded-temp-file] - a path inside bwrap's own tmpfs
GIT_EMAIL = "jarvis@localhost"
RESOLVER = Path("/run/systemd/resolve")  # where /etc/resolv.conf points on systemd-resolved
PYTHON = "/usr/bin/python3"
NET_PORTS = (53, 80, 443)  # the TCP ports a command may connect to: DNS, HTTP and HTTPS
LANDLOCK_ABI = 6  # network rules (4) and scoping of abstract sockets and signals (6)
FENCED = 126  # the exit status when the fence could not be put up: nothing ran
CHANGED = "the project folder changed after the command was checked. Nothing was run."
NOT_STARTED = "the command could not be started."
OUTSIDE_TEXT = "text from off this PC came into this request or the conversation it remembers"
# Outside text that does not make a command serious: the PC's own (the owner's files, command
# output, listings, skills), now or remembered (the owner's choice, 2026-12-02, ADR 0033).
OWN_TEXT = frozenset(
    {origin.value for origin in ON_THE_PC}
    | {REMEMBERED_OWN, REMEMBERED_LISTING, REMEMBERED_PRIVATE}
)
# What in a git folder can make git run a program: read-only inside the sandbox.
GIT_FILES = ("config", "config.worktree")
GIT_FOLDERS = ("hooks", "info")
MOST_LINKS = 40  # on one path, as in Linux itself
# Run inside the sandbox by the system's python3 (no site, no Jarvis), before the command: a
# Landlock domain that allows TCP connects only to `NET_PORTS` and keeps abstract Unix sockets
# and signals inside, then the shell. Binding stays open, so a project's own server can listen.
FENCE = """\
import ctypes, os, struct, sys
libc = ctypes.CDLL(None, use_errno=True)
call = libc.syscall
call.restype = ctypes.c_long
need, ports, command = int(sys.argv[1]), sys.argv[2].split(","), sys.argv[3]
abi = call(444, None, ctypes.c_size_t(0), ctypes.c_uint32(1))
if abi < need:
    sys.stderr.write(f"run_command: this kernel's Landlock (ABI {abi}) cannot fence the network\\n")
    sys.exit(126)
attr = ctypes.create_string_buffer(struct.pack("QQQ", 0, 2, 3), 24)
fd = call(444, attr, ctypes.c_size_t(24), ctypes.c_uint32(0))
ok = fd >= 0
for port in ports:
    rule = ctypes.create_string_buffer(struct.pack("QQ", 2, int(port)), 16)
    ok = ok and call(445, ctypes.c_int(fd), ctypes.c_int(2), rule, ctypes.c_uint32(0)) == 0
ok = ok and libc.prctl(38, 1, 0, 0, 0) == 0
ok = ok and call(446, ctypes.c_int(fd), ctypes.c_uint32(0)) == 0
if not ok:
    sys.stderr.write(f"run_command: the network fence failed: {os.strerror(ctypes.get_errno())}\\n")
    sys.exit(126)
os.close(fd)
os.execv("/bin/sh", ["/bin/sh", "-c", command])
"""


class CodingShell:
    """`run_command` over `[coding.shell]` and the file operations' boundary."""

    def __init__(  # ruff: ignore[too-many-parameters] - collaborators and keyword-only settings
        self,
        config: CodingShellConfig,
        boundary: Boundary,
        *,
        max_chars: int,
        author: str = "Jarvis",
        runner: OpenRunner = run_in_scope,
        bwrap: str = BWRAP,
        background: Background | None = None,
        starter: Callable[[list[str], tuple[int, ...]], Process] | None = None,
    ) -> None:
        """Run commands as `config` limits them, within `boundary`, keeping `max_chars` of output.

        `author` names the commits a command makes (`git commit`).
        """
        super().__init__()
        self._config = config
        self._boundary = boundary
        self._max_chars = max_chars
        self._author = author
        self._runner = runner
        self._bwrap = bwrap
        self.background = background or Background(end_scope)
        self._starter = starter or start_in_scope

    def tools(self) -> list[Path]:
        """Return the tool folders that exist, as named, for the sandbox's `PATH`."""
        found: list[Path] = []
        for raw in self._config.tool_paths:
            path = Path(raw).expanduser()
            if path.is_dir():
                found.append(path)
        return list(dict.fromkeys(found))

    def folder(self, raw: str) -> Path:
        """Return the project folder a command may write, resolved.

        Raises:
            OperationError: it is outside the folders Jarvis may write, or not a folder.
        """
        try:
            path = self._boundary.writable(raw)
        except FileRefusalError as exc:
            if self._a_write_root(raw):
                msg = (
                    "that is a folder projects go in, not a project: a command runs in a "
                    "project's own folder inside it. Make that folder first (write_file a "
                    "file into it), then run the command there."
                )
                raise OperationError(msg, note=exc.note) from exc
            error = (
                OperationRefusedError if isinstance(exc, OperationRefusedError) else OperationError
            )
            raise error(str(exc), origin=exc.origin, note=exc.note) from exc
        if not path.is_dir():
            msg = "that is not a folder. Make the project folder first."
            raise OperationError(msg)
        return path

    def _a_write_root(self, raw: str) -> bool:
        """Whether `raw` names a write root itself, a folder projects are made in."""
        try:
            path = self._boundary.readable(raw, folder=True)
        except FileRefusalError:
            return False
        return path in self._boundary.write_roots

    @contextlib.contextmanager
    def command_line(
        self, command: str, folder: Path, unit: str, *, port: int | None = None
    ) -> Generator[tuple[list[str], tuple[int, ...]]]:
        """Give the argument list that runs `command` in `folder`'s sandbox, in scope `unit`.

        With it come the open files that bwrap mounts by their numbers. A command still running in
        a folder above can put a link at any name in between, and a mount by name would follow it.

        With `port` it is a background command: it may run `background_max_s`, and `$PORT` and
        `$HOST` tell it where to listen.

        Raises:
            OperationError: a link, or nothing, stands now where the folder was checked.
        """
        with _Opened() as opened:
            try:
                project = opened.keep(open_folder(folder))
            except (FileNotFoundError, NotADirectoryError) as exc:
                raise OperationError(CHANGED) from exc
            except OSError as exc:
                raise OperationError(CHANGED if exc.errno == errno.ELOOP else NOT_STARTED) from exc
            mounts = [
                *opened.mount("--bind-fd", project, folder),
                *_git_guard(folder, project, opened),
            ]
            tools = self._tool_mounts(opened)
            yield self._argv(command, folder, unit, tools, mounts, port), tuple(opened.given)

    def _tool_mounts(self, opened: _Opened) -> dict[Path, list[str]]:
        """Return the mount of each tool folder, opened; one that led through a planted link is not.

        Raises:
            OSError: no more files can be opened.
        """
        mounts: dict[Path, list[str]] = {}
        for tool in self.tools():
            try:
                folder = opened.keep(open_folder(self._followed(tool)))
            except OSError as exc:
                if exc.errno in {errno.EMFILE, errno.ENFILE}:
                    raise
                log.warning("the tool folder %s is left out: %s", tool, exc)
            else:
                mounts[tool] = opened.mount("--ro-bind-fd", folder, tool)
        return mounts

    def _followed(self, path: Path) -> Path:
        """Return where `path` leads through the owner's own links, such as a tool manager's.

        A link that a command could have put there stays in it, for `open_folder` to refuse.
        """
        names = list(reversed(path.parts[1:]))
        at, links = Path("/"), 0
        while names:
            name = names.pop()
            if name == "..":
                at = at.parent
                continue
            at /= name
            if at.is_symlink() and not self._could_be_planted(at) and links < MOST_LINKS:
                target = at.readlink()
                at = Path("/") if target.is_absolute() else at.parent
                names += reversed([part for part in target.parts if part != "/"])
                links += 1
        return at

    def _could_be_planted(self, path: Path) -> bool:
        """Return whether some command may write at `path`: every one gets a folder of a write root.

        That folder is never a hidden one, but in the workspace; what is in it may well be.
        """
        for root in self._boundary.write_roots:
            if path.is_relative_to(root):
                below = path.relative_to(root).parts
                hidden = bool(below) and below[0].startswith(".")
                if root == self._boundary.workspace or not hidden:
                    return True
        return False

    def _argv(  # ruff: ignore[too-many-parameters, too-many-positional-parameters] - one command line's parts
        self,
        command: str,
        folder: Path,
        unit: str,
        tools: dict[Path, list[str]],
        project: list[str],
        port: int | None,
    ) -> list[str]:
        cfg = self._config
        limits = {
            "MemoryMax": f"{cfg.memory_max_mib}M",
            "MemorySwapMax": "0",
            "CPUQuota": f"{cfg.cpu_percent}%",
            "TasksMax": str(cfg.tasks_max),
            "RuntimeMaxSec": str(
                math.ceil(cfg.timeout_s if port is None else cfg.background_max_s)
            ),
        }
        mounts = [
            *("--ro-bind", "/usr", "/usr"),
            *("--symlink", "usr/bin", "/bin"),
            *("--symlink", "usr/bin", "/sbin"),
            *("--symlink", "usr/lib", "/lib"),
            *("--symlink", "usr/lib", "/lib64"),
            *("--ro-bind", "/etc", "/etc"),
            *("--proc", "/proc"),
            *("--dev", "/dev"),
            *("--tmpfs", "/tmp"),  # ruff: ignore[hardcoded-temp-file] - bwrap mounts a new empty one
            *("--tmpfs", "/run"),
            *("--ro-bind-try", str(RESOLVER), str(RESOLVER)),
            *(part for mount in tools.values() for part in mount),
            *("--dir", SANDBOX_HOME),
            *project,
            *("--chdir", str(folder)),
        ]
        environment = {
            "PATH": ":".join([*(str(tool) for tool in tools), PATH]),
            "HOME": SANDBOX_HOME,
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "CI": "1",  # tools run headless and ask nothing
            "GIT_AUTHOR_NAME": self._author,
            "GIT_AUTHOR_EMAIL": GIT_EMAIL,
            "GIT_COMMITTER_NAME": self._author,
            "GIT_COMMITTER_EMAIL": GIT_EMAIL,
            **({"PORT": str(port), "HOST": "127.0.0.1"} if port is not None else {}),
        }
        return [
            SYSTEMD_RUN,
            "--user",
            "--scope",
            "--quiet",
            "--collect",
            "--expand-environment=no",
            f"--unit={unit}",
            f"--description={DESCRIPTION}",
            *[part for key, value in limits.items() for part in ("-p", f"{key}={value}")],
            "--",
            SETPRIV,
            "--no-new-privs",
            self._bwrap,
            "--unshare-all",
            "--share-net",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            *[part for key, value in environment.items() for part in ("--setenv", key, value)],
            *mounts,
            "--",
            PYTHON,
            "-I",
            "-S",
            "-c",
            FENCE,
            str(LANDLOCK_ABI),
            ",".join(str(port) for port in NET_PORTS),
            command,
        ]

    @staticmethod
    def _owner_request(args: dict[str, Any]) -> dict[str, Any]:
        """Refuse a command for a request that is not the owner's own.

        That is PC audio (under the owner's grant too), a schedule, or a microphone request PC
        audio played over (#86): nothing asks first (ADR 0041), and a quiet upload is not serious.
        """
        refuse_unless_owner(current_request(), "run a command", allow_overlap=False)
        return args

    def _prepare(self, args: dict[str, Any]) -> dict[str, Any]:
        """Check the request and bind the resolved folder, so the audit and the run agree."""
        self._owner_request(args)
        return {**args, "folder": str(self.folder(str(args["folder"])))}

    @staticmethod
    def _summary(args: dict[str, Any]) -> str:
        """Word the action for an uncertain outcome: the command as written, the folder by name.

        It is offered only where questions are read, not heard (the chat, a coding app), so the
        command is not spelled out as `pc_shell`'s spoken question is.
        """
        folder = Path(str(args.get("folder", "")))
        return f"run this command in the project folder {folder.name}: {args.get('command', '')}"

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

        Raises:
            OperationError: the request is not the owner's, the folder changed or is not
                allowed, or the command could not start.
        """
        self._owner_request(args)
        folder = Path(str(args["folder"]))
        if self.folder(str(folder)) != folder:
            raise OperationError(CHANGED)
        command = str(args["command"])
        unit = f"jarvis-coding-{secrets.token_hex(6)}"
        if args.get("background"):
            return self._start_background(command, folder, unit)
        try:
            with self.command_line(command, folder, unit) as (argv, files):
                ran = self._runner(
                    argv, unit, self._config.timeout_s, self._max_chars * 4, pass_fds=files
                )
        except OSError as exc:
            log.warning("the command could not be started: %s", exc)
            raise OperationError(NOT_STARTED) from exc
        output = ran.output
        kept = cut_inert(output, max(self._max_chars // 2, self._max_chars - HEADROOM))
        if kept != output:
            output = f"{kept}\n[output cut at {len(kept)} characters]"
        if not ran.ended:
            log.warning("the command's scope %s could not be seen ended", unit)
            head = wording.line(
                wording.UNCERTAIN, "the command ran, but something it started may still be running"
            )
            said = "The command ran, but something it started may still be running."
            return Result(f"{head}\n{output}", Origin.SHELL, ok=False, spoken=said, acted=True)
        if ran.status is None:
            seconds = f"{self._config.timeout_s:g} seconds"
            head = wording.line(
                wording.STOPPED,
                f"the command ran out of time after {seconds}, and everything it started was ended",
            )
            said = f"The command ran out of time after {seconds} and was ended."
            return Result(f"{head}\n{output}", Origin.SHELL, ok=False, spoken=said, acted=True)
        if ran.status == FENCED and output.startswith("run_command:"):
            head = wording.line(
                wording.FAILED, "the command's sandbox could not be set up, so nothing ran"
            )
            return Result(
                f"{head}\n{output}",
                Origin.SHELL,
                ok=False,
                spoken="The command's sandbox could not be set up, so nothing ran.",
            )
        if ran.status == 0:
            return Result(f"Exit status 0.\n{output}", Origin.SHELL, acted=True)
        if ran.status < 0:
            why = f"the command was ended by signal {-ran.status}, perhaps by a limit"
        else:
            why = f"the command ended with exit status {ran.status}"
        head = wording.line(wording.FAILED, why)
        return Result(f"{head}\n{output}", Origin.SHELL, ok=False, acted=True)

    def _start_background(self, command: str, folder: Path, unit: str) -> Result:
        """Start `command` to keep running (a dev server); say where it listens and its id.

        Raises:
            OperationError: the command could not be started.
        """
        running = self.background.running()
        if len(running) >= self._config.max_background:
            listed = ", ".join(f"{job.id} ({job.command[:40]})" for job in running)
            return Result(
                wording.line(
                    wording.NOT_RUN,
                    f"{len(running)} background commands already run: {listed}",
                    "Stop one with stop_command first.",
                ),
                ok=False,
            )
        port = free_port()
        try:
            with self.command_line(command, folder, unit, port=port) as (argv, files):
                process = self._starter(argv, files)
        except OSError as exc:
            log.warning("the background command could not be started: %s", exc)
            raise OperationError(NOT_STARTED) from exc
        job = self.background.start(process, unit, command, folder, port)
        self.background.settle(job)
        output = cut_inert(self.background.output(job), self._max_chars // 2)
        if job.ended:
            head = wording.line(wording.FAILED, f"the background command stopped: {job.ended}")
            return Result(f"{head}\n{output}", Origin.SHELL, ok=False, acted=True)
        ports = self.background.ports(job)
        where = (
            ", ".join(f"http://127.0.0.1:{port}/" for port in ports)
            if ports
            else f"nothing yet (it was given port {job.port} in $PORT)"
        )
        return Result(
            f"Started in the background as {job.id} (scope {job.unit}, process {job.pid}); it "
            f"listens on {where}. It keeps running while you work, at most "
            f"{self._config.background_max_s / 3600:g} hours, until stop_command {job.id}, the "
            "conversation is cleared or coding mode ends. Give the owner the link to try it.\n"
            f"{output}",
            Origin.SHELL,
            acted=True,
        )

    def stop(self, args: dict[str, Any]) -> Result:
        """Stop one background command by its id."""
        job = self.background.stop(str(args["id"]), "the owner's work no longer needs it")
        if job is None:
            running = ", ".join(job.id for job in self.background.running()) or "none"
            return Result(
                wording.line(
                    wording.NOT_RUN, f"no background command {args['id']} runs (running: {running})"
                ),
                ok=False,
            )
        return Result(f"Stopped background command {job.id} ({job.command[:60]}).", acted=True)

    def reset(self) -> None:
        """End every background command: the conversation they served is gone."""
        self.background.stop_all("the conversation was cleared")

    def operations(self) -> list[Operation]:
        """Return `run_command` when `[coding.shell] enabled` is set and bwrap is there."""
        if not self._config.enabled or not Path(self._bwrap).is_file():
            return []
        keeps = self._config.max_background > 0
        return [
            Operation(
                "run_command",
                "Run a shell command in a project folder, as a developer would at a terminal: "
                "git, tests, linters, a build. It runs headless in a sandbox that can write "
                "only that folder and reaches the network; everything it starts is stopped when "
                f"it ends, after at most {self._config.timeout_s:g} seconds."
                + (
                    " With background, it keeps running instead (a dev server for the owner to "
                    "try): it gets a free port in $PORT, must listen on 127.0.0.1, and its id "
                    "stops it (stop_command)."
                    if keeps
                    else ""
                ),
                {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "minLength": 1, "maxLength": MAX_COMMAND},
                        "folder": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 4096,
                            "description": "The project folder to run it in.",
                        },
                        **(
                            {
                                "background": {
                                    "type": "boolean",
                                    "description": "Keep it running (a dev server).",
                                }
                            }
                            if keeps
                            else {}
                        ),
                    },
                    "required": ["command", "folder"],
                    "additionalProperties": False,
                },
                self.run,
                targets=(),  # a command of a project's own files: its sandbox is the limit
                spoken_summary=self._summary,
                prepare=self._prepare,
                serious=self.serious,
                audit_text=False,
            ),
            *(
                [
                    Operation(
                        "stop_command",
                        "Stop a command run_command keeps running in the background, by its id, "
                        "once the owner no longer needs it.",
                        {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "minLength": 1, "maxLength": 20}
                            },
                            "required": ["id"],
                            "additionalProperties": False,
                        },
                        self.stop,
                        side_effect=True,
                        targets=(),  # the id run_command gave
                        spoken_summary=lambda a: f"stop background command {a.get('id', '')}",
                    )
                ]
                if keeps
                else []
            ),
        ]


class _Opened:
    """Files and folders opened for bwrap, never through a link, and closed together."""

    def __init__(self) -> None:
        """Start with none."""
        super().__init__()
        self._all: list[int] = []
        # What bwrap mounts, and closes. Any other would stay open in the command, which could
        # reach around the read-only parts through it.
        self.given: list[int] = []

    def __enter__(self) -> Self:
        """Give itself."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close all: bwrap has its own by now."""
        for fd in self._all:
            os.close(fd)

    def keep(self, fd: int) -> int:
        """Close `fd` with the others."""
        self._all.append(fd)
        return fd

    def mount(self, how: str, fd: int, path: Path) -> list[str]:
        """Give `fd` to bwrap, to be mounted at `path`."""
        self.given.append(fd)
        return [how, str(fd), str(path)]

    def inner(self, name: str, at: int, *, kind: Callable[[int], bool]) -> int | None:
        """Open `name` in the open folder `at`; None when it is missing or not of this `kind`."""
        try:
            # It is only named to bwrap: a pipe is not waited for, and a link is itself.
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=at)
        except FileNotFoundError:
            return None
        if not kind(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return self.keep(fd)


def _git_guard(folder: Path, project: int, opened: _Opened) -> list[str]:
    """Return bwrap's mounts that keep git's executable configuration in `folder` read-only.

    The project's `.git` folder is bound onto itself, so it cannot be renamed or replaced, and
    its `config`, `config.worktree`, `hooks` and `info` are bound read-only over it; the same for
    each submodule's and worktree's git folder. A `hooks` or `info` folder that is missing gets
    an empty read-only one, so a command cannot make it. Objects, refs and the index stay
    writable: commits and fetches work.
    """
    top = folder / ".git"
    git = opened.inner(".git", project, kind=stat.S_ISDIR)
    if git is None:
        return []  # none, or a worktree's `.git` file pointing outside the project
    mounts = opened.mount("--bind-fd", git, top)
    for path, gitdir in [(top, git), *_inner_git_dirs(top, git, opened)]:
        for name in GIT_FILES:
            file = opened.inner(name, gitdir, kind=stat.S_ISREG)
            if file is not None:
                mounts += opened.mount("--ro-bind-fd", file, path / name)
        for name in GIT_FOLDERS:
            inner = opened.inner(name, gitdir, kind=stat.S_ISDIR)
            if inner is not None:
                mounts += opened.mount("--ro-bind-fd", inner, path / name)
            elif gitdir == git and not _is_there(name, git):
                mounts += ["--tmpfs", str(path / name), "--remount-ro", str(path / name)]
    return mounts


def _is_there(name: str, at: int) -> bool:
    try:
        os.stat(name, dir_fd=at, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _inner_git_dirs(path: Path, gitdir: int, opened: _Opened) -> list[tuple[Path, int]]:
    """Return the git folders inside `gitdir`: its worktrees' and its submodules' at any depth."""
    found: list[tuple[Path, int]] = []
    worktrees = opened.inner("worktrees", gitdir, kind=stat.S_ISDIR)
    if worktrees is not None:
        found += [
            (path / "worktrees" / name, inner)
            for name, inner in _folders(worktrees, opened)
            if _is_git_dir(inner)
        ]
    modules = opened.inner("modules", gitdir, kind=stat.S_ISDIR)
    # A submodule's name may hold slashes: modules/a/b.
    waiting = [] if modules is None else [(path / "modules", modules)]
    while waiting:
        above, holder = waiting.pop()
        for name, inner in _folders(holder, opened):
            if _is_git_dir(inner):
                found += [(above / name, inner), *_inner_git_dirs(above / name, inner, opened)]
            else:
                waiting.append((above / name, inner))
    return found


def _folders(at: int, opened: _Opened) -> list[tuple[str, int]]:
    """Open every folder in the open folder `at`."""
    names = sorted(entry.name for entry in Path(f"/proc/self/fd/{at}").iterdir())
    inner = ((name, opened.inner(name, at, kind=stat.S_ISDIR)) for name in names)
    return [(name, fd) for name, fd in inner if fd is not None]


def _is_git_dir(at: int) -> bool:
    """Return whether git takes the open folder `at` for one of its own: `HEAD` may be a link."""
    try:
        head = os.stat("HEAD", dir_fd=at, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return False
    return stat.S_ISREG(head) or stat.S_ISLNK(head)
