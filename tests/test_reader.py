"""`jarvis-reader` without the Rust program: its sandbox, its questions and its browser."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
from test_web_browser import FakeAgentBrowser
from test_web_browser import Page as Shown
from waiting import wait_until
from webchat_engine import require_sandbox

import jarvis
import jarvis_host
from jarvis import contract
from jarvis.operations import OperationStoppedError
from jarvis.web.page import MAX_BYTES, Body, NoTextError, Page, PageError, hidden_parts, page_of
from jarvis_host.reader import __main__ as entry
from jarvis_host.reader import apart, browsing, pages
from jarvis_host.reader.browsing import Browsing
from jarvis_host.reader.lookups import LookUps
from jarvis_host.reader.pages import Pages
from jarvis_host.reader.sites import UNCHECKED, Sites
from jarvis_host.speechproc.wire import ClosedError
from jarvis_host.web import browser
from jarvis_host.web.proxy import EgressProxy

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

URL = "https://tides.example/today"
TEXT = "High water é is at noon \U0001f30a today."
HTML = (
    f"<html><head><title>Tides</title></head><body><article><p>{TEXT}</p>"
    "<img src=/a.png alt=Pier></article></body></html>"
).encode()
# What the sandbox runs in place of a page's work, by what the page says.
FAULTS = """
import ctypes, json, os, resource, signal, stat, sys, time
from jarvis_host.reader import apart
real = apart.answer
libc = ctypes.CDLL(None, use_errno=True)
def called(number, *args):
    if libc.syscall(number, *map(ctypes.c_long, args)) < 0:
        raise OSError(ctypes.get_errno(), "refused")
def reached():
    above, said = os.getppid(), {}
    def tried(what, how):
        try:
            how(); said[what] = "done"
        except Exception as exc:
            said[what] = type(exc).__name__
    tried("signal", lambda: os.kill(above, 0))
    tried("thread's signal", lambda: called(200, above, 0))
    tried("group's signal", lambda: called(234, above, above, 0))
    tried("queued signal", lambda: called(129, above, 0, 0))
    tried("handle", lambda: os.pidfd_open(above))
    tried("limits", lambda: resource.prlimit(above, resource.RLIMIT_CPU))
    tried("order", lambda: os.setpriority(os.PRIO_PROCESS, above, 5))
    tried("shared memory", lambda: called(29, 0, 4096, 0o1600))
    tried("message queue", lambda: called(68, 0, 0o1600))
    tried("semaphores", lambda: called(64, 0, 1, 0o1600))
    tried("own limits", lambda: resource.getrlimit(resource.RLIMIT_CPU) and None)
    held = [n for n in range(3, 256) if is_open(n)]
    return {"said": said, "held": held, "jobs": is_open(0) and os.fstat(0).st_ino == JOBS}
def is_open(number):
    try:
        return bool(os.fstat(number))
    except OSError:
        return False
