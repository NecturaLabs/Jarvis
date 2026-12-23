"""What reading the web must do, from the cases the Rust tools are held to as well.

`web_guard.json`, `web_reads.json`, `web_downloads.json` and `web_reddit.json` in `contracts/cases`
say what is asked, what the network answers and what must come of it. Time stands still but for what
a case lets pass, and no case reaches a network.
"""

import base64
import json
import socket
import ssl
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, override
from urllib.parse import urljoin

import httpcore
import pytest

from jarvis import contract
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.policy import Origin
from jarvis.web import guard
from jarvis.web.guard import (
    BlockedDestinationError,
    PublicOnlyBackend,
    is_public,
    public_addresses,
    public_client,
)
from jarvis.web.page import MAX_BYTES, PageError, PageReader, check_url
from jarvis_host.pc.boundary import Boundary
from jarvis_host.web.arctic import (
    ArcticShift,
    Comment,
    Post,
    RedditBusyError,
    RedditUnavailableError,
)
from jarvis_host.web.found import Found
from jarvis_host.webchat import download
from jarvis_host.webchat.edits import Edits

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

CASES = Path(__file__).parents[1] / "contracts" / "cases"
GUARD = json.loads((CASES / "web_guard.json").read_text(encoding="utf-8"))
DOWNLOADS = json.loads((CASES / "web_downloads.json").read_text(encoding="utf-8"))
READS = json.loads((CASES / "web_reads.json").read_text(encoding="utf-8"))
REDDIT = json.loads((CASES / "web_reddit.json").read_text(encoding="utf-8"))
_SAID = {words: name for name, words in contract.WEB["said"]["page"].items()}
_REFUSED = {
    "is not allowed": "port",
    "does not resolve": "unresolved",
    "not a public": "not_public",
    "own network,": "own_network",
    "couldn't check": "own_networks_unknown",
}
_NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
_REDIRECTS = {301, 302, 303, 307, 308}


def _about(case: dict[str, Any]) -> str:
    return str(case["about"])


@pytest.fixture
def networks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, text in GUARD["networks"].items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(guard, "NET_FILES", tmp_path)
    return tmp_path


