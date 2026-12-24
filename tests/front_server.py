"""Jarvis Web as `jarvis-web` serves it, with the test in the place of the Python server behind it.

`Server` is given a `Site` and used as a server of `socketserver` is. The program reads the options,
the settings and the credentials as for a user (`host-rs/web/examples/apart.rs`). What a test has
stand-ins for is put in their place, and the program's questions are answered in this process, by
the site's own stand-ins.
"""

import datetime as dt
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NoReturn, Self, override
from urllib.parse import urlsplit

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

from jarvis.config import SpotifyConfig
from jarvis_host import hostprogram
from jarvis_host.speechproc import wire
from jarvis_host.webchat import behind, turn_front
from jarvis_host.webchat.program import MEMORY

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import TracebackType

    from web_site import Research, Site

    from jarvis_host.webchat.chat import ChatService

APART = os.environ.get("JARVIS_APART_PROGRAM", "")
needs_program = pytest.mark.skipif(not APART, reason="JARVIS_APART_PROGRAM names no program")
STARTS_S: Final = 25.0
ENDS_S: Final = 10.0
KEY: Final = "a-made-up-key-of-the-model-server-0123456789"
# The program starts this for Python: it hands its socket over to the test, and waits.
_BEHIND = """#!{python} -S
import os, socket
test = socket.socket(socket.AF_UNIX)
test.connect("\\0" + os.environ["JARVIS_BEHIND_AT"])
socket.send_fds(test, [b"."], [0])
os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
test.recv(1)
"""


def free_port() -> int:
    """Return a port that is free for TCP and UDP, below those the system gives to others."""
    while True:
        port = 10_240 + secrets.randbelow(20_000)
        with (
            suppress(OSError),
            socket.socket() as tcp,
            socket.socket(type=socket.SOCK_DGRAM) as udp,
        ):
            tcp.bind(("127.0.0.1", port))
            udp.bind(("127.0.0.1", port))
            return port


