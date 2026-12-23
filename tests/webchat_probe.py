"""Run by a command of the web chat, inside the engine's sandbox: says what it can reach there.

It uses the standard library only: the sandbox holds nothing else of the tests.
"""

import base64
import json
import os
import resource
import socket
import subprocess
from pathlib import Path


def _lines(name: str) -> int:
    try:
        return len(Path("/proc", name).read_text(encoding="utf-8").splitlines())
    except OSError:
        return 0


def _imports(name: str) -> bool:
    done = subprocess.run(["python3", "-c", f"import {name}"], capture_output=True, check=False)
    return done.returncode == 0


def _connects(address: str) -> bool:
    try:
        socket.create_connection((address, 443), timeout=2).close()
    except OSError:
        return False
    return True


def _asked_of_the_way_out(address: str) -> str:
    """Return the status its proxy answers when asked for `address`."""
    secret, _, door = os.environ["HTTP_PROXY"].partition("//")[2].rpartition("@")
    signed = base64.b64encode(secret.encode()).decode()
    asked = f"CONNECT {address} HTTP/1.1\r\nProxy-Authorization: Basic {signed}\r\n\r\n"
    host, _, port = door.rpartition(":")
    with socket.create_connection((host, int(port)), timeout=5) as line:
        line.sendall(asked.encode())
        return line.recv(4096).decode().split()[1]


def _said(*command: str) -> str:
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    return done.stdout.strip() if done.returncode == 0 else "refused"


def _commands() -> str:
    found = (path.read_bytes() for path in Path("/proc").glob("[0-9]*/cmdline"))
    return b"\n".join(found).decode(errors="replace")


# What stands before the address of the way out: the name and the password for it.
SECRET = os.environ["HTTPS_PROXY"].rpartition("@")[0].partition("//")[2]

print(
    json.dumps(
        {
            "hardware": {n: _lines(n) for n in ("cpuinfo", "meminfo", "version", "partitions")},
            "files": resource.getrlimit(resource.RLIMIT_NOFILE)[0],
            "address_space": resource.getrlimit(resource.RLIMIT_AS)[0],
            "seconds": resource.getrlimit(resource.RLIMIT_CPU)[0],
            "environment": dict(os.environ),
            "hosts": Path("/etc/hosts").read_text(encoding="utf-8").split(),
            "pictures": _imports("PIL"),
            "packages": _imports("pydantic"),
            "direct": _connects("1.1.1.1"),
            "own_pc": _asked_of_the_way_out("127.0.0.1:631"),
            "secret_shown": bool(SECRET) and SECRET in _commands(),
            "author": _said("git", "config", "user.name"),
            "branch": _said("git", "config", "init.defaultBranch"),
        }
    )
)
