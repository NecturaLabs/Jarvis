"""A PC of its own for one `jarvisctl spotify-login`: Spotify's token service and the browser.

`test_ctl_spotify.py` runs this file in a network namespace, where accounts.spotify.com is this
process and nothing leads out. It reads what to do as JSON, plays the browser to the command it
starts, and prints what it saw as JSON. The command is the real one: it has no way in for a test.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override
from urllib.parse import parse_qs, urlsplit

if TYPE_CHECKING:
    from collections.abc import Callable

LIMIT_S = 15.0
PAGE = re.compile(r"https://\S+")


def _until(holds: Callable[[], object], what: str) -> None:
    end = time.monotonic() + LIMIT_S
    while not holds():
        if time.monotonic() > end:
            sys.exit(f"the stage waited in vain: {what}")
        time.sleep(0.005)


class Accounts(ThreadingHTTPServer):
    """Spotify's token service: it gives the planned answers in their order."""

    daemon_threads = True
    request_queue_size = 64

    def __init__(self, grants: list[dict[str, Any]], certificate: str) -> None:
        """Answer with `grants`, and prove to be Spotify with `certificate`."""
        super().__init__(("127.0.0.1", 443), _Accounts)
        self.grants = grants
        self.asked: list[dict[str, str]] = []
        self.lines: list[str] = []
        self.free = threading.Event()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(certificate)
        self.socket = context.wrap_socket(self.socket, server_side=True)
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    @override
    def handle_error(self, request: object, client_address: object) -> None:
        """Say nothing of a command that was killed."""