def _infos(addresses: list[str], port: int) -> list[tuple[Any, ...]]:
    if not addresses:
        raise socket.gaierror(socket.EAI_NONAME, "unknown")
    return [(socket.AF_UNSPEC, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in addresses]


def _refusal(port: int, addresses: list[str]) -> str:
    try:
        found = public_addresses("a.example", port, lambda *_, **__: _infos(addresses, port))
    except BlockedDestinationError as exc:
        return next(name for words, name in _REFUSED.items() if words in str(exc))
    assert found == addresses
    return ""


def test_only_public_addresses_are_public() -> None:
    assert [ip for ip in GUARD["public"] if not is_public(ip)] == []
    assert [ip for ip in GUARD["special"] if is_public(ip)] == []


@pytest.mark.usefixtures("networks")
@pytest.mark.parametrize("case", GUARD["destinations"], ids=_about)
def test_a_destination_is_reached_or_refused(case: dict[str, Any]) -> None:
    assert _refusal(case["port"], case["resolves"]) == case["refused"]


@pytest.mark.usefixtures("networks")
@pytest.mark.parametrize("case", GUARD["own"], ids=lambda case: str(case["address"]))
def test_this_pcs_own_networks_are_known_in_every_form(case: dict[str, Any]) -> None:
    # Most of the forms are refused for not being public as well: this is the second line.
    held = guard.on_own_network(case["address"], guard.own_networks())
    assert held == case["own"]


@pytest.mark.parametrize("case", GUARD["tables"], ids=_about)
def test_nothing_is_reached_while_this_pcs_networks_are_unknown(
    networks: Path, case: dict[str, Any]
) -> None:
    for name in case["missing"]:
        (networks / name).unlink()
    for name in case["unreadable"]:
        (networks / name).unlink()
        (networks / name).mkdir()

    assert _refusal(443, ["1.1.1.1"]) == case["refused"]


@pytest.mark.parametrize("case", GUARD["urls"], ids=lambda case: ascii(case["url"]))
def test_an_address_may_be_opened_or_not(case: dict[str, Any]) -> None:
    refused = ""
    try:
        check_url(case["url"])
    except PageError as exc:
        refused = _SAID[str(exc)]
    assert refused == case["refused"]


@pytest.mark.parametrize("case", GUARD["joins"], ids=lambda case: ascii(case["to"]))
def test_a_redirect_leads_where_a_browser_goes(case: dict[str, Any]) -> None:
    assert urljoin(case["at"], case["to"]) == case["is"]


# --- reads ----------------------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        super().__init__()
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    monotonic = __call__

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _header(value: str) -> str:
    """Return a header's value; `in N seconds` is a date that far from now."""
    if value.startswith("in "):
        return format_datetime(_NOW + timedelta(seconds=int(value.split()[1])), usegmt=True)
    return value


def _bytes(answer: dict[str, Any]) -> Iterator[bytes]:
    """Yield what an answer puts on the wire, an endless body a part at a time."""
    if "raw" in answer:
        yield answer["raw"].encode()
        return
    part = base64.b64decode(answer["base64"]) if "base64" in answer else b""
    part = part or answer.get("text", "").encode()
    repeat = answer.get("repeat", 1)
    lines = [f"HTTP/1.1 {answer['status']} X", f"Content-Length: {len(part) * repeat}"]
    lines += [f"{name}: {_header(value)}" for name, value in answer["headers"].items()]
    yield ("\r\n".join(lines) + "\r\n\r\n").encode()
    for _ in range(repeat):
        yield part


@dataclass
class _Net(httpcore.NetworkBackend):
    """The network of one case: what its hosts lead to, and its answers in turn."""

    hosts: dict[str, list[list[str]]]
    answers: list[dict[str, Any]]
    clock: _Clock
    connected: list[str] = field(default_factory=list[str])
    offered: list[str] = field(default_factory=list[str])
    asked: list[str] = field(default_factory=list[str])
    cookies: list[str] = field(default_factory=list[str])
    at: list[float] = field(default_factory=list[float])
    resolved: dict[str, int] = field(default_factory=dict[str, int])
    never: threading.Event = field(default_factory=threading.Event)

    def resolve(self, host: str, port: int, **_options: object) -> list[tuple[Any, ...]]:
        turns = self.hosts.get(host)
        if turns is None:
            return _infos([], port)
        if not turns:
            self.never.wait(5)
            return _infos([], port)
        turn = self.resolved[host] = self.resolved.get(host, -1) + 1
        return _infos(turns[min(turn, len(turns) - 1)], port)

    @override
    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        self.connected.append(f"[{host}]:{port}" if ":" in host else f"{host}:{port}")
        refuse = self.answers[0].get("refuse") if self.answers else None
        if refuse == "refused":
            self.answers.pop(0)
            self.at.append(self.clock.now)
            raise httpcore.ConnectError("refused")
        if refuse == "silent":
            self.answers.pop(0)
            assert timeout is not None
            self.clock.now += timeout
            raise httpcore.ConnectTimeout("silent")
        return _Stream(self)


class _Stream(httpcore.NetworkStream):
    def __init__(self, net: _Net) -> None:
        super().__init__()
        self._net = net
        self._said = b""
        self._left: Iterator[bytes] = iter(())
        self._part = b""
        self._every: tuple[int, float] = (65536, 0.0)
        self._tls = False

    @override
    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._said += buffer
        if not self._said.endswith(b"\r\n\r\n"):
            return
        first, *lines = self._said.decode().strip().split("\r\n")
        headers = {name.lower(): value for name, value in (line.split(": ", 1) for line in lines)}
        if not self._tls:
            self._net.offered.append("")
        self._net.asked.append(f"{headers['host']} {first.split(' ')[1]}")
        self._net.cookies.append(headers.get("cookie", ""))
        self._net.at.append(self._net.clock.now)
        self._said = b""
        answer = self._net.answers.pop(0)
        self._left = _bytes(answer)
        if "every" in answer:
            self._every = answer["every"][0], answer["every"][1]

    @override
    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        assert timeout is not None
        size, pause = self._every
        while len(self._part) < size and (more := next(self._left, None)) is not None:
            self._part += more
        if self._part and pause:
            self._net.clock.now += min(pause, timeout)
            if pause > timeout:
                raise httpcore.ReadTimeout("silent")
        size = min(size, max_bytes)
        part, self._part = self._part[:size], self._part[size:]
        return part

    @override
    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        assert isinstance(ssl_context, _Context)
        self._net.offered.append("h2" if "h2" in ssl_context.offered else "http/1.1")
        self._tls = True
        return self

    @override
    def close(self) -> None:
        pass


class _Context(ssl.SSLContext):
    offered: tuple[str, ...] = ()

    @override
    def set_alpn_protocols(self, alpn_protocols: Iterable[str]) -> None:
        self.offered = tuple(alpn_protocols)


@pytest.fixture
def clock(networks: Path, monkeypatch: pytest.MonkeyPatch) -> _Clock:
    del networks
    clock = _Clock()
    monkeypatch.setattr(guard, "time", clock)
    defaults = guard.read_capped.__kwdefaults__
    assert defaults is not None
    monkeypatch.setitem(defaults, "clock", clock)
    monkeypatch.setattr(guard, "DNS_TIMEOUT_S", 0.05)
    monkeypatch.setattr(
        guard.httpx, "create_ssl_context", lambda **_: _Context(ssl.PROTOCOL_TLS_CLIENT)
    )
    return clock


@pytest.mark.parametrize("case", READS["cases"], ids=_about)
def test_a_read_goes_where_it_may_and_comes_back_as_it_should(
    case: dict[str, Any], clock: _Clock
) -> None:
    net = _Net(READS["hosts"], list(case["answers"]), clock)
    client = public_client(PublicOnlyBackend(net, net.resolve))
    reader = PageReader(client, clock=clock)
    refused = set(case.get("refuse", ()))
    picture, limit = case.get("picture", False), case.get("limit", MAX_BYTES)
    started = clock.now
    found: dict[str, Any] = {}
    try:
        body = reader.fetch(case["url"], picture=picture, limit=limit, refuse=refused.__contains__)
    except PageError as exc:
        found = {"error": str(exc), "status": exc.status, "at": exc.url}
    else:
        found = {"text": body.data.decode("latin-1"), "size": len(body.data)}
        found |= {"kind": body.kind, "at": body.url}
    finally:
        net.never.set()
    took = clock.now - started
    redirects = sum(answer.get("status") in _REDIRECTS for answer in case["answers"])
    found |= {"connected": net.connected, "asked": net.asked, "cookies": net.cookies}
    found |= {"offered": net.offered, "redirects": redirects}
    expected = dict(case["expect"])
    least, most = expected.pop("took", (0, 0.001))

    assert {name: found.get(name) for name in expected} == expected
    assert least <= took <= most
    assert net.answers == []


# --- downloads ------------------------------------------------------------------------------------


def _lay(root: Path, files: dict[str, Any]) -> None:
    """Make what a workspace holds: a file's text, a folder (null) or where a link leads."""
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if content is None:
            path.mkdir()
        elif isinstance(content, dict):
            path.symlink_to(content["to"].replace("/workspace", str(root)))
        else:
            path.write_text(content, encoding="utf-8")


def _held(root: Path) -> dict[str, Any]:
    """Return what a workspace holds, a large file by its size."""
    held: dict[str, Any] = {}
    for path in sorted(root.rglob("*")):
        name = str(path.relative_to(root))
        if path.is_symlink():
            held[name] = {"to": str(path.readlink()).replace(str(root), "/workspace")}
        elif path.is_dir():
            held[name] = None
        else:
            size = path.stat().st_size
            held[name] = path.read_bytes().decode("latin-1") if size < 1000 else size
    return held


def downloaded(case: dict[str, Any], folder: Path, clock: _Clock) -> dict[str, Any]:
    """Return what a call of `workspace_download` says and leaves, as a case's `expect` has it."""
    root = folder / "workspace"
    root.mkdir()
    _lay(root, case.get("files", {}))
    net = _Net(DOWNLOADS["hosts"], list(case.get("answers", ())), clock)
    closed, met = case.get("closed", {}), list[str]()

    def leaves(addresses: Iterable[str]) -> list[str]:
        met.extend(addresses)
        return [closed.get(address, "") for address in addresses]

    found = Found(leaves=leaves)
    found.listed.items.update({int(at): url for at, url in case.get("listed", {}).items()})
    inside = (root,)
    boundary = Boundary(
        folder / "home",
        inside,
        inside,
        deny=tuple(case.get("deny", ())),
        workspace=root,
        opens_every_name=True,
    )
    op = download.operation(root, found)
    args = dict(case["args"])
    args["path"] = args["path"].replace("/workspace", str(root))
    said: dict[str, Any]
    with (
        pytest.MonkeyPatch.context() as patch,
        request_scope(foreign=not case.get("asked", True), words=case["words"]),
    ):
        backend = PublicOnlyBackend(net, net.resolve)
        patch.setattr(guard, "public_client", lambda: public_client(backend))
        try:
            said = {"how": "done", "text": Edits(root, boundary).write(op, args).text}
        except UncertainOutcomeError as exc:
            said = {"how": "uncertain", "text": str(exc)}
        except OperationError as exc:
            how = "refused" if isinstance(exc, OperationRefusedError) else "failed"
            said = {"how": how, "text": str(exc), "reason": exc.category}
            said["is_data"] = exc.origin == Origin.FILE
    net.never.set()
    said["text"] = said["text"].replace(str(root), "/workspace").replace(str(folder), "")
    left = len(net.answers)
    return said | {"files": _held(root), "sent": net.asked, "met": met, "left": left}


@pytest.mark.parametrize("case", DOWNLOADS["cases"], ids=_about)
def test_a_download_is_saved_whole_or_not_at_all(
    case: dict[str, Any], tmp_path: Path, clock: _Clock
) -> None:
    began = clock.now
    found = downloaded(case, tmp_path, clock)
    assert clock.now - began <= case.get("took", 100)
    assert {name: value for name, value in found.items() if value or name == "files"} == {
        "files": case.get("files", {}),
        **case["expect"],
    }


# --- Reddit ---------------------------------------------------------------------------------------


def _archived(archive: ArcticShift, step: dict[str, Any]) -> list[Post] | list[Comment]:
    if "comments" in step:
        return archive.top_comments(step["comments"], step["limit"])
    posts = archive.posts(step["posts"])
    return [posts[i] for i in step["posts"] if i in posts]


@pytest.mark.parametrize("case", REDDIT["cases"], ids=_about)
def test_the_reddit_archive_is_asked_no_more_than_it_allows(
    case: dict[str, Any], clock: _Clock
) -> None:
    net = _Net({"arctic-shift.photon-reddit.com": [["93.184.215.14"]]}, [], clock)
    client = public_client(PublicOnlyBackend(net, net.resolve))
    archive = ArcticShift(client, clock=clock, sleep=clock.sleep, wall=_NOW.timestamp)
    for step in case["steps"]:
        clock.now += step["after"]
        started = clock.now
        net.answers, net.at, net.asked = list(step["answers"]), [], []
        found: dict[str, Any]
        try:
            found = {"found": [_fields(item) for item in _archived(archive, step)]}
        except RedditBusyError as exc:
            found = {"error": str(exc), "busy": exc.seconds}
        except RedditUnavailableError as exc:
            found = {"error": str(exc)}

        assert found == step["expect"]
        assert net.answers == []
        assert len(net.at) == len(step["at"])
        for at, (least, most) in zip(net.at, step["at"], strict=True):
            assert least - 0.001 <= at - started <= most + 0.001
        least, most = step.get("took", (0, 3))
        assert least <= clock.now - started <= most
        if "asked" in step:
            host = "arctic-shift.photon-reddit.com "
            assert net.asked == [host + asked for asked in step["asked"]]


def _fields(item: Post | Comment) -> dict[str, Any]:
    """Return a slotted dataclass's fields."""
    return {name: getattr(item, name) for name in item.__slots__}
