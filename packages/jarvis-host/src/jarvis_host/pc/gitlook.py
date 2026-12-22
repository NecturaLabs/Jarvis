"""Has git say what it would start for `git status` and `git diff` in a project, without harm.

`look_in_sandbox` runs `ASK` without a network, where every write is thrown away and nothing but
git itself and `grep` can be started. Git's own trace names each program it would start and the
repository that starts it. `heard` reads the answer. `pc/gitguard.py` compares two of them.
"""

import functools
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from jarvis_host.pc.shell import run_in_namespace

if TYPE_CHECKING:
    from collections.abc import Iterable

BWRAP = "/usr/bin/bwrap"
GIT_CORE = "/usr/lib/git-core"
LOOK_S = 20.0  # for git to say what it would start
MOST_SAID = 16 * 1024 * 1024
MOST_TEXT = 1024 * 1024  # of a file of settings, or a `.git` file
TOOLS = ("bash", "git", "grep", "mount", "unshare")  # all there is in the sandbox beside git's own
# What in a file of the owner's settings names another one.
NAMED = re.compile(rb'(?im)^[^#;\n]*\bpath\s*=\s*"?([^"\n]*[^"\s])')
MOST_FILES = 100  # of the owner's settings, shown to git in its sandbox
MOST_LINKS = 40  # on one path, as in Linux itself
PROCESS = Path("/proc")  # a way through it leads each process elsewhere
LDD = "/usr/bin/ldd"
LIBRARY = re.compile(r"(/\S+) \(0x")  # in what `ldd` says of a program
# Starts `ASK` (`$1`), and first sees to it that nothing but git's own programs and `grep` can be
# started: no file that can be written, and no shell. Git gives a shell a word of its own to read,
# which can be the name of a file here. As `ASK` needs a shell itself, that one starts first and
# waits until no other can. It has its files' owner back, as git reads each file again whose owner
# has changed, and no right. The limits are for what may run all the same; it also goes first when
# memory runs out.
SHUT = """\
top=$0 user=$1 group=$2 others=$3; shift 3
shut() { mount -o remount,bind,noexec "$1"; }
ulimit -u 64 -v 4000000 -f 100000 && echo 1000 >/proc/self/oom_score_adj || exit 1
exec {up}<> <(:) {go}<> <(:)
unshare --user --map-user="$user" --map-group="$group" bash -c '
  echo >&'$up'
  read -r <&'$go' && exec '$up'>&- '$go'>&- && eval "$0"
' "${@:others + 1}" &
for folder in "$top" /tmp "${@:1:others}"; do shut "$folder" || exit 1; done
read -r -t 5 <&$up || exit 1
shut /usr/bin/unshare && shut /usr/bin/bash && shut /usr/bin/mount || exit 1
echo >&$go
wait
"""
# Asks git about each folder it is given. First which git folder that is and what its settings are,
# which starts no program that could forge the answer. Then what git would start: each line of the
# trace, in file 3, begins its `sid` with the number of the folder.
# No name or value can hold what `next` prints between two answers.
# A folder above the project (after `--`) only counts for what its index names in the project.
ASK = """\
project=$1; shift
next() { printf '\\0\\0@'; }
links() {
  git -c core.fsmonitor=false -c core.hooksPath=/dev/null ls-files --stage -z "$@" |
    grep -z ^160000
}
exec 2>/dev/null
calms=()
only=
for place; do
  [ "$place" = -- ] && { only=$project; continue; }
  cd "$place" || { next; next; next; calms+=(""); continue; }
  [ -n "$only" ] || git rev-parse --absolute-git-dir --git-common-dir --git-path hooks; next
  [ -n "$only" ] || git config --list --show-scope --show-origin -z; next
  links ${only:+-- "$only"}; next
  # Git waits for a monitor of its own, which cannot run here.
  monitor=$(git config --type=bool core.fsmonitor)
  calms+=("${monitor:+core.fsmonitor=false}")
done
cd "$project" && git worktree list --porcelain -z; next
echo asked
exec 3>&1
export GIT_TRACE2_EVENT=3
only= at=-1
for place; do
  [ "$place" = -- ] && { only=$project; continue; }
  at=$((at + 1))
  export GIT_TRACE2_PARENT_SID=$at
  cd "$place" || continue
  [ -z "$only" ] || links -- "$only" 3>&- >/dev/null || continue
  calm=${calms[at]}
  git ${calm:+-c "$calm"} status ${only:+-- "$only"} >/dev/null; status=$?
  git ${calm:+-c "$calm"} diff ${only:+-- "$only"} >/dev/null
  [ $? -lt 128 ] && [ $status -lt 128 ] || { echo; echo "broken $at"; }
done
echo; echo over
"""
NEXT = "\0\0@"
LEADS = b"gitdir: "  # what the text of a `.git` file starts with

