"""What a browser chat's sandbox shows of the PC: its workspace, and only the programs it may run.

/usr starts empty inside the sandbox and gets back only the allowed tools, the folders they, the
compilers and the languages need, and the libraries and headers those use. A browser user, and
Jarvis working for them, cannot list what else the owner installed. The files under /proc that
describe the PC's hardware cannot be read by a command. Built once, on the host, where the loader
and the package records are at hand; a name missing on this PC is skipped.
"""

import functools
import os
import subprocess
import sys
from pathlib import Path
from typing import Final

from jarvis import contract

_SHOWN: Final[dict[str, list[str]]] = contract.VIEW
TOOLS = frozenset(_SHOWN["programs"])
LIBRARY_FOLDERS = frozenset(_SHOWN["libraries"])
# Inside the folders above: packages the owner added, emptied again. npm and the packages the
# system ships it with stay.
ADDED_PACKAGES = tuple(_SHOWN["emptied"])
KEPT_PACKAGES = tuple(_SHOWN["kept"])
# What the compilers link a program against, named in no library's own list of needs.
LINKED = frozenset(_SHOWN["linked"])
# Libraries a program opens by name while it runs, also named in no list of needs: NSS's own
# modules, without which Chromium stops as it starts.
OPENED = frozenset(_SHOWN["opened"])
SHARED_FOLDERS = frozenset(_SHOWN["shared"])
# The packages whose headers the compilers need: the C library, the kernel's and the compilers'.
HEADER_PACKAGES = tuple(_SHOWN["headers"])
REA_PACKAGE = Path(sys.prefix).parent / "tools/rea/node_modules/rea-agents"
PACKAGE_RECORDS = Path("/var/lib/pacman/local")
# Files that describe the PC's hardware and kernel rather than the sandbox: unreadable.
HOST_PROC = tuple(_SHOWN["unreadable"])
# Links in /usr to its own folders, kept so programs find them by either name.
USR_LINKS = ("sbin", "lib64")
_LDD_BATCH = 200


def _place(path: Path, placed: set[Path]) -> list[str]:
    """Return bwrap options that show one file as it is: a link stays a link to the same file."""
    if path in placed or not (path.exists() or path.is_symlink()):
        return []
    placed.add(path)
    if not path.is_symlink():
        return ["--ro-bind-try", str(path), str(path)]
    # A script found through a link still finds the files beside it, and a link to a file in the
    # same folder brings that file along.
    shown = ["--symlink", str(path.readlink()), str(path)]
    target = path.resolve()
    if target.parent == path.parent:
        shown += _place(target, placed)
    return shown


def _is_program(path: Path) -> bool:
    """Return True for a compiled program or library, the files that load others."""
    try:
        with path.open("rb") as file:
            return file.read(4) == b"\x7fELF"
    except OSError:
        return False


def _may_load(path: Path) -> bool:
    """Whether a file can be a program, or a library by its name: only those are opened.

    There are tens of thousands of others, and to open each took a first request half a minute.
    """
    if ".so" in path.name or path.name.endswith(".node"):
        return True
    try:
        return path.stat().st_mode & 0o111 != 0
    except OSError:
        return False


def _programs_in(folder: Path, skipped: tuple[Path, ...] = ()) -> list[str]:
    """Return the compiled files in `folder`, leaving out the `skipped` folders."""
    found = []
    for root, dirs, names in os.walk(folder):
        dirs[:] = [name for name in dirs if Path(root, name) not in skipped]
        found += [
            str(path)
            for name in names
            if not (path := Path(root, name)).is_symlink() and _may_load(path) and _is_program(path)
        ]
    return found


