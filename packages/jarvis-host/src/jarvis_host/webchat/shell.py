"""What a Bash command in a profile's workspace may use, and what the model is told of it.

The engine runs the command and asks `jarvis-web` for its way to the web
(`host-rs/web/src/engine/network.rs`).
"""

from jarvis import contract
from jarvis.operations import Operation, OperationError, Result

WORKSPACE = "/workspace"
LIMIT = 300  # seconds one command may run: the default of the server's setting
_limit = LIMIT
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
    return Operation.of(
        "run_command@web",
        _elsewhere,
        {"seconds": _limit},
    )
