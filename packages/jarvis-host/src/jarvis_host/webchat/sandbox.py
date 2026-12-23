"""The sandbox of a web request's tools."""

import logging
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import jarvis
from jarvis import config, contract
from jarvis_host.services import SPEECH_UNIT
from jarvis_host.webchat.profilefiles import SHOWN, checked
from jarvis_host.webchat.shell import BWRAP, ISOLATED, SYSTEM
from jarvis_host.webchat.usrview import view
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Generator

    from pydantic import BaseModel

    from jarvis_host.webchat.videos import VideoHost
    from jarvis_host.webchat.workspaces import Workspaces

log = logging.getLogger(__name__)

LIMIT_KEYS = frozenset(
    {
        "max_seconds",
        "max_steps",
        "max_tool_calls",
        "max_lookups",
        "thorough_seconds",
        "thorough_lookups",
        "no_progress_calls",
        "reply_tokens",
        "tool_text_chars",
        "memory_tokens",
        "auto_compact_percent",
        "thinking_tokens",
        "thinking_raised_tokens",
        "response_format",
    }
)
_RESPONSE_FORMATS = frozenset({"concise", "normal", "verbose"})
WRITE_S = 10.0  # a line to a sandbox: one that does not read it for this long is ended
SOURCE = Path(__file__).resolve().parents[2]
TOOL_PROGRAM = "/jarvis/bin/jarvis-tools"  # inside the sandbox of `toolhost`


def find_agent_browser(explicit: Path | None = None) -> Path | None:
    """Return the real `agent-browser` executable on the host, resolving version-manager shims."""
    if explicit is not None:
        resolved = explicit.resolve()
        return resolved if resolved.is_file() else None
    found = shutil.which("agent-browser")
    if not found:
        return None
    candidate = Path(found)
    resolved = candidate.resolve()
    if resolved.name == "mise":
        # Under systemd --user, PATH often exposes only mise's shims dir, whose symlink points to
        # /usr/bin/mise (which is not mounted in the sandbox). Locate the real binary beside it.
        installed = (
            candidate.parent.parent / "installs" / "agent-browser" / "latest" / "agent-browser"
        )
        if installed.is_file():
            return installed.resolve()
        return None
    return resolved if resolved.is_file() else None


def _budgets(section: BaseModel) -> dict[str, float | int | str | None]:
    """Return the limits a config section sets, by name: only the ones this version has."""
    found: dict[str, float | int | str | None] = {}
    for name in LIMIT_KEYS & set(type(section).model_fields):
        value = getattr(section, name, None)
        if name == "response_format":
            if isinstance(value, str) and value in _RESPONSE_FORMATS:
                found[name] = value
        elif value is None or (isinstance(value, int | float) and not isinstance(value, bool)):
            found[name] = value
    return found


@dataclass(frozen=True, slots=True)
class Limits:
    """The budgets a web request runs under: the server's `[chat]` and `[coding.chat]`.

    The request's tools apply them over their own config (the profile's, which they can write), so
    the server's settings hold, and the server's time limit for the request follows the longest
    budget it may reach (`worker_s`).
    """

    chat: dict[str, float | int | str | None]
    coding: dict[str, float | int | str | None]
    shell_s: int = 300

    @classmethod
    def from_config(cls, cfg: config.Config, shell_s: int = 300) -> Limits:
        """Take the budgets from `cfg`."""
        return cls(_budgets(cfg.chat), _budgets(cfg.coding.chat), shell_s)

    def request(self) -> dict[str, object]:
        """Return what the tools are told (`webconfig.apply_limits` checks it again)."""
        return {"chat": self.chat, "coding": self.coding, "shell_s": self.shell_s}


@dataclass(frozen=True, slots=True)
class Sandbox:
    """What the server gives a request: the workspaces, its own settings and its limits."""

    workspaces: Workspaces
    spotify_client_id: str = ""
    search_url: str = ""
    agent_browser: Path | None = None
    videos: VideoHost | None = None  # watches a video a request asks for (`watch_video`)
    limits: Limits = field(default_factory=lambda: Limits.from_config(config.Config()))


type Process = subprocess.Popen[bytes]


def session_environment() -> dict[str, str]:
    """Return what `systemd-run --user` needs of this server's environment, and no more.

    What starts a sandbox keeps its own variables, and a program inside can read them in `/proc`.
    """
    keep = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    return {key: os.environ[key] for key in keep if key in os.environ}


