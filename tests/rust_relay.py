"""A network for the Rust tool program in tests: a local server its test build sends everything to.

The test build (`host-rs/tools/examples/relayed.rs`) makes every check the real program makes. Only
where names lead and what connections end at is answered here.
"""

import contextlib
import json
import os
import socket
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Never, Protocol

import httpx

from jarvis_host.toolprogram import NAME, PROTOCOL, ToolProgram

if TYPE_CHECKING:
    import random
    from collections.abc import Callable, Iterator
    from pathlib import Path

    import httpcore

    type Resolver = Callable[..., list[tuple[Any, ...]]]

RELAYED = os.environ.get("JARVIS_TOOLS_RELAYED", "")
PUBLIC = "93.184.215.14"
_QUIET = (httpx.HTTPError, OSError, UnicodeError, httpx.InvalidURL)


class Network[C](Protocol):
    """What the relay asks. `C` is what the network knows of a connection."""

    def resolve(self, host: str, port: int) -> list[str]:
        """Return the addresses of a name, or raise `OSError`."""
        ...

    def connect(self, address: str, port: int, name: str, offered: str) -> C:
        """Return what `answer` takes for a new connection, or raise when it is refused.

        `name` is what a certificate must name and `offered` the newest HTTP, "" without TLS.
        """
        ...

    def answer(self, connection: C, stream: socket.socket) -> None:
        """Serve the connection."""
        ...


class Nowhere:
    """A network for a tool that needs none."""

    @staticmethod
    def resolve(host: str, port: int) -> list[str]:
        """Know no name.

        Raises:
            OSError: always.
        """
        raise OSError(host, port)

    @staticmethod
    def connect(address: str, port: int, name: str, offered: str) -> Never:
        """Reach nothing.

        Raises:
            OSError: always.
        """
        raise OSError(address, port, name, offered)

    @staticmethod
    def answer(connection: Never, stream: socket.socket) -> None:
        """Never get here.

        Raises:
            OSError: always.
        """
        raise OSError(connection, stream)


@dataclass(frozen=True, slots=True)
class World:
    """The time, the chance and the programs a test gives the program instead of the computer's."""

    now: Callable[[], float]
    sleep: Callable[[float], None]
    rng: random.Random
    wall: Callable[[], float] = time.time
    run: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # What a wait of the figures of the PC is, and the bytes of a folder's disk: all, and used.
    pause: Callable[[float], None] | None = None
    space: Callable[[str], tuple[int, int] | None] | None = None

    def answer(self, what: str, asked: list[str]) -> str | None:  # ruff: ignore[too-many-return-statements] - one for each question
        """Return what the program asked for, or None when it is not this world's to answer."""
        match what:
            case "now":
                return repr(self.now())
            case "wall":
                return repr(self.wall())
            case "sleep":
                self.sleep(float(asked[0]))
                return "slept"
            case "sample":
                below, count = map(int, asked)
                return " ".join(map(str, self.rng.sample(range(below), count)))
            case "run" if self.run is not None:
                return json.dumps(self.run(json.loads(" ".join(asked))))
            case "pause" if self.pause is not None:
                self.pause(float(asked[0]))
                return "paused"
            case "space" if self.space is not None:
                return " ".join(map(str, self.space(" ".join(asked)) or ()))
            case _:
                return None


class Relay[C]:
    """Serves `network` to one test build of the program."""

    def __init__(
        self,
        network: Network[C],
        folder: Path,
        world: World | None = None,
        *,
        build: str | Path = RELAYED,
    ) -> None:
        """Listen for one `build`, with a script in `folder` that starts it.

        Without a `world` the program goes by the computer's own clock.
        """
        super().__init__()
        self._network = network
        self._world = world
        self._server = socket.create_server(("127.0.0.1", 0))
        self._serving = threading.Thread(target=self._serve, daemon=True)
        self._serving.start()
        networks = folder / "net"
        networks.mkdir(exist_ok=True)
        for name in ("route", "fib_trie"):
            (networks / name).touch()
        self.path = start = folder / NAME
        clock = "test" if world is not None else "computer"
        start.write_text(
            f'#!/bin/sh\n[ "$1" = --version ] && exec echo {NAME} test protocol {PROTOCOL}\n'
            f"exec {build} {self._server.getsockname()[1]} {networks} {clock}\n",
            encoding="utf-8",
        )
        start.chmod(0o700)
        self.program = ToolProgram(start)

    def close(self) -> None:
        """End the build and stop listening."""
        self.program.close()
        # The thread first: the next relay may get this socket's number and so its connections.
        self._server.shutdown(socket.SHUT_RDWR)
        self._serving.join()
        self._server.close()

    def _serve(self) -> None:
        while True:
            try:
                stream, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._take, args=(stream,), daemon=True).start()

    def _take(self, stream: socket.socket) -> None:
        with stream, contextlib.suppress(OSError):
            what, *asked = _until(stream, b"\n").decode().rstrip("\n").split(" ")
            if self._world is not None and (said := self._world.answer(what, asked)) is not None:
                stream.sendall(said.encode() + b"\n")
                return
            if what == "resolve":
                try:
                    found = self._network.resolve(asked[1], int(asked[0]))
                except OSError:
                    found = []
                stream.sendall(" ".join(found).encode() + b"\n")
                return
            address, port, name, offered = asked
            try:
                connection = self._network.connect(
                    address, int(port), name.strip("-"), offered.strip("-")
                )
            except Exception:  # ruff: ignore[catch-exception-or-base-exception] - whatever a test raises refuses the connection
                stream.sendall(b"refused\n")
                return
            stream.sendall(b"ok\n")
            self._network.answer(connection, stream)


