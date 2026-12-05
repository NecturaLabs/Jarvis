"""A short Bash command in one profile's workspace."""

import os
import select
import subprocess
import time
from typing import TYPE_CHECKING

from jarvis.operations import Operation, OperationError, Result, current_request
from jarvis.pc.ownerrequest import refuse_unless_owner
from jarvis.policy import Origin
from jarvis.webchat.usrview import no_hardware

if TYPE_CHECKING:
    from typing import Any

WORKSPACE = "/workspace"
LIMIT = 12
MAX_OUTPUT = 8192
BWRAP = "/usr/bin/bwrap"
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
ISOLATED = ("--unshare-all", "--die-with-parent", "--new-session", "--clearenv")
# A command starts no sandbox or container of its own: each user namespace is kernel attack surface.
NO_NAMESPACES = ("--unshare-user", "--disable-userns", "--assert-userns-disabled")


def operation() -> Operation:
    """Offer Bash only through the workspace sandbox."""
    return Operation(
        "run_command",
        "Run Bash in the profile's /workspace for up to 12 seconds. "
        "The command can read and write this workspace and use installed programs. "
        "The command has no network access and exits with its child processes.",
        {
            "type": "object",
            "properties": {"command": {"type": "string", "minLength": 1, "maxLength": 4096}},
            "required": ["command"],
            "additionalProperties": False,
        },
        _run,
        hashed=frozenset({"command"}),
        audit_text=False,
        targets=(),
        spoken_summary=lambda _args: "run a Bash command in this profile's workspace",
    )


def _run(args: dict[str, Any]) -> Result:
    request = current_request()
    refuse_unless_owner(
        request,
        "run a Bash command",
        allowed_outside=frozenset({Origin.SHELL, Origin.FILE}),
        allow_overlap=False,
    )
    if not os.path.ismount(WORKSPACE):
        msg = "This profile's workspace is unavailable."
        raise OperationError(msg)
    command = str(args["command"])
    line = [
        "/usr/bin/prlimit",
        "--cpu=12",
        "--nofile=64",
        "--",
        BWRAP,
        *ISOLATED,
        *NO_NAMESPACES,
        *SYSTEM,
        "--proc",
        "/proc",
        *no_hardware(),
        "--dev",
        "/dev",
        "--size",
        "67108864",
        "--tmpfs",
        "/tmp",  # ruff: ignore[hardcoded-temp-file]
        "--bind",
        WORKSPACE,
        WORKSPACE,
        "--chdir",
        WORKSPACE,
        "--setenv",
        "PATH",
        "/usr/bin",
        "--setenv",
        "HOME",
        WORKSPACE,
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "TERM",
        "dumb",
        "/usr/bin/bash",
        "--noprofile",
        "--norc",
        "-c",
        command,
    ]
    with subprocess.Popen(
        line,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as process:
        if process.stdout is None:
            msg = "The command could not open an output pipe."
            raise OperationError(msg)
        output = bytearray()
        stop = "Command timed out."
        end = time.monotonic() + LIMIT
        try:
            while time.monotonic() < end:
                if request is not None and request.cancelled():
                    stop = "Command stopped."
                    break
                if not select.select([process.stdout], [], [], 0.1)[0]:
                    continue
                chunk = os.read(process.stdout.fileno(), MAX_OUTPUT + 1 - len(output))
                output.extend(chunk)
                if not chunk:
                    stop = ""
                    break
                if len(output) > MAX_OUTPUT:
                    stop = "Command stopped at the output limit."
                    break
        finally:
            if stop and process.poll() is None:
                process.kill()
            code = process.wait(timeout=2)
    words = output[:MAX_OUTPUT].decode("utf-8", errors="replace")
    summary = stop or f"Exit status {code}."
    return Result(f"{summary}\n{words}", ok=code == 0 and not stop, acted=True, origin=Origin.SHELL)
