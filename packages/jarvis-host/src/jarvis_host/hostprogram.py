"""How this process starts the Rust programs of `host-rs/` (ADR 0070, 0072, 0073, 0075-0077).

A program gets nothing of this process but one end of a private pair of sockets, as its standard
input (for the engine its standard output, too), and the way to the user's systemd if it starts
programs itself. When either end closes, the other reads its end, so neither outlives the other.

A program carries a digest of the sources it was built from. One that lies in a checkout is used
only while that checkout has the same sources, so that no older guard answers after an update.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shlex
import signal
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePath
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from jarvis import contract, paths
from jarvis.logline import LEVELS
from jarvis_host.childlog import ChildLog

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from types import FrameType

type Process = subprocess.Popen[bytes]  # a program that was started


@dataclass(frozen=True, slots=True)
class Programs:
    """What `contracts/programs.json` of one checkout says. `program/src/build.rs` reads it too."""

    names: tuple[str, ...]
    sources: tuple[str, ...]  # what every program is built from, seen from the checkout
    left_out: frozenset[str]  # names below a source that no program is built from


def programs(checkout: Path) -> Programs:
    """Return which programs `checkout` builds and from what.

    Raises:
        OSError: the list is not there or cannot be read.
    """
    path = checkout / LIST
    try:
        said = json.loads(path.read_bytes())
        names, sources, left_out = (
            tuple(map(str, said[key])) for key in ("programs", "sources", "left_out")
        )
    except (ValueError, KeyError, TypeError) as exc:
        msg = f"{path} does not say what the Rust programs are built from"
        raise OSError(msg) from exc
    # They become paths, and an update reads this list before it is the checkout's.
    if any(name in {"", ".."} or PurePath(name).name != name for name in names) or any(
        PurePath(source).is_absolute() or ".." in PurePath(source).parts for source in sources
    ):
        msg = f"{path} names a file outside the checkout"
        raise OSError(msg)
    return Programs(names, sources, frozenset(left_out))


def checkout_above(module: Path) -> Path:
    """Return the checkout a module of this package lies in.

    A web chat's sandbox has the packages without a checkout: there it is the root, which has no
    built program, so Python does the work.
    """
    above = module.parents
    return above[min(4, len(above) - 1)]


CHECKOUT = checkout_above(Path(__file__))
BUILT = CHECKOUT / "host-rs" / "target" / "release"
LIST: Final = "contracts/programs.json"  # what `host-rs/` builds, and from what
SUMS: Final[str] = contract.UPDATES["programs"]["sums"]  # beside the programs of a build
MOST_LINKS: Final = 40  # on one path, as in Linux itself
# How to reach the user's systemd, and the time zone where it is not the PC's own.
SESSION: Final = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "TZ")
START_S = 10.0  # for a program to say that it is ready, or which version it is
END_S = 5.0  # for a program to end once its socket is closed
# The same for one that may be renewing a Spotify login: a new token that is not saved is lost.
LAST_S = 30.0
# Where the user's folders are: all of the environment that a program with a question gets.
FOLDERS: Final = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")


def _said(name: str, /, **about: object) -> str:
    said: dict[str, str] = contract.doctor()["said"]
    return said[name].format(**about)


def problem(path: Path, name: str, protocol: int) -> str:
    """Return why the program at `path` cannot be used as `name`, or "" when it can."""
    if not path.is_file():
        return _said("program_missing", path=path)
    if not is_whole(path):  # and so it is not started, not even to say what it is
        return _said("program_damaged", path=path)
    said = _version(path)
    if not said:
        return _said("program_fails", path=path)
    if said[:1] != [name] or said[2:4] != ["protocol", str(protocol)]:
        return _said("program_other", path=path)
    for checkout in checkouts_of(path):
        if not _is_current(said, checkout):
            return _said("program_old", path=path, checkout=checkout)
    return ""


def sum_of(program: Path) -> str:
    """Return the line `sha256sum` writes about a program."""
    with program.open("rb") as opened:
        return f"{hashlib.file_digest(opened, 'sha256').hexdigest()}  {program.name}\n"


def is_whole(program: Path) -> bool:
    """Say whether a program is there and still is what the sums beside it say.

    A build from before the sums has none, nor has what Cargo built in the checkout: both count as
    whole.
    """
    try:
        real = program.resolve(strict=True)  # a link, for a build that is in use
        beside = real.with_name(SUMS)
        # A whole line: it is as long as a line with this name can be. The last may lack its end.
        return not beside.exists() or sum_of(real) in f"{beside.read_text('utf-8')}\n"
    except OSError, ValueError:
        return False


def never_started(environment: Path) -> tuple[str, str]:
    """Return why `jarvisctl` never starts the Rust program behind it, and what mends that.

    The script beside the Python of `environment` starts it only when nobody but the user can have
    written it (`is_own` in `scripts/jarvisctl`). Two empty texts when it would start it.
    """
    if environment.name != ".venv":
        why = _said("program_environment", folder=environment)
        return why, _said("program_environment_fix")
    checkout = environment.parent
    path = checkout / "host-rs" / "target" / "release" / "jarvis-ctl"
    real = path.resolve()
    if checkout not in real.parents:
        way = [one for one in (*reversed(path.parents), path) if checkout in one.parents]
        links = (one for one in way if one.is_symlink() and checkout not in one.resolve().parents)
        link = next(links, path)
        installer = shlex.quote(str(checkout / "install.sh"))
        fix = _said("program_outside_fix", link=link, installer=installer)
        return _said("program_outside", path=path, real=real), fix
    places = [one for one in (*reversed(real.parents), real) if one.is_relative_to(checkout)]
    found = [(place, place.stat()) for place in places]
    if foreign := [str(place) for place, its in found if its.st_uid != os.getuid()]:
        why = _said("program_foreign", places=", ".join(foreign))
        return why, _said("program_foreign_fix")
    if shared := [str(place) for place, its in found if its.st_mode & 0o022]:
        command = "chmod go-w " + " ".join(map(shlex.quote, shared))
        why = _said("program_open", places=", ".join(shared))
        return why, _said("program_open_fix", command=command)
    return "", ""


def finish_update() -> int:
    """Have the Rust program of this checkout take a step of the update that an older Jarvis makes.

    One from before `jarvis-ctl finish` asks this Python: `python -c "from jarvis_host.cli import
    finish_update; ..."`. This goes one release after 1.0, when no such Jarvis updates any more.
    """
    environment = Path(sys.prefix)
    checkout = environment.parent
    program = checkout / "host-rs" / "target" / "release" / "jarvis-ctl"
    with contextlib.suppress(OSError):
        if is_whole(program):
            return _ends_with(program, "finish", environment, *sys.argv[1:])
    why: str = contract.UPDATES["said"]["not_finished"]
    folder, installer = (shlex.quote(str(path)) for path in (checkout, checkout / "install.sh"))
    said = why.format(program=program, checkout=folder, installer=installer)
    print(f"jarvis: {said}", file=sys.stderr)
    return 1


def _ends_with(program: Path, *words: str | Path) -> int:
    """Run a program that ends when this process is told to, and return its exit code.

    An update ends the process that it started and puts the files back at once. A program that went
    on would write its own over them.
    """
    begun: list[Process] = []
    told: list[int] = []

    def end(number: int, _frame: FrameType | None) -> None:
        told.append(number)
        for process in begun:
            process.send_signal(number)

    before = signal.signal(signal.SIGTERM, end)
    try:
        process = subprocess.Popen([program, *words])
        begun.append(process)
        if told:  # it came as the program began
            process.terminate()
        return process.wait()
    finally:
        signal.signal(signal.SIGTERM, before)


def as_it_is(path: Path) -> tuple[int, ...]:
    """Return what changes when the file at `path` is written again, or nothing without a file."""
    try:
        found = path.stat()
    except OSError:
        return ()
    return (found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns)


def nameless(why: str, path: Path) -> str:
    """Return why the program at `path` cannot be used as the logs say it: without the paths."""
    why = why.replace(str(path), "the set path")
    for checkout in checkouts_of(path):
        why = why.replace(str(checkout), "its checkout")
    return why


def outdated(checkout: Path) -> list[str]:
    """Return which programs of `checkout` are not there or damaged, or are of other sources.

    A checkout from before the list of programs has none. Sources that cannot be read raise
    `OSError`.
    """
    if not (checkout / LIST).is_file():
        return []
    built = checkout / "host-rs" / "target" / "release"
    now = digest(checkout)
    return [
        name
        for name in programs(checkout).names
        if not is_whole(built / name) or built_from(built / name) != now
    ]


def built_from(path: Path) -> str:
    """Return the digest of the sources the program at `path` says it was built from, or ""."""
    said = _version(path)
    return said[5] if said[:1] == [path.name] and said[4:5] == ["sources"] and said[5:] else ""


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


def digest(checkout: Path) -> str:
    """Return the digest of the sources of the programs of `checkout`, as their build does.

    A file that cannot be read raises `OSError`.
    """
    made = programs(checkout)
    found: dict[bytes, Path] = {}
    for source in made.sources:
        _find(checkout / source, source, made.left_out, found)
    whole = hashlib.sha256()
    for name, path in sorted(found.items()):
        content = path.read_bytes()
        whole.update(b"%b\0%d\0" % (name, len(content)))
        whole.update(content)
    return whole.hexdigest()


def _find(path: Path, name: str, left_out: frozenset[str], found: dict[bytes, Path]) -> None:
    if not path.is_dir():
        found[os.fsencode(name)] = path
        return
    for inner in path.iterdir():
        if not inner.name.startswith(".") and inner.name not in left_out:
            _find(inner, f"{name}/{inner.name}", left_out, found)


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


def answer(path: Path, args: tuple[str, ...], asked: str, within: float) -> str:
    """Return what the program at `path` prints when it is given `asked`.

    It is told where the user's folders are and nothing else.

    Raises:
        OSError: it cannot be started, fails or takes longer than `within` seconds.
    """
    try:
        return subprocess.run(
            [str(path), *args],
            input=asked,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=within,
            check=True,
            env={name: os.environ[name] for name in FOLDERS if name in os.environ},
            cwd="/",
        ).stdout
    except subprocess.SubprocessError as exc:
        msg = f"{path.name} failed"
        raise OSError(msg) from exc


def _is_current(said: list[str], checkout: Path) -> bool:
    try:
        return said[4:6] == ["sources", digest(checkout)]
    except OSError:
        return False


def start(
    path: Path,
    theirs: socket.socket,
    *,
    session: bool = False,
    answers: bool = False,
    also: Mapping[str, str] = MappingProxyType({}),
) -> Process:
    """Start the program at `path` with the socket `theirs`. Its log lines join this process's.

    With `session` it can start scopes with the user's systemd and tell the time (`SESSION`), and
    knows where the user's folders are (`FOLDERS`), so that it can tell their files from an
    account's and read their settings as this process does. With `answers` it writes to its
    standard output, which is then the same socket. `also` is added to its environment. A file
    that cannot be started raises `OSError`.
    """
    env = {name: os.environ[name] for name in SESSION if session and name in os.environ}
    if session:
        env["HOME"] = str(Path.home())
        env["XDG_CONFIG_HOME"] = str(paths.xdg_config_home())
        env["XDG_DATA_HOME"] = str(paths.xdg_data_home())
        env["XDG_STATE_HOME"] = str(paths.xdg_state_home())
    env.update(also)
    said = ChildLog(path.name, trusted=True)
    try:
        process = subprocess.Popen(
            [str(path)],
            stdin=theirs.fileno(),
            stdout=theirs.fileno() if answers else subprocess.DEVNULL,
            stderr=said.fileno(),
            env=env,
            cwd="/",
        )
    except BaseException:
        said.close()
        raise
    said.started(process.pid)
    return process


def log_level() -> str:
    """Return the least severe level a program should log, as this process does."""
    name = logging.getLevelName(logging.getLogger().getEffectiveLevel())
    return name if name in LEVELS else "INFO"


def hang_up(link: socket.socket) -> None:
    """Close a socket another thread may be reading, which `close` alone leaves open."""
    with contextlib.suppress(OSError):
        link.shutdown(socket.SHUT_RDWR)
    link.close()


def end(process: Process, within: float = END_S) -> int:
    """Wait for a program whose socket was closed to end, and end it when it does not."""
    try:
        return process.wait(within)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()
