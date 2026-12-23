"""Download and update plugin marketplaces with Git, and `jarvisctl plugins` (docs/adr/0027).

Jarvis follows the latest of each repository, never a pinned version. A marketplace (and a plugin
that lives in a repository of its own) is cloned once, shallow, and later fast-forwarded to the
default branch's newest commit that has waited `plugins.cooldown_days` since Jarvis first saw it
(`pluginheads.py`), or that the owner accepted with `jarvisctl plugins review`. Git never runs
anything from the repository: hooks are off, only https is allowed, links are not written (so
none can point outside the folder), submodules are not fetched, and Git reads none of the owner's
own configuration. Jarvis starts Git only through the launcher the CLI gives it
(`cli.launch_for_plugins`), with a limit of memory.
Each change is audited with the commit before and after and the files that changed.
"""

import contextlib
import fcntl
import os
import re
import shutil
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from jarvis import config, contract, paths
from jarvis.audit import AuditLog, last_event
from jarvis_host import pluginchange, pluginheads, plugins
from jarvis_host.pluginchange import Change, _when
from jarvis_host.update import EndlessError, UpdateError

if TYPE_CHECKING:
    from argparse import Namespace
    from collections.abc import Callable, Generator, Iterable

    from jarvis_host.update import Launch

_SAID: Final[dict[str, str]] = contract.PLUGINS["said"]
_LIMITS: Final[dict[str, int]] = contract.PLUGINS["limits"]
_GIT: Final[dict[str, Any]] = contract.PLUGINS["git"]
CLONE_S: Final = _LIMITS["clone_s"]
GIT_S: Final = _LIMITS["git_s"]
# Enough history to see that a new commit builds on the one held.
FETCH_DEPTH: Final = _LIMITS["first_history"]
# A repository bigger than this (`.git` included) is not used.
MAX_CLONE_BYTES: int = _LIMITS["clone_bytes"]
# The most commits of history fetched to show a commit is on the branch.
MAX_DEPTH: Final = _LIMITS["most_history"]
# Commits added to a clone's history at a time, after the first FETCH_DEPTH.
DEEPEN_STEP: Final = _LIMITS["more_history"]
MAX_FOLDERS: Final = _LIMITS["nested_folders"]  # one in another, in a repository
# What starts Git: it ends with Jarvis, and gets so much memory and no more.
MOST_MEMORY: Final = _LIMITS["git_bytes"]
STARTED_BY: Final[tuple[str, ...]] = tuple(
    word.format(bytes=MOST_MEMORY) for word in _GIT["started_by"]
)
# What Git and the system say when there is no more.
_NO_MEMORY: Final = ("out of memory", "cannot allocate memory")
MAX_FILES: Final = _LIMITS["files"]  # with the folders, in one commit
MAX_AUDITED_FILES = pluginchange.MAX_AUDITED_FILES
# Of skill text changes `jarvisctl plugins review` shows for one repository.
MAX_REVIEW_CHARS: Final = _LIMITS["review"]
_REASON: Final = _LIMITS["reason"]
_OTHERS_WRITE = 0o022
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
# Everything Git is told on every call: no hooks, https only, no links written, no submodules.
SAFE: Final[tuple[str, ...]] = tuple(
    word for setting in _GIT["settings"] for word in ("-c", setting)
)
# What Git may inherit: where it is and the network settings. Nothing else of the owner's
# environment: their home, Git configuration, credentials and `GIT_*` settings stay out.
INHERITED: Final[tuple[str, ...]] = tuple(_GIT["inherited"])
# Letters that print as nothing: fillers, a blank braille cell, variation selectors.
_BLANKS: Final = tuple((int(low, 16), int(high, 16)) for low, high in contract.PLUGINS["blank"])
_PREFIX = re.compile(rf"[0-9a-f]{{{_LIMITS['accept']},64}}")
# The tree with no files by the length of its id. A repository with nothing installed is compared
# with it, and a checkout takes its attributes from it.
_EMPTY_TREE: Final = {int(length): tree for length, tree in _GIT["empty_tree"].items()}
_NOT_FOUND: Final = _SAID["no_git"]
_REF = re.compile(rf"{plugins.NAME.pattern}@{plugins.NAME.pattern}")


class PluginError(Exception):
    """A plugin step that could not complete."""


class UsageError(PluginError):
    """A command line that cannot be carried out as given."""


class OffBranchError(PluginError):
    """A commit that is no longer on the repository's branch, or not shown to be."""


class TooMuchSaidError(PluginError):
    """Git said more than is read. `said` has the start of it."""

    def __init__(self, message: str, said: str) -> None:
        """Keep what was said by then."""
        super().__init__(message)
        self.said = said


@dataclass(slots=True)
class Follow:
    """What moving a repository to a newer commit needs: the heads seen, the wait and the clock."""

    heads: pluginheads.Heads
    wait_s: float
    clock: Callable[[], float]
    audit: AuditLog


def _env(cwd: Path, *, local: bool = False, attributes: str = "") -> dict[str, str]:
    env = {name: os.environ[name] for name in INHERITED if name in os.environ}
    # The plugins folder can lie in a repository of the owner's, which has settings, too.
    env[_GIT["not_above"]] = str(cwd.parent)
    if local:
        env.update(_GIT["local"])  # a partial clone must not fetch what it is asked about
    if attributes:
        env[_GIT["attributes_of"]] = attributes
    env.update(_GIT["environment"])
    return env


def _said(name: str, /, **about: object) -> str:
    return _SAID[name].format(**about)