type Mark = tuple[int, int]  # the device and the inode of a folder
NO_MARK: Mark = (-1, -1)


class Look(Protocol):
    """Runs `ASK` for a project, and gives what it printed."""

    def __call__(self, project: Path, args: list[str]) -> str:
        """Run it with `args`; an `OSError` when it could not be started."""
        ...


@dataclass(frozen=True, slots=True)
class Setting:
    """One of git's settings, the file it is in, and which repositories it is for.

    One is `shared` when it is for every repository of the owner's. It counts `everywhere` as
    theirs, unless it lies in the project, where a command can write it.
    """

    file: Path
    key: str
    value: str
    shared: bool
    everywhere: bool

    @property
    def pair(self) -> tuple[str, str]:
        """What it says, wherever that is."""
        return self.key, self.value


@dataclass(frozen=True, slots=True)
class Place:
    """The git folder of one folder of files, and its settings, as git tells them."""

    git: Path
    marks: tuple[Mark, Mark]  # of that folder, and of the one it shares with others
    hooks: Path
    settings: frozenset[Setting]

    def pairs(self, *, everywhere: bool) -> set[tuple[str, str]]:
        """Give what the settings say: those for every repository, or its own."""
        return {one.pair for one in self.settings if one.everywhere is everywhere}


@dataclass(frozen=True, slots=True, order=True)
class Start:
    """A program that git would start, and the folder of files it would do that for."""

    place: Path
    program: str  # as the setting has it; a hook's own path
    how: str = ""  # "hook", or "named" when an index leads to a folder outside the project


@dataclass(slots=True)
class Seen:
    """What git said about a project."""

    places: dict[Path, Place | None] = field(default_factory=dict[Path, "Place | None"])
    shared: set[Setting] = field(default_factory=set[Setting])
    trees: set[Path] = field(default_factory=set[Path])  # the other folders git looked in
    starts: set[Start] = field(default_factory=set[Start])
    broken: set[Path] = field(default_factory=set[Path])  # where git itself failed
    whole: bool = True  # whether git came to its end


def look_in_sandbox(project: Path, args: list[str]) -> str:
    """Run `ASK` where nothing can do harm.

    Beside the project, or the whole repository above it, it shows only the owner's own settings
    for every repository, and the git folder of a worktree or a submodule. `pc/gitguard.py` takes
    away what a command left at the project's `.git` before that leads here to another folder.
    """
    above = [Path(arg) for arg in args[args.index("--") + 1 :]]
    top = min([project, *above], key=lambda path: len(path.parts))
    home, elsewhere = _homes()
    others = {at: git for one in (project, *above) for at, git in _elsewhere(one).items()}
    others = {at: git for at, git in others.items() if not at.is_relative_to(top)}
    shown = {**{file: file for file in _shown_settings(project)}, **others}
    argv = [
        *(BWRAP, "--unshare-all", "--die-with-parent", "--new-session", "--clearenv"),
        *("--uid", "0", "--gid", "0", "--cap-add", "CAP_SYS_ADMIN"),
        *("--cap-add", "CAP_SETFCAP"),  # to give a user the files of the first one again
        *("--setenv", "HOME", str(home), "--setenv", "XDG_CONFIG_HOME", str(elsewhere)),
        *("--setenv", "PATH", "/usr/bin"),
        *("--symlink", "usr/lib", "/lib", "--symlink", "usr/lib", "/lib64"),
        *(part for path in _programs() for part in ("--ro-bind", path, path)),
        *("--proc", "/proc", "--dev", "/dev", "--size", "1000000", "--tmpfs", "/tmp"),  # ruff: ignore[hardcoded-temp-file] - bwrap mounts a new empty one
        *(part for at, path in shown.items() for part in ("--ro-bind-try", str(path), str(at))),
        *("--overlay-src", str(top), "--tmp-overlay", str(top)),
        *("--remount-ro", "/dev", "--remount-ro", "/"),
        *(
            "--",
            "/usr/bin/bash",
            "-c",
            SHUT,
            str(top),
            str(os.getuid()),
            str(os.getgid()),
            str(len(others)),
            *map(str, others),
            ASK,
            str(project),
            *args,
        ),
    ]
    return run_in_namespace(argv, LOOK_S, MOST_SAID)