def ended(process: Process, seconds: float) -> None:
    """Wait for a sandbox to end; one that takes longer than `seconds` is ended."""
    try:
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@contextmanager
def speech_wanted(cfg: config.Config) -> Generator[None]:
    """Have systemd keep the speech process up during the block, however this server was started.

    Its unit runs only while another wants it, so a scope of this server's own does. The `cat` in
    it waits, using no processor time, for a pipe that closes when this server ends, killed or not.
    Without the setting, its unit or systemd nothing happens, as when the process is down.
    """
    if not cfg.audio.speech_process:
        yield
        return
    command = [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--description=Jarvis Web uses the speech models",
        "-p",
        f"Wants={SPEECH_UNIT}",
        "--",
        "/usr/bin/cat",
    ]
    try:
        held = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            env=session_environment(),
        )
    except OSError as exc:
        log.warning("the speech process was not asked for: %s", exc)
        yield
        return
    with held:  # closes the pipe and waits
        yield


def worker_command(
    profile: Path,
    workspace: Path,
    *,
    agent_browser: Path | None = None,
    tool_program: Path | None = None,
) -> list[str]:
    """Return the command that starts one request's `toolhost` in its own scope and sandbox.

    `tool_program` is `jarvis-tools`, if it is to run some of them. No command of the user runs
    here.

    Of the profile it sees the folders in `SHOWN`, each mounted by itself, so it cannot put a link
    in place of one for this server to follow.

    Raises:
        WorkspaceError: the shared files lead to a folder that is not `contracts`, or a folder of
            the profile is a link.
    """
    # The sandbox shows this whole folder. A link that leads elsewhere must not show it another one.
    if contract.FOLDER.name != "contracts":
        msg = f"{contract.FOLDER} is not the contracts folder"
        raise WorkspaceError(msg)
    shown = {name: checked(profile, profile / name) for name in SHOWN}
    resolver = Path("/etc/resolv.conf").resolve()
    browser_binds = (
        ("--ro-bind", str(agent_browser), "/jarvis/bin/agent-browser")
        if agent_browser is not None
        else ()
    )
    program_binds = (
        ("--ro-bind", str(tool_program), TOOL_PROGRAM) if tool_program is not None else ()
    )
    worker_path = "/jarvis/bin:/usr/bin" if agent_browser is not None else "/usr/bin"
    return [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--expand-environment=no",
        "-p",
        "MemoryMax=4G",  # the headless browser alone took 1.7 GiB reading news sites (2026-12-09)
        "-p",
        "MemorySwapMax=0",
        "-p",
        # The tools, their look-ups, the headless browser (about 340 tasks loading a page) and the
        # browser's proxy, a thread for each connection. No CPU quota: the run uses the cores it
        # needs, as the voice service does.
        "TasksMax=1024",
        "--",
        BWRAP,
        *ISOLATED,
        "--share-net",
        *SYSTEM,
        *view(),
        "--hostname",
        "jarvis-profile",
        "--ro-bind",
        str(SOURCE),
        "/jarvis/src",
        "--ro-bind",
        str(Path(jarvis.__file__).resolve().parents[1]),
        "/jarvis/packages/jarvis/src",
        # The package's links into `contracts/` hold where both keep their places in the checkout.
        "--ro-bind",
        str(contract.FOLDER),
        "/jarvis/contracts",
        "--ro-bind",
        sys.prefix,
        "/jarvis/venv",
        *browser_binds,
        *program_binds,
        "--ro-bind-try",
        str(resolver),
        "/etc/resolv.conf",
        "--ro-bind-try",
        "/etc/ssl",
        "/etc/ssl",
        "--ro-bind-try",
        "/etc/ca-certificates",
        "/etc/ca-certificates",
        "--ro-bind-try",
        "/etc/fonts",
        "/etc/fonts",
        "--ro-bind-try",
        "/etc/localtime",
        "/etc/localtime",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        "134217728",
        "--tmpfs",
        "/dev/shm",  # ruff: ignore[hardcoded-temp-file] - private sandbox mount
        "--size",
        "134217728",
        "--tmpfs",
        "/tmp",  # ruff: ignore[hardcoded-temp-file]
        "--tmpfs",
        "/run",
        *(part for name in SHOWN for part in ("--bind", str(shown[name]), f"/profile/{name}")),
        "--bind",
        str(workspace),
        "/workspace",
        "--chdir",
        "/workspace",
        "--setenv",
        "HOME",
        "/profile/home",
        "--setenv",
        "XDG_CONFIG_HOME",
        "/profile/config",
        "--setenv",
        "XDG_STATE_HOME",
        "/profile/state",
        "--setenv",
        "XDG_DATA_HOME",
        "/profile/data",
        "--setenv",
        "XDG_RUNTIME_DIR",
        "/run/profile",
        "--setenv",
        "PYTHONPATH",
        "/jarvis/src:/jarvis/packages/jarvis/src",
        "--setenv",
        "PATH",
        worker_path,
        "--setenv",
        "PULSE_SERVER",
        "unix:/nonexistent",
        "--setenv",
        "PIPEWIRE_REMOTE",
        "/nonexistent",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "/jarvis/venv/bin/python",
        "-P",  # never import code from the writable working directory
        "-s",
        "-m",
        "jarvis_host.webchat.toolhost",
    ]
