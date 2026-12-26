"""Hermetic tests: no test reads the owner's environment, reaches the network or runs a real tool.

Every test not marked `local` runs with its own home and XDG directories, silent audio, no outside
network and no real `systemctl`, `voxtype` or other program Jarvis drives. A guard raises
`HermeticError`, which no production code catches by accident (it is not an `OSError`), and the
test also fails at teardown if a guard tripped, so code that swallows the error cannot hide it.
Tests of the real PC are marked `local` and are run with the owner.
"""

import importlib.util
import inspect
import ipaddress
import itertools
import os
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import messages
import pytest

from jarvis import paths

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Sequence

# Programs Jarvis drives; a unit test fakes them, it never starts the real one.
FORBIDDEN_PROGRAMS = frozenset(
    {
        "systemctl",
        "journalctl",
        "voxtype",
        "pw-record",
        "pw-play",
        "pw-dump",
        "pw-cat",
        "wpctl",
        "pactl",
        "paplay",
        "hyprctl",
        "xdg-open",
        "unshare",
        "agent-browser",
    }
)
# The search path the process started with, before a test replaced it: `host_program` links from it.
# `jarvis_host` sets this too, but some tests load ONNX Runtime before any of its modules. The
# library uploads usage events by itself, past the network guard below.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
_HOST_PATH = os.environ.get("PATH", "")
# The utilities tests run as stand-in children (a player that ends at once, a microphone that
# prints frames, a command that waits). Every host has them (`setsid` is util-linux, the rest
# POSIX), so a test that runs one does not depend on this PC. They are the only programs a test's
# `PATH` holds before the test places its own.
POSIX_UTILITIES = (
    "sh",
    "true",
    "false",
    "cat",
    "head",
    "sleep",
    "touch",
    "echo",
    "env",
    "tr",
    "setsid",
)
_LOOPBACK_NAMES = frozenset({"localhost", "ip6-localhost"})
# Variables a test must not inherit from the owner's shell: the audio debug dump directory (every
# `GIT_*` setting is cleared too: it would point git at the owner's repository or identity).
_DEBUG_VARIABLES = ("JARVIS_DEBUG_AUDIO_DIR",)

_FOLDERS = itertools.count()  # the numbers of the tests' own folders


class HermeticError(Exception):
    """A test tried to leave its sandbox: the message says what was refused and how to fix it."""


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--piece",
        action="append",
        default=[],
        metavar="FILE:NUMBER/OF",
        help="run only this part of a file's tests (tools/run_tests.py shares a slow file so)",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    pieces: dict[str, set[tuple[int, int]]] = {}
    for piece in config.getoption("--piece"):
        file, _, part = piece.rpartition(":")
        number, of = map(int, part.split("/"))
        if not 1 <= number <= of:
            raise pytest.UsageError(f"no such piece: {piece}")
        pieces.setdefault(file, set()).add((number, of))
    if not pieces:
        return
    # By name, so that every process shares them alike.
    tests: dict[str, list[str]] = {}
    for item in items:
        tests.setdefault(item.nodeid.partition("::")[0], []).append(item.nodeid)
    left_out = {
        name
        for file, chosen in pieces.items()
        for place, name in enumerate(sorted(tests.get(file, ())))
        if not any(place % of == number - 1 for number, of in chosen)
    }
    config.hook.pytest_deselected(items=[item for item in items if item.nodeid in left_out])
    items[:] = [item for item in items if item.nodeid not in left_out]


def _is_loopback(host: str) -> bool:
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def refusal(
    family: int, address: object, allowed_dir: Path, bound_ports: Collection[int] = ()
) -> str | None:
    """Return why a socket connection is refused, or None when a test may make it.

    Loopback is reachable only on a port a socket in this test process bound: another loopback
    port may be the owner's real Strata server or the Spotify login callback.
    """
    if family in {socket.AF_INET, socket.AF_INET6}:
        fields: tuple[object, ...] = (
            cast("tuple[object, ...]", address) if isinstance(address, tuple) else ()
        )
        host: object = fields[0] if fields else address
        if isinstance(host, str) and _is_loopback(host):
            port = fields[1] if len(fields) > 1 else None
            if isinstance(port, int) and port in bound_ports:
                return None
            return (
                f"a test tried to connect to {host}:{port} but no socket in this test process "
                "bound that port; it may be a real service of the owner's. Start a server in the "
                "test (bind port 0) or fake the transport, or mark the test `local`."
            )
        return (
            f"a test tried to connect to {host!r} over the network; unit tests may only reach "
            "loopback (127.0.0.1, ::1, localhost). Fake the service, or mark the test `local`."
        )
    if family == socket.AF_UNIX and isinstance(address, (str, bytes)):
        path = Path(os.fsdecode(address))
        if path.is_absolute() and path.resolve().is_relative_to(allowed_dir.resolve()):
            return None
        return (
            f"a test tried to connect to the Unix socket {path}; unit tests may only use a "
            f"socket inside pytest's temporary directory ({allowed_dir}). Mark the test "
            "`local` if it needs a real service."
        )
    return None