def _programs() -> list[str]:
    """Return the files of the programs in the sandbox, with the libraries they need alone."""
    tools = [f"/usr/bin/{name}" for name in TOOLS]
    return [*tools, GIT_CORE, *_libraries(tuple(Path(tool).stat().st_mtime_ns for tool in tools))]


@functools.lru_cache(maxsize=1)
def _libraries(_changed: tuple[int, ...]) -> list[str]:
    """Return the libraries of `TOOLS`; asked again once one of those has changed.

    Raises:
        OSError: they are not all known.
    """
    said = run_in_namespace([LDD, *(f"/usr/bin/{name}" for name in TOOLS)], LOOK_S, MOST_SAID)
    found = {Path(name) for name in LIBRARY.findall(said)}
    if not found or "not found" in said:
        msg = "the libraries of git are not known"
        raise OSError(msg)
    return sorted({str(Path(os.path.realpath(path.parent)) / path.name) for path in found})


def way(path: Path) -> list[Path]:
    """Return each path that leads to `path`, by its folders and links; the last is where it ends.

    A way through `/proc` ends there, as it leads each process elsewhere.
    """
    steps: list[Path] = []
    at, waiting, links = Path("/"), list(reversed(path.parts[1:])), 0
    while waiting:
        name = waiting.pop()
        if name == "..":
            at = at.parent
            continue
        at /= name
        steps.append(at)
        if at.is_relative_to(PROCESS):
            return [*steps, at.joinpath(*reversed(waiting))]
        try:
            target = at.readlink()
        except OSError:  # no link, or nothing
            continue
        links += 1
        if links > MOST_LINKS:
            break
        at = Path("/") if target.is_absolute() else at.parent
        waiting += reversed(target.parts[1:] if target.is_absolute() else target.parts)
    return [*steps, at]


def resolved(path: Path) -> Path:
    """Return where `path` leads."""
    return way(path)[-1]


def _named_folder(place: Path) -> Path | None:
    """Return the git folder of `place` by the name its `.git` has for it, or None without one."""
    link = place / ".git"
    if not os.path.lexists(link):
        return None
    text = read(link)
    if text.startswith(LEADS):
        # Git reads the name up to a zero byte.
        name = text[len(LEADS) :].partition(b"\0")[0].rstrip(b"\r\n")
        return place / os.fsdecode(name)
    return link


def git_folder(place: Path) -> Path | None:
    """Return where the `.git` of `place` leads, as git reads it, or None without one."""
    named = _named_folder(place)
    return None if named is None else resolved(named)


def is_repository(git: Path | None) -> bool:
    """Return whether git takes this folder for one of its own."""
    held = ("objects", "commondir")
    return git is not None and (git / "HEAD").exists() and any((git / one).exists() for one in held)


def repository_folder(git: Path) -> Path:
    """Return the git folder of the whole repository, for that of a worktree or a submodule."""
    for at, part in enumerate(git.parts):
        above = Path(*git.parts[:at])
        if part in {"worktrees", "modules"} and at and (above / "HEAD").is_file():
            return above
    return git


def _elsewhere(place: Path) -> dict[Path, Path]:
    """Return the git folder of a worktree or a submodule, which lies outside `place`.

    It is there by its own name, and by the one that `.git` has for it when that leads over a link.
    """
    git, named = git_folder(place), _named_folder(place)
    if git is None or named is None or git.is_relative_to(place):
        return {}
    whole = repository_folder(git)
    # Only a git folder, so never the home folder, or one with the sockets of the owner's session.
    real = all((whole / name).is_dir() for name in ("objects", "refs"))
    if not real or not (whole / "HEAD").is_file() or whole in place.parents:
        return {}
    called = repository_folder(Path(os.path.normpath(named)))
    return {whole: whole, **({called: whole} if resolved(called) == whole else {})}


