"""A short Bash command in one profile's workspace with public-only HTTP(S) egress."""

import contextlib
import os
import select
import shutil
import subprocess
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import PIL

from jarvis import contract
from jarvis.operations import (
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
from jarvis_host.webchat.outside_host import named_outside, read_outside
from jarvis_host.webchat.usrview import no_hardware
from jarvis_host.webchat.workspaces import open_tmp, project_fd

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from typing import Any

WORKSPACE = "/workspace"
LIMIT = 300  # seconds one command may run: the default of the server's setting
_limit = LIMIT
_no_web = ""  # why no command of this worker process reaches the web, or ""
MAX_OUTPUT = 8192
OPEN_FILES = 512  # of one command
MAX_EGRESS_BYTES = 128 * 1024 * 1024
MAX_EGRESS_CONNECTIONS = 16
BWRAP = "/usr/bin/bwrap"
GITCONFIG = Path(__file__).with_name("gitconfig")
HOSTS = Path(__file__).with_name("hosts")  # the sandbox's own loopback, never the PC's hosts file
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
# The command's own servers: this loopback is the sandbox's, so the PC's stays out of reach.
env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
try:
    sys.exit(subprocess.run(cmd, env=env, check=False).returncode)
finally:
    try:
        srv.close()
    except OSError:
        pass
""".lstrip()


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


def _write_private(path: Path, text: str, mode: int = 0o600) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(text)


def shut_web(why: str) -> None:
    """Let no command of this worker process reach the web, and say `why` when one tries."""
    global _no_web  # ruff: ignore[global-statement] - one setting for the worker process
    _no_web = why


def set_limit(seconds: int) -> None:
    """Set how long one command may run: the server's setting, which the worker is told."""
    global _limit  # ruff: ignore[global-statement] - one setting for the worker process
    _limit = seconds


def limit() -> int:
    """Return how many seconds one command may run."""
    return _limit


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


def operation() -> Operation:
    """Offer Bash only through the workspace sandbox."""
    return Operation(
        "run_command",
        capabilities(),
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


def command_environment(home: str) -> dict[str, str]:
    """Return the whole environment of a command, whichever program starts its sandbox."""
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


def _command_line(
    command: str,
    egress: tuple[Path, Path, Path] | None,
    *,
    tmp_fd: int | None,
    filter_fd: int,
    project: tuple[int, str] | None = None,
) -> list[str]:
    # Confined to one project, a command keeps its caches in its own /tmp.
    home = "/tmp" if project else WORKSPACE  # ruff: ignore[hardcoded-temp-file] - as above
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
        f"--nofile={OPEN_FILES}",
        "--",
        BWRAP,
        *ISOLATED,
        *NO_NAMESPACES,
        "--seccomp",
        str(filter_fd),
        *SYSTEM,
        # The nested command gets Pillow and its bundled native libraries only.
        "--ro-bind",
        str(Path(PIL.__file__).parent),
        "/opt/media/PIL",
        "--ro-bind-try",
        str(Path(PIL.__file__).parent.parent / "pillow.libs"),
        "/opt/media/pillow.libs",
        "--ro-bind-try",
        "/etc/ssl",
        "/etc/ssl",
        "--ro-bind-try",
        "/etc/ca-certificates",
        "/etc/ca-certificates",
        "--ro-bind",
        str(GITCONFIG),
        "/etc/gitconfig",
        "--ro-bind",
        str(HOSTS),
        "/etc/hosts",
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
        "--bind" if tmp_fd is not None and not project else "--ro-bind",
        WORKSPACE,
        WORKSPACE,
        *(["--bind-fd", str(project[0]), str(Path(WORKSPACE) / project[1])] if project else []),
        "--chdir",
        WORKSPACE,
        *(part for pair in command_environment(home).items() for part in ("--setenv", *pair)),
        *egress_launch,
        "/usr/bin/bash",
        "--noprofile",
        "--norc",
        "-c",
        command,
    ]


MAX_NAMED = 3
MAX_NAMED_CHARS = 60
SHUT = (
    "The connection to {} was refused: only a web page or other outside text named it, not the "
    "user. The command's other connections stayed open. If the task needs this host, say so. The "
    "user can ask for it in their next message."
)


def _make_proxy(sock_path: Path, refuse: Callable[[str], str] | None) -> EgressProxy:
    """Build the per-command public-only Unix-socket egress proxy."""
    return EgressProxy(
        unix_socket=sock_path,
        max_bytes=MAX_EGRESS_BYTES,
        max_connections=MAX_EGRESS_CONNECTIONS,
        refuse=refuse,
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


def _run(args: dict[str, Any]) -> Result:
    request = current_request()
    # Outside text refuses no command here. A host only it named stays shut (`_run_in`).
    refuse_unless_owner(request, "run a Bash command", allow_overlap=False)
    if not os.path.ismount(WORKSPACE):
        msg = "This profile's workspace is unavailable."
        raise OperationError(msg, category="blocked")
    if args.get("read_only"):
        return _run_in(str(args["command"]), request, None)
    try:
        tmp_fd = open_tmp(Path(WORKSPACE))
    except OSError as exc:
        msg = "This workspace's /tmp folder could not be prepared."
        raise OperationError(msg, category="blocked") from exc
    try:
        with contextlib.ExitStack() as stack:
            project = None
            if rel := args.get("project"):
                try:
                    fd = project_fd(Path(WORKSPACE), rel)
                except ValueError, OSError:
                    raise OperationError(
                        "Create the project files before running its build."
                    ) from None
                stack.callback(os.close, fd)
                project = (fd, rel)
            return _run_in(str(args["command"]), request, tmp_fd, project=project)
    finally:
        os.close(tmp_fd)


@contextlib.contextmanager
def _egress(refuse: Callable[[str], str] | None) -> Generator[tuple[Path, Path, Path]]:
    directory = private_tempdir()
    sock_path, auth_path, bridge_path = (
        directory / name for name in ("p.sock", "auth", "bridge.py")
    )
    proxy = _make_proxy(sock_path, refuse)
    try:
        proxy.start()
        _write_private(auth_path, proxy.credential + "\n", 0o600)
        _write_private(bridge_path, _EGRESS_BRIDGE, 0o500)
        yield sock_path, auth_path, bridge_path
    finally:
        proxy.stop()
        shutil.rmtree(directory, ignore_errors=True)


def _run_in(
    command: str,
    request: Request | None,
    tmp_fd: int | None,
    *,
    project: tuple[int, str] | None = None,
) -> Result:
    """Run Bash with the profile mount and a proxy of its own.

    Raises:
        OperationError: the request ended before starting Bash.
    """
    asked: dict[str, str] = {}  # each host contacted, with how outside text named it

    def refuse(host: str) -> str:
        if _no_web:
            asked[host] = _no_web
            return _no_web
        if request is None:
            return ""
        if host not in asked:
            asked[host] = named_outside(host, request)
        return "Only outside text named this host, not the user." if asked[host] else ""

    guarded = _no_web or (request is not None and read_outside(request))
    with _egress(refuse if guarded else None) as egress:
        filter_fd = _filter_fd()
        try:
            line = _command_line(
                command, egress, tmp_fd=tmp_fd, filter_fd=filter_fd, project=project
            )
            if request is not None and (request.cancelled() or request.time_left() <= 0):
                raise OperationError("The request ended before Bash started.", category="blocked")
            with subprocess.Popen(
                line,
                pass_fds=tuple(
                    fd
                    for fd in (tmp_fd, filter_fd, project[0] if project else None)
                    if fd is not None
                ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            ) as process:
                result = _output(process, request)
        finally:
            os.close(filter_fd)
    shut = sorted(set(asked.values()) - {""})
    note = _no_web or shut_note(shut)
    return replace(result, note=note) if shut else result


def shut_note(hosts: list[str]) -> str:
    """Tell the model about refused hosts: a few, and a long one by its end. A page chose them."""
    shown = [h if len(h) <= MAX_NAMED_CHARS else f"…{h[-MAX_NAMED_CHARS:]}" for h in hosts]
    more = len(shown) - MAX_NAMED
    return SHUT.format(", ".join(shown[:MAX_NAMED]) + (f" and {more} more" if more > 0 else ""))


def _exit_category(code: int) -> str:
    return "ok" if code == 0 else "exit"


def _display(output: bytearray, total: int) -> str:
    if total <= MAX_OUTPUT:
        return output.decode(errors="replace")
    half = MAX_OUTPUT // 2
    return (
        output[:half].decode(errors="replace")
        + "\n[… output clipped …]\n"
        + output[half:].decode(errors="replace")
    )


def _output(process: subprocess.Popen[bytes], request: Request | None) -> Result:
    if process.stdout is None:
        msg = "The command could not open an output pipe."
        raise OperationError(msg)
    output = bytearray()
    total = 0
    category = "timeout"
    stop = contract.TEXTS["receipt"]["timed_out"]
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
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                eof = True
                continue
            total += len(chunk)
            output.extend(chunk)
            del output[MAX_OUTPUT // 2 : -MAX_OUTPUT // 2]
            if total > 64 * 1024 * 1024:
                category = "cutoff"
                stop = "Command stopped after 64 MiB of output."
                break
    finally:
        if stop and process.poll() is None:
            process.kill()
        code = process.wait(timeout=2)
    words = _display(output, total)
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
        truncated=total > MAX_OUTPUT,
    )