JOBS = os.fstat(0).st_ino
def answer(asked, data):
    if data == b"hangs":
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        time.sleep(60)
    if data == b"computes":
        while True: pass
    if data == b"eats":
        bytearray(apart.MEMORY)
        return {"page": {"title": "t", "image": "", "images": []}}, b"x"
    if data == b"dies":
        os.abort()
    if data == b"writes":
        os.close(os.open("/dev/null", os.O_RDONLY)); raise OSError
    if data == b"lies":
        return {"page": {"title": 7, "image": "", "images": []}}, b"x"
    if data == b"reaches":
        return {"page": {"title": "t", "image": "", "images": []}}, json.dumps(reached()).encode()
    if data == b"floods":
        return {"page": [[]] * (apart.MOST_SAID // 5)}, b""
    if data == b"names":
        raise type("marzipan", (Exception,), {})
    if data == b"points":
        return {"page": {"title": "t", "image": "file:///etc/passwd", "images": []}}, b"x"
    if data == b"garbles":
        return {"page": {"title": "t", "image": "", "images": []}}, b"\\xff"
    return real(asked, data)
apart.answer = answer
apart.WALL_S = 3
apart.CPU_S = 1
sys.exit(apart.main())
"""


def _never() -> bool:
    return False


def _body(data: bytes = HTML, kind: str = "text/html", encoding: str = "utf-8") -> Body:
    return Body(URL, data, kind, encoding)


@pytest.fixture(name="apart_pages")
def _apart_pages() -> Generator[Pages]:
    require_sandbox(engine=False)
    made = Pages()
    yield made
    made.close()


@pytest.fixture(name="faulty")
def _faulty(monkeypatch: pytest.MonkeyPatch) -> Generator[Pages]:
    monkeypatch.setattr(pages, "command", lambda _fd: [sys.executable, "-I", "-c", FAULTS])
    made = Pages()
    yield made
    made.close()


def _inside(monkeypatch: pytest.MonkeyPatch, script: str) -> dict[str, Any]:
    """Return what a script says that runs in place of the sandbox's program."""
    command = pages.command
    monkeypatch.setattr(pages, "command", lambda fd: [*command(fd)[:-2], "-c", script])
    ours, theirs = socket.socketpair()
    with theirs:
        process = pages.start_sandbox(theirs)
    with ours, ours.makefile() as said:
        found: dict[str, Any] = json.loads(said.readline())
    process.wait(10)
    return found


def test_a_page_reads_the_same_in_the_sandbox(apart_pages: Pages) -> None:
    for body in (
        _body(),
        _body(b"# Tides\n\nNoon <b hidden>never</b>", "text/markdown"),
        _body(b'{"noon":  4}', "application/json"),
        _body("Hochwässer".encode("latin-1"), "text/plain", "latin-1"),
        _body(HTML, "text/html", ""),
    ):
        assert apart_pages.page(body, _never) == page_of(body), body.kind
    with pytest.raises(NoTextError):
        apart_pages.page(_body(b"<html><body></body></html>"), _never)
    html = "<p style='display:none'>not \ud83d shown</p><p>shown</p>"
    assert apart_pages.hidden(html, 80, _never) == hidden_parts(html, 80)


def test_the_sandbox_has_no_network_no_files_of_the_user_and_no_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    require_sandbox(engine=False)
    monkeypatch.setenv("SECRET", "token")
    (tmp_path / "file").write_text("private", encoding="utf-8")
    (Path.home() / ".config").mkdir(parents=True, exist_ok=True)
    assert "--unshare-all" in pages.command(3)  # the filter alone would hide that it is not
    script = f"""
import ctypes, json, os, socket, sys
def is_open(number):
    try:
        return bool(os.fstat(number))
    except OSError:
        return False
said = {{"environment": sorted(os.environ), "open": [n for n in range(256) if is_open(n)]}}
def tried(what, how):
    try:
        how(); said[what] = "done"
    except Exception as exc:
        said[what] = type(exc).__name__
libc = ctypes.CDLL(None, use_errno=True)
def called(number, *args):
    if libc.syscall(number, *map(ctypes.c_long, args)) < 0:
        raise OSError(ctypes.get_errno(), "refused")
tried("internet", lambda: socket.socket(socket.AF_INET))
tried("unix", lambda: socket.socket(socket.AF_UNIX))
# Of itself, which only the filter refuses.
tried("memory", lambda: called(310, os.getpid(), 0, 0, 0, 0, 0))
tried("trace", lambda: called(101, 0, 0, 0, 0))
tried("file", lambda: open({str(tmp_path / "file")!r}))
tried("home", lambda: os.listdir({str(Path.home())!r} + "/.config"))
tried("state", lambda: os.listdir("/run"))
tried("processes", lambda: os.listdir("/proc"))
tried("writes", lambda: open("/x", "w"))
tried("device", lambda: os.mkdir("/dev/x"))
tried("shared", lambda: os.mkdir("/dev/shm/x"))
socket.socket(fileno=0).sendall(json.dumps(said).encode() + b"\\n")
"""
    said = _inside(monkeypatch, script)
    assert "SECRET" not in said["environment"]
    assert set(said["environment"]) <= {"LC_CTYPE", "PWD"}
    assert said["open"] == [0, 1, 2]
    refused = {key: value for key, value in said.items() if key not in {"environment", "open"}}
    assert refused.keys() >= {
        "internet",
        "unix",
        "memory",
        "trace",
        "file",
        "home",
        "writes",
        "device",
        "shared",
    }
    assert "done" not in refused.values()
    assert refused["memory"] == refused["trace"] == "PermissionError"  # by the filter


def test_the_sandbox_shows_a_python_by_each_name_it_has_and_no_folder_beside_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The environment of uv names its Python by a link that has only the minor version."""
    base, minor = tmp_path / "python-3.14.10", tmp_path / "python-3.14"
    for folder in (base / "bin", tmp_path / "home/bin", tmp_path / "environment/bin"):
        folder.mkdir(parents=True)
    (base / "bin/python").touch()
    minor.symlink_to(base.name)
    (tmp_path / "home/bin/python").symlink_to(minor / "bin/python")
    ours = tmp_path / "environment/bin/python"
    ours.symlink_to("python3")
    (tmp_path / "environment/bin/python3").symlink_to(tmp_path / "home/bin/python")
    monkeypatch.setattr(sys, "base_prefix", str(base))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "environment"))
    monkeypatch.setattr(sys, "executable", str(ours))
    told = pages.command(3)
    shown = {told[at + 1] for at, word in enumerate(told) if word == "--ro-bind"}
    assert {one for one in shown if one.startswith(str(tmp_path))} == {
        str(base),
        str(minor),
        str(tmp_path / "environment"),
    }


def test_a_page_is_read_where_the_environment_names_the_packages() -> None:
    """In the sandbox of Jarvis Web's tools they lie elsewhere than the interpreter knows."""
    require_sandbox(engine=False)
    host, own = (Path(one.__file__).resolve().parents[1] for one in (jarvis_host, jarvis))
    line = pages.command(0)
    cleared = line.index("--clearenv")
    places = {
        host: "/jarvis/src",
        own: "/jarvis/packages/jarvis/src",
        contract.FOLDER.resolve(): "/jarvis/contracts",
        Path(sys.prefix): "/jarvis/venv",
    }
    moved = [part for path, to in places.items() for part in ("--ro-bind", str(path), to)]
    base = Path(sys.base_prefix)
    kept = [] if base.resolve().is_relative_to("/usr") else list(_shown_of(line, base.resolve()))
    asks = (
        "from jarvis_host.reader.pages import Pages\n"
        "found = Pages().hidden('<p hidden>Low water</p><p>Noon</p>', 80, lambda: False)\n"
        "print(found.keys)"
    )
    said = subprocess.run(
        [
            *(line[0], "--unshare-all", "--die-with-parent", line[cleared]),
            *("--ro-bind", "/usr", "/usr", *_links(line), *kept, *moved),
            *("--proc", "/proc", "--dev", "/dev"),
            *("--tmpfs", "/tmp"),  # ruff: ignore[hardcoded-temp-file] - a sandbox needs it to start
            *("--setenv", "PYTHONPATH", f"{places[host]}:{places[own]}"),
            *("/jarvis/venv/bin/python", "-P", "-s", "-c", asks),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=25,
    )
    assert "lowwater" in said.stdout.lower().replace(" ", ""), said.stderr


def _links(line: Sequence[str]) -> list[str]:
    """Return the links of the root folder that a sandbox's command makes."""
    at = [place for place, part in enumerate(line) if part == "--symlink"]
    return [part for place in at for part in line[place : place + 3]]


def _shown_of(line: Sequence[str], base: Path) -> Generator[str]:
    """Yield what shows an interpreter outside `/usr` by each of its names."""
    for place, part in enumerate(line):
        if part == "--ro-bind" and Path(line[place + 1]).resolve() == base:
            yield from line[place : place + 3]


@pytest.mark.parametrize(
    "page", ["hangs", "computes", "eats", "dies", "writes", "lies", "points", "garbles"]
)
def test_a_page_that_breaks_its_process_costs_that_page_alone(faulty: Pages, page: str) -> None:
    began = time.monotonic()
    good = list[Page]()
    beside = threading.Thread(target=lambda: good.append(faulty.page(_body(), _never)))
    beside.start()
    with pytest.raises(PageError) as failed:
        faulty.page(_body(page.encode()), _never)
    assert not isinstance(failed.value, NoTextError)
    beside.join(20)
    assert good == [page_of(_body())]
    assert faulty.page(_body(), _never) == page_of(_body())
    assert time.monotonic() - began < 20


def test_a_page_that_takes_its_process_over_reaches_nothing_beside_it(faulty: Pages) -> None:
    beside = threading.Thread(target=lambda: _refused(faulty, b"hangs"))
    beside.start()
    assert wait_until(lambda: faulty.process is not None and bool(_children(faulty.process.pid)))
    found = json.loads(faulty.page(_body(b"reaches"), _never).text)
    assert found["said"].pop("own limits") == "done"
    assert set(found["said"].values()) == {"PermissionError"}, found
    # Not the socket that the next jobs come from, and nothing of the page beside it.
    assert not found["jobs"]
    assert not found["held"]
    beside.join(10)


def _refused(pages: Pages, page: bytes) -> None:
    with pytest.raises(PageError):
        pages.page(_body(page), _never)


def test_an_answer_that_would_fill_the_reader_is_not_read(
    faulty: Pages, monkeypatch: pytest.MonkeyPatch
) -> None:
    read, loads = list[int](), json.loads

    def counted(text: bytes) -> object:
        read.append(len(text))
        return loads(text)

    monkeypatch.setattr(apart.json, "loads", counted)
    _refused(faulty, b"floods")
    assert not read


def test_the_largest_page_fits_in_an_answer(apart_pages: Pages) -> None:
    for data in (b"\xff" * MAX_BYTES, "\U0001f30a".encode() * (MAX_BYTES // 4)):
        body = _body(data, "text/plain")
        assert apart_pages.page(body, _never) == page_of(body)


def test_a_failure_is_not_named_by_the_page(
    faulty: Pages, caplog: pytest.LogCaptureFixture
) -> None:
    _refused(faulty, b"names")
    _refused(faulty, b"writes")
    assert "marzipan" not in caplog.text
    assert "OSError" in caplog.text


def _all_of(pid: int) -> list[int]:
    return [pid, *(one for child in _children(pid) for one in _all_of(child))]


def _is_there(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text("ascii").rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


def test_nothing_is_left_of_a_sandbox_that_hangs(
    apart_pages: Pages, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pages, "END_S", 0.2)
    monkeypatch.setattr(pages, "PATIENCE_S", 1)
    apart_pages.page(_body(), _never)
    first = apart_pages.process
    assert first is not None
    assert wait_until(lambda: len(_all_of(first.pid)) == 3)
    everything = _all_of(first.pid)
    os.kill(everything[-1], signal.SIGSTOP)
    _refused(apart_pages, HTML)
    monkeypatch.setattr(pages, "PATIENCE_S", 30)
    # The next page has another one, and of the first nothing is left.
    assert apart_pages.page(_body(), _never) == page_of(_body())
    assert wait_until(lambda: not any(map(_is_there, everything)))


def test_a_sandbox_ends_with_the_reader_even_if_it_hangs() -> None:
    require_sandbox(engine=False)
    script = (
        "import time; from jarvis_host.reader.pages import Pages; made = Pages(); made.start();"
        "print(made.process.pid, flush=True); time.sleep(60)"
    )
    with subprocess.Popen([sys.executable, "-I", "-c", script], stdout=subprocess.PIPE) as reader:
        assert reader.stdout is not None
        sandbox = int(reader.stdout.readline())
        assert wait_until(lambda: len(_all_of(sandbox)) == 3)
        everything = _all_of(sandbox)
        os.kill(everything[-1], signal.SIGSTOP)
        reader.kill()
    assert wait_until(lambda: not any(map(_is_there, everything)))


def _children(pid: int) -> list[int]:
    try:
        said = Path(f"/proc/{pid}/task/{pid}/children").read_text(encoding="ascii")
    except FileNotFoundError:  # it ended since its parent was asked
        return []
    return [int(one) for one in said.split()]


def _handles(pid: int) -> int:
    return len(list(Path(f"/proc/{pid}/fd").iterdir()))


def test_a_page_nobody_waits_for_ends_at_once_and_each_child_is_buried(faulty: Pages) -> None:
    faulty.page(_body(), _never)
    process = faulty.process
    assert process is not None
    with pytest.raises(OperationStoppedError):
        faulty.page(_body(b"hangs"), lambda: bool(_children(process.pid)))
    assert wait_until(lambda: not _children(process.pid), 1.5)  # long before its time is over
    handles = _handles(process.pid)
    for _ in range(20):
        faulty.page(_body(), _never)
    assert wait_until(lambda: not _children(process.pid))
    assert _handles(process.pid) == handles


def test_a_sandbox_that_is_killed_starts_again(apart_pages: Pages) -> None:
    apart_pages.page(_body(), _never)
    first = apart_pages.process
    assert first is not None
    first.kill()
    first.wait()
    assert apart_pages.page(_body(), _never) == page_of(_body())
    assert apart_pages.process is not first


def test_without_a_sandbox_no_page_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pages, "command", lambda _fd: ["/nonexistent/bwrap"])
    with pytest.raises(PageError):
        Pages().page(_body(), _never)


def test_a_message_that_is_too_long_or_none_is_not_taken() -> None:
    for sent in (apart.SIZES.pack(5, 2**31), apart.SIZES.pack(2, 0) + b"[]", b"\0"):
        ours, theirs = socket.socketpair()
        with ours, theirs:
            theirs.sendall(sent)
            theirs.shutdown(socket.SHUT_WR)
            with pytest.raises(apart.BrokenError):
                apart.hear(ours, 1024)


def test_what_chrome_asks_for_at_its_start_is_refused_unasked() -> None:
    """No page asked for it, so there is nothing to judge. One that does is judged as any other."""
    asked: list[str] = []

    def ask(addresses: Sequence[str]) -> list[str]:
        asked.extend(addresses)
        return [""] * len(addresses)

    sites = Sites(ask)
    sites.named(URL)
    assert sites.refuse("www.google.com") == UNCHECKED
    assert not asked

    assert not sites.refuse("www.tides.example")  # the page
    assert not sites.refuse("www.google.com")
    assert asked == ["https://www.google.com/"]

    sites = Sites(ask)
    sites.named("https://www.google.com/maps")
    assert not sites.refuse("www.google.com")
    assert len(asked) == 1


def test_sites_are_asked_about_once_and_together() -> None:
    asked, go = list[list[str]](), threading.Event()

    def ask(addresses: Sequence[str]) -> list[str]:
        asked.append(list(addresses))
        assert go.wait(10)
        return ["no" if "bad" in address else "" for address in addresses]

    sites = Sites(ask)
    sites.named(URL)
    assert not sites.refuse("www.tides.example")
    assert not asked
    told = dict[str, str]()
    hosts = ["first.example", *(f"{name}.example" for name in ("bad", "gulls", "terns", "gulls"))]

    def reaches(host: str) -> None:
        told[host] = sites.refuse(host)

    threads = [threading.Thread(target=reaches, args=(host,)) for host in hosts]
    threads[0].start()
    assert wait_until(lambda: len(asked) == 1)
    for thread in threads[1:]:
        thread.start()
    assert wait_until(lambda: len(sites.waiting) == 3)
    go.set()
    for thread in threads:
        thread.join(10)
    assert asked[0] == ["https://first.example/"]
    assert sorted(asked[1]) == [f"https://{one}.example/" for one in ("bad", "gulls", "terns")]
    assert not sites.refuse("first.example")
    assert len(asked) == 2
    assert {host for host, why in told.items() if why} == {"bad.example"}
    assert sites.why_not([URL, "https://bad.example/x"]) == ["", "no"]


def test_a_site_nobody_can_say_yes_to_stays_shut() -> None:
    def gone(_addresses: Sequence[str]) -> list[str]:
        raise ClosedError

    assert Sites(gone).refuse("gulls.example") == UNCHECKED
    # What is said later answers that question, and not the next one.
    asked = list[str]()

    def late(addresses: Sequence[str]) -> list[str]:
        asked.extend(addresses)
        if len(asked) == 1:
            raise ClosedError
        return [""] * len(addresses)

    sites = Sites(late)
    assert sites.refuse("gulls.example") == UNCHECKED
    assert sites.refuse("terns.example") == UNCHECKED
    sites = Sites(lambda addresses: [""] * len(addresses))
    sites.named(URL)
    assert sites.refuse("tides.example/x.bad.example") == UNCHECKED
    assert sites.refuse("") == UNCHECKED


class _Browsers:
    """Fake browsers that ask their proxy for a site, as a page's scripts would."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, files: Path) -> None:
        self.proxies = list[EgressProxy]()
        self.answers = list[bytes]()
        self.agent = FakeAgentBrowser(Shown(URL, text="Built by scripts."))
        self.agent.on["open"] = lambda _command: self.answers.append(self.connect("gulls.example"))
        self.pages = Pages()
        self.browsing = Browsing("/bin/agent-browser", files, self.pages)

        def made(refuse: Callable[[str], str] | None) -> EgressProxy:
            self.proxies.append(EgressProxy(resolve=self.resolves, refuse=refuse))
            return self.proxies[-1]

        monkeypatch.setattr(browsing, "EgressProxy", made)
        monkeypatch.setattr(browsing, "run_program", self._runs)
        monkeypatch.setattr(self.pages.__class__, "hidden", lambda *_: hidden_parts("", 80))
        self.looked_up = list[object]()
        self.stopped = _never

    def resolves(self, host: object, *_: object, **__: object) -> list[tuple[Any, ...]]:
        self.looked_up.append(host)
        raise OSError

    def _runs(
        self,
        argv: Sequence[str],
        *,
        stopped: Callable[[], bool] = _never,
        **more: Any,  # ruff: ignore[any-type] - as `FakeAgentBrowser`
    ) -> str:
        self.stopped = stopped
        return self.agent(argv, **more)

    def connect(self, host: str) -> bytes:
        proxy = self.proxies[-1]
        with socket.create_connection(("127.0.0.1", proxy.port)) as tunnel:
            signed = f"Proxy-Authorization: {proxy.authorization}\r\n"
            tunnel.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n{signed}\r\n".encode())
            return tunnel.recv(4096)


@pytest.mark.parametrize("why", ["", "no"])
def test_a_browser_asks_before_it_reaches_another_site(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, why: str
) -> None:
    browsers, asked = _Browsers(monkeypatch, tmp_path), list[list[str]]()

    def ask(addresses: Sequence[str]) -> list[str]:
        assert not browsers.looked_up  # its name is not even looked up before
        asked.append(list(addresses))
        return [why] * len(addresses)

    read = browsers.browsing.reads(Sites(ask), _never)
    assert read(URL).text == "Built by scripts."
    assert asked == [["https://gulls.example/"]]
    assert (browsers.looked_up == ["gulls.example"]) == (not why)
    assert b"403" in browsers.answers[0]
    # And nobody is asked for whoever is not judged.
    browsers.looked_up.clear()
    browsers.browsing.reads(None, _never)(URL)
    assert len(asked) == 1
    assert browsers.looked_up == ["gulls.example"]


def test_each_browser_belongs_to_one_look_up_and_is_gone_with_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    browsers = _Browsers(monkeypatch, tmp_path)
    for _ in range(2):
        browsers.browsing.reads(None, _never)(URL)
    assert len(browsers.proxies) == 2
    sessions = {argv[argv.index("--session") + 1] for argv, _, _ in browsers.agent.calls}
    assert len(sessions) == 2
    assert [argv[-1] for argv, _, _ in browsers.agent.calls].count("close") == 2
    assert not list(tmp_path.glob("session-*"))
    assert browsers.stopped is _never  # what closes it is not cut short


def test_a_browser_nobody_waits_for_is_stopped(tmp_path: Path) -> None:
    began = time.monotonic()
    with pytest.raises(browser.BrowserTimeoutError):
        browser.run_program(
            ["/bin/sleep", "30"],
            stdin="",
            env={},
            cwd=tmp_path,
            timeout=30,
            stopped=lambda: time.monotonic() - began > 0.3,
        )
    assert time.monotonic() - began < 5


class _Ups(LookUps):
    """Look-ups that go as their name says."""

    @override
    def look_up(
        self, name: str, given: object, leaves: object, stopped: object
    ) -> dict[str, object]:
        if name == "fails":
            msg = "words of a page"
            raise RuntimeError(msg)
        return {"ok": True, "text": "One \ud83d two", "listed": []}


def test_each_question_has_its_answer_on_its_own_socket(caplog: pytest.LogCaptureFixture) -> None:
    link, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    serving = threading.Thread(target=entry.serve, args=(theirs, _Ups(Pages())))
    serving.start()
    question = {"what": "look_up", "request": "1", "profile": "2", "judged": False}
    question["args"] = {"url": "https://marzipan.example/"}
    for name, heard in (
        ("reads", b'{"ok":true,"listed":[],"bytes":9}\nOne ? two'),
        ("fails", b""),
    ):
        ours, held = socket.socketpair()
        with ours, held:
            words = json.dumps({**question, "name": name}).encode()
            socket.send_fds(link, [words], [held.fileno()])
            held.close()
            ours.settimeout(10)
            assert b"".join(iter(lambda ours=ours: ours.recv(4096), b"")) == heard
    link.close()
    serving.join(10)
    theirs.close()
    assert not serving.is_alive()
    assert "RuntimeError at test_reader.py:" in caplog.text
    assert "words of a page" not in caplog.text
    assert "marzipan" not in caplog.text


def test_a_stop_does_not_end_it_before_its_socket_closes() -> None:
    # `jarvis-web` hears the same stop, and may still wait for a look-up.
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with theirs:
        process = subprocess.Popen(
            [sys.executable, "-I", "-m", "jarvis_host.reader"],
            stdin=theirs.fileno(),
            env={},
            cwd="/",
        )
    first = {"log_level": "INFO", "research": {}, "tools": {}, "denied": [], "browser": None}
    ours.send(json.dumps(first).encode())
    caught = Path(f"/proc/{process.pid}/status")

    def handles() -> bool:
        line = next(
            one for one in caught.read_text("ascii").splitlines() if one.startswith("SigCgt")
        )
        return bool(int(line.split()[1], 16) & 1 << (signal.SIGTERM - 1))

    assert wait_until(handles)
    process.terminate()
    with pytest.raises(subprocess.TimeoutExpired):
        process.wait(0.5)
    ours.close()
    assert process.wait(10) == 0