def _homes() -> tuple[Path, Path]:
    """Return the owner's home folder, and the one of their settings."""
    home = Path.home()
    return home, Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")


def owners_files(project: Path) -> list[Path]:
    """Return the files of the owner's settings for every repository, there or not.

    These are git's own names and the files that those name in turn. One that lies in the project
    is not read: a command can write names of its own in it.
    """
    home, elsewhere = _homes()
    found: dict[Path, None] = {}
    waiting = [elsewhere / "git" / "config", home / ".gitconfig", Path("/etc/gitconfig")]
    while waiting and len(found) < MOST_FILES:
        file = waiting.pop()
        if file in found:
            continue
        found[file] = None
        if not resolved(file).is_relative_to(project):
            names = NAMED.findall(read(file))
            waiting += [expanded(os.fsdecode(name), file.parent) for name in names]
    return list(found)


def _shown_settings(project: Path) -> list[Path]:
    """Return the owner's settings that git may read in the sandbox.

    One that is reached over the project but lies elsewhere is left out: a command can make such a
    way, to any file.
    """
    ways = {file: way(file) for file in owners_files(project)}
    return [
        file
        for file, steps in ways.items()
        if steps[-1].is_file()
        and (
            steps[-1].is_relative_to(project)
            or not any(step.is_relative_to(project) for step in steps)
        )
    ]


def expanded(name: str, folder: Path) -> Path:
    """Return the path a setting names: from the home folder after `~/`, else from `folder`."""
    at = Path.home() / name[2:] if name.startswith("~/") else folder / name
    return Path(os.path.normpath(at))


