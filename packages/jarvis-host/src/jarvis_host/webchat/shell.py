"""What a Bash command in a profile's workspace may use, and what the model is told of it.

The engine runs the command (`engine_sandbox.py`) and asks the server for its way to the web
(`engine_network.py`).
"""

import contextlib
import os
import tempfile
from pathlib import Path

from jarvis import contract
from jarvis.operations import Operation, OperationError, Result

WORKSPACE = "/workspace"
LIMIT = 300  # seconds one command may run: the default of the server's setting
_limit = LIMIT
OPEN_FILES = 512  # of one command
MAX_EGRESS_BYTES = 128 * 1024 * 1024
MAX_EGRESS_CONNECTIONS = 16
BWRAP = "/usr/bin/bwrap"
GITCONFIG = contract.GITCONFIG
HOSTS = contract.HOSTS  # the sandbox's own loopback, never the PC's hosts file
SYSTEM = (
    "--ro-bind",
    "/usr",
    "/usr",
    "--symlink",
    "usr/bin",
    "/bin",
    "--symlink",
    "usr/lib",
    "/lib",
    "--symlink",
    "usr/lib",
    "/lib64",
)
ISOLATED = (
    "--unshare-all",
    "--die-with-parent",
    "--new-session",
    "--clearenv",
    "--cap-drop",
    "ALL",
)
_MAX_UNIX_PATH = 90


def private_tempdir() -> Path:
    """Create a short `0700` directory in which a socket fits Linux's 108-byte `AF_UNIX` limit."""
    candidates = [os.environ.get("XDG_RUNTIME_DIR", ""), tempfile.gettempdir()]
    for base in candidates:
        if not base:
            continue
        parent = Path(base)
        if len(str(parent / "jv-eg-XXXXXXXX" / "p.sock")) <= _MAX_UNIX_PATH:
            with contextlib.suppress(OSError):
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                return Path(tempfile.mkdtemp(prefix="jv-eg-", dir=parent))
    return Path(tempfile.mkdtemp(prefix="jv-eg-"))


def set_limit(seconds: int) -> None:
    """Set how long one command may run: the server's setting."""
    global _limit  # ruff: ignore[global-statement] - one setting for the process
    _limit = seconds


def capabilities() -> str:
    """Describe the active Web command runner."""
    return (
        f"Bash in /workspace, {_limit} seconds, 8 KiB shown, 64 MiB output limit. "
        "Use python3 with Pillow (PIL) for image edits and animated GIFs. "
        "Git works over HTTPS, not SSH. Check programs with command -v. "
        "The /tmp folder persists across writable commands. "
        "Public HTTP/HTTPS through the preset proxy. "
        "A host that only outside text named is refused. "
        "Respect read-only limits. No background servers."
    )


def _elsewhere(_args: dict[str, object]) -> Result:
    msg = "Only the engine runs a command."
    raise OperationError(msg, category="blocked")


def operation() -> Operation:
    """Describe Bash to the model. The engine runs it."""
    return Operation(
        "run_command",
        capabilities(),
        {
            "type": "object",
            "properties": {"command": {"type": "string", "minLength": 1, "maxLength": 4096}},
            "required": ["command"],
            "additionalProperties": False,
        },
        _elsewhere,
        hashed=frozenset({"command"}),
        audit_text=False,
        targets=(),
        spoken_summary=lambda _args: "run a Bash command in this profile's workspace",
    )


def command_environment(home: str) -> dict[str, str]:
    """Return the whole environment of a command."""
    return {
        "PYTHONPATH": "/opt/media",
        "PATH": "/usr/bin",
        "HOME": home,
        "GIT_CONFIG_GLOBAL": f"{WORKSPACE}/.gitconfig",
        "LANG": "C.UTF-8",
        "TMPDIR": "/tmp",  # ruff: ignore[hardcoded-temp-file] - the workspace's own scratch folder
        "TERM": "dumb",
        "CI": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "NODE_USE_ENV_PROXY": "1",  # Node's own `fetch` and `http` ignore the proxy without it
        "DOTNET_CLI_HOME": home,
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
        "DOTNET_NOLOGO": "1",
        "MSBUILDDISABLENODEREUSE": "1",
    }


MAX_NAMED = 3
MAX_NAMED_CHARS = 60
SHUT = (
    "The connection to {} was refused: only a web page or other outside text named it, not the "
    "user. The command's other connections stayed open. If the task needs this host, say so. The "
    "user can ask for it in their next message."
)


def shut_note(hosts: list[str]) -> str:
    """Tell the model about refused hosts: a few, and a long one by its end. A page chose them."""
    shown = [h if len(h) <= MAX_NAMED_CHARS else f"…{h[-MAX_NAMED_CHARS:]}" for h in hosts]
    more = len(shown) - MAX_NAMED
    return SHUT.format(", ".join(shown[:MAX_NAMED]) + (f" and {more} more" if more > 0 else ""))