def resolve_refusal(host: object) -> str | None:
    """Return why resolving `host` is refused, or None for loopback (or no host at all)."""
    if host is None:
        return None
    name = os.fsdecode(host) if isinstance(host, (str, bytes)) else repr(host)
    if _is_loopback(name):
        return None
    return (
        f"a test tried to resolve {name!r}, which would send the name to a DNS server; unit tests "
        "may only resolve loopback (127.0.0.1, ::1, localhost). Fake the service, or mark the "
        "test `local`."
    )


def forbidden_program(args: object, *, shell: bool = False, env: object = None) -> str | None:
    """Return the name of the forbidden program `args` would really start, or None.

    A program that is not installed (or whose path does not exist) cannot start, so a test of
    "the tool is missing" may name one, and so may a test of an argument the operating system
    rejects (a NUL byte); only a program that would actually run is refused.
    """
    if isinstance(args, (str, bytes, Path)):
        first = os.fsdecode(args)
        if shell:
            words = shlex.split(first)
            first = words[0] if words else ""
    elif isinstance(args, (list, tuple)) and args:
        argv = cast("Sequence[object]", args)
        first = os.fsdecode(cast("str | bytes | Path", argv[0]))
    else:
        return None
    name = Path(first).name
    if name not in FORBIDDEN_PROGRAMS:
        return None
    if isinstance(args, (list, tuple)) and any(
        "\0" in os.fsdecode(cast("str | bytes | Path", a)) for a in cast("Sequence[object]", args)
    ):
        return None
    environment = cast("dict[str, str]", env) if isinstance(env, dict) else None
    search = os.pathsep.join(os.get_exec_path(environment))
    return name if shutil.which(first, path=search) is not None else None