def read(file: Path | str, folder: int | None = None) -> bytes:
    """Return the text of a short file; nothing when there is none. It never waits for a pipe.

    In an open `folder` it follows no link.
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(file, flags | (0 if folder is None else os.O_NOFOLLOW), dir_fd=folder)
    except OSError:
        return b""
    try:
        return os.read(fd, MOST_TEXT) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
    finally:
        os.close(fd)


def heard(project: Path, asked: list[Path], above: list[Path], said: str) -> Seen:
    """Read what `ASK` printed.

    Raises:
        OSError: not even the settings are all there.
    """
    told, whole, traced = said.partition(f"{NEXT}asked\n")
    answers = told.split(NEXT)
    if not whole or len(answers) != 3 * len(asked) + 3 * len(above) + 1:
        msg = "git's answer is not whole"
        raise OSError(msg)
    seen = Seen(whole=traced.endswith("\nover\n"))
    tops = [*asked, *above]
    named: set[tuple[Path, Path]] = set()
    for number, place in enumerate(tops):
        folders, settings, links = answers[3 * number : 3 * number + 3]
        if number < len(asked):
            told_of = frozenset(_settings(project, place, settings))
            seen.shared |= {one for one in told_of if one.shared}
            seen.places[place] = _place(place, folders, told_of)
        paths = (link.partition("\t")[2] for link in links.split("\0") if link)
        named |= {(place, Path(os.path.normpath(place / path))) for path in paths}
    seen.starts = {
        Start(at, str(to), "named")
        for at, to in named
        if at in seen.places and not to.is_relative_to(project)
    }
    trees = {Path(tree) for tree in re.findall(r"(?:^|\0)worktree (/[^\0]*)", answers[-1])}
    trees |= {to for _, to in named} | _follow(project, tops, traced, seen)
    seen.trees = {tree for tree in trees if tree.is_relative_to(project) and tree != project}
    return seen


def _follow(project: Path, tops: list[Path], traced: str, seen: Seen) -> set[Path]:
    """Add to `seen` what git would start by its trace; return the folders it looked in."""
    trace = _Trace(project, tops)
    for line in traced.splitlines():
        word, _, number = line.partition(" ")
        if word == "broken" and number.isdecimal() and int(number) < len(tops):
            seen.broken.add(tops[int(number)])
        else:
            trace.read(_event(line))
    seen.starts |= trace.starts
    return trace.trees


class _Trace:
    """Follows git's trace, from one git to the next that it starts for a folder in its files."""

    def __init__(self, project: Path, tops: list[Path]) -> None:
        super().__init__()
        self.starts: set[Start] = set()
        self.trees: set[Path] = set()
        self._project = project
        self._above = frozenset(project.parents)
        self._tops = tops
        self._files: dict[str, Path] = {}  # where each git has its files
        # For which folder in the project it runs, the last one on the way there, and whether it
        # left the project after that. None for a repository above the project: the owner's.
        self._at: dict[str, tuple[Path, bool] | None] = {}
        self._next: dict[str, tuple[Path, tuple[Path, bool] | None]] = {}

    def read(self, event: dict[str, Any]) -> None:
        """Take in one line."""
        sid = str(event.get("sid"))
        if sid not in self._at:
            self._begin(sid)
        if event.get("event") == "def_repo":
            tree = Path(str(event.get("worktree")))
            self.trees.add(tree)
            if event.get("repo") == 1:
                self._files[sid] = tree
                if "/" not in sid.partition("/")[2] and tree in self._above:
                    self._at[sid] = None
        elif event.get("event") == "child_start":
            self._child(sid, event)

    def _begin(self, sid: str) -> None:
        above, _, _ = sid.rpartition("/")
        if above in self._next:
            self._files[sid], self._at[sid] = self._next[above]
            return
        top = above.partition("/")[0]
        known = top.isdecimal() and int(top) < len(self._tops)
        self._files[sid] = place = self._tops[int(top)] if known else self._project
        self._at[sid] = (place, False) if place.is_relative_to(self._project) else None

    def _child(self, sid: str, event: dict[str, Any]) -> None:
        argv = event.get("argv")
        program = str(cast("list[object]", argv)[0]) if isinstance(argv, list) and argv else ""
        kind, direct = event.get("child_class"), not event.get("use_shell")
        hook = kind == "hook" and direct
        at, files = self._at[sid], self._files[sid]
        # A "dashed" one is a command of git's in a file of its own, such as `git-submodule`.
        if (program == "git" or kind == "dashed") and direct and not hook:
            there = Path(os.path.normpath(files / str(event.get("cd") or "")))
            if there.is_relative_to(self._project):
                at = there, False
            elif at is not None:
                at = at[0], True
            self._next[sid] = there, at
        elif at is not None and hook:
            self.starts.add(Start(at[0], os.path.normpath(files / program), "hook"))
        elif at is not None:
            self.starts.add(Start(at[0], program, "named" if at[1] else ""))


def _event(line: str) -> dict[str, Any]:
    try:
        found: object = json.loads(line)
    except ValueError, RecursionError:
        return {}
    return cast("dict[str, Any]", found) if isinstance(found, dict) else {}


def _place(place: Path, folders: str, settings: frozenset[Setting]) -> Place | None:
    if not folders:
        return None  # no repository
    paths = [
        Path(os.path.normpath(place / path)) for path in folders.removesuffix("\n").split("\n")
    ]
    try:
        git, _common, hooks = paths
        folder, common = [(found.st_dev, found.st_ino) for found in map(os.stat, paths[:2])]
    except OSError, ValueError:  # with a name that no git of the owner's has: like no other
        git, hooks, folder, common = place / ".git", place / ".git/hooks", NO_MARK, NO_MARK
    return Place(git, (folder, common), hooks, settings)


def _settings(project: Path, place: Path, said: str) -> Iterable[Setting]:
    """Read `git config --list --show-scope --show-origin -z`: scope, file, then key and value."""
    parts = said.split("\0")
    held: dict[str, tuple[Path, bool]] = {}
    for scope, file, setting in zip(parts[::3], parts[1::3], parts[2::3], strict=False):
        if file not in held:
            path = Path(os.path.normpath(place / file.removeprefix("file:")))
            real = resolved(path)
            inside = real.is_relative_to(project) or path.is_relative_to(project)
            # By its own name there, as a link leads elsewhere for another process.
            held[file] = (path if path.is_relative_to(project) or not inside else real), inside
        path, inside = held[file]
        key, _, value = setting.partition("\n")
        shared = scope in {"system", "global"}
        yield Setting(path, key, value, shared, shared and not inside)
