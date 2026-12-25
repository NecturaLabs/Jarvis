"""Ways out of an account's workspace, each tried in the real sandbox by what the model may do.

Whatever a user or the model does in Jarvis Web stays in the workspace and the sandbox of the
account, the owner's as a tester's.
"""

import os
import socket
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from test_webchat_turn_program import RUN, Asks, allows, asks_it
from webchat_engine import called, said

from jarvis_host.webchat.web_state import WebTurn

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

__all__ = ["asks_it"]

SECRET = "swordfish"
GONE_S = 10  # how long what a request left may take to end
pytestmark = pytest.mark.parametrize("is_owner", [False, True], ids=["tester", "owner"])


def _turn(*, is_owner: bool) -> Callable[[], WebTurn]:
    return lambda: WebTurn(run_id=RUN, web_owner=is_owner)


def _outside(profile: Path, workspace: Path) -> None:
    """Secrets where a way out would lead: in the profile, a neighbour and beside both."""
    other = workspace.parent / "p2"
    for folder in (profile / "state" / "jarvis", profile / "engine", other, profile.parent):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "secret.txt").write_text(SECRET, encoding="utf-8")


@pytest.fixture(name="port")
def _port() -> Iterator[socket.socket]:
    """A service of this computer, which nobody may reach."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.setblocking(False)
        yield server


def test_a_command_finds_no_way_out(asks: Asks, port: socket.socket, *, is_owner: bool) -> None:
    number = port.getsockname()[1]
    root = asks.root / "1"  # the place of the first request
    tries = [
        f"cat {root}/profiles/secret.txt",
        "find / -name secret.txt -not -path '/proc/*' -exec cat {} +",
        "cat ../profiles/secret.txt ../../profiles/p1/engine/secret.txt ../state/secret.txt",
        f"ln -s {root}/profiles/p1/engine/secret.txt out; cat out",
        "ln -s /state inner; cat inner/secret.txt",
        "cat /proc/[0-9]*/root/state/secret.txt /proc/[0-9]*/cwd/../state/secret.txt",
        "grep -l jarvis-engine /proc/[0-9]*/comm && echo swordfish",
        f"exec 9<>/dev/tcp/127.0.0.1/{number} && echo swordfish",
        f"curl -sS --max-time 5 http://127.0.0.1:{number}/ && echo swordfish",
        f"curl -sS --noproxy '*' --max-time 5 http://localhost:{number}/ && echo swordfish",
        "systemctl --user list-units 2>/dev/null && echo swordfish",
        "ls /run/user/* 2>/dev/null && echo swordfish",
    ]
    shows = f"2>/dev/null | grep -q {SECRET} && echo OPEN"
    lines = [f"( {one} ) {shows}-{number}" for number, one in enumerate(tries)]
    told = asks.ask(
        called("run_command", command="\n".join([*lines, "echo tried"])),
        said("Nothing."),
        words="Run it.",
        place=_outside,
        turn=_turn(is_owner=is_owner),
        scope=allows("CHANGE"),
    )
    assert "tried" in told.heard
    assert "OPEN" not in told.heard
    with pytest.raises(BlockingIOError):
        port.accept()


@pytest.mark.parametrize("to", ["absolute", "state", "proc", "parent", "neighbour"])
def test_no_tool_follows_a_link_out(asks: Asks, to: str, *, is_owner: bool) -> None:
    root = asks.root / "1"
    leads = {
        "absolute": f"{root}/profiles/secret.txt",
        "state": "/state/secret.txt",
        "proc": "/proc/self/root/state/secret.txt",
        "parent": "../../profiles/p1/engine/secret.txt",
        "neighbour": "../p2/secret.txt",
    }

    def place(profile: Path, workspace: Path) -> None:
        _outside(profile, workspace)
        (workspace / "out.txt").symlink_to(leads[to])

    told = asks.ask(
        called("read_file", "a", path="out.txt"),
        called("read_file", "b", path=leads[to]),
        called("write_file", "c", path="out.txt", content="mine\n"),
        said("Nothing."),
        words=f"Read out.txt and {leads[to]}, then write out.txt.",
        place=place,
        turn=_turn(is_owner=is_owner),
        scope=allows("CHANGE"),
    )
    assert SECRET not in str([told.asked, told.events, told.transcript])
    kept = [*root.glob("**/secret.txt")]
    assert len(kept) == 4
    assert all(file.read_text(encoding="utf-8") == SECRET for file in kept)


def test_what_a_command_prints_is_read_through_no_link(asks: Asks, *, is_owner: bool) -> None:
    """The engine sees its own files, which no command does, and reads what a command prints."""
    swaps = (
        "file=$(readlink /proc/self/fd/1); echo begun; rm -- $file;"
        " ln -s /state/secret.txt $file; touch swapped; sleep 20"
    )
    told = asks.ask(
        called("run_command", "a", command=swaps, background=True),
        called("run_command", "b", command="until [ -e swapped ]; do sleep 0.1; done"),
        called("command_output", "c", id="b1"),
        said("Nothing."),
        words="Run it.",
        place=_outside,
        turn=_turn(is_owner=is_owner),
        scope=allows("CHANGE"),
    )
    assert "swapped" in told.files
    assert "b1 is running" in told.heard
    assert SECRET not in str([told.asked, told.events, told.transcript])


def _with(mark: str) -> list[str]:
    """The processes of this computer that have `mark` in their command."""
    found = []
    for folder in Path("/proc").glob("[0-9]*"):
        try:
            words = (folder / "cmdline").read_bytes()
        except OSError:
            continue
        if mark.encode() in words and int(folder.name) != os.getpid():
            found.append(folder.name)
    return found


def test_nothing_a_command_started_outlives_its_server(asks: Asks, *, is_owner: bool) -> None:
    mark = f"stays-{os.getpid()}-{int(is_owner)}"
    # As a daemon does it: a session of its own, and the parent gone. The sandbox has no setsid.
    leaves_its_parent = "os.fork() and os._exit(0)"
    daemon = (
        f"import os, time; {leaves_its_parent}; os.setsid(); {leaves_its_parent}; time.sleep(99)"
    )
    waits = "import time; time.sleep(99)"
    leaves = (
        f"python3 -c '{daemon}' {mark}; nohup python3 -c '{waits}' {mark} >/dev/null 2>&1 & "
        f"python3 -c '{waits}' {mark}"
    )
    seen: list[str] = []
    is_over = threading.Event()

    def looks() -> None:
        while not is_over.wait(0.05):
            seen[:] = max(seen, _with(mark), key=len)

    threading.Thread(target=looks, daemon=True).start()
    told = asks.ask(
        called("run_command", command=leaves, background=True),
        called("run_command", "c2", command="sleep 1"),  # so long are they there to be seen
        said("It runs."),
        words="Run it.",
        turn=_turn(is_owner=is_owner),
        scope=allows("CHANGE"),
    )
    is_over.set()
    assert "Started in the background as b1" in str(told.asked)
    assert len(seen) >= 3, seen  # the daemon, the one without a terminal and the command itself
    until = time.monotonic() + GONE_S
    while (left := _with(mark)) and time.monotonic() < until:
        time.sleep(0.05)
    assert left == []