def certificate(folder: Path, *names: str) -> tuple[Path, Path]:
    """Return a certificate for 127.0.0.1 and `names`, and its key. They are made only once."""
    files = folder / "cert.pem", folder / "key.pem"
    if not files[0].exists():
        key, now = ec.generate_private_key(ec.SECP256R1()), dt.datetime.now(dt.UTC)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "a test")])
        own = x509.SubjectAlternativeName(
            [x509.IPAddress(ip_address("127.0.0.1")), *map(x509.DNSName, names)]
        )
        made = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(own, critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        plain = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        for file, words in zip(files, (made.public_bytes(Encoding.PEM), plain), strict=True):
            _private(file, words.decode())
    return files


def _private(file: Path, words: str) -> Path:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(words, encoding="utf-8")
    file.chmod(0o600)
    return file


def _options(site: Site, port: int, tls: tuple[Path, Path] | None, folder: Path) -> list[str]:
    """What a user would give the command for this site."""
    options = [f"--state-dir={site.root}", f"--port={port}"]
    if tls:
        options += [f"--tls-cert={tls[0]}", f"--tls-key={tls[1]}"]
    if site.auth is None and site.google is None:
        return [*options, "--local"]
    options += [f"--workspaces={folder / 'disks'}", f"--fuse2fs={folder / 'fuse2fs'}"]
    options += [f"--origin={site.origin}"] if site.origin else []
    options += [f"--page={site.page}"] if site.page else []
    for name, auth in (("discord", site.auth), ("google", site.google)):
        if auth is not None:
            kept = {"client_id": auth.client_id, "client_secret": auth.client_secret}
            words = json.dumps({"web": kept} if name == "google" else kept)
            options.append(f"--{name}={_private(folder / f'{name}.json', words)}")
    return options


class Answers(ThreadingHTTPServer):
    """A test's own model server or provider, in this process, at an address of its own."""

    def __init__(self, transport: httpx.MockTransport) -> None:
        """Answer each request as `transport` does."""
        self.transport = transport
        super().__init__(("127.0.0.1", 0), _Answer)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def address(self) -> str:
        """Where it is, on this PC."""
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Answer(BaseHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        self.do_POST()

    def do_POST(self) -> None:
        assert isinstance(self.server, Answers)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        url = f"http://127.0.0.1{self.path}"
        asked = httpx.Request(self.command, url, headers=self.headers.items(), content=body)
        try:
            said = self.server.transport.handle_request(asked)
        except httpx.HTTPError:  # nothing answers: the connection ends
            return
        self.send_response(said.status_code)
        for name, value in said.headers.items():
            if name.lower() not in {"content-length", "transfer-encoding"}:
                self.send_header(name, value)
        self.end_headers()
        assert isinstance(said.stream, httpx.SyncByteStream)
        with suppress(OSError, httpx.HTTPError):
            for part in said.stream:
                self.wfile.write(part)
                self.wfile.flush()


def _stand_in(url: str) -> str:
    """Return the address of a test's own service, or one where nobody answers: never a real one."""
    return (
        url if urlsplit(url).hostname in {"127.0.0.1", "localhost"} else "http://127.0.0.1:9/nobody"
    )


def reader_of(research: Research) -> dict[str, object]:
    """Return how the page reader starts: with a web of the test's own, or not at all."""
    program = research.tools.program
    # What `rust_relay.Relay` writes has a web of its own.
    has_web = bool(program) and Path(program).read_bytes().startswith(b"#!")
    kept = ("HOME", "LANG", "PATH", "TZ", "XDG_RUNTIME_DIR")
    return {
        "command": list(research.command) if has_web else ["/bin/false"],
        "environment": {name: os.environ[name] for name in kept if name in os.environ},
        "first": {
            "log_level": hostprogram.log_level(),
            "research": research.research.model_dump(mode="json"),
            "tools": research.tools.model_dump(mode="json"),
            "denied": sorted(research.denied),
            "browser": None,
        },
    }


def _of_the_test(site: Site) -> dict[str, Any]:
    """What the test has in the place of what the program read."""
    chat, usage, store, speech = site.chat, site.usage_store(), site.auth_store, site.chat.speech
    accounts: dict[str, Any] = {
        "access": str((store.file if store else site.root / "access.sqlite3").absolute()),
        "slots": site.slots,
        "limits": usage.limits.model_dump(),
        "diagnostics": {"search": site.search},
        "model": turn_front.model_server(chat.model),
        "research": {
            "denied": sorted(site.research.denied),
            "reader": reader_of(site.research),
        },
        "spotify": site.spotify
        and {
            "client_id": site.spotify.client_id,
            "setting": SpotifyConfig().model_dump(),
            "stand_in": site.spotify.stand_in or "127.0.0.1:9",
        },
        "speech": speech
        and {
            "socket": str(wire.socket_path()),
            "models": str(speech.cfg.data_dir),
            "audio": speech.cfg.audio.model_dump(mode="json"),
        },
    }
    if site.auth is not None:
        accounts["discord"] = {
            "exchange_url": _stand_in(site.auth.exchange_url),
            "user_url": _stand_in(site.auth.user_url),
        }
    if site.google is not None:
        accounts["google"] = {"exchange_url": _stand_in(site.google.exchange_url)}
    if speech is not None:
        shown = {"accent", "gender", "about"}
        accounts["profile"] = {
            "audio": {
                name: {"voices": {key: one.model_dump(include=shown) for key, one in own.items()}}
                for name, own in (
                    ("bluetts", speech.cfg.audio.bluetts.voices),
                    ("pockettts", speech.cfg.audio.pockettts.voices),
                )
            }
        }
    return {"accounts": accounts}


def merged(known: dict[str, Any], by: Mapping[str, Any]) -> dict[str, Any]:
    """Return `known` with what `by` says in its place, field by field, as the program does it."""
    whole = dict(known)
    for name, value in by.items():
        before = whole.get(name)
        is_both = isinstance(value, dict) and isinstance(before, dict)
        whole[name] = merged(before, value) if is_both else value
    return whole


class Server:
    """A site at an address of this PC, with `jarvis-web` in front of it."""

    def __init__(
        self,
        port: int,
        site: Site,
        *,
        tls: tuple[Path, Path] | None = None,
        knows: Mapping[str, Any] | None = None,
    ) -> None:
        """Prepare to serve `site`. `knows` is what else the program is to know otherwise."""
        if not APART:
            pytest.skip("JARVIS_APART_PROGRAM names no program")
        self.server_address = ("127.0.0.1", port or free_port())
        self.port = self.server_address[1]
        self.knows = knows or {}
        self._site, self._tls = site, tls
        # Among the test's own folders, which are taken away with it.
        beside = Path(os.environ["XDG_STATE_HOME"]).parent
        beside.mkdir(parents=True, exist_ok=True)
        self._folder = Path(tempfile.mkdtemp(prefix="jarvis-web-", dir=beside))
        self._program: subprocess.Popen[str] | None = None
        self._behind: threading.Thread | None = None
        self._model: Answers | None = None
        self._stopped = threading.Event()
        self._lock = threading.RLock()

    @property
    def site(self) -> Site:
        """The site served. A running program is started again for another one."""
        return self._site

    @site.setter
    def site(self, site: Site) -> None:
        with self._lock:
            self._site = site
            if self._program is not None:
                self.stop()
                self.start()

    @property
    def pid(self) -> int:
        """The program's process ID."""
        assert self._program is not None
        return self._program.pid

    @property
    def origin(self) -> str:
        """Where a page of it is, on this PC."""
        return f"{'https' if self._tls else 'http'}://127.0.0.1:{self.port}"

    def start(self) -> Self:
        """Start the program, and return once it serves."""
        with self._lock:
            self._start()
        return self

    def _start(self) -> None:
        folder, name = self._folder, f"jarvis-behind-{secrets.token_hex(8)}"
        key = Path(os.environ["XDG_STATE_HOME"]) / "jarvis-host" / "strata.env"
        if not key.exists():
            _private(key, f"STRATA_API_KEY={KEY}\n")
        stand_in = folder / "behind"
        if not stand_in.exists():
            stand_in.write_text(_BEHIND.format(python=sys.executable), encoding="utf-8")
            stand_in.chmod(0o700)
        site = self._site
        if site.auth_store is not None:
            site.auth_store.prepare()
        test = _of_the_test(site)
        if isinstance(mocked := site.chat.model.transport, httpx.MockTransport):
            if self._model is None:
                self._model = Answers(mocked)
            self._model.transport = mocked
            test["accounts"]["model"]["address"] = f"{self._model.address}/v1"
        test = merged(test, self.knows)
        command = [APART, sys.executable, *_options(site, self.port, self._tls, folder)]
        env = (
            os.environ
            | MEMORY
            | {
                "JARVIS_APART": json.dumps(test),
                "JARVIS_BEHIND": str(stand_in),
                "JARVIS_BEHIND_AT": name,
                "JARVIS_LOG_LEVEL": "DEBUG",
            }
        )
        with socket.socket(socket.AF_UNIX) as listener, (folder / "said").open("wb") as said:
            listener.bind(f"\0{name}")
            listener.listen(1)
            listener.settimeout(0.05)
            self._program = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=said, env=env, text=True
            )
            held = self._joined(listener)
        with held:
            _, (link,), _, _ = socket.recv_fds(held, 1, 1)
            held, link = held.dup(), socket.socket(fileno=link)
        _ROOTS[id(site.chat)] = site.root
        about = behind.Site(site.root, site.chat, spotify=site.spotify is not None)
        given = (behind.Behind(about, link), link, held)
        self._behind = threading.Thread(target=self._answer, args=given, daemon=True)
        self._behind.start()
        assert self._program.stdout is not None
        if not self._program.stdout.readline():
            self._failed()

    def _joined(self, listener: socket.socket) -> socket.socket:
        ends = time.monotonic() + STARTS_S
        while time.monotonic() < ends:
            assert self._program is not None
            with suppress(TimeoutError):
                return listener.accept()[0]
            if self._program.poll() is not None:
                break
        return self._failed()

    def _failed(self) -> NoReturn:
        self.stop()
        raise RuntimeError(self.said())

    def said(self) -> str:
        """What the program wrote on its standard error."""
        return (self._folder / "said").read_text("utf-8")

    @staticmethod
    def _answer(answers: behind.Behind, link: socket.socket, held: socket.socket) -> None:
        with held, link:
            answers.serve_forever()
            answers.shutdown()

    def stop(self) -> None:
        """Stop the program as systemd does, and wait for it."""
        with self._lock:
            program, self._program = self._program, None
            if program is None:
                return
            program.terminate()
            try:
                program.wait(ENDS_S)
            finally:
                program.kill()
                program.communicate()
                if self._behind is not None:
                    self._behind.join(ENDS_S)

    def kill(self) -> None:
        """End the program without a word to it, as a crash does. `start` starts it again."""
        with self._lock:
            assert self._program is not None
            self._program.kill()
            self.stop()

    def crash(self) -> None:
        """End the program without a word to it, and start it again as systemd does."""
        self.kill()
        self.start()

    def serve_forever(self) -> None:
        """Serve until `shutdown`."""
        self._stopped.clear()
        if self._program is None:
            self.start()
        self._stopped.wait()

    def shutdown(self) -> None:
        """Stop serving."""
        self.stop()
        self._stopped.set()

    def server_close(self) -> None:
        """Stop, and take away what was made for it."""
        self.shutdown()
        if self._model is not None:
            self._model.shutdown()
            self._model.server_close()
            self._model = None

    def __enter__(self) -> Self:
        """Return the server."""
        return self

    def __exit__(
        self,
        _type: type[BaseException] | None,
        _error: BaseException | None,
        _trace: TracebackType | None,
    ) -> None:
        """Stop."""
        self.server_close()


def log_text() -> str:
    """Everything that programs wrote into the log files of this test."""
    logs = Path(os.environ["XDG_STATE_HOME"]) / "jarvis-host" / "logs"
    return "".join(file.read_text("utf-8") for file in sorted(logs.rglob("*.jsonl")))


def logged(event: str = "") -> list[dict[str, Any]]:
    """Return the lines of those files, or the ones of an event."""
    lines = [json.loads(line) for line in re.findall(r".+\n", log_text())]
    return [line for line in lines if not event or line.get("event") == event]


_ROOTS: Final[dict[int, Path]] = {}  # where the site of each service keeps what it has


@dataclass(frozen=True)
class Running:
    """A request that the program works on, as its file says."""

    file: Path
    request: str
    chat: str
    started_at: float

    @property
    def finished(self) -> bool:
        """Whether the request has ended."""
        return not self.file.exists()


def run_of(service: ChatService, profile: str, chat: str | None = None) -> Running | None:
    """Return the request that a profile runs, or only the one of a chat."""
    for file in (_ROOTS[id(service)] / "runs" / profile).glob(f"{chat or '*'}.*.json"):
        with suppress(OSError):  # it ended just now
            kept = json.loads(file.read_text("utf-8"))
            return Running(file, kept["request"], kept["chat"], kept["started_at"])
    return None
