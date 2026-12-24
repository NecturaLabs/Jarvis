"""`jarvis-web serve` starts by itself what Python started it for (ADR 0070).

Runs with the program built: `JARVIS_WEB_PROGRAM=<host-rs target>/release/jarvis-web`, and
`JARVIS_HELLO_PROGRAM=<host-rs target>/release/examples/hello`. All accounts are made up.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
from collections import Counter
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

import pytest
from front_sides import OWNER, PAGE, SITE, TESTER, alike, get, identity, post
from waiting import wait_until

from jarvis_host.webchat import front
from jarvis_host.webchat.artifact_store import ArtifactStore
from jarvis_host.webchat.auth import AuthStore
from jarvis_host.webchat.devices import DeviceStore
from jarvis_host.webchat.site_store import SiteStore
from jarvis_host.webchat.terms import TERMS_VERSION, Consent
from jarvis_host.webchat.transport import ensure_self_signed_cert
from jarvis_host.webchat.usage import UsageStore

if TYPE_CHECKING:
    from collections.abc import Generator

    from front_sides import Side, Step

ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / ".venv" / "bin" / "python"
WEB = os.environ.get("JARVIS_WEB_PROGRAM", "")
CTL = os.environ.get("JARVIS_CTL_PROGRAM", "")
TOOLS = os.environ.get("JARVIS_TOOLS_PROGRAM", "")
HELLO = os.environ.get("JARVIS_HELLO_PROGRAM", "")
KEY = "a-made-up-key-of-the-model-server-0123456789"
CLIENT = "0123-abc.apps.googleusercontent.com"
# In place of `jarvis-web`: keeps what Python tells it, and lets that one serve.
STAND_IN = f"""#!{sys.executable}
import json, os, socket, sys
if sys.argv[1:] == ["--version"]:
    print("jarvis-web 0 protocol {front.PROTOCOL} sources none")
    raise SystemExit
link = socket.socket(fileno=0)
told, sockets, _, _ = socket.recv_fds(link, 1 << 20, 4)
with open(KEPT, "wb") as kept:
    kept.write(told)
link.sendall(b"ready")
link.recv(1)
"""
SETTINGS = {
    "nothing set": "",
    "much set": """
[logging]
level = "warning"
[model]
request_timeout_s = 77.5
[research]
searxng_url = "http://127.0.0.1:9999/"
results = 7
[spotify]
client_id = "0123456789abcdef0123456789abcdef"
[testers]
warn_at = 0.5
t1 = { five_hours = 5, week = 6 }
[boundaries.classes]
web_search = "deny"
weather = "deny"
[audio.bluetts.voices.made-up]
file = "/nowhere/voice.json"
about = "deep"
[persona]
personality = "a made-up one"
""",
    "a model server for others": """
[strata]
mode = "backend"
listen = "::1"
port = 9002
""",
    "a model server elsewhere": """
[strata]
mode = "remote"
url = "https://model.example.org:8443/"
remote_pictures = true
[model]
model = "made-up"
request_timeout_s = 1
""",
}


@pytest.fixture
def site(host_namespace: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The folder of a site, with credentials beside it and a key for the model server.

    Its servers find no systemd of the user, which they would have start the speech service.
    """
    del host_namespace
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "no systemd"))
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    folder = tmp_path / "a site"
    folder.mkdir(mode=0o700)
    _private(tmp_path / "google.json", {"web": {"client_id": CLIENT, "client_secret": "s"}})
    _private(tmp_path / "discord.json", {"client_id": "1000", "client_secret": "ü"})
    return folder


def _private(file: Path, content: object) -> None:
    file.write_text(json.dumps(content), encoding="utf-8")
    file.chmod(0o600)