class _Accounts(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        accounts = cast("Accounts", self.server)
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        accounts.lines.append(f"{self.headers['Host']} {self.path}")
        accounts.asked.append({name: value[0] for name, value in parse_qs(body).items()})
        grant = accounts.grants.pop(0)
        if grant.get("held"):
            accounts.free.wait(LIMIT_S)
        if grant.get("breaks"):
            return
        said = grant["text"] if "text" in grant else json.dumps(grant["json"])
        self.send_response(grant["status"])
        for name, value in grant.get("headers", {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(said.encode())))
        self.end_headers()
        self.wfile.write(said.encode())

    @override
    def log_message(self, format: str, *args: object) -> None:
        return


class Stage:
    """The command, and what is done to it."""

    def __init__(self, plan: dict[str, Any]) -> None:
        """Start what the plan names."""
        self.plan = plan
        self.port: int = plan["port"]
        self.token = Path(plan["token"])
        self.accounts = Accounts(plan["grants"], plan["certificate"])
        self.said = {"stdout": "", "stderr": ""}
        self.told: dict[int, tuple[int, str]] = {}
        self.gets: list[threading.Thread] = []
        self.idle: list[socket.socket] = []
        self.renewed: list[str] = []
        self.seen: set[str] = set()
        if plan.get("taken"):
            holder = socket.create_server(("127.0.0.1", self.port))
            self.idle.append(holder)
        self.command = subprocess.Popen(
            plan["command"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(os.environ) | plan.get("env", {}),
        )
        self.readers = [
            threading.Thread(target=self._read, args=(name,), daemon=True) for name in self.said
        ]
        for reader in self.readers:
            reader.start()
        threading.Thread(target=self._watch, daemon=True).start()

    def _read(self, name: str) -> None:
        for line in getattr(self.command, name):
            self.said[name] += line

    def _watch(self) -> None:
        """Note every command line that anybody on this PC could see."""
        while True:
            for file in Path("/proc").glob("[0-9]*/cmdline"):
                with contextlib.suppress(OSError):
                    line = file.read_bytes()
                    if b"spotify_stage" not in line:
                        self.seen.add(line.replace(b"\0", b" ").decode())
            time.sleep(0.01)

    @property
    def page(self) -> str:
        """The address that the command shows."""
        found = PAGE.search(self.said["stdout"])
        return found[0] if found else ""

    def _open(self, step: dict[str, Any]) -> socket.socket:
        if "over" in step:
            return self.idle[step["over"]]
        return socket.create_connection(("127.0.0.1", self.port), LIMIT_S)

    def _browse(self, number: int, target: str, step: dict[str, Any]) -> None:
        head = f"{step.get('as', 'GET')} {target} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n"
        try:
            with self._open(step) as browser:
                browser.sendall(head.encode("latin-1"))
                reply = b"".join(iter(lambda: browser.recv(65536), b"")).decode()
        except OSError as gone:
            self.told[number] = (0, type(gone).__name__)
            return
        head, _, body = reply.partition("\r\n\r\n")
        status = int(head.split()[1]) if head else 0
        self.told[number] = (status, body if status in {200, 400} else "")

    def get(self, target: str, step: dict[str, Any]) -> None:
        """Ask the command's own server, in the place of the browser or of another program."""
        asked = parse_qs(urlsplit(self.page).query)
        target = target.replace("STATE", asked["state"][0])
        args = (len(self.gets), target, step)
        self.gets.append(threading.Thread(target=self._browse, args=args, daemon=True))
        self.gets[-1].start()
        if step.get("waits", True):
            self.gets[-1].join(LIMIT_S)

    def connect(self, count: int, step: dict[str, Any]) -> None:
        """Connect so often, say what `sends` has and then nothing more."""
        for _ in range(count):
            self.idle.append(self._open({}))
            self.idle[-1].sendall(step.get("sends", "").encode())

    def leave(self, target: str, _: dict[str, Any]) -> None:
        """Ask, and be gone before the command can look who asked."""
        state = parse_qs(urlsplit(self.page).query)["state"][0]
        self.command.send_signal(signal.SIGSTOP)
        gone = self._open({})
        gone.sendall(f"GET {target.replace('STATE', state)} HTTP/1.1\r\n\r\n".encode())
        gone.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        gone.close()
        self.command.send_signal(signal.SIGCONT)

    def lock(self, *_: object) -> None:
        """Take the lock on the login, as a program does that renews it. It stays taken."""
        self.token.parent.mkdir(parents=True, exist_ok=True)
        path = self.token.with_name(f"{self.token.name}.lock")
        fcntl.flock(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), fcntl.LOCK_EX)

    def renew(self, *_: object) -> None:
        """Renew the older login, as the voice service does, and go on meanwhile."""
        self.gets.append(threading.Thread(target=self._renew, daemon=True))
        self.gets[-1].start()

    def asked(self, count: int, _: dict[str, Any]) -> None:
        """Wait until Spotify was asked so often."""
        _until(lambda: len(self.accounts.asked) >= count, "nobody asked")

    @staticmethod
    def rest(seconds: float, _: dict[str, Any]) -> None:
        """Let some time go by."""
        time.sleep(seconds)

    def free(self, *_: object) -> None:
        """Let Spotify give the answers it holds back."""
        self.accounts.free.set()

    def signal(self, number: int, _: dict[str, Any]) -> None:
        """Send the command a signal."""
        self.command.send_signal(number)

    def run(self) -> None:
        """Do every step once the page is on the screen."""
        _until(lambda: self.page or self.command.poll() is not None, "no page")
        for step in self.plan["steps"]:
            name = next(iter(step))
            getattr(self, name)(step[name], step)

    def _renew(self) -> None:
        """Renew the older login, as the voice service does."""
        import certifi  # ruff: ignore[import-outside-top-level] - only for this step

        setattr(certifi, "where", lambda: self.plan["authorities"])  # ruff: ignore[setattr-with-constant] - a stand-in
        from jarvis_host.spotify.auth import TokenStore  # ruff: ignore[import-outside-top-level] - as above

        self.renewed.append(TokenStore("the-client", self.token).access_token())

    def end(self) -> dict[str, Any]:
        """Return what there was to see."""
        code = self.command.wait(LIMIT_S)
        for thread in (*self.readers, *self.gets):
            thread.join(LIMIT_S)
        for one in self.idle:
            one.close()
        with socket.socket() as again:  # the port is free after it
            again.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            again.bind(("127.0.0.1", self.port))
        return self.said | {
            "code": code,
            "told": [self.told[number] for number in sorted(self.told)],
            "asked": self.accounts.asked,
            "lines": self.accounts.lines,
            "renewed": self.renewed,
            "seen": sorted(self.seen),
        }


def main() -> None:
    """Play the plan on the standard input."""
    stage = Stage(json.load(sys.stdin))
    try:
        stage.run()
        print(json.dumps(stage.end()))
    finally:
        stage.command.kill()


if __name__ == "__main__":
    main()