class Git:
    """Runs Git with the safe settings through the launcher the CLI gave."""

    def __init__(self, launch: Launch) -> None:
        """Run every command through `launch`."""
        super().__init__()
        self._launch = launch

    def run(
        self,
        cwd: Path,
        *args: str,
        timeout: float = GIT_S,
        abort_when: Callable[[], bool] | None = None,
        local: bool = False,
        attributes: str = "",
    ) -> tuple[int, str]:
        """Return Git's exit status and its output (errors included).

        With `local` Git answers from what the clone holds and never fetches a missing object.
        With `attributes` it takes those from this tree, and not from the files of the repository.

        Raises:
            PluginError: Git is missing, ran past `timeout` or was stopped by `abort_when`.
            TooMuchSaidError: a watched Git (`abort_when`) said more than is read.
        """
        watch = {} if abort_when is None else {"abort_when": abort_when}
        try:
            done = self._launch(
                ("git", *SAFE, *args),
                cwd=cwd,
                timeout=timeout,
                env=_env(cwd, local=local, attributes=attributes),
                show=False,
                **watch,
            )
        except FileNotFoundError as error:
            raise PluginError(_NOT_FOUND) from error
        except EndlessError as error:
            msg = _said("git_endless", command=args[0])
            raise TooMuchSaidError(msg, error.said.strip()) from error
        except (OSError, UpdateError) as error:
            raise PluginError(plugins.tidy(str(error), _REASON)) from error
        return done.returncode, (done.stdout or "").strip() or (done.stderr or "").strip()

    def read(
        self,
        cwd: Path,
        *args: str,
        timeout: float = GIT_S,
        abort_when: Callable[[], bool] | None = None,
        attributes: str = "",
    ) -> str:
        """Return what Git printed.

        Raises:
            PluginError: Git failed.
        """
        code, out = self.run(
            cwd, *args, timeout=timeout, abort_when=abort_when, attributes=attributes
        )
        if code and any(words in out.lower() for words in _NO_MEMORY):
            raise PluginError(_said("git_memory", command=args[0], limit=MOST_MEMORY // 2**20))
        if code:
            why = plugins.tidy(shown(out), _REASON)
            raise PluginError(_said("git_failed", command=args[0], why=why))
        return out

    def head(self, folder: Path) -> tuple[str, str]:
        """Return the commit a downloaded repository is at, and its date."""
        commit, _, date = self.read(folder, "log", "-1", "--format=%H %cI").partition(" ")
        return commit, date


def _tree_bytes(folder: Path) -> int:
    """Return the bytes of every file under `folder`, `.git` included; no link is followed."""
    total = 0
    for here, _dirs, names in os.walk(folder):
        for name in names:
            with contextlib.suppress(OSError):
                total += (Path(here) / name).lstat().st_size
    return total


def _strip(folder: int, below: int = 0) -> None:
    """Take group and other write permission off the open folder and all that is in it.

    Raises:
        PluginError: the folder lies more than `MAX_FOLDERS` deep.
    """
    if below > MAX_FOLDERS:
        raise PluginError(_said("too_deep", limit=MAX_FOLDERS))
    with os.scandir(folder) as scan:
        entries = list(scan)
    for entry in entries:
        if entry.is_symlink():
            continue  # a link is never followed, so what it points at is never changed
        if entry.is_dir(follow_symlinks=False):
            child = os.open(entry.name, _DIR_FLAGS, dir_fd=folder)
            try:
                _strip(child, below + 1)
            finally:
                os.close(child)
        else:
            file = os.open(entry.name, _FILE_FLAGS, dir_fd=folder)
            try:
                os.fchmod(file, os.fstat(file).st_mode & ~_OTHERS_WRITE)
            finally:
                os.close(file)
    os.fchmod(folder, os.fstat(folder).st_mode & ~_OTHERS_WRITE)


def _only_yours(folder: Path) -> None:
    """Take group and other write permission off `folder` and all that is in it.

    Jarvis reads only what nobody else can write (`plugins.read_file`), whatever the umask was.
    Everything is changed through descriptors opened without following a link.
    """
    fd = os.open(folder, _DIR_FLAGS)
    try:
        _strip(fd)
    finally:
        os.close(fd)


def _prepare(parent: Path) -> None:
    """Make the plugins folder and `parent` (its `marketplaces` or `sources`), yours alone.

    Raises:
        PluginError: one of them is a link, which is never followed, or cannot be opened.
    """
    parent.parent.parent.mkdir(parents=True, exist_ok=True)
    for folder in (parent.parent, parent):
        if folder.is_symlink():
            raise PluginError(_said("link", folder=folder))
        folder.mkdir(mode=0o700, exist_ok=True)
        try:
            fd = os.open(folder, _DIR_FLAGS)
        except OSError as error:
            raise PluginError(_said("no_folder", folder=folder, why=error.strerror)) from error
        try:
            os.fchmod(fd, os.fstat(fd).st_mode & ~_OTHERS_WRITE)
        finally:
            os.close(fd)


def _partial(destination: Path) -> Path:
    return destination.parent / f".{destination.name}.partial"


@dataclass(slots=True)
class _Clone:
    """A shallow clone in `partial` whose newest commit is `tip`, and how much history it holds.

    The history held is counted once for the clone, so however many commits are asked about the
    clone is deepened at most up to `MAX_DEPTH` commits in all.
    """

    git: Git
    partial: Path
    tip: str
    abort_when: Callable[[], bool]
    depth: int = FETCH_DEPTH

    def ensure_on_branch(self, commit: str) -> None:
        """Check that `commit` is the clone's newest commit or one before it.

        The clone holds the newest `FETCH_DEPTH` commits, so a commit further back is not there
        yet: the history is deepened by `DEEPEN_STEP` commits at a time, up to `MAX_DEPTH`, until
        the commit is found or the whole history is. One in the history that is no ancestor of the
        newest commit, or not in the whole history (it was pushed away), is off the branch.

        Raises:
            OffBranchError: `commit` is not on the branch.
            PluginError: Git failed, `merge-base` failed for another reason than saying `commit` is
                no ancestor, or `commit` is further back than `MAX_DEPTH` commits and cannot be
                told.
        """
        git = self.git
        while git.run(self.partial, "cat-file", "-e", commit, local=True)[0]:  # not held yet
            if git.read(self.partial, "rev-parse", "--is-shallow-repository") != "true":
                raise OffBranchError(_said("pushed_away", commit=commit[:12]))
            if self.depth >= MAX_DEPTH:
                raise PluginError(_said("too_far", commit=commit[:12], limit=MAX_DEPTH))
            git.read(
                self.partial,
                *("fetch", "--deepen", str(DEEPEN_STEP), *_GIT["deepen"]),
                timeout=CLONE_S,
                abort_when=self.abort_when,
            )
            self.depth += DEEPEN_STEP
        code = git.run(self.partial, "merge-base", "--is-ancestor", commit, self.tip, local=True)[0]
        if code == 1:
            raise OffBranchError(_said("off_branch", commit=commit[:12]))
        if code:
            raise PluginError(_said("merge_base", commit=commit[:12], code=code))


def ensure_on_branch(
    git: Git, partial: Path, commit: str, tip: str, abort_when: Callable[[], bool]
) -> None:
    """Check that `commit` is the newest commit `tip` of the clone in `partial` or one before it.

    See `_Clone.ensure_on_branch`, which says what it raises; this asks about one commit of a
    clone not asked about before.
    """
    _Clone(git, partial, tip, abort_when).ensure_on_branch(commit)


@dataclass(frozen=True, slots=True)
class Fetched:
    """A clone made for a list of commits: the first of them that is on the branch, and the rest.

    `commit` is empty when none was; `dropped` has each commit found off the branch with why.
    """

    commit: str
    dropped: tuple[tuple[str, str], ...] = ()


def _pick(
    git: Git, partial: Path, commits: tuple[str, ...], tip: str, abort_when: Callable[[], bool]
) -> tuple[str, list[tuple[str, str]]]:
    """Return the first of `commits` that is on the branch (or ""), and each one found off it.

    A commit that cannot be told to be on the branch is passed over without being reported as off
    it, so an older one can still be used; with none used, its failure is raised as a
    `PluginError`.
    """
    dropped: list[tuple[str, str]] = []
    failures: list[PluginError] = []
    clone = _Clone(git, partial, tip, abort_when)  # one count of history for every commit asked
    for commit in commits:
        try:
            if commit != tip:
                clone.ensure_on_branch(commit)
        except OffBranchError as error:
            dropped.append((commit, str(error)))
        except PluginError as error:
            failures.append(error)
        else:
            return commit, dropped
    if failures:
        raise failures[0]
    return "", dropped


def _fill(
    git: Git,
    url: str,
    partial: Path,
    check: Callable[[Path], None] | None,
    commits: tuple[str, ...],
) -> Fetched:
    """Clone `url` into `partial`, judge it and return the commit it is at.

    The newest commit alone is cloned, or with `commits` (the ones ready, newest first) the newest
    `FETCH_DEPTH` ones, and the first of them that is on the branch is checked out whatever the
    newest is, so what is used is a commit that was judged ready and never one that arrived since.
    One found off the branch is passed over and reported. With none chosen the copy is not judged.

    No file is written before the commit is chosen, and then each as it is in the repository: its
    own attributes could have Git write another text than a review shows.

    Raises:
        PluginError: Git failed, a commit could not be told to be on the branch, or the copy is too
            big or did not pass `check`.
    """

    def too_big() -> bool:
        return _tree_bytes(partial) > MAX_CLONE_BYTES

    msg = _said("too_big", limit=MAX_CLONE_BYTES // 2**20)
    try:
        _git_clone(git, url, partial, FETCH_DEPTH if commits else 1, too_big)
        tip = git.head(partial)[0]
        chosen, dropped = _pick(git, partial, commits, tip, too_big) if commits else (tip, [])
        if chosen:
            _check_out(git, partial, chosen, too_big)
    except PluginError:
        if too_big():
            raise PluginError(msg) from None
        raise
    if not chosen:
        return Fetched("", tuple(dropped))
    if too_big():
        raise PluginError(msg)
    _only_yours(partial)
    if check is not None:
        check(partial)
    return Fetched(git.head(partial)[0], tuple(dropped))


def _check_out(git: Git, partial: Path, commit: str, too_big: Callable[[], bool]) -> None:
    """Write the files of `commit`, unless there are too many, each as it is in the repository."""
    _count(git, partial, commit, too_big)
    git.read(
        partial,
        *("checkout", "--quiet", "--detach", commit, "--"),
        timeout=CLONE_S,
        abort_when=too_big,
        attributes=_EMPTY_TREE[len(commit)],
    )


def _count(git: Git, partial: Path, commit: str, too_big: Callable[[], bool]) -> None:
    """Check that `commit` does not hold too many files, before Git lists them all in memory.

    A small repository can name one folder in others again and again.

    Raises:
        PluginError: it holds more than `MAX_FILES`.
    """
    try:
        found = git.read(partial, *_GIT["files"], commit, abort_when=too_big)
    except TooMuchSaidError as error:
        found = error.said
    if found.count(".") > MAX_FILES:
        raise PluginError(_said("too_many", limit=MAX_FILES))


def _git_clone(git: Git, url: str, partial: Path, depth: int, too_big: Callable[[], bool]) -> None:
    """Clone the newest `depth` commits of `url` into `partial`, stopped when it grows too big."""
    git.read(
        partial.parent,
        "clone",
        "--depth",
        str(depth),
        *_GIT["clone"],
        "--",
        url,
        str(partial),
        timeout=CLONE_S,
        abort_when=too_big,  # stopped while it runs, not only judged when it is done
    )


def _download(
    git: Git,
    url: str,
    partial: Path,
    check: Callable[[Path], None] | None,
    commits: tuple[str, ...] = (),
) -> Fetched:
    """Clone `url` into the new folder `partial`, check it and return what it is at.

    With `commits` the copy is at the first of them that is on the branch, or removed when none
    is (see `_fill`); without, it is at the newest. A copy bigger than `MAX_CLONE_BYTES` or
    failing `check` is refused and removed.

    Raises:
        PluginError: Git failed, or the copy was refused.
        OSError: a folder or permission could not be set.
    """
    _prepare(partial.parent)
    shutil.rmtree(partial, ignore_errors=True)
    try:
        fetched = _fill(git, url, partial, check, commits)
    except PluginError, OSError:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    if not fetched.commit:
        shutil.rmtree(partial, ignore_errors=True)
    return fetched


def _clone(
    git: Git, url: str, destination: Path, check: Callable[[Path], None] | None = None
) -> str:
    """Download `url` to `destination` (which must not exist) and return its commit.

    The clone is made beside it and moved into place once it passed `check`, so a failure leaves
    nothing behind and a reader never sees half of it. Git failing, or the copy being refused,
    raises `PluginError`.

    Raises:
        OSError: a folder or permission could not be set, or the move failed.
    """
    partial = _partial(destination)
    commit = _download(git, url, partial, check).commit
    try:
        partial.rename(destination)
    except OSError:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return commit


def _builds_on(git: Git, partial: Path, folder: Path, before: str, after: str) -> None:
    """Check that the commit `after` in `partial` builds on the commit `before` held in `folder`.

    Raises:
        PluginError: it does not, or that cannot be told within `MAX_DEPTH` commits.
    """
    try:
        ensure_on_branch(
            git, partial, before, after, lambda: _tree_bytes(partial) > MAX_CLONE_BYTES
        )
    except OffBranchError:
        msg = _said("rewritten", commit=before[:12], limit=MAX_DEPTH, folder=folder)
        raise PluginError(msg) from None


@dataclass(frozen=True, slots=True)
class Delta:
    """What differs between the installed copy of a repository and a commit of it."""

    files: tuple[str, ...] = ()
    skill_files: tuple[str, ...] = ()
    new_sources: tuple[str, ...] = ()  # repositories its marketplace names that the old one did not


def _sources(folder: Path) -> set[tuple[str, str]]:
    """Return each plugin and the repository the marketplace in `folder` says it lives in."""
    try:
        market = plugins.read_marketplace_at(folder.parent, folder.name)
    except FileNotFoundError, ValueError:
        return set()
    return {(entry.name, entry.source.url) for entry in market.entries if entry.source.url}


def _compared(git: Git, folder: Path, *words: str) -> str:
    """Return what Git says of the difference between two commits in `folder`.

    It fetches what it needs and the clone left out, until that is too big.

    Raises:
        PluginError: Git failed, said too much, or the folder became too big.
    """

    def too_big() -> bool:
        return _tree_bytes(folder) > MAX_CLONE_BYTES

    try:
        return git.read(folder, "diff", *words, abort_when=too_big)
    except PluginError:
        if too_big():
            raise PluginError(_said("too_big", limit=MAX_CLONE_BYTES // 2**20)) from None
        raise


def _changed(git: Git, folder: Path, partial: Path, before: str, after: str) -> Delta:
    """Return what changed from the installed `folder` at `before` (none) to `after` in `partial`.

    A plugin is new when the marketplace names it, or names it in another repository, where the
    installed one did not.
    """
    base = before or _EMPTY_TREE[len(after)]  # nothing installed: everything is new
    out = _compared(git, partial, "--name-only", "-z", "--no-renames", base, after, "--")
    names = tuple(sorted(name for name in out.split("\0") if name))
    return Delta(
        names,
        tuple(name for name in names if plugins.is_skill_file(name)),
        tuple(sorted({url for _, url in _sources(partial) - _sources(folder)})),
    )


def _replace(git: Git, folder: Path, partial: Path, before: str) -> tuple[str, Delta]:
    """Swap the new copy in `partial` for `folder`, if it builds on the commit `before`.

    Returns the new commit and what changed. The new commit is `before` when nothing changed (the
    copy is then dropped). One that does not build on `before` raises `PluginError`.
    """
    after = git.head(partial)[0]
    if after == before:
        shutil.rmtree(partial, ignore_errors=True)
        return after, Delta()
    _builds_on(git, partial, folder, before, after)
    delta = _changed(git, folder, partial, before, after)
    _swap(folder, partial)
    return after, delta


def _remote_head(git: Git, folder: Path, url: str) -> str:
    """Return the commit `url` names as its newest.

    Raises:
        PluginError: the remote could not be asked or did not name a commit.
    """
    if not folder.parent.is_dir():  # nothing of its kind was downloaded yet
        _prepare(folder.parent)
    named = git.read(folder.parent, "ls-remote", "--", url, "HEAD").split()[:1]
    if not named or not pluginheads.is_commit(named[0]):
        raise PluginError(_SAID["no_head"])
    return named[0]


def _await_ready(  # ruff: ignore[too-many-parameters, too-many-positional-parameters] - one repository: what it is called, where, from where
    git: Git,
    name: str,
    url: str,
    partial: Path,
    check: Callable[[Path], None] | None,
    follow: Follow,
    *,
    before: str,
    head: str,
) -> Change | str:
    """Clone `partial` at the newest commit of `url` that may be used, or say it is held.

    `head` is the commit the remote names as newest and `before` the installed one (none for a
    first download). It is noted as seen now (its wait never restarts), and the commit used is the
    newest seen one that has waited `follow.wait_s` or was accepted: that may be an older commit
    than `head`. With none, nothing is downloaded and the held `Change` says when one will be
    allowed. All ready commits are tried against one clone, newest first; one off the branch is
    forgotten and audited as `dropped`. Returns the commit now in `partial`, or the held change.
    Git failing, or a commit that cannot be told to be on the branch, raises `PluginError`.
    """
    now = follow.clock()
    follow.heads.see(url, head, now)
    ready = follow.heads.ready(url, before, now, follow.wait_s)
    if ready:
        fetched = _download(git, url, partial, check, tuple(ready))
        for commit, why in fetched.dropped:
            follow.heads.drop(url, commit)
            follow.audit.record(
                "plugin", name=name, result="dropped", before=before, after=commit, error=why
            )
        if fetched.commit:
            return fetched.commit
    until = follow.heads.next_allowed(url, before, now, follow.wait_s)
    repeat = not follow.heads.announce(url, head, until)
    return Change(name, "held", before, head, until=until, repeat=repeat)


def _refresh(  # ruff: ignore[too-many-parameters, too-many-positional-parameters] - one repository: what it is called, where, from where
    git: Git,
    name: str,
    folder: Path,
    url: str,
    check: Callable[[Path], None] | None,
    follow: Follow,
) -> Change:
    """Move a downloaded repository to the newest commit that has waited long enough.

    See `_await_ready` for which commit that is. The commit is cloned into a new folder beside the
    old one, checked, and only then swapped in, so what is read is always the old copy whole or the
    new one whole.

    Raises:
        PluginError: the remote or the clone failed, or the commit does not build on the old one.
        OSError: a folder or permission could not be set, or the swap failed.
    """
    before = git.head(folder)[0]
    head = _remote_head(git, folder, url)
    if head == before:
        follow.heads.clear(url)  # nothing is waiting
        return Change(name, "current", before, before)
    partial = _partial(folder)
    got = _await_ready(git, name, url, partial, check, follow, before=before, head=head)
    if isinstance(got, Change):
        return got
    try:
        after, delta = _replace(git, folder, partial, before)
    except PluginError, OSError:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    follow.heads.moved(url, got)
    if after == before:
        return Change(name, "current", before, before)
    return Change(
        name,
        "updated",
        before,
        after,
        files=delta.files,
        skill_files=delta.skill_files,
        new_sources=delta.new_sources,
    )


def _first(git: Git, name: str, folder: Path, url: str, follow: Follow) -> Change:
    """Download a plugin repository for the first time, once its wait has passed.

    The remote or the clone failing raises `PluginError`.

    Raises:
        OSError: a folder or permission could not be set, or the move failed.
    """
    _prepare(folder.parent)
    partial = _partial(folder)
    head = _remote_head(git, folder, url)
    got = _await_ready(git, name, url, partial, None, follow, before="", head=head)
    if isinstance(got, Change):
        return got
    try:
        partial.rename(folder)
    except OSError:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    follow.heads.moved(url, got)
    return Change(name, "downloaded", after=got)


def _old(folder: Path) -> Path:
    return folder.parent / f".{folder.name}.old"


def _swap(folder: Path, fresh: Path) -> None:
    """Put the folder `fresh` where `folder` is, keeping the old one if that fails.

    The old copy stays beside as `.<name>.old` until the next swap, so a reader that opened it
    before the swap still reads it whole.

    Raises:
        OSError: the swap failed.
    """
    old = _old(folder)
    shutil.rmtree(old, ignore_errors=True)
    folder.rename(old)
    try:
        fresh.rename(folder)
    except OSError:
        old.rename(folder)
        raise


def _is_marketplace(folder: Path) -> None:
    """Check that `folder` holds a marketplace Jarvis can use.

    Raises:
        PluginError: it does not.
    """
    try:
        plugins.read_marketplace_at(folder.parent, folder.name)
    except FileNotFoundError as error:
        raise PluginError(_SAID["no_marketplace"]) from error
    except plugins.MarketplaceError as error:
        raise PluginError(str(error)) from error


@contextlib.contextmanager
def _locked() -> Generator[None]:
    path = paths.state_dir() / "plugins.lock"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise PluginError(_SAID["busy"]) from error
        yield
    finally:
        os.close(fd)


def _bring(  # ruff: ignore[too-many-parameters] - one repository: where, from where, whether to move it on
    git: Git,
    name: str,
    folder: Path,
    url: str,
    *,
    follow: Follow | None = None,
    update: bool = False,
    hold_first: bool = False,
    check: Callable[[Path], None] | None = None,
) -> Change:
    """Download a repository when it is missing, else (with `update`) move it to the newest.

    `follow` is needed for `update` and `hold_first`. With `hold_first`, a repository never
    downloaded is downloaded only after its wait, whether or not the run updates.
    """
    try:
        if folder.exists() or folder.is_symlink():
            if not update or follow is None:
                return Change(name, "current", after=git.head(folder)[0])
            return _refresh(git, name, folder, url, check, follow)
        if follow is not None and hold_first:
            return _first(git, name, folder, url, follow)
        return Change(name, "downloaded", after=_clone(git, url, folder, check))
    except (PluginError, OSError) as error:
        return Change(name, "failed", error=plugins.tidy(str(error), _REASON))


class Wanted(NamedTuple):
    """A repository the settings call for."""

    name: (
        str  # what `jarvisctl plugins` calls it: the marketplace's setting, or `plugin@marketplace`
    )
    folder: Path
    url: str
    market: bool  # a marketplace, else a plugin in a repository of its own
    spec: str  # the setting of the marketplace it is, or comes from


def _wanted(settings: config.PluginsConfig, root: Path) -> Iterable[Wanted]:
    """Yield each repository the settings call for."""
    for spec in settings.marketplaces:
        url = plugins.address(spec)
        yield Wanted(
            spec, root.joinpath(*plugins.marketplace_parts(spec)), url, market=True, spec=spec
        )
    seen: set[str] = set()
    for spec in settings.marketplaces:
        try:
            market = plugins.read_marketplace(root, spec)
        except FileNotFoundError, plugins.MarketplaceError:
            continue
        for ref in settings.enabled:
            name, _, called = ref.partition("@")
            entry = market.entry(name) if called == market.name else None
            if entry is not None and entry.source.url and entry.source.url not in seen:
                seen.add(entry.source.url)
                folder = root.joinpath(*plugins.plugin_parts(spec, entry.source))
                yield Wanted(ref, folder, entry.source.url, market=False, spec=spec)


def sync(  # ruff: ignore[too-many-parameters] - the settings, where, how to run Git, the log, whether to update
    settings: config.PluginsConfig,
    data_dir: Path,
    launch: Launch,
    audit: AuditLog,
    *,
    update: bool,
    clock: Callable[[], float] = time.time,
) -> list[Change]:
    """Download what the enabled plugins call for that is missing and, with `update`, update it.

    An update takes a repository's newest commit only after `settings.cooldown_days` since `clock`
    first saw it, or once the owner accepted it; until then the repository is held. So is the first
    download of a plugin repository when its marketplace was already installed: what is held is
    worked out from the folders present, so no record has to survive a crash.

    Nothing is done, and nothing fetched, while no plugin is enabled.

    A repository that fails does not stop the others. Every change and failure is audited with the
    commits before and after. Another update running raises `PluginError`.
    """
    changes: list[Change] = []
    if not settings.enabled:
        return changes  # nothing is downloaded until a plugin is enabled
    git = Git(launch)
    root = plugins.plugins_root(data_dir)
    with _locked():
        plugins.recover_folders(root)
        follow = Follow(
            pluginheads.load(root), settings.cooldown_days * pluginheads.DAY_S, clock, audit
        )
        urls: set[str] = set()
        installed_now: set[str] = set()  # the marketplaces downloaded in this run
        for wanted in _wanted(settings, root):
            urls.add(wanted.url)
            change = _bring(
                git,
                wanted.name,
                wanted.folder,
                wanted.url,
                follow=follow,
                update=update,
                # A plugin repository never downloaded waits, unless its marketplace is new here.
                hold_first=not wanted.market and wanted.spec not in installed_now,
                check=_is_marketplace if wanted.market else None,
            )
            if wanted.market and change.action == "downloaded":
                installed_now.add(wanted.spec)
            changes.append(change)
            if not change.repeat:
                audit.record("plugin", **change.audit())
        follow.heads.keep_only(urls)
        _save_heads(root, follow.heads)
    return changes


def _save_heads(root: Path, heads: pluginheads.Heads) -> None:
    """Write the heads seen into the plugins folder.

    Raises:
        PluginError: they could not be written.
    """
    try:
        pluginheads.save(root, heads)
    except OSError as error:
        raise PluginError(_said("not_recorded", why=error.strerror)) from error


def update_all(cfg: config.Config, launch: Launch, audit: AuditLog) -> None:
    """Bring the plugins up to date for `jarvisctl update --apply`; say a failure, never raise."""
    if not cfg.plugins.enabled or not cfg.plugins.auto_update:
        return
    try:
        changes = sync(cfg.plugins, cfg.data_dir, launch, audit, update=True)
    except (PluginError, OSError) as error:
        print(f"jarvis: {_said('not_updated', why=error)}", file=sys.stderr)
        why = plugins.tidy(str(error), _REASON)
        audit.record("plugin", name="all", result="failed", error=why)
        return
    for change in changes:
        if change.action == "failed":
            print(f"jarvis: {_said('of_update', line=change.line())}", file=sys.stderr)
        elif change.action not in {"current", "held"}:  # a held one is audited and in `doctor`
            print(f"jarvis: {_said('of_update', line=change.line())}")


# -- the command and doctor ---------------------------------------------------------------------


def _inventory(cfg: config.Config, git: Git) -> list[dict[str, Any]]:
    """Return what is downloaded and enabled, for `jarvisctl plugins` and its agent format."""
    root = plugins.plugins_root(cfg.data_dir)
    loaded = plugins.load(cfg.plugins, cfg.data_dir)
    found: list[dict[str, Any]] = []
    for spec in cfg.plugins.marketplaces:
        row: dict[str, Any] = {"source": spec, "downloaded": False, "plugins": []}
        found.append(row)
        try:
            market = plugins.read_marketplace(root, spec)
        except FileNotFoundError:
            continue
        except plugins.MarketplaceError as error:
            row["error"] = str(error)
            continue
        folder = root.joinpath(*plugins.marketplace_parts(spec))
        row |= {"name": market.name, "downloaded": True, "refused": list(market.refused)}
        with contextlib.suppress(PluginError):
            row["commit"], row["date"] = git.head(folder)
        for entry in market.entries:
            skills = [
                skill.name for skill in loaded.skills if skill.name.startswith(f"{entry.name}:")
            ]
            parts = plugins.plugin_parts(spec, entry.source)
            row["plugins"].append(
                {
                    "name": entry.name,
                    "description": entry.description,
                    "enabled": f"{entry.name}@{market.name}" in cfg.plugins.enabled,
                    "skills": skills,
                    "ignored": plugins.ignored_parts(root, parts),
                }
            )
    return found


def inventory(cfg: config.Config, launch: Launch) -> list[dict[str, Any]]:
    """Return the marketplaces and plugins as `jarvisctl plugins` shows them."""
    return _inventory(cfg, Git(launch))


def _list(cfg: config.Config, launch: Launch) -> int:
    rows = inventory(cfg, launch)
    if not rows:
        print(_SAID["no_marketplaces"])
    for row in rows:
        if not row["downloaded"]:
            print(_said("listed_missing", source=row["source"]))
            if row.get("error"):
                print(_said("listed_error", why=row["error"]))
            continue
        at = ""
        if row.get("commit"):
            at = _said("listed_at", commit=row["commit"][:12], day=row["date"][:10])
        print(_said("listed", name=row["name"], source=row["source"], at=at))
        for plugin in row["plugins"]:
            state = "enabled" if plugin["enabled"] else "not_enabled"
            state = _said(state, count=len(plugin["skills"]))
            print(_said("listed_plugin", name=plugin["name"], state=state))
            if plugin["ignored"]:
                print(_said("listed_ignored", parts=", ".join(plugin["ignored"])))
        for why in row["refused"]:
            print(_said("listed_refused", why=why))
    print(_SAID["only_skills"])
    return 0


def _update(cfg: config.Config, launch: Launch) -> int:
    if not cfg.plugins.enabled:
        print(_SAID["nothing_to_update"])
        return 0
    audit = AuditLog(paths.audit_file(), privacy=cfg.privacy)
    try:
        changes = sync(cfg.plugins, cfg.data_dir, launch, audit, update=True)
    except PluginError as error:
        print(f"jarvis: {error}", file=sys.stderr)
        return 1
    for change in changes:
        print(change.line(), file=sys.stderr if change.action == "failed" else sys.stdout)
    if any(change.action in {"downloaded", "updated"} for change in changes):
        print(_SAID["after_restart"])
    return int(any(change.action == "failed" for change in changes))


def _hidden(char: str) -> bool:
    """Return whether `char` is a control, format or blank-looking character a person cannot see."""
    return char not in "\n\t" and (
        unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}
        or any(low <= ord(char) <= high for low, high in _BLANKS)
    )


def shown(text: str) -> str:
    r"""Return `text` with every control, invisible and blank-looking character shown as `?`.

    So is each that ends a line but `\n`: a skill could make a line look like another one with it.

    What a repository's text and file names say reaches only the owner's terminal, and a terminal
    obeys escape sequences, so none is passed on. Characters that print as nothing (a Hangul
    filler, a blank braille cell, variation selectors) are marked too, so text cannot hide.
    """
    return "".join("?" if _hidden(char) else char for char in text)


def text_diff(git: Git, folder: Path, before: str, after: str, *paths: str) -> str:
    """Return the text changes between two commits in `paths` (Git path filters).

    `--text` makes every file text, so a NUL byte or a `diff` attribute in the repository cannot
    turn a change into "Binary files differ"; no external diff or text conversion runs. What the
    clone left out is fetched, until that is too big.
    """
    return _compared(git, folder, *_GIT["text_diff"], before, after, "--", *paths)


@dataclass(frozen=True, slots=True)
class _Waiting:
    """What a waiting commit changes: the files, the skill text and the marketplace file."""

    delta: Delta
    diff: str
    market_diff: str
    whole: bool  # whether that is all of the text


def _compare(git: Git, folder: Path, url: str, before: str, head: str) -> _Waiting:
    """Return what the remote's `head` changes from the installed `before` in `folder`.

    With nothing installed (`before` empty) every file is a change. The commit is cloned beside
    the installed copy for the comparison and the clone is removed again.

    Raises:
        PluginError: the commit is not on the branch or does not build on the installed one, or
            Git failed.
    """
    partial = _partial(folder)
    try:
        fetched = _download(git, url, partial, None, (head,))
        if not fetched.commit:
            raise PluginError(fetched.dropped[0][1])
        base = before or _EMPTY_TREE[len(head)]
        if before:
            _builds_on(git, partial, folder, before, head)
        texts: list[str] = []
        whole = True
        for path in (plugins.SKILL_PATHSPEC, "/".join(plugins.MARKETPLACE_FILE)):
            try:
                texts.append(text_diff(git, partial, base, head, path))
            except TooMuchSaidError as error:
                texts.append(error.said)
                whole = False
        return _Waiting(
            _changed(git, folder, partial, before, head),
            *texts,
            whole=whole,
        )
    finally:
        shutil.rmtree(partial, ignore_errors=True)


def _verdict(row: dict[str, Any], accept: str) -> str:
    """Return why the commit in a held `row` may not be accepted as `accept`, or an empty string."""
    if row["diff_cut"]:
        return _SAID["accept_cut"]
    if not row["waiting"].startswith(accept):
        return _said("accept_other", waiting=row["waiting"][:12], accept=accept[:12])
    return ""


def _review_one(  # ruff: ignore[too-many-parameters] - one repository: what it is called, where, from where
    git: Git, name: str, folder: Path, url: str, follow: Follow, *, accept: str
) -> dict[str, Any]:
    """Return what one repository's waiting commit changes in the skill text.

    With `accept`, the first characters of that commit, the next update takes it at once, if the
    waiting commit is that one and every change could be shown. Nothing in the commit is run or
    read as instructions, and what it says is only shown. A comparison that fails is a row with an
    `error` and accepts nothing.
    """
    before = git.head(folder)[0] if folder.is_dir() else ""
    row: dict[str, Any] = {"name": name, "installed": before, "state": "current"}
    now = follow.clock()
    try:
        head = _remote_head(git, folder, url)
        if head == before:
            follow.heads.clear(url)
            return row
        follow.heads.see(url, head, now)
        waiting = _compare(git, folder, url, before, head)
    except (PluginError, OSError) as error:
        return row | {"state": "failed", "error": plugins.tidy(str(error), _REASON)}
    first = follow.heads.first_seen(url, head) or now
    diff, market_diff = shown(waiting.diff), shown(waiting.market_diff)
    row |= {
        "state": "held",
        "waiting": head,
        "first_seen": _when(first),
        "eligible": _when(first + follow.wait_s),
        "files": [shown(file) for file in waiting.delta.files],
        "skill_files": [shown(file) for file in waiting.delta.skill_files],
        "new_sources": [shown(source) for source in waiting.delta.new_sources],
        "diff": diff[:MAX_REVIEW_CHARS],
        "market_diff": market_diff[:MAX_REVIEW_CHARS],
        "diff_cut": not waiting.whole or max(len(diff), len(market_diff)) > MAX_REVIEW_CHARS,
        "accepted": False,
    }
    why = _verdict(row, accept) if accept else ""
    if accept and not why:
        follow.heads.accept(url, head, now)
        row["accepted"] = True
    elif why:
        row["refused"] = why
    return row


def review(  # ruff: ignore[too-many-parameters] - the settings, how to run Git, the log, which one, what to accept
    cfg: config.Config,
    launch: Launch,
    audit: AuditLog,
    *,
    only: str | None = None,
    accept: str = "",
    clock: Callable[[], float] = time.time,
) -> list[dict[str, Any]]:
    """Return what the commit waiting in each downloaded repository (or in `only`) changes.

    Each row has the repository's `name`, its `state` (`current`, `held` or `failed`) and, when a
    commit waits, its skill text changes, the changes to its marketplace file and the names of the
    files that changed. With `accept`, the first 32 or more characters of the commit the owner
    read about, and the name of one repository, the next update takes that commit at once; a row
    whose commit is another, or whose changes were too long to show, is `refused` instead.
    Nothing is changed otherwise.

    Raises:
        UsageError: `accept` is not a commit prefix, or no `only` repository goes with it.
        PluginError: another update is running, no such repository is wanted, or the record could
            not be written.
    """
    if accept and only is None:
        raise UsageError(_SAID["accept_which"])
    if accept and not _PREFIX.fullmatch(accept):
        raise UsageError(_said("accept_what", limit=_LIMITS["accept"]))
    git = Git(launch)
    root = plugins.plugins_root(cfg.data_dir)
    rows: list[dict[str, Any]] = []
    with _locked():
        plugins.recover_folders(root)
        follow = Follow(
            pluginheads.load(root), cfg.plugins.cooldown_days * pluginheads.DAY_S, clock, audit
        )
        known: list[str] = []
        for wanted in _wanted(cfg.plugins, root):
            name, folder = wanted.name, wanted.folder
            known.append(name)
            # A plugin repository not downloaded yet is reviewed too: it waits like an update.
            if (only is None or only == name) and (folder.is_dir() or not wanted.market):
                row = _review_one(git, name, folder, wanted.url, follow, accept=accept)
                rows.append(row)
                if row.get("accepted"):
                    audit.record(
                        "plugin",
                        name=name,
                        result="accepted",
                        before=row["installed"],
                        after=row["waiting"],
                    )
        if only is not None and only not in known:
            raise PluginError(_said("no_repository", name=only, names=", ".join(known)))
        _save_heads(root, follow.heads)
    return rows


def _print_changes(label: str, text: str) -> None:
    print(label)
    for line in text.splitlines():
        print(_said("review_line", line=line))


def _show(row: dict[str, Any]) -> None:
    """Print one review row for a person."""
    installed = row["installed"][:12] or _SAID["review_nothing"]
    match row["state"]:
        case "current":
            print(_said("review_current", name=row["name"], installed=installed))
        case "failed":
            print(_said("review_failed", name=row["name"], why=row["error"]), file=sys.stderr)
        case _:
            print(
                _said(
                    "review_held",
                    name=row["name"],
                    installed=installed,
                    waiting=row["waiting"][:12],
                    first_seen=row["first_seen"],
                    eligible=row["eligible"],
                )
            )
            others = [file for file in row["files"] if file not in row["skill_files"]]
            named = ", ".join(others[: _LIMITS["other_files"]])
            print(
                _said(
                    "review_files",
                    files=len(row["files"]),
                    skills=len(row["skill_files"]),
                    others=_said("review_others", others=named) if others else "",
                )
            )
            if row["new_sources"]:
                print(_said("review_sources", sources=", ".join(row["new_sources"])))
                print(_SAID["review_sources_wait"])
            if row["market_diff"]:
                _print_changes(_SAID["review_market"], row["market_diff"])
            _print_changes(
                _SAID["review_skills" if row["diff"] else "review_no_skills"], row["diff"]
            )
            if row["diff_cut"]:
                print(_said("review_cut", limit=MAX_REVIEW_CHARS))
            if row["accepted"]:
                print(_SAID["review_accepted"])
            elif row.get("refused"):
                print(_said("review_refused", why=row["refused"]), file=sys.stderr)
            elif not row["diff_cut"]:
                print(_said("review_how", name=row["name"], waiting=row["waiting"]))


def _review(args: Namespace, cfg: config.Config, launch: Launch) -> int:
    if not cfg.plugins.enabled:
        print(_SAID["nothing_to_review"])
        args.plugin_reviews = []
        return 0
    try:
        rows = review(
            cfg,
            launch,
            AuditLog(paths.audit_file(), privacy=cfg.privacy),
            only=args.target,
            accept=args.accept or "",
        )
    except UsageError as error:
        print(f"jarvis: {error}", file=sys.stderr)
        return 2
    except PluginError as error:
        print(f"jarvis: {error}", file=sys.stderr)
        return 1
    args.plugin_reviews = rows
    if not rows:
        print(_SAID["nothing_downloaded"])
    for row in rows:
        _show(row)
    return int(any(row["state"] == "failed" or row.get("refused") for row in rows))


def _save(**changes: object) -> None:
    """Write `[plugins]` settings into the config file, leaving the rest of it as it is."""
    current = config.load()
    config.save(
        current.model_copy(update={"plugins": current.plugins.model_copy(update=changes)}),
        base=current,
    )


def _fetched(fetched: list[str]) -> str:
    return _said("fetched", marketplaces=", ".join(fetched)) if fetched else ""


def _hinted(spec: str, called: str) -> bool:
    """Return whether a setting's repository name is the marketplace name looked for."""
    return spec.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1] == called


def _find(
    cfg: config.Config, ref: str, git: Git, audit: AuditLog
) -> tuple[str, plugins.Marketplace, plugins.Entry, list[str]]:
    """Return what a `plugin@marketplace` names, and which marketplaces were downloaded to find it.

    The answer is the marketplace's setting, the marketplace, the entry and the settings of the
    marketplaces downloaded.

    Marketplaces already downloaded are asked first, then those whose repository is called like
    the marketplace; one is downloaded only while the name is still unfound.

    Raises:
        PluginError: no set marketplace has that name, or it lists no such plugin.
    """
    name, _, called = ref.partition("@")
    root = plugins.plugins_root(cfg.data_dir)

    def folder(spec: str) -> Path:
        return root.joinpath(*plugins.marketplace_parts(spec))

    have = [spec for spec in cfg.plugins.marketplaces if folder(spec).exists()]
    missing = [spec for spec in cfg.plugins.marketplaces if spec not in have]
    missing.sort(key=lambda spec: not _hinted(spec, called))
    failures: list[str] = []
    fetched: list[str] = []
    for spec in (*have, *missing):
        if spec in missing:
            change = _bring(git, spec, folder(spec), plugins.address(spec), check=_is_marketplace)
            if change.action == "failed":
                failures.append(f"{spec}: {change.error}")
                audit.record("plugin", name=spec, result="failed", error=change.error)
                continue
            fetched.append(spec)
            audit.record("plugin", name=spec, result="downloaded", after=change.after)
        try:
            market = plugins.read_marketplace(root, spec)
        except (FileNotFoundError, plugins.MarketplaceError) as error:
            failures.append(f"{spec}: {error}")
            continue
        if market.name == called:
            entry = market.entry(name)
            if entry is None:
                held = ", ".join(entry.name for entry in market.entries) or _SAID["none"]
                about = {"marketplace": called, "name": name, "fetched": _fetched(fetched)}
                raise PluginError(_said("no_plugin", listed=held, **about))
            return spec, market, entry, fetched
    why = "".join(f"; {failure}" for failure in failures)
    about = {"marketplace": called, "failures": why, "fetched": _fetched(fetched)}
    raise PluginError(_said("no_marketplace_named", **about))


def _fetch_for(
    cfg: config.Config, ref: str, git: Git, audit: AuditLog
) -> tuple[str, plugins.Marketplace, plugins.Entry, list[str], Change | None]:
    """Download what installing `ref` needs: its marketplace and, if apart, its repository.

    A plugin repository not downloaded before, of a marketplace that was installed before this
    command, waits like an update (see `sync`); the last answer is then the held change, and
    nothing of that repository is downloaded.

    Raises:
        PluginError: it could not be found or downloaded.
    """
    waiting: Change | None = None
    root = plugins.plugins_root(cfg.data_dir)
    with _locked():
        plugins.recover_folders(root)
        spec, market, entry, fetched = _find(cfg, ref, git, audit)
        if entry.source.url:
            folder = root.joinpath(*plugins.plugin_parts(spec, entry.source))
            hold = not folder.exists() and spec not in fetched
            follow = (
                Follow(
                    pluginheads.load(root),
                    cfg.plugins.cooldown_days * pluginheads.DAY_S,
                    time.time,
                    audit,
                )
                if hold
                else None
            )
            change = _bring(git, ref, folder, entry.source.url, follow=follow, hold_first=hold)
            if change.action == "failed":
                raise PluginError(change.error)
            if follow is not None:
                _save_heads(root, follow.heads)
            if change.action == "held":
                waiting = change
                if not change.repeat:
                    audit.record("plugin", **change.audit())
        audit.record("plugin", name=ref, result="installed")
    return spec, market, entry, fetched, waiting


def _install(ref: str, cfg: config.Config, launch: Launch) -> int:
    try:
        spec, market, entry, fetched, waiting = _fetch_for(
            cfg, ref, Git(launch), AuditLog(paths.audit_file(), privacy=cfg.privacy)
        )
    except PluginError as error:
        print(f"jarvis: {error}", file=sys.stderr)
        return 1
    if fetched:
        print(_said("installed_fetched", marketplaces=", ".join(fetched)))
    enabled = list(cfg.plugins.enabled)
    if ref not in enabled:
        enabled.append(ref)
    _save(enabled=enabled)
    now = config.load()
    held = [
        s.name
        for s in plugins.load(now.plugins, now.data_dir).skills
        if s.name.startswith(f"{entry.name}:")
    ]
    names = ", ".join(held) or _SAID["none"]
    print(_said("installed", plugin=ref, count=len(held), skills=names))
    if waiting is not None:
        print(_said("installed_waits", line=waiting.line(), plugin=ref))
    ignored = plugins.ignored_parts(
        plugins.plugins_root(cfg.data_dir), plugins.plugin_parts(spec, entry.source)
    )
    if ignored:
        print(_said("installed_ignored", parts=", ".join(ignored)))
    print(_said("installed_how", marketplace=market.name))
    return 0


def _uninstall(ref: str, cfg: config.Config) -> int:
    if ref not in cfg.plugins.enabled:
        print(f"jarvis: {_said('uninstall_what', plugin=ref)}", file=sys.stderr)
        return 2
    name = ref.partition("@")[0]
    root = plugins.plugins_root(cfg.data_dir)
    left = [other for other in cfg.plugins.enabled if other != ref]
    for spec in cfg.plugins.marketplaces:
        with contextlib.suppress(FileNotFoundError, plugins.MarketplaceError):
            market = plugins.read_marketplace(root, spec)
            entry = market.entry(name) if ref.endswith(f"@{market.name}") else None
            if entry is not None and entry.source.url:
                shared = any(
                    (other := market.entry(o.partition("@")[0])) is not None
                    and other.source.url == entry.source.url
                    for o in left
                    if o.endswith(f"@{market.name}")
                )
                if not shared:
                    gone = root.joinpath(*plugins.plugin_parts(spec, entry.source))
                    shutil.rmtree(gone, ignore_errors=True)
                    shutil.rmtree(_old(gone), ignore_errors=True)
    on = cfg.plugins.always_on
    _save(
        enabled=left,
        always_on=on.model_copy(
            update={
                "chat": [skill for skill in on.chat if not skill.startswith(f"{name}:")],
                "voice": [skill for skill in on.voice if not skill.startswith(f"{name}:")],
                "coding": [skill for skill in on.coding if not skill.startswith(f"{name}:")],
            }
        ),
        always_on_args={
            skill: arg
            for skill, arg in cfg.plugins.always_on_args.items()
            if not skill.startswith(f"{name}:")
        },
    )
    AuditLog(paths.audit_file(), privacy=cfg.privacy).record(
        "plugin", name=ref, result="uninstalled"
    )
    print(_said("uninstalled", plugin=ref))
    return 0


def _change_plugin(args: Namespace, cfg: config.Config, launch: Launch) -> int:
    """Run `jarvisctl plugins install` or `uninstall`."""
    if not args.target or not _REF.fullmatch(args.target):
        print(f"jarvis: {_said('which_plugin', action=args.action)}", file=sys.stderr)
        return 2
    if args.action == "install":
        return _install(args.target, cfg, launch)
    return _uninstall(args.target, cfg)


def command(args: Namespace, launch: Launch) -> int:
    """Run `jarvisctl plugins`: list, install, uninstall, update or review."""
    cfg = config.load()
    if args.accept is not None and args.action != "review":
        print(f"jarvis: {_SAID['accept_where']}", file=sys.stderr)
        return 2
    match args.action:
        case "review":
            return _review(args, cfg, launch)
        case "update":
            return _update(cfg, launch)
        case "install" | "uninstall":
            return _change_plugin(args, cfg, launch)
        case _:
            return _list(cfg, launch)


def doctor_notes(cfg: config.Config, launch: Launch) -> list[str]:
    """Return `jarvisctl doctor`'s notes on plugins: commits, failed updates and skills left out."""
    if not cfg.plugins.enabled:
        return []
    git = Git(launch)
    notes: list[str] = []
    for row in _inventory(cfg, git):
        if row["downloaded"] and row.get("commit"):
            at = {"commit": row["commit"][:12], "day": row["date"][:10]}
            notes.append(_said("note_commit", name=row["name"], **at))
        last = last_event(paths.audit_file(), "plugin", name=row["source"])
        if last and last.get("result") == "failed":
            about = {"at": last.get("ts"), "why": last.get("error", "unknown")}
            notes.append(_said("note_failed", name=row["source"], **about))
    root = plugins.plugins_root(cfg.data_dir)
    for wanted in _wanted(cfg.plugins, root):
        name = wanted.name
        last = last_event(paths.audit_file(), "plugin", name=name)
        if last and last.get("result") == "held":
            about = {"commit": str(last.get("after"))[:12], "until": last.get("until")}
            notes.append(_said("note_held", name=name, **about))
    how = _SAID["note_auto" if cfg.plugins.auto_update else "note_by_hand"]
    notes.append(_said("note_updates", how=how))
    return [*notes, *plugins.doctor_notes(cfg.plugins, cfg.data_dir)]
