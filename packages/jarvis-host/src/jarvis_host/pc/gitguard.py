"""Keeps git, started by the owner, from running a program that a sandboxed command chose.

`run_command`'s sandbox can write the project folder, and git reads settings there that can name a
program: one to ask what changed (`core.fsmonitor`), hooks, or another place to look. So a plain
`git status` in the project, outside the sandbox, could run what a command left there.

- **While a command runs**, the settings and hooks of the project's git folders are mounted
  read-only (`GitGuard.begin`).
- **Before and after it**, git itself says what it would start: `git status` and `git diff` run in a
  sandbox of their own (`pc/gitlook.py`), without a network and with every write thrown away. What
  was not there before the command, and is not in the owner's own settings, is planted:
  `GitGuard.end` puts back or renames what led to it, and asks git again.

A background command may still run when the next one starts, so it is looked at then too.
Git's other commands may start more than these two do: an editor, a hook of a commit. In the
repositories the project had, those settings are read-only. In a repository that a command made,
they count once git is started in it.
"""

import contextlib
import functools
import logging
import os
import re
import secrets
import stat
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Self

from jarvis_host.pc.files import open_folder
from jarvis_host.pc.gitlook import (
    MOST_TEXT,
    Look,
    Place,
    Seen,
    Setting,
    Start,
    expanded,
    git_folder,
    heard,
    is_repository,
    look_in_sandbox,
    owners_files,
    read,
    repository_folder,
    resolved,
    way,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from jarvis.audit import AuditLog

log = logging.getLogger(__name__)

AUDIT_EVENT = "git_guard"
ROUNDS = 5  # how often what git would start is taken away, and git asked again
ALL_S = 45.0  # for the looks after one command: no other look begins after that
DEEP = 5  # repositories in one another that are asked about
SAID = 3  # changes named in a command's result; the audit log has them all
OWNERS = "If the owner made that change, they can put it back."
MOST_FOLDERS = 10_000  # in `.git/modules`, looked through for git folders
LONGEST_NAME = 120  # of a file, in a command's result
# What in a git folder can make git run a program: read-only inside the sandbox.
FILES = ("config", "config.worktree")
FOLDERS = ("hooks", "info")
COMMON = "commondir"  # names the folder that git takes the settings from instead
WORKTREES = b"../..\n"  # what `git worktree add` writes in a `commondir`
# The settings that name a program for `git status` or `git diff`, though it may take a file that
# changed, an attribute or a terminal before git starts it.
PROGRAMS = re.compile(
    r"core\.(fsmonitor|pager)|pager\.(status|diff)|diff\.external"
    r"|(filter\..*\.(clean|smudge|process)|diff\..*\.(command|textconv)|hook\..*\.command)",
    re.DOTALL,
)
# In a clone without all its files, git also fetches what it lacks to compare them.
FETCHES = re.compile(
    r"core\.(sshcommand|gitproxy|askpass)|credential\.(.*\.)?helper"
    r"|remote\..*\.(uploadpack|vcs)|protocol\.(.*\.)?allow",
    re.DOTALL,
)
FILTER = re.compile(r"filter\.(.*)\.(?:clean|smudge|process)", re.DOTALL)
LAZY = re.compile(r"remote\..*\.promisor|extensions\.partialclone", re.DOTALL)
SWITCHES = frozenset({"", "true", "false", "yes", "no", "on", "off", "1", "0"})  # no program
HOOK = "post-index-change"  # the one they start, once a file has changed
INCLUDES = re.compile(r"include\.path|includeif\..*\.path", re.DOTALL)
# What `git clone` and `git submodule` write: the settings of an ordinary repository.
ORDINARY = re.compile(
    r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|worktree|symlinks|ignorecase)"
    r"|remote\..*\.(url|pushurl|fetch|tagopt|mirror|promisor|partialclonefilter)"
    r"|branch\..*\.(remote|merge|rebase)|submodule\.(active|.*\.(url|active|branch|update))"
    r"|extensions\.(objectformat|refstorage|partialclone)|lfs\.repositoryformatversion",
    re.DOTALL,
)