def _set(text: str, model: str = "https://model.example.org:8443/v1") -> None:
    homes = [Path(os.environ[name]) for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")]
    config, state = (home / "jarvis-host" for home in homes)
    for folder in (config, state):
        folder.mkdir(parents=True, exist_ok=True)
    (config / "config.toml").write_text(text, encoding="utf-8")
    for name in ("strata.env", "strata-backend.env"):
        key = state / name
        key.write_text(f"STRATA_API_KEY={KEY}\n", encoding="utf-8")
        key.chmod(0o600)
    _private(state / "strata-remote.json", {"key": KEY, "url": model})


def _options(site: Path, *more: str, port: int = 8765) -> list[str]:
    beside = site.parent
    return [
        f"--state-dir={site}",
        f"--port={port}",
        f"--google={beside / 'google.json'}",
        f"--workspaces={beside / 'disks'}",
        f"--fuse2fs={beside / 'fuse2fs'}",
        *more,
    ]


def _free() -> int:
    """A port that is free for TCP and UDP now."""
    while True:
        with (
            socket.create_server(("127.0.0.1", 0)) as tcp,
            socket.socket(type=socket.SOCK_DGRAM) as udp,
        ):
            port: int = tcp.getsockname()[1]
            try:
                udp.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port


@contextmanager
def _running(command: list[str], says: str, **env: str) -> Generator[subprocess.Popen[str]]:
    """Run a server until it says that it serves, and end it afterwards."""
    server = subprocess.Popen(
        command, stdout=subprocess.PIPE, text=True, env=os.environ | env, stderr=subprocess.PIPE
    )
    assert server.stdout is not None
    assert server.stderr is not None
    os.set_blocking(server.stderr.fileno(), False)
    try:
        said = server.stdout.readline()
        assert says in said, (said, server.poll(), server.stderr.read())
        yield server
    finally:
        server.terminate()
        try:
            server.wait(40)
        finally:
            server.kill()
            server.communicate()


def _by_python(*options: str) -> list[str]:
    return [str(PYTHON), "-P", "-m", "jarvis_host.cli", "webchat", "serve", *options]


def _by_itself(*options: str) -> list[str]:
    return [WEB, "serve", str(PYTHON), *options]


def _told_by_python(tmp_path: Path, text: str, options: list[str]) -> dict[str, Any]:
    kept, stand_in = tmp_path / "told", tmp_path / "jarvis-web"
    stand_in.write_text(STAND_IN.replace("KEPT", repr(str(kept))), encoding="utf-8")
    stand_in.chmod(0o700)
    _set(f"{text}\n[webchat]\nprogram = {json.dumps(str(stand_in))}\n")
    with _running(_by_python(*options), "listening") as server:
        told = json.loads(kept.read_bytes())
        server.kill()  # the stand-in knows no other end
        return told


def _told_by_itself(options: list[str]) -> dict[str, Any]:
    done = subprocess.run([HELLO, PYTHON, *options], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _alike(told: dict[str, Any]) -> dict[str, Any]:
    """Leave out what differs on purpose: whose authorities, and how a pattern is spelt."""
    accounts = told["accounts"]
    accounts["certificates"] = "authorities"
    accounts["model"]["certificates"] = "authorities"
    shown = accounts["shown"]
    shown["receipt"] = re.sub(r"\\(?=[ ,'-])", "", shown["receipt"])
    shown["private"].sort(key=lambda value: (-len(value), value))
    return told


@pytest.mark.skipif(not HELLO, reason="needs the built example")
@pytest.mark.parametrize("text", SETTINGS.values(), ids=SETTINGS)
@pytest.mark.parametrize(
    "more",
    [
        [],
        ["--origin=https://jarvis.example.org", "--page=https://page.example.org", "--slots=3"],
        ["--https", "--discord=DISCORD", "--spotify"],
    ],
    ids=["plain", "public", "with a certificate"],
)
def test_it_knows_what_python_told(site: Path, tmp_path: Path, text: str, more: list[str]) -> None:
    if "--spotify" in more and "[spotify]" not in text:
        more = [option for option in more if option != "--spotify"]
    more = [option.replace("DISCORD", str(tmp_path / "discord.json")) for option in more]
    options = _options(site, *more, port=_free())
    python = _told_by_python(tmp_path, text, options)
    ours = _told_by_itself(options)
    assert ours["accounts"]["certificates"] == "/etc/ssl/cert.pem"
    assert _alike(ours) == _alike(python)


@pytest.mark.skipif(not HELLO, reason="needs the built example")
@pytest.mark.parametrize("level", ["notset", " debug ", "loud", ""])
def test_a_level_that_says_nothing_leaves_that_of_the_settings(
    site: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    monkeypatch.setenv("JARVIS_LOG_LEVEL", level)
    options = [f"--state-dir={site}", f"--port={_free()}", "--local"]
    python = _told_by_python(tmp_path, "[logging]\nlevel = 'warning'\n", options)
    assert python["log_level"] == ("DEBUG" if "debug" in level else "WARNING")
    assert _told_by_itself(options)["log_level"] == python["log_level"]


@pytest.mark.skipif(not HELLO, reason="needs the built example")
def test_a_site_without_accounts_is_told_so(site: Path, tmp_path: Path) -> None:
    options = [f"--state-dir={site}", f"--port={_free()}", "--local"]
    python = _told_by_python(tmp_path, "", options)
    accounts = python["accounts"]
    assert isinstance(accounts, dict)
    assert accounts["local"] is True
    assert (accounts["google"], accounts["discord"], accounts["spotify"]) == (None, None, None)
    port = options[1].partition("=")[2]
    here = [f"127.0.0.1:{port}", f"http://127.0.0.1:{port}"]
    assert all(host == here for host in python["hosts"])
    assert _alike(_told_by_itself(options)) == _alike(python)


needs_web = pytest.mark.skipif(not WEB, reason="needs the built program")
# No service of this PC is asked anything: neither its model server nor its search.
APART = """
[strata]
mode = "remote"
url = "https://127.0.0.1:1/"
[research]
searxng_url = "http://127.0.0.1:1"
[webchat]
server = "rust"
"""
WRONG = "jarvisctl webchat: error: "
SCRIPT_KEY = "dGhlIHNhbXBsZSBub25jZQ=="


@dataclass
class Asked:
    """A running site for the steps of `front_sides`, which fill in what is `kept`."""

    port: int
    kept: dict[str, str]
    secure: bool = False

    def send(self, request: str) -> str:
        """Send one request and read until the server closes."""
        reply = b""
        with socket.create_connection(("127.0.0.1", self.port), timeout=20) as plain:
            anyone = ssl.create_default_context()
            anyone.check_hostname, anyone.verify_mode = False, ssl.CERT_NONE
            anyone.minimum_version = ssl.TLSVersion.TLSv1_2
            link = anyone.wrap_socket(plain) if self.secure else plain
            with link:
                link.sendall(request.encode())
                while part := link.recv(65536):
                    reply += part
        return reply.decode("latin-1")


def _seeded(folder: Path) -> dict[str, str]:
    """Make an owner, a tester and one who was turned away; return their cookies."""
    others = os.umask(0o077)  # as `jarvisctl` does for what makes accounts
    store = AuthStore(folder / "access.sqlite3")
    kept = {}
    for name, email in (("owner", OWNER), ("tester", TESTER), ("gone", "gone@example.com")):
        store.allow(email, permitted=True, owner=name == "owner")
        user = identity(email, f"subject-of-{name}")
        token = store.grant(user)
        assert token is not None
        kept[name] = token
        Consent(folder / "consent.sqlite3").accept(user.profile, TERMS_VERSION)
        (folder / "profiles" / user.profile).mkdir(parents=True, mode=0o700)
    store.revoke_entry("google", "gone@example.com")
    os.umask(others)
    return kept


CHAT = {"id": "a-made-up-chat", "message": "x"}
UPGRADE = f"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {SCRIPT_KEY}\r\n"
STEPS = {
    "the page": get("/"),
    "the page of the owner": get("/", "owner"),
    "a script of the page": get("/app.js"),
    "no such file": get("/../access.sqlite3"),
    "a file of the state": get("/access.sqlite3"),
    "health": get("/healthz"),
    "sign in with Google": get("/auth/google/start"),
    "sign in with Discord": get("/auth/start"),
    "a callback nobody asked for": get("/auth/google/callback?code=x&state=y"),
    "the terms": get("/terms"),
    "me, a stranger": get("/api/me"),
    "me": get("/api/me", "tester"),
    "me, the owner": get("/api/me", "owner"),
    "me, turned away": get("/api/me", "gone"),
    "me, from the page elsewhere": get("/api/me", "tester", extra=f"Origin: {PAGE}\r\n"),
    "me, from another site": get("/api/me", "tester", extra="Origin: https://evil.example\r\n"),
    "status": get("/api/status", "tester"),
    "accounts, a tester": get("/api/access", "tester"),
    "accounts, the owner": get("/api/access", "owner"),
    "usage": get("/api/usage", "tester"),
    "diagnostics": get("/api/diagnostics", "owner"),
    "chats": get("/api/chats", "tester"),
    "artifacts": get("/api/artifacts", "tester"),
    "a site nobody made": get("/sites/nobody/", "tester"),
    "an artifact nobody shared": get("/a/abcdefghijklmnopqrstuvwx"),
    "settings, from another site": post(
        "/api/preferences", {"theme": "dark"}, "tester", origin="https://evil.example"
    ),
    "settings, from nowhere": post("/api/preferences", {"theme": "dark"}, "tester", origin=""),
    "settings": post("/api/preferences", {"theme": "dark"}, "tester"),
    "settings, a stranger": post("/api/preferences", {"theme": "dark"}),
    "a computer begins": post("/device/start", {"name": "PC", "system": "Linux", "version": "1"}),
    "a request, a stranger": post("/api/send", CHAT),
    "a socket, a stranger": get("/api/listen", extra=f"{UPGRADE}Connection: Upgrade\r\n"),
}


def _asked(step: Step, on: Asked, host: str = "") -> str:
    request = step(cast("Side", on))  # which only looks at what is kept
    if host:
        request = request.replace(f"Host: {SITE.removeprefix('https://')}", f"Host: {host}")
    # Not among the digits of a name that is made up anew each time.
    port = re.compile(rf"(?<![0-9a-f]){on.port}(?![0-9a-f])")
    said = alike(port.sub("PORT", on.send(request)))
    if '"hardware": ' in said or '"now": ' in said:  # measured for each answer
        said = re.sub(r"(Content-Length: )\d+", r"\1LONG", said)
        measured = r'("(?:percent|temp_c|used|vram_used)": )(?:[\d.]+|null)(?=[,}])'
        said = re.sub(measured, r"\1SOME", said)
    return said


HERE = "0100007F"  # 127.0.0.1, as Linux lists it


def _bound(port: int) -> set[tuple[str, str]]:
    """Return at which addresses of this PC something takes connections to a port."""
    found = set()
    for kind in ("tcp", "udp", "tcp6", "udp6"):
        for line in Path(f"/proc/net/{kind}").read_text("ascii").splitlines()[1:]:
            _, local, remote, *_ = line.split()
            address, at = local.split(":")
            if int(at, 16) == port and remote.endswith(":0000"):
                found.add((kind, address))
    return found


def _lines(event: str = "web.request.ended") -> list[dict[str, object]]:
    """Return what the log files say of the requests so far, or of something else."""
    logs = Path(os.environ["XDG_STATE_HOME"]) / "jarvis-host" / "logs"
    lines = [
        json.loads(line)
        for file in logs.rglob("*-web*.jsonl")
        for line in file.read_text("utf-8").splitlines(keepends=True)
        if line.endswith("\n")
    ]
    return [line for line in lines if line.get("event") == event]


def _logged(asked: int) -> Counter[tuple[object, ...]]:
    """Return what is logged of so many requests, and start the log files anew."""
    # Python reads the lines of the program behind it a moment later.
    wait_until(lambda: len(_lines()) >= asked, timeout_s=10)
    lines = _lines()
    shutil.rmtree(Path(os.environ["XDG_STATE_HOME"]) / "jarvis-host" / "logs")
    about = ("process", "level", "program", "method", "route", "status", "outcome", "msg")
    return Counter(tuple(line.get(name) for name in about) for line in lines)


def _rights(folder: Path) -> dict[str, str]:
    """Return who may read each file of a site, and each folder."""
    return {
        file.relative_to(folder).as_posix(): f"{file.stat().st_mode & 0o7777:o}"
        for file in [folder, *folder.rglob("*")]
        if not file.name.endswith(("-wal", "-shm"))
    }


@needs_web
@pytest.mark.parametrize("secure", [False, True], ids=["behind a tunnel", "with a certificate"])
@pytest.mark.parametrize("first", ["python", "rust"], ids=["Python alone", "Python first"])
def test_both_ways_to_start_serve_the_same_site(
    site: Path, tmp_path: Path, secure: bool, first: str
) -> None:
    kept = _seeded(site)
    second = tmp_path / "another"
    shutil.copytree(site, second)
    _starts_with("python", WEB, first)
    more = [f"--origin={SITE}", f"--page={PAGE}", *(["--https"] if secure else [])]
    answers, logged = [], [Counter[tuple[object, ...]]()]
    for folder, start in ((second, _by_itself), (site, _by_python)):
        port = _free()
        with _running(start(*_options(folder, *more, port=port)), "listening") as server:
            assert _bound(port) == {("tcp", HERE), *([("udp", HERE)] if secure else [])}
            on = Asked(port, dict(kept), secure)
            answers.append({name: _asked(step, on) for name, step in STEPS.items()})
            for host in ("evil.example", f"127.0.0.1:{port}", f"localhost:{port}", ""):
                said = _asked(STEPS["me"], on, host or "chat.example.test, evil.example")
                answers[-1][f"host {host.partition(':')[0]}"] = said
            logged.append(_logged(logged[-1].total()))
            if start is _by_itself:
                server.send_signal(signal.SIGTERM)
                assert server.wait(40) == 0
    if first == "python":  # which then also writes the lines of what the program answers
        for lines in logged:
            for process, *line in list(lines.elements()):
                lines[process, *line] -= 1
                lines["either", *line] += 1
    assert +logged[1] == +logged[2]
    assert logged[1].total() > 5
    answers.reverse()
    for name, said in answers[0].items():
        assert answers[1][name] == said, name
    assert "HTTP/1.1 200" in answers[1]["me, the owner"]
    assert answers[1]["me, turned away"] == answers[1]["me, a stranger"]
    leads = re.search(r"\r\nLocation: (\S+)", answers[1]["sign in with Google"])
    assert leads is not None
    assert urlsplit(leads[1]).hostname == "accounts.google.com"
    python, ours = _rights(site), _rights(second)
    assert {name: ours.get(name) for name in python} == python
    # What is only made when it is needed there exists here from the start.
    assert {name for name in ours if name not in python} <= {
        "consent.sqlite3",
        "devices.sqlite3",
        "artifacts.sqlite3",
        "sites.sqlite3",
        "usage.sqlite3",
    }
    assert all(mode in {"600", "700"} for mode in ours.values()), ours


def _tables(folder: Path) -> dict[str, list[tuple[object, ...]]]:
    made = {}
    for file in sorted(folder.glob("*.sqlite3")):
        with closing(sqlite3.connect(file)) as db:
            for kind, name in db.execute("SELECT type, name FROM sqlite_master").fetchall():
                columns = db.execute(f"PRAGMA table_info({name})").fetchall()
                made[f"{file.name} {kind} {name}"] = columns
            made[f"{file.name} version"] = db.execute("PRAGMA user_version").fetchall()
            made[f"{file.name} mode"] = db.execute("PRAGMA journal_mode").fetchall()
    return made


@needs_web
def test_a_new_site_has_every_table_before_its_first_request(site: Path, tmp_path: Path) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    python = tmp_path / "by python"
    python.mkdir(mode=0o700)
    store = AuthStore(python / "access.sqlite3")
    Consent(python / "consent.sqlite3").accepted("nobody")
    DeviceStore(python / "devices.sqlite3").computers()
    UsageStore(python / "usage.sqlite3", owner=store.is_owner).usage("nobody")
    ArtifactStore(python / "artifacts.sqlite3").prepare()
    SiteStore(python / "sites.sqlite3").prepare()
    command = [WEB, "serve", "/usr/bin/false", *_options(site, port=_free())]
    done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    assert (done.returncode, done.stdout) == (1, "")
    assert "behind-it-did-not-start" in done.stderr
    assert _tables(site) == _tables(python)
    assert set(_rights(site).values()) == {"600", "700"}


LOCAL_LOOKS = (
    "/api/me?init=1",
    "/api/me",
    "/api/chats",
    "/api/chat?chat=" + "0" * 32,
    "/api/usage",
    "/api/usage?status=1",
    "/api/devices",
    "/api/access",
    "/api/accounts",
    "/api/memories",
    "/api/profile",
    "/api/files",
    "/api/artifacts",
    "/api/sites",
    "/api/wake",
    "/api/nothing",
    "/auth/google/start",
    "/spotify/start",
    "/gateway/v1/usage",
)
LOCAL_CHANGES = {
    "/api/preferences": {
        "subject": hashlib.sha256(b"web-ui:local").hexdigest()[:16],
        "preferences": {"theme": "dark"},
    },
    "/api/chats/rename": {"chat": "0" * 32, "title": "x"},
    "/api/chats/delete": {"chat": "0" * 32},
    "/api/queue/remove": {"chat": "0" * 32, "id": "x"},
    "/api/files/save": {"path": "a", "content": "b"},
    "/api/files/create": {"path": "a", "content": "b"},
    "/api/access/allow": {"provider": "google", "id": "a@example.org"},
    "/api/accounts/reset-all": {"confirm": True, "window": "week"},
    "/api/devices/code": {"code": "x"},
    "/api/devices/revoke": {"id": "x"},
    "/auth/link": {"provider": "google"},
    "/auth/logout": {},
}


def _of_this_pc(on: Asked) -> dict[str, str]:
    """All that a site without accounts says to its own page and to others, by what was asked."""
    here, said = f"127.0.0.1:{on.port}", {}
    for host in ("evil.example", "chat.example.test", f"localhost.evil.example:{on.port}"):
        name = host.partition(":")[0]
        for path in ("/", "/api/me", "/api/chats", "/api/usage"):
            said[f"{path} at {name}"] = _asked(get(path), on, host)
        change = post("/api/consent", {}, origin=f"http://{here}")
        said[f"a change at {name}"] = _asked(change, on, host)
    others = ("https://evil.example", "", "null", f"https://{here}", "http://localhost")
    for which, origin in enumerate(others):
        for path, body in LOCAL_CHANGES.items():
            said[f"{path} from {which}"] = _asked(post(path, body, origin=origin), on, here)
    assert not [name for name, answer in said.items() if "HTTP/1.1 2" in answer]
    for when in ("before the terms", "after"):
        for path in LOCAL_LOOKS:
            said[f"{path} {when}"] = _asked(get(path), on, here)
        for path, body in LOCAL_CHANGES.items():
            said[f"{path} {when}"] = _asked(post(path, body, origin=f"http://{here}"), on, here)
        terms = post("/api/consent", {"version": TERMS_VERSION}, origin=f"http://{here}")
        said[f"the terms {when}"] = _asked(terms, on, here)
    return {name: re.sub(r'"now": [\d.]+', "NOW", answer) for name, answer in said.items()}


@needs_web
@pytest.mark.skipif(not TOOLS, reason="needs what reads the memories (JARVIS_TOOLS_PROGRAM)")
def test_a_site_without_accounts_answers_this_pc_alone(site: Path, tmp_path: Path) -> None:
    answers, folders = [], [site, tmp_path / "with the program", tmp_path / "the program first"]
    for folder in folders[1:]:
        folder.mkdir(mode=0o700)
    own = f"program = {json.dumps(WEB)}\n"
    starts = (("", _by_python), (own, _by_python), ("", _by_itself))
    for folder, (more, start) in zip(folders, starts, strict=True):
        tools = f"[tools]\nprogram = {json.dumps(TOOLS)}\n"
        _set(tools + APART + more, "https://127.0.0.1:1/v1")
        port = _free()
        with _running(start(f"--state-dir={folder}", f"--port={port}", "--local"), "listening"):
            answers.append(_of_this_pc(Asked(port, {})))
    for name, python in answers[0].items():
        assert (name, answers[1][name]) == (name, python)
        assert (name, answers[2][name]) == (name, python)
    assert '"local": true' in answers[2]["/api/me before the terms"]
    assert '"owner": false' in answers[2]["/api/me after"]
    assert '"theme": "dark"' in answers[2]["/api/preferences after"]
    assert "HTTP/1.1 403" in answers[2]["/api/chats before the terms"]
    assert "HTTP/1.1 200" in answers[2]["/api/chats after"]
    assert "HTTP/1.1 400" in answers[2]["/auth/logout after"]
    rights = [_rights(folder) for folder in folders]
    assert rights[2] == rights[1]
    assert rights[0].items() <= rights[1].items()  # the program makes them all at its start
    assert "access.sqlite3" not in rights[1], "nobody signs in"


@needs_web
@pytest.mark.parametrize("who", ["the program", "the Python server"])
def test_when_one_of_the_two_dies_so_does_the_other(site: Path, who: str) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    with _running(_by_itself(*_options(site, port=_free())), "listening") as server:
        behind = _children(server.pid)
        assert len(behind) == 1
        os.kill(server.pid if who == "the program" else behind[0], signal.SIGKILL)
        assert server.wait(40) != 0
        assert wait_until(lambda: not Path(f"/proc/{behind[0]}/cmdline").exists(), timeout_s=40)


def _children(pid: int) -> list[int]:
    """Return what any thread of a process started and still has."""
    tasks = Path(f"/proc/{pid}/task").glob("*/children")
    return sorted({int(child) for task in tasks for child in task.read_text("ascii").split()})


@needs_web
@pytest.mark.parametrize("there", [False, True], ids=["no program", "another program"])
def test_the_log_says_at_the_start_why_nobody_is_answered(
    site: Path, tmp_path: Path, there: bool
) -> None:
    engine = tmp_path / "made-up-engine"
    if there:
        engine.write_text("#!/bin/sh\necho jarvis-other 1 protocol 1\n", encoding="utf-8")
        engine.chmod(0o755)
    _set(f'{APART}engine_program = "{engine}"\n', "https://127.0.0.1:1/v1")
    port = _free()
    with _running(_by_itself(*_options(site, port=port)), f":{port}"):
        said = _lines("program.refused")
        assert "answers nobody" in str(said)
    assert [line["why"] for line in said] == ["other" if there else "missing"]
    assert str(engine) not in str(said)


def _tidies(pid: int) -> list[str]:
    """What the threads that tidy up after a while are called."""
    tasks = Path(f"/proc/{pid}/task").glob("*/comm")
    names = (task.read_text("utf-8").strip() for task in tasks)
    return [name for name in names if name in {"jarvis-sweep", "jarvis-webchat-"}]


@needs_web
@pytest.mark.timeout(120)  # a busy computer takes its time to start Python's server
@pytest.mark.parametrize("first", ["python", "rust"], ids=["Python alone", "the program first"])
def test_one_of_the_two_tidies_up(site: Path, first: str) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    port = _free()
    command = _by_python if first == "python" else _by_itself
    with _running(command(*_options(site, port=port)), f":{port}") as server:
        started = [server.pid, *_children(server.pid)]
        assert len(started) > 1 or first == "python"
        assert [pid for pid in started if _tidies(pid)] == [server.pid]


def _refused(*options: str) -> tuple[int, str]:
    """Return how `jarvis-web serve` ends that must not serve, and its one line."""
    done = subprocess.run(
        [WEB, "serve", "/usr/bin/false", *options],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert not done.stdout
    assert done.stderr.count("\n") == 1, done.stderr
    return done.returncode, done.stderr.strip()


def _refused_by_python(*options: str) -> tuple[int, str]:
    done = subprocess.run(
        _by_python(*options), capture_output=True, text=True, check=False, timeout=60
    )
    assert not done.stdout
    return done.returncode, done.stderr.strip().splitlines()[-1]


REFUSED = {
    "neither accounts nor --local": ["--google="],
    "both": ["--local"],
    "a page for this PC alone": ["--google=", "--local", "--page=https://page.example.org"],
    "a port that is none": ["--port=0"],
    "a port too high": ["--port=65536"],
    "too many at once": ["--slots=9"],
    "a command too long": ["--command-seconds=3601"],
    "a page without encryption": ["--page=http://page.example.org"],
    "an origin with a path": ["--origin=https://jarvis.example.org/x"],
    "an origin with a name": ["--origin=https://me@jarvis.example.org"],
    "half a certificate": ["--tls-cert=/nowhere"],
    "two certificates": ["--https", "--tls-cert=/nowhere", "--tls-key=/nowhere"],
    "accounts without disks of their own": ["--workspaces="],
    "Spotify without an app": ["--spotify"],
    "no such credentials": ["--google=/nowhere"],
}


@needs_web
@pytest.mark.parametrize("name", REFUSED)
def test_what_cannot_be_served_is_refused_with_the_words_of_python(site: Path, name: str) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    options = _options(site, port=_free())
    for word in REFUSED[name]:
        option, given, value = word.partition("=")
        options = [kept for kept in options if kept.partition("=")[0] != option]
        options += [word] if value or not given else []
    if name == "accounts without disks of their own":
        options = [option for option in options if not option.startswith("--fuse2fs")]
    assert _refused(*options) == _refused_by_python(*options)
    assert not list(site.glob("tls*"))


@needs_web
def test_credentials_that_are_open_or_wrong_are_not_used(site: Path, tmp_path: Path) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    options = _options(site, port=_free())
    file = tmp_path / "google.json"
    for spoil in (
        lambda: file.chmod(0o644),
        lambda: (file.chmod(0o600), file.write_text("{", "utf-8")),
        *(
            functools.partial(
                _private, file, {"web": {"client_id": client, "client_secret": secret}}
            )
            for client, secret in ((CLIENT, " "), (f"{CLIENT}\n", "s"), ("evil.example", "s"))
        ),
        lambda: _private(file, {"client_id": CLIENT, "client_secret": "s"}),
        lambda: (file.unlink(), file.symlink_to(tmp_path / "discord.json")),
    ):
        spoil()
        ours = _refused(*options)
        assert ours == _refused_by_python(*options)
        assert ours[0] == 2


@needs_web
def test_a_key_that_others_can_read_is_not_used_and_said_to_be_open(site: Path) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    key = Path(os.environ["XDG_STATE_HOME"]) / "jarvis-host" / "strata-remote.json"
    options = _options(site, port=_free())
    for spoil in (
        lambda: key.chmod(0o644),
        lambda: (key.rename(key.with_name("other")), key.symlink_to("other")),
    ):
        spoil()
        ours = _refused(*options)
        assert ours == _refused_by_python(*options)
        assert ours[0] == 2
        assert str(key) in ours[1]


@needs_web
def test_files_that_make_no_certificate_are_refused_by_name(site: Path, tmp_path: Path) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    chain, key = tmp_path / "chain.pem", tmp_path / "key.pem"
    whole = [ensure_self_signed_cert(tmp_path / name, ("a.example.org",)) for name in ("a", "b")]
    options = _options(site, f"--tls-cert={chain}", f"--tls-key={key}", port=_free())
    for of_chain, of_key in ((None, None), (whole[0][0], None), (whole[0][0], whole[1][1])):
        for file, content in ((chain, of_chain), (key, of_key)):
            file.write_bytes(b"nothing" if content is None else content.read_bytes())
        code, said = _refused(*options)
        assert code == 2
        assert str(chain) in said
        assert str(key) in said
    assert _rights(site) == {".": "700"}
    chain.unlink()
    assert "No such file" in _refused(*options)[1]


@needs_web
def test_nothing_is_served_without_the_key_of_the_model_server(site: Path) -> None:
    _set(APART)  # whose key is for another address
    options = _options(site, port=_free())
    assert _refused(*options) == _refused_by_python(*options)
    assert _rights(site) == {".": "700"}


@needs_web
def test_an_address_in_use_is_left_to_its_server(site: Path) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    with socket.create_server(("127.0.0.1", 0)) as other:
        port = other.getsockname()[1]
        code, said = _refused(*_options(site, port=port))
    assert code == 1
    assert f"http://127.0.0.1:{port}" in said
    assert _rights(site) == {".": "700"}


@needs_web
def test_a_damaged_table_stops_the_start(site: Path) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    damaged = site / "consent.sqlite3"
    damaged.write_bytes(b"no database, but longer than the head of one" * 9)
    before = damaged.read_bytes()
    code, said = _refused(*_options(site, port=_free()))
    assert code == 1
    assert str(damaged) in said
    assert damaged.read_bytes() == before


@needs_web
def test_files_of_accounts_that_others_can_read_are_closed_to_them(site: Path) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    _seeded(site)
    files = [site / "access.sqlite3", site / "consent.sqlite3"]
    for file in files:
        file.chmod(0o644)
    command = [WEB, "serve", "/usr/bin/false", *_options(site, port=_free())]
    subprocess.run(command, capture_output=True, check=False, timeout=60)
    assert {file.stat().st_mode & 0o777 for file in files} == {0o600}


@needs_web
def test_a_certificate_is_kept_whoever_made_it(site: Path) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    options = ["--https", f"--origin={SITE}"]

    def start() -> None:
        subprocess.run(
            [WEB, "serve", "/usr/bin/false", *_options(site, *options, port=_free())],
            capture_output=True,
            check=False,
            timeout=60,
        )

    tls, host = site / "tls", SITE.removeprefix("https://")
    ensure_self_signed_cert(tls, (host,))
    python = [(tls / name).read_bytes() for name in ("cert.pem", "key.pem")]
    start()
    assert [(tls / name).read_bytes() for name in ("cert.pem", "key.pem")] == python
    shutil.rmtree(tls)
    start()
    ours = [(tls / name).read_bytes() for name in ("cert.pem", "key.pem")]
    assert ours != python
    ensure_self_signed_cert(tls, (host,))
    assert [(tls / name).read_bytes() for name in ("cert.pem", "key.pem")] == ours
    assert _rights(tls) == {".": "700", "cert.pem": "600", "key.pem": "600"}
    options[1] = "--origin=https://other.example.org"
    start()
    assert (tls / "cert.pem").read_bytes() != ours[0]


needs_ctl = pytest.mark.skipif(not (WEB and CTL), reason="needs both built programs")


def _by_jarvisctl(*options: str) -> list[str]:
    return [CTL, "command", str(ROOT / ".venv"), "webchat", "serve", *options]


def _starts_with(first: str, program: str, server: str = "rust") -> None:
    more = f"start = {json.dumps(first)}\nprogram = {json.dumps(program)}\n"
    _set(APART.replace('server = "rust"', f'server = "{server}"') + more, "https://127.0.0.1:1/v1")


@needs_ctl
@pytest.mark.parametrize(
    ("server", "first", "programs"),
    [
        ("rust", "python", ["python", "jarvis-web"]),
        ("rust", "rust", ["jarvis-web", "python"]),
        ("python", "rust", ["python"]),
    ],
)
def test_the_settings_say_which_program_is_first(
    site: Path, server: str, first: str, programs: list[str]
) -> None:
    _starts_with(first, WEB, server)
    with _running(_by_jarvisctl(*_options(site, port=_free())), "listening") as started:
        # The process that was started is the server, so a unit's signals reach it.
        found = []
        for pid in (started.pid, *_children(started.pid)):
            words = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            if words[0] in {b"", b"/usr/bin/systemd-run"}:  # it found no systemd, and ends
                continue
            found.append(Path(words[0].decode()).name)
            # What either makes is for the user alone.
            assert "Umask:\t0077" in Path(f"/proc/{pid}/status").read_text("utf-8")
        assert found == programs


@needs_ctl
def test_without_a_usable_program_nothing_is_served_and_the_repair_is_said(
    site: Path, tmp_path: Path
) -> None:
    other = tmp_path / "jarvis-web"
    other.write_text("#!/bin/sh\necho jarvis-web 0 protocol 1 sources none\n", encoding="utf-8")
    for mode in (None, 0o700):
        program = tmp_path / "nothing" if mode is None else other
        other.chmod(mode or 0o600)
        _starts_with("rust", str(program))
        done = subprocess.run(
            _by_jarvisctl(*_options(site, port=_free())),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert (done.returncode, done.stdout) == (127, "")
        assert str(program) in done.stderr
        assert "jarvisctl update --apply" in done.stderr
        assert done.stderr.count("\n") == 1
    assert _rights(site) == {".": "700"}


@needs_ctl
def test_jarvisctl_says_what_is_wrong_with_a_line_or_the_settings(site: Path) -> None:
    _starts_with("rust", WEB)
    short = _by_jarvisctl("--port=8765")
    done = subprocess.run(short, capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 2
    assert "--state-dir" in done.stderr
    _set(APART + "stat = 1\n")
    wrong = _by_jarvisctl(*_options(site, port=_free()))
    done = subprocess.run(wrong, capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 2
    assert "webchat.stat" in done.stderr
    ours = subprocess.run(
        [WEB, "serve", "/usr/bin/false", *_options(site, port=_free())],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert (ours.returncode, ours.stderr) == (2, done.stderr[done.stderr.index(WRONG) :])


@needs_web
def test_a_key_at_the_terminal_stops_the_program_which_stops_python(site: Path) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    with _running(_by_itself(*_options(site, port=_free())), "listening") as server:
        (python,) = _children(server.pid)
        assert os.getpgid(python) != os.getpgid(server.pid)
        server.send_signal(signal.SIGINT)
        assert server.wait(40) == 0
        assert not Path(f"/proc/{python}/cmdline").exists()


@contextmanager
def _starting(site: Path, python: Path) -> Generator[tuple[subprocess.Popen[str], int]]:
    """Run the program with a stand-in for Python that never gets ready; return that one, too."""
    command = [WEB, "serve", str(python), *_options(site, port=_free())]
    server = subprocess.Popen(command, stderr=subprocess.PIPE, text=True)
    pids = [server.pid]
    try:
        assert server.stderr is not None
        # Before it the program says that there is no engine here.
        assert "began\n" in [server.stderr.readline() for _ in range(2)]
        pids += _children(server.pid)
        _, child = pids
        yield server, child
    finally:
        for pid in pids:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        server.communicate()


def _runs(pid: int) -> bool:
    """Whether a process has not ended; one that nobody waited for yet has."""
    try:
        return bool(Path(f"/proc/{pid}/cmdline").read_bytes())
    except OSError:
        return False


def _stands_in(tmp_path: Path, script: str) -> Path:
    """Make a program in the place of Python."""
    python = tmp_path / "python"
    python.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    python.chmod(0o700)
    return python


@needs_web
@pytest.mark.parametrize("who", ["the program", "both"])
def test_a_stop_while_python_starts_is_a_good_end(site: Path, tmp_path: Path, who: str) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    python = _stands_in(tmp_path, "echo began >&2; exec sleep 600")
    with _starting(site, python) as (server, child):
        if who == "both":  # and the end of Python is seen first
            os.kill(child, signal.SIGTERM)
            assert wait_until(lambda: not _runs(child), timeout_s=10)
        server.terminate()
        assert server.wait(20) == 0
        assert not Path(f"/proc/{child}/cmdline").exists()


@needs_web
def test_a_python_that_goes_on_after_a_stop_is_ended(site: Path, tmp_path: Path) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    python = _stands_in(tmp_path, "trap '' TERM; echo began >&2; while :; do sleep 0.1; done")
    with _starting(site, python) as (server, child):
        server.terminate()
        assert server.wait(20) == 0
        assert not Path(f"/proc/{child}/cmdline").exists()


@needs_web
@pytest.mark.parametrize("where", ["a pipe nobody reads", "a full disk"])
def test_it_serves_on_when_its_lines_cannot_be_written(site: Path, where: str) -> None:
    _set(APART, "https://127.0.0.1:1/v1")
    port = _free()
    reads, writes = os.pipe()
    if where == "a full disk":
        os.close(writes)
        writes = os.open("/dev/full", os.O_WRONLY)
    command = _by_itself(*_options(site, port=port))
    server = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=writes, text=True)
    try:
        os.close(writes)
        os.close(reads)
        assert server.stdout is not None
        assert "listening" in server.stdout.readline()
        on = Asked(port, {})
        for _ in range(3):
            assert "HTTP/1.1 " in _asked(STEPS["me, a stranger"], on, f"127.0.0.1:{port}")
        server.terminate()
        # It ends by itself. Python says with its code that its last lines were lost.
        assert server.wait(40) >= 0
    finally:
        server.kill()
        server.communicate()