def _until(stream: socket.socket, end: bytes) -> bytes:
    read = b""
    while not read.endswith(end):
        if not (byte := stream.recv(1)):
            raise ConnectionResetError
        read += byte
    return read


def _exactly(stream: socket.socket, size: int) -> bytes:
    read = b""
    while len(read) < size:
        if not (some := stream.recv(size - len(read))):
            raise ConnectionResetError
        read += some
    return read


class Handled:
    """Answers requests with a test's `httpx` client, which holds a `MockTransport`."""

    def __init__(self, client: httpx.Client) -> None:
        """Send every request to `client`."""
        super().__init__()
        self._client = client
        self._refused: dict[str, bytes] = {}

    @staticmethod
    def resolve(host: str, port: int) -> list[str]:
        """Return a public address for every name, and loopback for this PC."""
        del port
        return ["127.0.0.1"] if host in {"127.0.0.1", "localhost"} else [PUBLIC]

    @staticmethod
    def connect(address: str, port: int, name: str, offered: str) -> tuple[str, str]:
        """Take every connection."""
        del address, port
        return name, offered

    def answer(self, connection: tuple[str, str], stream: socket.socket) -> None:
        """Pass requests to the client until it fails, which breaks the connection off.

        A 403 is asked for again without HTTP/2 below the client, so the test counts it once.
        """
        name, offered = connection
        scheme = "https" if name else "http"
        with contextlib.suppress(*_QUIET):
            while head := _until(stream, b"\r\n\r\n"):
                request = _request(head, stream, scheme)
                url = str(request.url)
                if offered == "http/1.1" and (refused := self._refused.pop(url, b"")):
                    stream.sendall(refused)
                    continue
                response = self._client.send(request, stream=True)
                written = _written(response)
                if offered == "h2" and response.status_code == HTTPStatus.FORBIDDEN:
                    self._refused[url] = written
                stream.sendall(written)


def _request(head: bytes, stream: socket.socket, scheme: str) -> httpx.Request:
    """Read the rest of a request that begins with `head`."""
    first, *lines = head.decode("latin-1").strip().split("\r\n")
    headers = [(line.split(": ", 1)[0], line.split(": ", 1)[1]) for line in lines]
    size = next((int(value) for name, value in headers if name.lower() == "content-length"), 0)
    method, path, _ = first.split(" ")
    url = f"{scheme}://{dict(headers)['Host']}{path}"
    return httpx.Request(method, url, headers=headers, content=_exactly(stream, size) or None)


def _written(response: httpx.Response) -> bytes:
    raw = b"".join(_raw(response))
    kept = [(k, v) for k, v in response.headers.raw if k.lower() not in _LENGTHS]
    lines = [b"HTTP/1.1 %d X" % response.status_code, *(k + b": " + v for k, v in kept)]
    return b"\r\n".join([*lines, b"Content-Length: %d" % len(raw)]) + b"\r\n\r\n" + raw


_LENGTHS = {b"content-length", b"transfer-encoding"}


def _raw(response: httpx.Response) -> Iterator[bytes]:
    if response.is_stream_consumed:
        yield response.content
    else:
        yield from response.iter_raw()


class Canned:
    """Answers connections as a guarded client's own backend does (`test_web.Wire`)."""

    def __init__(self, backend: httpcore.NetworkBackend, resolver: Resolver) -> None:
        """Resolve with `resolver` and connect through `backend`."""
        super().__init__()
        self._backend = backend
        self._resolver = resolver

    def resolve(self, host: str, port: int) -> list[str]:
        """Ask the test's resolver."""
        return [str(info[4][0]) for info in self._resolver(host, port, type=socket.SOCK_STREAM)]

    def connect(self, address: str, port: int, name: str, offered: str) -> httpcore.NetworkStream:
        """Open the backend's canned stream."""
        del name, offered
        return self._backend.connect_tcp(address, port)

    @staticmethod
    def answer(connection: httpcore.NetworkStream, stream: socket.socket) -> None:
        """Send what the stream holds once the request is in."""
        _until(stream, b"\r\n\r\n")
        with contextlib.suppress(Exception):
            while chunk := connection.read(65536):
                stream.sendall(chunk)