class Opened:
    """Files and folders opened for bwrap, never through a link, and closed together."""

    def __init__(self) -> None:
        """Start with none."""
        super().__init__()
        self._all: list[int] = []
        # What bwrap mounts, and closes. Any other would stay open in the command, which could
        # reach around the read-only parts through it.
        self.given: list[int] = []

    def __enter__(self) -> Self:
        """Give itself."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close all: bwrap has its own by now."""
        for fd in self._all:
            os.close(fd)

    def keep(self, fd: int) -> int:
        """Close `fd` with the others."""
        self._all.append(fd)
        return fd

    def mount(self, how: str, fd: int, path: Path) -> list[str]:
        """Give `fd` to bwrap, to be mounted at `path`."""
        self.given.append(fd)
        return [how, str(fd), str(path)]

    def inner(self, name: str, at: int, *, kind: Callable[[int], bool]) -> int | None:
        """Open `name` in the open folder `at`; None when it is missing or not of this `kind`."""
        try:
            # It is only named to bwrap: a pipe is not waited for, and a link is itself.
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=at)
        except FileNotFoundError:
            return None
        if not kind(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return self.keep(fd)


@dataclass(frozen=True, slots=True)
class _File:
    """What a file in the project was: a link has a target, and only a regular file a text."""

    regular: bool
    text: bytes = b""
    target: str = ""
    mode: int = field(default=0o644, compare=False)

    def is_like(self, other: _File) -> bool:
        """Return whether both are files, folders, or links to the same place."""
        return (self.regular, self.target) == (other.regular, other.target)

    def can_be_put_back(self) -> bool:
        """Return whether all of it is known."""
        return bool(self.target) or (self.regular and len(self.text) < MOST_TEXT)


@dataclass(slots=True)
class _Before:
    """What was there as a command started."""

    git: Path | None = None  # the project's own git folder
    seen: Seen | None = None  # none when git could not be asked
    led: dict[Path, _File | None] = field(default_factory=dict[Path, "_File | None"])
    """What in the project leads to the owner's settings for every repository, or holds them."""
    files: dict[Path, _File] = field(default_factory=dict[Path, _File])
    """Each file in the project that git takes settings from, or that leads it to them."""
    hooks: set[Path] = field(default_factory=set[Path])
    ways: dict[Path, set[Path]] = field(default_factory=dict[Path, set[Path]])  # out of the project
    late: bool = False  # the command was not seen to end


class GitGuard:
    """The two halves of the guard, and what it had to change."""

    def __init__(self, audit: AuditLog | None = None, look: Look = look_in_sandbox) -> None:
        """Record every change in `audit`; `look` asks git."""
        super().__init__()
        self._audit = audit
        self._look = look
        self._lock = threading.RLock()
        self._running: dict[str, tuple[Path, _Before]] = {}
        self._changed: list[str] = []
        self._warned: list[str] = []
        self._places: dict[Path, set[Path]] = {}  # where git looked last, to ask in one go

    def begin(self, unit: str, project: Path, fd: int, opened: Opened) -> list[str]:
        """Return bwrap's mounts for the command `unit` in the folder `project`, open as `fd`.

        The project's `.git` is bound onto itself, so it cannot be renamed or replaced, and its
        settings and hooks are bound read-only over it; the same in the folders of its submodules
        and worktrees. A `hooks` or `info` folder that is missing gets an empty read-only one, so
        a command cannot make it. Objects, refs and the index stay writable: commits and fetches
        work. `OSError` passes through when no more files can be opened.
        """
        with self._lock:
            for name, (folder, before) in list(self._running.items()):  # one may still be at work
                if folder.is_relative_to(project) or project.is_relative_to(folder):
                    if before.late:  # no later than now: what comes after is not its doing
                        del self._running[name]
                    self._look_again(folder, before)
            mounts = _mounts(project, fd, opened)
            self._running[unit] = project, self._before(project)
            return mounts

    def end(self, unit: str, *, gone: bool) -> None:
        """Look at what the command `unit` left; once more later when it may not be `gone`."""
        with self._lock:
            if (running := self._running.get(unit)) is None:
                return  # it was not started, or this was called before
            project, before = running
            before.late = not gone
            if gone:
                del self._running[unit]
            self._look_again(project, before)

    def said(self) -> str:
        """Return what was changed since the last call, for the one who runs commands."""
        with self._lock:
            changed, warned = self._changed, self._warned
            self._changed, self._warned = [], []
        more = len(changed) - SAID
        rest = [f"Jarvis changed the names of {more} more files."] if more > 0 else []
        owners = [OWNERS] if changed else []
        return "\n".join([*changed[:SAID], *rest, *owners, *warned[:SAID], *warned[SAID:][-1:]])

    def _ask(self, project: Path, places: Iterable[Path]) -> Seen:
        """Ask git about the project and `places` in it, and about every repository above it."""
        above = [path for path in project.parents if os.path.lexists(path / ".git")]
        asked = [project, *sorted(set(places) - {project})]
        said = self._look(project, [*map(str, asked), "--", *map(str, above)])
        return heard(project, asked, above, said)

    def _ask_all(self, project: Path, places: Iterable[Path], until: float) -> Seen:
        """Ask as `_ask` does, and again as long as git looked in other folders too."""
        seen = self._ask(project, {*places, *self._places.get(project, ())})
        for _ in range(DEEP):
            more = seen.trees - seen.places.keys()
            if not more or time.monotonic() > until:
                break
            try:
                again = self._ask(project, {*seen.places, *more})
            except OSError as exc:  # what the first one said still holds
                log.warning("git could not be asked about every repository: %s", exc)
                break
            again.starts |= seen.starts
            again.whole &= seen.whole
            seen = again
        seen.whole &= seen.trees <= seen.places.keys()
        self._places[project] = seen.trees
        return seen

    def _before(self, project: Path) -> _Before:
        before = _Before(git=git_folder(project))
        before.led = _steps(project, owners_files(project))
        if not _has_git(project) and not before.led:
            before.seen = Seen()
            return before
        try:
            seen = self._ask_all(project, [], time.monotonic() + ALL_S)
            files = _leading(project, seen)
        except (OSError, ValueError) as exc:
            log.warning("git could not be asked before a command: %s", exc)
            return before
        if not seen.whole or _is_hidden(project, seen):
            log.warning("git did not come to its end before a command, or found no repository")
            return before
        before.seen = seen
        before.led |= _steps(project, (one.file for one in seen.shared))
        before.files = {file: was for file in files if (was := _found(project, file)) is not None}
        for at, place in seen.places.items():
            before.ways[at] = _ways_out(project, at, place, before.git)
            before.hooks |= set() if place is None else _hooks(place.hooks)
        return before

    def _look_again(self, project: Path, before: _Before) -> None:
        """Take away what would have git start a program of a command's choice."""
        if not _has_git(project) and not before.led:
            return
        left: list[Start] = []
        try:
            self._lead_back(project, before)
            *_, left = self._rounds(project, before)
            if not left:
                return
        except (OSError, ValueError) as exc:
            log.warning("git could not be asked after a command: %s", exc)
            self._warn(
                project,
                "unchecked",
                f"In {_plain(project.name)}, Jarvis could not check whether git would now start a "
                "program that a command left.",
            )
        for start in left:
            where = _plain(str(start.place))
            self._warn(
                project, "left", f"Git would still start {_plain(start.program)} in {where}."
            )
        if left:
            log.warning("git would still start a program that a command left")
        self._say(self._warned, "Tell the owner to look at the project before they use git there.")

    def _lead_back(self, project: Path, before: _Before) -> None:
        """Take away what newly leads outside the project, before git is asked in the sandbox.

        That shows git the folder `.git` leads to, and the owner's settings for every repository.

        Raises:
            OSError: it still leads there.
        """
        if before.seen is None:
            return
        for step, was in before.led.items():
            if _is_swapped(project, step, was):
                self._change(project, step, was)
            if _is_swapped(project, step, was):
                msg = "the owner's settings are led elsewhere"
                raise OSError(msg)
        file = project / ".git"
        for change in (True, False):
            git = git_folder(project)
            inside = _inside(project, before.git)
            if git is None or git == before.git or any(git.is_relative_to(one) for one in inside):
                return
            if change:
                self._change(project, file, before.files.get(file))
        msg = "the project's git folder is outside it"
        raise OSError(msg)

    def _rounds(self, project: Path, before: _Before) -> Iterator[list[Start]]:
        """Ask git and take away what it names, again and again; yield what is left each time."""
        until = time.monotonic() + ALL_S
        ask = functools.partial(self._ask_all, until=until)
        for _ in range(ROUNDS):
            now, left = _planted(project, before, ask)
            changed = self._put_back_shared(project, before)
            for start in left:
                self._take_away(project, before, now, start)
            yield left
            if (not left and not changed) or time.monotonic() > until:
                return

    def _put_back_shared(self, project: Path, before: _Before) -> bool:
        """Have each git folder take its settings from where it did; return whether one changed.

        `commondir` names that place. A repository's own folder has none, and a worktree's never
        changes; the worktree itself may well be outside the project.
        """
        changed = False
        for file in _shared_files(project, before.seen):
            old = before.files.get(file)
            if old is None and _is_of_a_worktree(file.parent):
                old = _File(regular=True, text=WORKTREES)
            if os.path.lexists(file) and _found(project, file) != old:
                changed |= self._change(project, file, old)
        return changed

    def _take_away(self, project: Path, before: _Before, now: Seen, start: Start) -> None:
        """Put back, or give another name, what leads git to a program of a command's."""
        if start.how == "shared":
            self._take_files(project, before, {one.file for one in now.shared}, now.shared)
            return
        if start.how == "named" and start.place == project:
            self._change(project, project / ".git" / "index", None)
            return
        link = start.place / ".git"
        was, found = before.files.get(link), _found(project, link)
        if start.place == project and was is not None and found is not None and was != found:
            self._change(project, link, was)  # it is not the owner's any more
        elif (place := now.places.get(start.place)) is None or not self._take_from(
            project, before, place, start
        ):
            if was is None or was != found:
                self._change(project, link, was)
            elif start.place != project:  # else it is the owner's own, and none of its files
                self._change(project, link, None)

    def _take_from(self, project: Path, before: _Before, place: Place, start: Start) -> bool:
        """Do it in the git folder of a repository, unless a command put that whole one there."""
        old = None if before.seen is None else before.seen.places.get(start.place)
        if start.place != project and (old is None or place.marks != old.marks):
            return False
        if place.git == project:  # with a `HEAD` in it, git may take it for a git folder
            self._change(project, project / "HEAD", None)
            return True
        if start.how == "hook":  # the hook itself: what it links to may be the owner's
            file = place.hooks / HOOK
            if _in_project(project, file) == _in_project(project, Path(start.program)):
                self._change(project, file, None)
            return True
        links = {place.git / name for name in (*FILES, "hooks")} | {place.hooks / HOOK}
        settings = place.settings | (frozenset() if old is None else old.settings)
        files = {one.file for one in settings} | set(filter(Path.is_symlink, links))
        return self._take_files(project, before, files, place.settings)

    def _take_files(
        self, project: Path, before: _Before, files: set[Path], told: Iterable[Setting]
    ) -> bool:
        """Put back those of the files that changed, or else take away the new ones.

        What `told` says of a filter goes with that. Git stops from then on at files under it, as it
        would otherwise store those as they are that it was to encrypt.
        """
        known = files & before.files.keys()
        changed = {file for file in known if _found(project, file) != before.files[file]}
        done = False
        for file in sorted(changed or files - known):
            was = before.files.get(file)
            if lost := _lost_filters(before, file, told):
                text = b"" if was is None else was.text
                shut = _File(regular=True, text=text + b"".join(map(_required, sorted(lost))))
                shut = shut if was is None else replace(shut, mode=was.mode)
                if self._change(project, file, shut, lost):
                    before.files[file] = shut  # what it is now
                    done = True
            else:
                done |= self._change(project, file, was)
        return done

    def _change(
        self, project: Path, file: Path, old: _File | None, lost: Iterable[str] = ()
    ) -> bool:
        """Put back what `file` was, or give what is there a name git does not read.

        `lost` are the filters without a program after that.
        """
        held = _in_project(project, file)
        if held is None:
            return False  # no command can write there
        if old is not None and not old.can_be_put_back():
            old = None
        aside = f"{file.name}.set-aside-{secrets.token_hex(4)}"
        try:
            back = _replace(held, aside, old)
        except FileNotFoundError:
            return False  # an earlier change took it along
        except OSError as exc:  # git is asked again, and the owner told
            log.warning("something that git would read could not be set aside: %s", exc)
            return False
        shown = str(held.relative_to(project))
        done = "put back what was there" if back else "gave it a name that git does not read"
        self._say(
            self._changed,
            f"In {_plain(project.name)}, with what a command left at {_plain(shown)}, git would "
            "have started a program of the command's, or been led to one, outside the sandbox. "
            f"Jarvis {done}; the new one is now {_plain(aside)}."
            + "".join(f" Git now stops at files under the filter {_plain(one)}." for one in lost),
        )
        log.warning("something that git would have read in a project was set aside")
        if self._audit is not None:
            how = "put_back" if back else "set_aside"
            self._audit.record(AUDIT_EVENT, folder=str(project), path=shown, how=how, aside=aside)
        return True

    def _warn(self, project: Path, how: str, note: str) -> None:
        self._say(self._warned, note)
        if self._audit is not None:
            self._audit.record(AUDIT_EVENT, folder=str(project), how=how)

    @staticmethod
    def _say(notes: list[str], note: str) -> None:
        if note not in notes:
            notes.append(note)


def _has_git(project: Path) -> bool:
    if os.path.lexists(project / "HEAD"):
        return True
    return any(os.path.lexists(path / ".git") for path in (project, *project.parents))


def _shared_files(project: Path, seen: Seen | None) -> set[Path]:
    """Return where a `commondir` is, or would count, also for a submodule that is not there now.

    Raises:
        OSError: there are too many folders to look through.
    """
    places = [] if seen is None else [place for place in seen.places.values() if place is not None]
    top = project / ".git"
    folders = {top, *(place.git for place in places)}
    waiting, left = [top / "worktrees", top / "modules"], MOST_FOLDERS
    while waiting:
        for inner in _inner(waiting.pop()):
            if (left := left - 1) < 0:
                msg = "too many folders in .git/modules"
                raise OSError(msg)
            if os.path.lexists(inner / "HEAD"):  # git takes a link too, wherever it leads
                folders.add(inner)
                waiting += [inner / "worktrees", inner / "modules"]
            elif not _is_of_a_worktree(inner):
                waiting.append(inner)  # a submodule's name may hold slashes
    return {folder / COMMON for folder in folders if folder.is_relative_to(project)}


def _inner(folder: Path) -> list[Path]:
    """Return the folders in a folder, but no links."""
    try:
        return [path for path in folder.iterdir() if path.is_dir() and not path.is_symlink()]
    except OSError:
        return []


def _is_of_a_worktree(git: Path) -> bool:
    return git.parent.name == "worktrees" and os.path.lexists(git.parent.parent / "HEAD")


def _steps(project: Path, files: Iterable[Path]) -> dict[Path, _File | None]:
    """Return what in the project leads to these files, with the files that lie there."""
    steps = {step for file in files for step in way(file)}
    inside = (step for step in steps if step != project and step.is_relative_to(project))
    return {step: _found(project, step) for step in sorted(inside)}


def _is_swapped(project: Path, step: Path, was: _File | None) -> bool:
    """Return whether another kind of file, or another link, now stands on the way to settings."""
    now = _found(project, step)
    if now is None:
        return False
    return bool(now.target) if was is None else not now.is_like(was)


def _lost_filters(before: _Before, file: Path, told: Iterable[Setting]) -> set[str]:
    """Return the filters whose programs only `file` names, and did not name before."""
    seen = before.seen or Seen()
    old = {one for place in seen.places.values() if place is not None for one in place.settings}
    named = {(one.file, found[1]) for one in {*told, *old} if (found := FILTER.fullmatch(one.key))}
    left = {name for at, name in named if at != file}
    left |= {found[1] for one in old if (found := FILTER.fullmatch(one.key))}
    return {name for at, name in named if at == file} - left


def _required(name: str) -> bytes:
    """Return the setting that has git stop where a filter has no program."""
    quoted = name.replace("\\", "\\\\").replace('"', '\\"')
    return os.fsencode(f'\n[filter "{quoted}"]\n\trequired = true\n')


def _stops_itself(place: Place | None) -> bool:
    """Return whether git stops in a repository, started by the owner too, at a file it filters."""
    if place is None:
        return False
    with_program = {
        found[1] for one in place.settings if one.value and (found := FILTER.fullmatch(one.key))
    }
    return any(
        one.key.startswith("filter.")
        and one.key.endswith(".required")
        and one.value.lower() in {"", "true", "yes", "on", "1"}
        and one.key.removeprefix("filter.").removesuffix(".required") not in with_program
        for one in place.settings
    )


def _is_hidden(project: Path, seen: Seen) -> bool:
    """Return whether git in its sandbox does not see the repository that the project is in."""
    around = (git for one in (project, *project.parents) if (git := git_folder(one)) is not None)
    return seen.places.get(project) is None and is_repository(next(around, None))


def _leading(project: Path, seen: Seen) -> set[Path]:
    """Return the files that git takes settings from, or that lead it to them."""
    places = [place for place in seen.places.values() if place is not None]
    settings = {one.file for place in places for one in place.settings}
    settings |= {one.file for one in seen.shared}
    links = {place.git / name for place in places for name in (*FILES, "hooks")}
    return {
        *settings,
        *_shared_files(project, seen),
        *(at / ".git" for at in seen.places),
        *(link for link in links if link.is_symlink()),
    }


def _in_project(project: Path, file: Path) -> Path | None:
    """Return where `file` itself really is, a link not followed; None when that is outside."""
    held = resolved(file.parent) / file.name
    return held if held != project and held.is_relative_to(project) else None


def _found(project: Path, file: Path) -> _File | None:
    """Return what `file` is now; None without one in the project. It follows no link."""
    held = _in_project(project, file)
    if held is None:
        return None
    try:
        at = open_folder(held.parent)
    except OSError:
        return None
    try:
        info = os.stat(held.name, dir_fd=at, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            return _File(regular=False, target=os.readlink(held.name, dir_fd=at))
        regular = stat.S_ISREG(info.st_mode)
        text = read(held.name, at) if regular else b""
        return _File(regular=regular, text=text, mode=stat.S_IMODE(info.st_mode))
    except OSError:
        return None
    finally:
        os.close(at)


def _hooks(folder: Path) -> set[Path]:
    """Return the hooks in a folder that git would start."""
    try:
        return {file for file in folder.iterdir() if file.suffix != ".sample" and _runs(file)}
    except OSError:
        return set()


def _runs(file: Path) -> bool:
    return file.is_file() and os.access(file, os.X_OK)


def _planted(
    project: Path, before: _Before, ask: Callable[[Path, Iterable[Path]], Seen]
) -> tuple[Seen, list[Start]]:
    """Return what git says now, and what of it is only so since the command.

    Raises:
        OSError: git could not say it all, and nothing was found.
    """
    if (was := before.seen) is None:
        msg = "it could not be asked before the command"
        raise OSError(msg)
    now = ask(project, was.places)
    if shared := _new_for_all(project, was, now):  # what each repository has of it goes with it
        return now, sorted(shared)
    found = {
        start for start in now.starts - was.starts if not _is_known(project, before, now, start)
    }
    for at in now.places.keys() | now.trees:
        place = now.places.get(at)
        ways = _ways_out(project, at, place, before.git) - _of_the_same(was, before.ways, at, place)
        found |= {Start(at, str(way)) for way in ways}
        if place is not None:
            found |= _dormant(project, before, now, at)
    # Git also fails where a program of the owner's does, as each does in the sandbox.
    # That also ends the git of each repository above, which asks for what changed in there.
    ended = {start.place for start in now.starts}
    ended |= {at for at, place in now.places.items() if _stops_itself(place)}
    excused = {above for at in ended for above in (at, *at.parents)}
    failed = now.broken - was.broken - excused
    unseen = _is_hidden(project, now) or any(now.places.get(at) for at in failed)
    if not found and (unseen or not now.whole):
        msg = "it did not come to its end"
        raise OSError(msg)
    return now, sorted(found)


def _new_for_all(project: Path, was: Seen, now: Seen) -> set[Start]:
    """Return what the owner's settings for every repository name anew, of those in the project."""
    old = {one.pair for one in was.shared}
    new = {one for one in now.shared if not one.everywhere and one.pair not in old}
    found = {one.value for one in new if _names_program(*one.pair, lazy=False)}
    for one in new:
        if INCLUDES.fullmatch(one.key):
            to = resolved(expanded(one.value, one.file.parent))
            found |= set() if to.is_relative_to(project) else {str(to)}
    return {Start(project, value, "shared") for value in found}


def _dormant(project: Path, before: _Before, now: Seen, at: Path) -> set[Start]:
    """Return what git would start in one repository once a file or a setting there changes."""
    was, place = before.seen or Seen(), now.places[at]
    if place is None:
        return set()
    own, owners = place.pairs(everywhere=True), _owners(was, at, place)
    lazy = any(LAZY.fullmatch(one.key) for one in place.settings)
    if lazy and not any(LAZY.fullmatch(key) for key, _ in owners):
        # Only now does git start these, so they may be from a command before.
        owners = {(key, value) for key, value in owners if not FETCHES.fullmatch(key)}
    named = place.pairs(everywhere=False) - own - owners
    found = {Start(at, value) for key, value in named if _names_program(key, value, lazy=lazy)}
    hooks = _hooks(place.hooks) - before.hooks
    found |= {
        start
        for start in (Start(at, str(hook), "hook") for hook in hooks if hook.name == HOOK)
        if not _is_known(project, before, now, start)
    }
    old = was.places.get(at)
    # A submodule may be cloned or added anew. Behind the same `.git` as before, another git folder
    # may only be what a clone is, as its hooks and settings were read-only.
    link = before.files.get(at / ".git")
    another = old is not None and old.marks != place.marks
    if another and link is not None and link.regular and link == _found(project, at / ".git"):
        more = hooks or not all(ORDINARY.fullmatch(key) for key, _ in named)
        found |= {Start(at, "what its settings and hooks name")} if more else set()
    return found


def _inside(project: Path, git: Path | None) -> list[Path]:
    """Return where git may be led: the project, and the whole repository it is a part of.

    `git` is the project's own git folder as it was before a command.
    """
    above = (folder for one in project.parents if (folder := git_folder(one)) is not None)
    return [project, *(repository_folder(one) for one in (git, next(above, None)) if one)]


def _ways_out(project: Path, at: Path, place: Place | None, own: Path | None) -> set[Path]:
    """Return where git is led outside the project for the settings or files of a repository.

    Git makes no such way, but from a project that is itself a part of a repository. What is there
    is no matter: a command in another project can change it later. `own` is as in `_inside`.
    """
    git = git_folder(at)
    if git is None:
        return set()
    inside = _inside(project, own)
    named = [git, *(git / name for name in (*FILES, COMMON, "hooks"))]
    if place is not None:
        named += _named_paths(at, git, place)
        if _in_project(project, place.hooks / HOOK) is not None:
            named.append(place.hooks / HOOK)
    real = {path: resolved(path) for path in named}
    out = {to for to in real.values() if not any(to.is_relative_to(one) for one in inside)}
    # Git would wait for a pipe.
    return out | {
        to for path, to in real.items() if path.name in FILES and to.exists() and not to.is_file()
    }


def _named_paths(at: Path, git: Path, place: Place) -> Iterator[Path]:
    """Yield the folders and files that a repository's own settings name for git to use."""
    for one in place.settings:
        if one.everywhere:
            continue
        if one.key == "core.worktree":
            yield expanded(one.value, git)
        elif one.key == "core.hookspath":
            yield expanded(one.value, at)
        elif INCLUDES.fullmatch(one.key):
            yield expanded(one.value, one.file.parent)


def _of_the_same(
    was: Seen, ways: dict[Path, set[Path]], at: Path, place: Place | None
) -> set[Path]:
    """Return the ways out a repository had before, also when its files were elsewhere then."""
    found = set(ways.get(at, ()))
    for path, old in was.places.items():
        if old is not None and place is not None and old.marks[1] == place.marks[1]:
            found |= ways.get(path, set())
    return found


def _owners(was: Seen, at: Path, place: Place | None) -> set[tuple[str, str]]:
    """Return the settings a repository had before, also when its files were elsewhere then.

    With them go those the owner had for every repository, wherever they are.
    """
    pairs = {one.pair for one in was.shared}
    for path, old in was.places.items():
        if old is not None and (path == at or (place and old.marks[1] == place.marks[1])):
            pairs |= old.pairs(everywhere=False)
    return pairs


def _is_known(project: Path, before: _Before, now: Seen, start: Start) -> bool:
    """Return whether a program is the owner's: from their settings, or a hook that was there."""
    place = now.places.get(start.place) or now.places.get(project)
    own = place.pairs(everywhere=True) if place is not None else set()
    if start.how == "hook":
        file = Path(start.program)
        mine = {expanded(value, start.place) for key, value in own if key == "core.hookspath"}
        return file in before.hooks or (file.parent in mine and not file.is_relative_to(project))
    pairs = own | _owners(before.seen or Seen(), start.place, now.places.get(start.place))
    return any(
        _names_program(key, value, lazy=True) and _is_of(value, start.program)
        for key, value in pairs
    )


def _names_program(key: str, value: str, *, lazy: bool) -> bool:
    names = PROGRAMS.fullmatch(key) or (lazy and FETCHES.fullmatch(key))
    return bool(names) and value.lower() not in SWITCHES


def _is_of(setting: str, program: str) -> bool:
    """Return whether git started `program` for this setting: `%f` in it is the file's name."""
    head, name, tail = setting.partition("%f")
    if not name:
        return program in {setting, str(expanded(setting, Path("/")))}
    return program.startswith(head) and program.endswith(tail.rpartition("%f")[2])


def _mounts(project: Path, fd: int, opened: Opened) -> list[str]:
    """Return bwrap's mounts that keep git's settings and hooks in the project read-only."""
    top = project / ".git"
    git = opened.inner(".git", fd, kind=stat.S_ISDIR)
    if git is None:  # none, or the project is a worktree or a submodule
        file = opened.inner(".git", fd, kind=stat.S_ISREG)
        return [] if file is None else opened.mount("--ro-bind-fd", file, top)
    mounts = opened.mount("--bind-fd", git, top)
    for path, folder in [(top, git), *_inner_git_dirs(top, git, opened)]:
        for name in (*FILES, *FOLDERS):
            kind = stat.S_ISREG if name in FILES else stat.S_ISDIR
            part = opened.inner(name, folder, kind=kind)
            if part is not None:
                mounts += opened.mount("--ro-bind-fd", part, path / name)
            elif name in FOLDERS and folder == git and not _is_there(name, git):
                mounts += ["--tmpfs", str(path / name), "--remount-ro", str(path / name)]
    return mounts


def _is_there(name: str, at: int) -> bool:
    try:
        os.stat(name, dir_fd=at, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _inner_git_dirs(path: Path, gitdir: int, opened: Opened) -> list[tuple[Path, int]]:
    """Return the git folders inside `gitdir`: its worktrees' and its submodules' at any depth."""
    found: list[tuple[Path, int]] = []
    worktrees = opened.inner("worktrees", gitdir, kind=stat.S_ISDIR)
    if worktrees is not None:
        found += [
            (path / "worktrees" / name, inner)
            for name, inner in _folders(worktrees, opened)
            if _is_git_dir(inner)
        ]
    modules = opened.inner("modules", gitdir, kind=stat.S_ISDIR)
    # A submodule's name may hold slashes: modules/a/b.
    waiting = [] if modules is None else [(path / "modules", modules)]
    while waiting:
        above, holder = waiting.pop()
        for name, inner in _folders(holder, opened):
            if _is_git_dir(inner):
                found += [(above / name, inner), *_inner_git_dirs(above / name, inner, opened)]
            else:
                waiting.append((above / name, inner))
    return found


def _folders(at: int, opened: Opened) -> list[tuple[str, int]]:
    """Open every folder in the open folder `at`."""
    names = sorted(entry.name for entry in Path(f"/proc/self/fd/{at}").iterdir())
    inner = ((name, opened.inner(name, at, kind=stat.S_ISDIR)) for name in names)
    return [(name, fd) for name, fd in inner if fd is not None]


def _is_git_dir(at: int) -> bool:
    """Return whether git takes the open folder `at` for one of its own: `HEAD` may be a link."""
    try:
        head = os.stat("HEAD", dir_fd=at, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return False
    return stat.S_ISREG(head) or stat.S_ISLNK(head)


def _replace(file: Path, aside: str, old: _File | None) -> bool:
    """Rename `file` to `aside`; return whether the `old` one, if any, now stands in its place.

    Raises:
        OSError: nothing was changed.
    """
    at = _open_up(file.parent)
    new = f"{aside}.new"
    try:
        os.stat(file.name, dir_fd=at, follow_symlinks=False)
        if old is not None:  # first, so that nothing is lost when there is no room for it
            _write(new, at, old)
        try:
            os.rename(file.name, aside, src_dir_fd=at, dst_dir_fd=at)
        except OSError:
            _unlink(new, at)
            raise
        if old is None:
            return False
        try:
            os.rename(new, file.name, src_dir_fd=at, dst_dir_fd=at)
        except OSError as exc:  # what is asked of git does no harm without it
            log.warning("what was there before could not be put back: %s", exc)
            _unlink(new, at)
            return False
        return True
    finally:
        os.close(at)


def _write(name: str, at: int, old: _File) -> None:
    if old.target:
        os.symlink(old.target, name, dir_fd=at)
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        with os.fdopen(os.open(name, flags, 0o600, dir_fd=at), "wb") as made:
            made.write(old.text)
            os.fchmod(made.fileno(), old.mode)
    except OSError:
        _unlink(name, at)
        raise


def _unlink(name: str, at: int) -> None:
    with contextlib.suppress(OSError):
        os.unlink(name, dir_fd=at)


def _open_up(folder: Path) -> int:
    """Open a folder of the project, after giving back the rights a command took from it."""
    parent = open_folder(folder.parent)
    try:
        flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        held = os.open(folder.name, flags, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        itself = f"/proc/self/fd/{held}"
        mode = stat.S_IMODE(Path(itself).stat().st_mode)
        if mode & stat.S_IRWXU != stat.S_IRWXU:
            Path(itself).chmod(mode | stat.S_IRWXU)
        return os.open(itself, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    finally:
        os.close(held)


def _plain(name: str) -> str:
    return "".join(char if char.isprintable() else "?" for char in name)[:LONGEST_NAME]
