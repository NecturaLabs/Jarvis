"""A short Bash command in one profile's workspace with public-only HTTP(S) egress."""

import contextlib
import os
import select
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis.operations import (
    REMEMBERED_ORIGINS,
    Operation,
    OperationError,
    Request,
    Result,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.web.proxy import EgressProxy
from jarvis_host.webchat import seccomp
from jarvis_host.webchat.usrview import no_hardware
from jarvis_host.webchat.workspaces import open_tmp

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import Any

WORKSPACE = "/workspace"
LIMIT = 180  # seconds one command may run: the default of the server's setting
_limit = LIMIT
MAX_OUTPUT = 8192
MAX_EGRESS_BYTES = 128 * 1024 * 1024
MAX_EGRESS_CONNECTIONS = 16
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
ISOLATED = (
    "--unshare-all",
    "--die-with-parent",
    "--new-session",
    "--clearenv",
    "--cap-drop",
    "ALL",
)
# A command starts no sandbox or container of its own: each user namespace is kernel attack surface.
NO_NAMESPACES = ("--unshare-user", "--disable-userns", "--assert-userns-disabled")
_MAX_UNIX_PATH = 90

# Runs inside the command's own isolated network namespace (`--unshare-all`): forwards inner
# loopback proxy connections over the bind-mounted Unix socket to the worker's `EgressProxy`,
# then runs the requested Bash command with `HTTP_PROXY`/`HTTPS_PROXY` pointed at that inner port.
_EGRESS_BRIDGE = """
import os, selectors, socket, subprocess, sys, threading

sock_path, auth_path, *cmd = sys.argv[1:]
cred = open(auth_path, encoding="ascii").read().strip()

def relay(client, upstream):
    client.setblocking(False)
    upstream.setblocking(False)
    peer = {client: upstream, upstream: client}
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(client, selectors.EVENT_READ)
            sel.register(upstream, selectors.EVENT_READ)
            while True:
                ready = sel.select(30.0)
                if not ready:
                    return
                for key, _ in ready:
                    src = key.fileobj
                    try:
                        data = src.recv(65536)
                    except BlockingIOError:
                        continue
                    if not data:
                        return
                    dst = peer[src]
                    view = memoryview(data)
                    while view:
                        try:
                            sent = dst.send(view)
                        except BlockingIOError:
                            with selectors.DefaultSelector() as wsel:
                                wsel.register(dst, selectors.EVENT_WRITE)
                                if not wsel.select(30.0):
                                    return
                            continue
                        view = view[sent:]
    except OSError:
        pass
    finally:
        for s in (client, upstream):
            try:
                s.close()
            except OSError:
                pass

slots = threading.BoundedSemaphore(16)

def handle(client):
    try:
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.connect(sock_path)
    except OSError:
        client.close()
        slots.release()
        return
    try:
        relay(client, upstream)
    finally:
        slots.release()

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.bind(("127.0.0.1", 0))
srv.listen(16)
port = srv.getsockname()[1]

def accept_loop():
    while True:
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        if not slots.acquire(blocking=False):
            conn.close()
            continue
        threading.Thread(target=handle, args=(conn,), daemon=True).start()

threading.Thread(target=accept_loop, daemon=True).start()
proxy_url = "http://" + cred + "@127.0.0.1:" + str(port)
env = dict(os.environ)
for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    env[key] = proxy_url
env["NO_PROXY"] = ""
env["no_proxy"] = ""
try:
    sys.exit(subprocess.run(cmd, env=env, check=False).returncode)
finally:
    try:
        srv.close()
    except OSError:
        pass
""".lstrip()


def _egress_tempdir() -> Path:
    """Create a short `0700` directory whose `p.sock` fits Linux's 108-byte `AF_UNIX` limit."""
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


def _write_private(path: Path, text: str, mode: int = 0o600) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(text)


def set_limit(seconds: int) -> None:
    """Set how long one command may run: the server's setting, which the worker is told."""
    global _limit  # ruff: ignore[global-statement] - one setting for the worker process
    _limit = seconds


def limit() -> int:
    """Return how many seconds one command may run."""
    return _limit


def operation() -> Operation:
    """Offer Bash only through the workspace sandbox."""
    return Operation(
        "run_command",
        f"Run Bash in the profile's /workspace for up to {_limit} seconds. "
        "The command can read and write this workspace and use installed programs. "
        "/tmp is this workspace's scratch folder: it lasts from one command to the next, and "  # ruff: ignore[hardcoded-temp-file] - tells the model where the sandbox's /tmp is
        "what goes unused for a day is cleared. Put temporary files there, not in the workspace. "
        "Commands such as curl can reach public HTTP/HTTPS addresses (ports 80 and 443) "
        "through the egress proxy; loopback, LAN and private addresses stay blocked, and "
        "the command exits with its child processes.",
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


def _command_line(
    command: str,
    egress: tuple[Path, Path, Path] | None,
    *,
    tmp_fd: int | None,
    filter_fd: int,
) -> list[str]:
    egress_mounts: list[str] = []
    egress_launch: list[str] = []
    if egress is not None:
        sock, auth, bridge = egress
        egress_mounts = [
            "--bind",
            str(sock),
            "/run/egress.sock",
            "--ro-bind",
            str(auth),
            "/run/egress-auth",
            "--ro-bind",
            str(bridge),
            "/run/egress-bridge.py",
        ]
        egress_launch = [
            "/usr/bin/python3",
            "-I",
            "/run/egress-bridge.py",
            "/run/egress.sock",
            "/run/egress-auth",
        ]
    return [
        "/usr/bin/prlimit",
        f"--cpu={_limit}",
        "--nofile=512",
        "--",
        BWRAP,
        *ISOLATED,
        *NO_NAMESPACES,
        "--seccomp",
        str(filter_fd),
        *SYSTEM,
        "--ro-bind-try",
        "/etc/ssl",
        "/etc/ssl",
        "--ro-bind-try",
        "/etc/ca-certificates",
        "/etc/ca-certificates",
        "--proc",
        "/proc",
        *no_hardware(),
        "--dev",
        "/dev",
        *(["--bind-fd", str(tmp_fd)] if tmp_fd is not None else ["--size", "134217728", "--tmpfs"]),
        "/tmp",  # ruff: ignore[hardcoded-temp-file] - private scratch for this command
        "--tmpfs",
        "/run",
        *egress_mounts,
        "--bind" if tmp_fd is not None else "--ro-bind",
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
        "TMPDIR",
        "/tmp",  # ruff: ignore[hardcoded-temp-file] - the workspace's own scratch folder
        "--setenv",
        "TERM",
        "dumb",
        "--setenv",
        "CI",
        "1",
        "--setenv",
        "DOTNET_CLI_HOME",
        WORKSPACE,
        "--setenv",
        "DOTNET_CLI_TELEMETRY_OPTOUT",
        "1",
        "--setenv",
        "DOTNET_SKIP_FIRST_TIME_EXPERIENCE",
        "1",
        "--setenv",
        "DOTNET_NOLOGO",
        "1",
        "--setenv",
        "MSBUILDDISABLENODEREUSE",
        "1",
        *egress_launch,
        "/usr/bin/bash",
        "--noprofile",
        "--norc",
        "-c",
        command,
    ]


def _make_proxy(sock_path: Path) -> EgressProxy:
    """Build the per-command public-only Unix-socket egress proxy."""
    return EgressProxy(
        unix_socket=sock_path,
        max_bytes=MAX_EGRESS_BYTES,
        max_connections=MAX_EGRESS_CONNECTIONS,
    )


def _filter_fd() -> int:
    """Return a descriptor holding the seccomp filter every command runs under.

    Raises:
        OperationError: the filter is not written for this machine's architecture.
    """
    try:
        return seccomp.program_fd()
    except seccomp.UnsupportedError as exc:
        msg = "Commands run only on x86-64 PCs."
        raise OperationError(msg, category="blocked") from exc


# The outside text that does not refuse a command: its own workspace's output and files, and text
# the request only remembers from earlier turns, since the request is the tester's new words
# (ADR 0042). A page read in the request itself still refuses it.
_ALLOWED_OUTSIDE = frozenset({Origin.SHELL.value, Origin.FILE.value, *REMEMBERED_ORIGINS})


def _run(args: dict[str, Any]) -> Result:
    request = current_request()
    refuse_unless_owner(
        request,
        "run a Bash command",
        allowed_outside=_ALLOWED_OUTSIDE,
        allow_overlap=False,
    )
    if not os.path.ismount(WORKSPACE):
        msg = "This profile's workspace is unavailable."
        raise OperationError(msg, category="blocked")
    if args.get("read_only"):
        if args.get("local_only"):
            return _run_in(str(args["command"]), request, None, local_only=True)
        return _run_in(str(args["command"]), request, None)
    try:
        tmp_fd = open_tmp(Path(WORKSPACE))
    except OSError as exc:
        msg = "This workspace's /tmp folder could not be prepared."
        raise OperationError(msg, category="blocked") from exc
    try:
        if args.get("local_only"):
            return _run_in(str(args["command"]), request, tmp_fd, local_only=True)
        return _run_in(str(args["command"]), request, tmp_fd)
    finally:
        os.close(tmp_fd)


@contextlib.contextmanager
def _egress() -> Generator[tuple[Path, Path, Path]]:
    directory = _egress_tempdir()
    sock_path, auth_path, bridge_path = (
        directory / name for name in ("p.sock", "auth", "bridge.py")
    )
    proxy = _make_proxy(sock_path)
    try:
        proxy.start()
        _write_private(auth_path, proxy.credential + "\n", 0o600)
        _write_private(bridge_path, _EGRESS_BRIDGE, 0o500)
        yield sock_path, auth_path, bridge_path
    finally:
        proxy.stop()
        shutil.rmtree(directory, ignore_errors=True)


def _run_in(
    command: str, request: Request | None, tmp_fd: int | None, *, local_only: bool = False
) -> Result:
    """Run Bash with the profile mount; local-only calls get no proxy or credentials.

    Raises:
        OperationError: the request ended before starting Bash.
    """
    with contextlib.nullcontext(None) if local_only else _egress() as egress:
        filter_fd = _filter_fd()
        try:
            line = _command_line(command, egress, tmp_fd=tmp_fd, filter_fd=filter_fd)
            if request is not None and (request.cancelled() or request.time_left() <= 0):
                raise OperationError("The request ended before Bash started.", category="blocked")
            with subprocess.Popen(
                line,
                pass_fds=(tmp_fd, filter_fd) if tmp_fd is not None else (filter_fd,),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            ) as process:
                return _output(process, request)
        finally:
            os.close(filter_fd)


def _exit_category(code: int) -> str:
    return "ok" if code == 0 else "exit"


def _output(process: subprocess.Popen[bytes], request: Request | None) -> Result:
    if process.stdout is None:
        msg = "The command could not open an output pipe."
        raise OperationError(msg)
    output = bytearray()
    category = "timeout"
    stop = "Command timed out."
    eof = False
    end = time.monotonic() + _limit
    try:
        while time.monotonic() < end:
            if request is not None and request.cancelled():
                category = "cancelled"
                stop = "Command stopped."
                break
            if eof:
                if process.poll() is not None:
                    stop = ""
                    break
                time.sleep(0.05)
                continue
            if not select.select([process.stdout], [], [], 0.1)[0]:
                continue
            chunk = os.read(process.stdout.fileno(), MAX_OUTPUT + 1 - len(output))
            output.extend(chunk)
            if not chunk:
                eof = True
                continue
            if len(output) > MAX_OUTPUT:
                category = "cutoff"
                stop = "Command stopped at the output limit."
                break
    finally:
        if stop and process.poll() is None:
            process.kill()
        code = process.wait(timeout=2)
    words = output[:MAX_OUTPUT].decode("utf-8", errors="replace")
    summary = stop or f"Exit status {code}."
    category = category if stop else _exit_category(code)
    ok = code == 0 and not stop
    # Only an empty, successful output is a pure runner receipt. Even whitespace from
    # the child is still child output, not trustworthy wording from the runner.
    return Result(
        f"{summary}\n{words}",
        ok=ok,
        acted=True,
        origin=Origin.TOOL_STATUS if ok and not output else Origin.SHELL,
        exit_code=code,
        category=category,
        truncated=category == "cutoff",
    )