def _needed(files: list[str], lib: Path) -> set[Path]:
    """Return the libraries directly in `lib` that `files` load, by asking the loader."""
    needed: set[Path] = set()
    for start in range(0, len(files), _LDD_BATCH):
        try:
            done = subprocess.run(
                ["/usr/bin/ldd", *files[start : start + _LDD_BATCH]],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except OSError, subprocess.SubprocessError:
            continue
        for line in done.stdout.splitlines():
            # A library is named after "=>", the loader itself first on its own line.
            _, arrow, found = line.partition("=>")
            words = (found if arrow else line).split(maxsplit=1)
            # The loader is named through /usr/lib64, a link to /usr/lib.
            if words and Path(words[0]).parent.resolve() == lib.resolve():
                needed.add(lib / Path(words[0]).name)
    return needed


def _folders(root: Path, names: frozenset[str]) -> list[Path]:
    """Return the real folders of `root` named in `names`."""
    return [
        root / name
        for name in sorted(names)
        if (root / name).is_dir() and not (root / name).is_symlink()
    ]


def _bind(paths: list[Path]) -> list[str]:
    return [part for path in paths for part in ("--ro-bind-try", str(path), str(path))]


def _binaries(usr: Path) -> list[str]:
    placed: set[Path] = set()
    return [part for name in sorted(TOOLS) for part in _place(usr / "bin" / name, placed)]


def _libraries(usr: Path, extra: tuple[Path, ...]) -> list[str]:
    """Return options that show /usr/lib with the kept folders and the libraries in use."""
    lib = usr / "lib"
    if not lib.is_dir():
        return []
    folders = _folders(lib, LIBRARY_FOLDERS)
    added = tuple(lib / name for name in ADDED_PACKAGES)
    kept = [lib / name for name in KEPT_PACKAGES if (lib / name).is_dir()]
    programs = [str((usr / "bin" / name).resolve()) for name in sorted(TOOLS)]
    # What an opened library needs is shown too.
    programs += [str((lib / name).resolve()) for name in sorted(OPENED)]
    programs = [path for path in programs if _is_program(Path(path))]
    for folder in (*folders, *extra):
        programs += _programs_in(folder, added)
    dotnet = usr / "share" / "dotnet"
    if dotnet.is_dir() and not dotnet.is_symlink():
        programs += _programs_in(dotnet)
    for folder in kept:
        programs += _programs_in(folder)
    shown = _bind(folders)
    for folder in added:
        if folder.is_dir():
            shown += ["--tmpfs", str(folder)]
    shown += _bind(kept)
    placed: set[Path] = set()
    for path in sorted(_needed(programs, lib) | {lib / name for name in LINKED | OPENED}):
        shown += _place(path, placed)
    return shown


def _headers(usr: Path, records: Path) -> list[str]:
    """Return options that show /usr/include with only the compilers' own headers."""
    include = usr / "include"
    names: set[str] = set()
    for package in HEADER_PACKAGES:
        for record in records.glob(f"{package}-[0-9]*/files"):
            if record.parent.name.rsplit("-", 2)[0] != package:
                continue
            for line in record.read_text(errors="replace").splitlines():
                if line.startswith("usr/include/") and len(line) > len("usr/include/"):
                    names.add(line.removeprefix("usr/include/").split("/", 1)[0])
    if not include.is_dir() or not names:
        return []
    shown: list[str] = []
    placed: set[Path] = set()
    for name in sorted(names):
        path = include / name
        shown += _bind([path]) if path.is_dir() and not path.is_symlink() else _place(path, placed)
    return shown


def _shared(usr: Path) -> list[str]:
    share = usr / "share"
    if not share.is_dir():
        return []
    return _bind(_folders(share, SHARED_FOLDERS))


def build(usr: Path, records: Path, extra: tuple[Path, ...] = ()) -> tuple[str, ...]:
    """Return the bwrap options, after /usr is bound, that show only the allowed programs in it.

    `extra` names folders of programs that must keep running too, such as Jarvis's own packages.
    """
    shown = ["--tmpfs", str(usr)]
    for name in USR_LINKS:
        if (usr / name).is_symlink():
            shown += ["--symlink", str((usr / name).readlink()), str(usr / name)]
    shown += [
        *_binaries(usr),
        *_libraries(usr, extra),
        *_headers(usr, records),
        *_shared(usr),
    ]
    # Both the worker and its nested Bash sandbox see this same read-only /usr.
    entry = REA_PACKAGE / "scripts/rea.mjs"
    if entry.is_file() and entry.resolve() == entry:
        destination = usr / "lib/jarvis-rea"
        shown += [
            "--ro-bind-try",
            str(REA_PACKAGE),
            str(destination),
            "--symlink",
            str(destination / "scripts/rea.mjs"),
            str(usr / "bin/rea"),
        ]
    return (*shown, "--remount-ro", str(usr))


def view() -> tuple[str, ...]:
    """Return the options for this PC, worked out again after an update installs or removes files.

    Jarvis's own packages keep working. Each folder's time of change moves when a file in it is
    added, replaced or removed, so a library an update renamed never leaves a stale bind behind.
    """
    watched = (
        *(Path("/usr") / name for name in ("bin", "lib", "include", "share")),
        PACKAGE_RECORDS,
        REA_PACKAGE / "scripts",
    )
    changed = []
    for folder in watched:
        try:
            changed.append(folder.stat().st_mtime_ns)
        except OSError:
            changed.append(0)
    return _view(tuple(changed))


@functools.lru_cache(maxsize=1)
def _view(changed: tuple[int, ...]) -> tuple[str, ...]:
    del changed
    return build(Path("/usr"), PACKAGE_RECORDS, (Path(sys.prefix),))