def _isolate_environment(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the process at fresh directories, silent audio and an empty git configuration."""
    for variable, name in (
        ("HOME", "home"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_RUNTIME_DIR", "runtime"),
    ):
        (root / name).mkdir(mode=0o700)
        monkeypatch.setenv(variable, str(root / name))
    monkeypatch.setenv("PIPEWIRE_REMOTE", "/nonexistent")
    monkeypatch.setenv("PULSE_SERVER", "unix:/nonexistent")
    # The search path is the test's own folder, with the POSIX utilities and nothing else, so
    # `shutil.which` finds no program of the host: a test that needs one places a stub there with
    # `stub_program`. Otherwise it passes where the program is installed and fails where it is not.
    programs = root / "bin"
    programs.mkdir(mode=0o700)
    for name in POSIX_UTILITIES:
        if (found := shutil.which(name, path=_HOST_PATH)) is not None:
            (programs / name).symlink_to(found)
    monkeypatch.setenv("PATH", str(programs))
    for variable in (*_DEBUG_VARIABLES, *(name for name in os.environ if name.startswith("GIT_"))):
        monkeypatch.delenv(variable, raising=False)
    # Outside `home`, which tests expect to be empty: an empty global git config and no system one.
    gitconfig = root / "gitconfig"
    gitconfig.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # The RAM checks read how much memory is free: never this PC's, which a game or a loaded model
    # changes from one run to the next. Tests of the checks themselves point it elsewhere.
    meminfo = root / "meminfo"
    meminfo.write_text("MemTotal: 67108864 kB\nMemAvailable: 50331648 kB\n", encoding="utf-8")
    # The isolated user wheel has no host package or RAM probe.
    if importlib.util.find_spec("jarvis_host") is not None:
        monkeypatch.setattr("jarvis_host.ramguard.MEMINFO", meminfo)
        # The web tools go through `jarvis-tools` where the checkout has built it. It makes its own
        # connections, past the network guard, so a test that wants it names the program itself.
        monkeypatch.setattr("jarvis_host.toolprogram.BUILT", root / "jarvis-tools")


def _guard_lookup(
    real: Callable[..., object], refuse: Callable[[str | None], None]
) -> Callable[..., object]:
    """Wrap one of the older name lookups so it refuses what `getaddrinfo` refuses."""

    def lookup(host: object, *args: object, **kwargs: object) -> object:
        refuse(resolve_refusal(host))
        return real(host, *args, **kwargs)

    return lookup


def _guard_network(
    monkeypatch: pytest.MonkeyPatch, refuse: Callable[[str | None], None], allowed_dir: Path
) -> None:
    """Refuse connections, datagrams and name lookups that leave the test's own sockets."""
    bound_ports: set[int] = set()
    real_bind = cast("Callable[..., object]", socket.socket.bind)

    def bind(self: socket.socket, address: object, *args: object) -> object:
        result = real_bind(self, address, *args)
        if self.family in {socket.AF_INET, socket.AF_INET6}:
            # After the real bind, so port 0 (any free port) is recorded as the port it became.
            bound_ports.add(cast("int", self.getsockname()[1]))
        return result

    def guard_connect(real: Callable[..., object]) -> Callable[..., object]:
        def connect(self: socket.socket, address: object, *args: object) -> object:
            refuse(refusal(self.family, address, allowed_dir, bound_ports))
            return real(self, address, *args)

        return connect

    real_sendto = cast("Callable[..., object]", socket.socket.sendto)

    def sendto(self: socket.socket, data: object, *args: object) -> object:
        # `sendto(data, address)` or `sendto(data, flags, address)`: the address is last.
        if args:
            refuse(refusal(self.family, args[-1], allowed_dir, bound_ports))
        return real_sendto(self, data, *args)

    real_getaddrinfo = cast("Callable[..., object]", socket.getaddrinfo)

    def getaddrinfo(host: object, *args: object, **kwargs: object) -> object:
        refuse(resolve_refusal(host))
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "bind", bind)
    monkeypatch.setattr(socket.socket, "connect", guard_connect(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guard_connect(socket.socket.connect_ex))
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    for name in ("gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        monkeypatch.setattr(
            socket,
            name,
            _guard_lookup(cast("Callable[..., object]", getattr(socket, name)), refuse),
        )


def _guard_programs(monkeypatch: pytest.MonkeyPatch, refuse: Callable[[str | None], None]) -> None:
    """Refuse to start any of the programs Jarvis drives."""
    real_init = cast("Callable[..., None]", subprocess.Popen.__init__)

    def guarded_init(
        self: subprocess.Popen[bytes], args: object, *rest: object, **kwargs: object
    ) -> None:
        name = forbidden_program(args, shell=bool(kwargs.get("shell")), env=kwargs.get("env"))
        if name is not None:
            refuse(
                f"a test tried to start the real {name!r}; unit tests fake the programs Jarvis "
                "drives (monkeypatch the call), or mark the test `local`."
            )
        real_init(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_init)


@pytest.fixture
def stub_program(request: pytest.FixtureRequest, hermetic: list[str]) -> Callable[..., Path]:
    """Return a function that puts a stub program on the test's `PATH`; it returns the stub's path.

    `stub_program("uv")` makes `shutil.which("uv")` find a program that exits 0. `script` is the
    stub's `sh` body, run with an empty `PATH` (so it may use only shell built-ins), and `code`
    sets the exit status when no script is given.
    """
    del hermetic  # only to run after the isolation has pointed `PATH` at the test's own folder
    if request.node.get_closest_marker("local") is not None:
        pytest.fail("a `local` test runs on the real PC with its real programs: no stub needed")

    def place(name: str, *, script: str = "", code: int = 0) -> Path:
        folder = Path(os.environ["PATH"].split(os.pathsep)[0])
        program = folder / name
        program.unlink(missing_ok=True)  # a utility's link: never write through it to the host's
        program.write_text(f"#!/bin/sh\n{script}\nexit {code}\n", encoding="utf-8")
        program.chmod(0o700)
        return program

    return place


@pytest.fixture
def host_program(stub_program: Callable[..., Path]) -> Callable[..., Path]:
    """Return a function that links a real program of the host onto the test's `PATH`.

    Only for a tool a test cannot do without, such as `git` to build a repository for a test of
    code that reads one; each such use says why. `host_program("python3", sys.executable)` links
    the given program under that name. A program Jarvis drives is never linked (the guards would
    refuse to start it), and a test of Jarvis's own behaviour uses `stub_program`.
    """

    def link(name: str, target: str | None = None) -> Path:
        found = target or shutil.which(name, path=_HOST_PATH)
        if found is None:
            pytest.fail(f"the host has no {name!r}, which this test needs")
        program = stub_program(name)
        program.unlink()
        program.symlink_to(found)
        return program

    return link


# What the repository's own shell scripts (the git hooks, the training script) run besides `git`.
SHELL_USERLAND = (
    "bash",
    "basename",
    "chmod",
    "cmp",
    "cp",
    "cut",
    "date",
    "dirname",
    "grep",
    "install",
    "ln",
    "mkdir",
    "mktemp",
    "mv",
    "readlink",
    "realpath",
    "rm",
    "sed",
    "sort",
    "stat",
    "tail",
    "tee",
    "uname",
    "wc",
)


@pytest.fixture
def shell_userland(host_program: Callable[..., Path]) -> None:
    """Link `git`, `bash` and the userland the repository's own shell scripts use onto `PATH`.

    For a test that runs one of those scripts: the script is the code under test, so it gets the
    system's tools, and nothing else a test does can find them.
    """
    for name in ("git", *SHELL_USERLAND):
        host_program(name)


@pytest.fixture
def git(host_program: Callable[..., Path]) -> Path:
    """Put the host's `git` on the test's `PATH`, for a test that builds a real repository."""
    return host_program("git")


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test is isolated
def hermetic(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[str]]:
    """Isolate a test from the owner's environment; yield the refusals recorded so far."""
    refused: list[str] = []
    if request.node.get_closest_marker("local") is not None:
        yield refused
        return

    def refuse(why: str | None) -> None:
        if why is not None:
            refused.append(why)
            raise HermeticError(why)

    # Reset active app/profile per test so host CLI calls (`jarvis-host`) never leak into user
    # tests.
    paths.select_app(paths.USER_APP)
    paths.select_profile(paths.LIVE)
    # A sibling of the test's `tmp_path`, not inside it: tests list their own directory.
    # Never a name twice: a thread that outlives its test must not write into another's folder.
    own = tmp_path_factory.mktemp(f"hermetic{next(_FOLDERS)}", numbered=False)
    _isolate_environment(own, monkeypatch)
    _guard_network(monkeypatch, refuse, tmp_path_factory.getbasetemp())
    _guard_programs(monkeypatch, refuse)
    failed = request.session.testsfailed

    try:
        yield refused
    finally:
        paths.select_app(paths.USER_APP)
        paths.select_profile(paths.LIVE)
    if refused:
        pytest.fail(
            "hermetic guard tripped (even if the code under test hid the error):\n"
            + "\n".join(refused)
        )
    # pytest keeps what `mktemp` made until the run ends, and a whole run has 14,000 tests.
    if request.session.testsfailed == failed:
        monkeypatch.undo()  # a test may have replaced what removes a folder
        shutil.rmtree(own, ignore_errors=True)


@pytest.fixture
def host_namespace() -> None:
    """Arrange host files under the same namespace selected by jarvisctl."""
    paths.select_app(paths.HOST_APP)


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every message is checked
def agreed_messages(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail a test in which the web service sends a message `contracts/messages.json` lacks."""
    problems: list[str | bool] = []
    if runs := sys.modules.get("jarvis_host.webchat.runs"):
        event_line = runs.event_line

        def checked_line(payload: dict[str, Any]) -> bytes:
            fields = {key: value for key, value in payload.items() if key != "type"}
            if payload["type"] not in runs.LIVE_ONLY:
                fields.pop("seq", None)
            wrong = [messages.problem(way, payload["type"], fields) for way in ("run", "speech")]
            problems.append(all(wrong) and wrong[0])
            return event_line(payload)

        monkeypatch.setattr(runs, "event_line", checked_line)
    if listen := sys.modules.get("jarvis_host.webchat.listen"):
        send = listen.Link.send

        def checked_send(self: object, kind: str, /, **values: object) -> None:
            here = inspect.currentframe()
            sender = here and here.f_back and here.f_back.f_globals["__name__"]
            if channel := messages.SENDERS.get(str(sender)):
                problems.append(messages.problem(channel, kind, values))
            send(self, kind, **values)

        monkeypatch.setattr(listen.Link, "send", checked_send)
    yield
    assert not list(filter(None, problems))


@pytest.fixture
def needs_agent() -> None:
    """Skip a test of a tool that asks the Rust agent, where its program is not built."""
    from rust_agent import needs_program  # ruff: ignore[import-outside-top-level] - as in `with_tools`

    needs_program()


@pytest.fixture
def with_tools(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Have `jarvis-tools` at work for all a test builds; without a test build it is skipped."""
    from with_tools import at_work  # ruff: ignore[import-outside-top-level] - loads Jarvis, which a test of the start must not find loaded

    with at_work(tmp_path_factory.mktemp("tools"), monkeypatch):
        yield


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - no test leaves a program behind
def _agents_end() -> Iterator[None]:
    yield
    if rust_agent := sys.modules.get("rust_agent"):
        rust_agent.ends_programs()
