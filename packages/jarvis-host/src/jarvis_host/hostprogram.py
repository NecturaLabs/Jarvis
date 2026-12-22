"""How this process starts Jarvis's own Rust programs, and which build of one is used.

They are `jarvis-web` and `jarvis-tools` of `host-rs/` (ADR 0070, ADR 0072) and `jarvis-engine` of
`cli-rs/` (ADR 0073).

A program gets nothing of this process but one end of a private pair of sockets, as its standard
input. When either end closes, the other reads its end, so neither outlives the other.

A program carries a digest of the sources it was built from. One that lies in a checkout is used
only while that checkout has the same sources, so that no older guard answers after an update.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterator

type Process = subprocess.Popen[bytes]  # a program that was started

CHECKOUT = Path(__file__).parents[4]


@dataclass(frozen=True, slots=True)
class Workspace:
    """A Cargo workspace of the checkout that programs of the host are built in."""

    folder: str
    names: tuple[str, ...]  # the programs
    # What they are built from, seen from the checkout. As `HOST` and `ENGINE` in
    # host-rs/program/src/build.rs.
    sources: tuple[str, ...]
    package: str = ""  # the one to build, when the workspace has more than these programs

    @property
    def built(self) -> Path:
        """Where Cargo puts the programs, seen from the checkout."""
        return Path(self.folder, "target", "release")


HOST: Final = Workspace(
    "host-rs",
    ("jarvis-tools", "jarvis-web"),
    (
        "host-rs/Cargo.lock",
        "host-rs/Cargo.toml",
        "host-rs/program",
        "host-rs/tools",
        "host-rs/tools-web",
        "host-rs/web",
        "cli-rs/Cargo.toml",
        "cli-rs/contracts",
        "contracts",
    ),
)
ENGINE: Final = Workspace(
    "cli-rs",
    ("jarvis-engine",),
    (
        "cli-rs/Cargo.lock",
        "cli-rs/Cargo.toml",
        "cli-rs/contracts",
        "cli-rs/engine",
        "cli-rs/local",
        "cli-rs/process",
        "cli-rs/secrets",
        "host-rs/program",
        "contracts",
    ),
    "jarvis-engine-process",
)
BUILT = CHECKOUT / HOST.built
MOST_LINKS: Final = 40  # on one path, as in Linux itself
# Names below a source that no program is built from. As `LEFT_OUT` in the same file.
_LEFT_OUT: Final = frozenset({"README.md", "cases", "dist", "examples", "target", "tests"})
START_S = 10.0  # for a program to say that it is ready, or which version it is
END_S = 5.0  # for a program to end once its socket is closed


def problem(path: Path, name: str, protocol: int, workspace: Workspace = HOST) -> str:
    """Return why the program at `path` cannot be used as `name`, or "" when it can."""
    if not path.is_file():
        return f"there is no program at {path}"
    said = _version(path)
    if not said:
        return f"{path} does not run"
    if said[:1] != [name] or said[2:4] != ["protocol", str(protocol)]:
        return f"{path} was built from another version of Jarvis"
    for checkout in checkouts_of(path):
        if not _is_current(said, checkout, workspace):
            return f"{path} was built from other sources than {checkout} has now"
    return ""


def outdated(checkout: Path, workspace: Workspace = HOST) -> list[str]:
    """Return which programs of `checkout` are not built, or not from the sources it has."""
    built = checkout / workspace.built
    return [
        name
        for name in workspace.names
        if not _is_current(_version(built / name), checkout, workspace)
    ]


def checkouts_of(path: Path) -> list[Path]:
    """Return the checkouts of Jarvis the program at `path` lies in.

    Mostly there is one or none. A link, such as a build folder moved to another disk, can lead from
    one into another or out of all of them, and hides neither side.
    """
    found: list[Path] = []
    for way in (*_ways(path), path.resolve()):
        lies_in = (one for one in way.parents if (one / "host-rs" / "Cargo.toml").is_file())
        checkout = next(lies_in, None)
        if checkout is not None and checkout not in found:
            found.append(checkout)
    return found


def _ways(path: Path) -> Iterator[Path]:
    """Yield `path` as it is named, and again after each link on it."""
    way = Path(os.path.normpath(path.absolute()))
    for _ in range(MOST_LINKS):
        yield way
        link = next((one for one in (*reversed(way.parents), way) if one.is_symlink()), None)
        if link is None:
            return
        way = Path(os.path.normpath(link.parent / link.readlink() / way.relative_to(link)))


def digest(checkout: Path, roots: tuple[str, ...] = HOST.sources) -> str:
    """Return the digest of the files under `roots`, as the build of a program does.

    A file that cannot be read raises `OSError`.
    """
    found: dict[bytes, Path] = {}
    for root in roots:
        _find(checkout / root, root, found)
    whole = hashlib.sha256()
    for name, path in sorted(found.items()):
        content = path.read_bytes()
        whole.update(b"%b\0%d\0" % (name, len(content)))
        whole.update(content)
    return whole.hexdigest()


def _find(path: Path, name: str, found: dict[bytes, Path]) -> None:
    if not path.is_dir():
        found[os.fsencode(name)] = path
        return
    for inner in path.iterdir():
        if not inner.name.startswith(".") and inner.name not in _LEFT_OUT:
            _find(inner, f"{name}/{inner.name}", found)


def _version(path: Path) -> list[str]:
    """Return the words the program at `path` says of itself, or none when it does not run."""
    try:
        return subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=START_S,
            check=True,
            env={},
        ).stdout.split()
    except OSError, subprocess.SubprocessError, ValueError:
        return []


def _is_current(said: list[str], checkout: Path, workspace: Workspace) -> bool:
    try:
        return said[4:6] == ["sources", digest(checkout, workspace.sources)]
    except OSError:
        return False


def start(path: Path, theirs: socket.socket) -> Process:
    """Start the program at `path` with the socket `theirs`. Its errors go to this process's log."""
    return subprocess.Popen(
        [str(path)], stdin=theirs.fileno(), stdout=subprocess.DEVNULL, env={}, cwd="/"
    )


def hang_up(link: socket.socket) -> None:
    """Close a socket another thread may be reading, which `close` alone leaves open."""
    with contextlib.suppress(OSError):
        link.shutdown(socket.SHUT_RDWR)
    link.close()


def end(process: Process) -> int:
    """Wait for a program whose socket was closed to end, and end it when it does not."""
    try:
        return process.wait(END_S)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()
