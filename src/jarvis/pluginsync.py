"""Download and update plugin marketplaces with Git, and `jarvis plugins` (docs/adr/0027).

Jarvis follows the latest of each repository, never a pinned version. A marketplace (and a plugin
that lives in a repository of its own) is cloned once, shallow, and later fast-forwarded to the
default branch's newest commit that has waited `plugins.cooldown_days` since Jarvis first saw it
(`pluginheads.py`), or that the owner accepted with `jarvis plugins review`. Git never runs
anything from the repository: hooks are off, only https is allowed, links are not written (so
none can point outside the folder), submodules are not fetched, and Git reads none of the owner's
own configuration. Jarvis starts Git only through the launcher the CLI gives it
(`cli.launch_for_update`), as `jarvis update` does.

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
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from jarvis import config, paths, pluginheads, plugins
from jarvis.audit import AuditLog, last_event
from jarvis.update import UpdateError

if TYPE_CHECKING:
    from argparse import Namespace
    from collections.abc import Callable, Generator, Iterable

    from jarvis.update import Launch

CLONE_S = 180
GIT_S = 60
FETCH_DEPTH = 100  # enough history to see that a new commit builds on the one held
MAX_CLONE_BYTES = 50 * 2**20  # a repository bigger than this (`.git` included) is not used
MAX_AUDITED_FILES = 100  # changed file names one audit event lists (it says how many there were)
MAX_REVIEW_CHARS = 30_000  # of skill text changes `jarvis plugins review` shows for one repository
_OTHERS_WRITE = 0o022
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
# Everything Git is told on every call: no hooks, https only, no links written, no submodules.
SAFE = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "protocol.allow=never",
    "-c",
    "protocol.https.allow=always",
    "-c",
    "core.symlinks=false",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "submodule.recurse=false",
    "-c",
    "core.attributesFile=/dev/null",
)
# What Git may inherit: where it is, its home, the network settings. Nothing else of the
# owner's environment (their Git configuration, credentials and `GIT_*` settings stay out).
INHERITED = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)
_BLANKS = frozenset({0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0})
_BLANK_RANGES = ((0xFE00, 0xFE0F), (0xE0100, 0xE01EF))  # variation selectors
_PREFIX = re.compile(r"[0-9a-f]{12,64}")
_NOT_FOUND = "git is not installed (sudo pacman -S git)"
_REF = re.compile(rf"{plugins.NAME.pattern}@{plugins.NAME.pattern}")


class PluginError(Exception):
    """A plugin step that could not complete."""


class UsageError(PluginError):
    """A command line that cannot be carried out as given."""


class OffBranchError(PluginError):
    """A commit that is no longer on the repository's branch, or not shown to be."""


@dataclass(frozen=True, slots=True)
class Change:
    """What one download or update did to one repository."""

    name: str
    action: Literal["downloaded", "updated", "current", "held", "failed"]
    before: str = ""
    after: str = ""
    error: str = ""
    files: tuple[str, ...] = ()  # updated: every file that changed between the two commits
    skill_files: tuple[str, ...] = ()  # updated: those of them the loader reads as skills
    new_sources: tuple[str, ...] = ()  # updated: plugin repositories its marketplace now names
    until: float = 0.0  # held: when the next commit may be used (seconds since the epoch)
    repeat: bool = False  # held: the same commit and time as the last run said

    def line(self) -> str:
        """Return the line `jarvis plugins update` prints for it."""
        match self.action:
            case "downloaded":
                return f"{self.name}: downloaded {self.after[:12]}"
            case "updated":
                more = f" and now names {', '.join(self.new_sources)}" if self.new_sources else ""
                return f"{self.name}: {self.before[:12]} → {self.after[:12]}{more}"
            case "current":
                return f"{self.name}: up to date at {self.after[:12]}"
            case "held":
                return (
                    f"{self.name}: new commit {self.after[:12]} is held until "
                    f"{_when(self.until)}; `jarvis plugins review` shows what changed"
                )
            case "failed":
                return f"{self.name}: failed ({self.error})"

    def audit(self) -> dict[str, object]:
        """Return the fields of the audit event that records it."""
        fields: dict[str, object] = {
            "name": self.name,
            "result": self.action,
            "before": self.before,
            "after": self.after,
            "error": self.error,
        }
        if self.action == "updated":
            fields |= {
                "files": list(self.files[:MAX_AUDITED_FILES]),
                "files_total": len(self.files),
                "skill_files": list(self.skill_files[:MAX_AUDITED_FILES]),
                "new_sources": list(self.new_sources[:MAX_AUDITED_FILES]),
            }
        if self.action == "held":
            fields["until"] = _when(self.until)
        return fields


def _when(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M UTC")


@dataclass(slots=True)
class Follow:
    """What moving a repository to a newer commit needs: the heads seen, the wait and the clock."""

    heads: pluginheads.Heads
    wait_s: float
    clock: Callable[[], float]
    audit: AuditLog


def _env() -> dict[str, str]:
    env = {name: os.environ[name] for name in INHERITED if name in os.environ}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="https",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ATTR_NOSYSTEM="1",
        LC_ALL="C",
    )
    return env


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
    ) -> tuple[int, str]:
        """Return Git's exit status and its output (errors included).

        Raises:
            PluginError: Git is missing, ran past `timeout` or was stopped by `abort_when`.
        """
        watch = {} if abort_when is None else {"abort_when": abort_when}
        try:
            done = self._launch(
                ("git", *SAFE, *args), cwd=cwd, timeout=timeout, env=_env(), show=False, **watch
            )
        except FileNotFoundError as error:
            raise PluginError(_NOT_FOUND) from error
        except (OSError, UpdateError) as error:
            raise PluginError(plugins.tidy(str(error), 200)) from error
        return done.returncode, (done.stdout or "").strip() or (done.stderr or "").strip()

    def read(
        self,
        cwd: Path,
        *args: str,
        timeout: float = GIT_S,
        abort_when: Callable[[], bool] | None = None,
    ) -> str:
        """Return what Git printed.

        Raises:
            PluginError: Git failed.
        """
        code, out = self.run(cwd, *args, timeout=timeout, abort_when=abort_when)
        if code:
            raise PluginError(f"git {args[0]} failed: {plugins.tidy(out, 200)}")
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


def _strip(folder: int) -> None:
    """Take group and other write permission off the open folder and all that is in it."""
    with os.scandir(folder) as scan:
        entries = list(scan)
    for entry in entries:
        if entry.is_symlink():
            continue  # a link is never followed, so what it points at is never changed
        if entry.is_dir(follow_symlinks=False):
            child = os.open(entry.name, _DIR_FLAGS, dir_fd=folder)
            try:
                _strip(child)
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
            msg = f"{folder} is a link, which is not followed"
            raise PluginError(msg)
        folder.mkdir(mode=0o700, exist_ok=True)
        try:
            fd = os.open(folder, _DIR_FLAGS)
        except OSError as error:
            msg = f"{folder} is not a folder Jarvis can use ({error.strerror})"
            raise PluginError(msg) from error
        try:
            os.fchmod(fd, os.fstat(fd).st_mode & ~_OTHERS_WRITE)
        finally:
            os.close(fd)


def _partial(destination: Path) -> Path:
    return destination.parent / f".{destination.name}.partial"


def _checkout(
    git: Git, partial: Path, commit: str, tip: str, abort_when: Callable[[], bool]
) -> None:
    """Put the clone in `partial`, whose newest commit is `tip`, at `commit` (detached).

    Raises:
        OffBranchError: `commit` is not among the newest `FETCH_DEPTH` commits leading to `tip`,
            so it is not shown to be on the branch (a commit pushed away is not).
    """
    if git.run(partial, "merge-base", "--is-ancestor", commit, tip)[0]:
        msg = f"{commit[:12]} is not on the branch (or further back than {FETCH_DEPTH} commits)"
        raise OffBranchError(msg)
    git.read(
        partial,
        "checkout",
        "--quiet",
        "--detach",
        commit,
        "--",
        timeout=CLONE_S,
        abort_when=abort_when,
    )


def _fill(
    git: Git, url: str, partial: Path, check: Callable[[Path], None] | None, commit: str
) -> str:
    """Clone `url` into `partial`, judge it and return its commit: `commit` when one is named.

    The newest commit alone is cloned, or with a `commit` the newest `FETCH_DEPTH` ones, and the
    named one is checked out whatever the newest is, so what is used is the commit that was judged
    ready and never one that arrived since.

    Raises:
        OffBranchError: `commit` is not on the branch the clone follows.
        PluginError: Git failed, or the copy is too big or did not pass `check`.
    """

    def too_big() -> bool:
        return _tree_bytes(partial) > MAX_CLONE_BYTES

    msg = f"the repository is bigger than {MAX_CLONE_BYTES // 2**20} MB and is not used"
    try:
        git.read(
            partial.parent,
            "clone",
            "--depth",
            str(FETCH_DEPTH if commit else 1),
            "--filter=blob:limit=1m",
            "--no-recurse-submodules",
            "--single-branch",
            "--no-tags",
            "--quiet",
            "--",
            url,
            str(partial),
            timeout=CLONE_S,
            abort_when=too_big,  # stopped while it runs, not only judged when it is done
        )
    except PluginError:
        if too_big():
            raise PluginError(msg) from None
        raise
    tip = git.head(partial)[0]
    if commit and tip != commit:
        try:
            _checkout(git, partial, commit, tip, too_big)
        except OffBranchError:
            raise
        except PluginError:
            if too_big():
                raise PluginError(msg) from None
            raise
    if too_big():
        raise PluginError(msg)
    _only_yours(partial)
    if check is not None:
        check(partial)
    return git.head(partial)[0]


def _download(
    git: Git, url: str, partial: Path, check: Callable[[Path], None] | None, commit: str = ""
) -> str:
    """Clone `url` into the new folder `partial`, check it and return its commit.

    With `commit` the copy is at that commit, which must be among the newest `FETCH_DEPTH` or
    reachable by name; without, it is at the newest.

    A copy bigger than `MAX_CLONE_BYTES` or failing `check` is refused and removed.

    Raises:
        PluginError: Git failed, or the copy was refused.
        OSError: a folder or permission could not be set.
    """
    _prepare(partial.parent)
    shutil.rmtree(partial, ignore_errors=True)
    try:
        return _fill(git, url, partial, check, commit)
    except PluginError, OSError:
        shutil.rmtree(partial, ignore_errors=True)
        raise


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
    commit = _download(git, url, partial, check)
    try:
        partial.rename(destination)
    except OSError:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return commit


def _builds_on(git: Git, partial: Path, folder: Path, before: str, after: str) -> None:
    """Check that the commit `after` in `partial` builds on the commit `before` held in `folder`.

    Raises:
        PluginError: it does not.
    """
    if git.run(partial, "merge-base", "--is-ancestor", before, after)[0]:
        msg = (
            f"upstream no longer builds on {before[:12]} (rewritten, or over {FETCH_DEPTH} "
            f"commits ahead); delete {folder} and update again"
        )
        raise PluginError(msg)


@dataclass(frozen=True, slots=True)
class Delta:
    """What differs between the installed copy of a repository and a commit of it."""

    files: tuple[str, ...] = ()
    skill_files: tuple[str, ...] = ()
    new_sources: tuple[str, ...] = ()  # repositories its marketplace names that the old one did not


def _sources(folder: Path) -> set[str]:
    """Return the plugin repositories the marketplace in `folder` names, none if it is none."""
    try:
        market = plugins.read_marketplace_at(folder.parent, folder.name)
    except FileNotFoundError, ValueError:
        return set()
    return {entry.source.url for entry in market.entries if entry.source.url}


def _changed(git: Git, folder: Path, partial: Path, before: str, after: str) -> Delta:
    """Return what changed from the installed `folder` at `before` to `after` in `partial`."""
    out = git.read(partial, "diff", "--name-only", "-z", "--no-renames", before, after, "--")
    names = tuple(sorted(name for name in out.split("\0") if name))
    return Delta(
        names,
        tuple(name for name in names if plugins.is_skill_file(name)),
        tuple(sorted(_sources(partial) - _sources(folder))),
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
    named = git.read(folder.parent, "ls-remote", "--", url, "HEAD").split()[:1]
    if not named or not pluginheads.is_commit(named[0]):
        msg = "the remote did not name its newest commit"
        raise PluginError(msg)
    return named[0]


def _refresh(  # ruff: ignore[too-many-arguments, too-many-positional-arguments] - one repository: what it is called, where, from where
    git: Git,
    name: str,
    folder: Path,
    url: str,
    check: Callable[[Path], None] | None,
    follow: Follow,
) -> Change:
    """Move a downloaded repository to the newest commit that has waited long enough.

    The remote's newest commit is noted as seen now (its wait never restarts), and the commit moved
    to is the newest seen one that has waited `follow.wait_s` or was accepted: that may be an older
    commit than the remote's, and with none the repository is held, nothing is downloaded and the
    change says when one will be allowed. The commit must be on the branch the clone follows; one
    pushed away is forgotten and audited as `dropped`, and the next ready one is tried. The commit
    is cloned into a new folder beside the old one, checked, and only then swapped in, so what is
    read is always the old copy whole or the new one whole.

    Raises:
        PluginError: the remote or the clone failed, or the commit does not build on the old one.
        OSError: a folder or permission could not be set, or the swap failed.
    """
    before = git.head(folder)[0]
    head = _remote_head(git, folder, url)
    if head == before:
        follow.heads.clear(url)  # nothing is waiting
        return Change(name, "current", before, before)
    now = follow.clock()
    follow.heads.see(url, head, now)
    partial = _partial(folder)
    while True:
        target, until = follow.heads.choose(url, before, now, follow.wait_s)
        if not target:
            repeat = not follow.heads.announce(url, head, until)
            return Change(name, "held", before, head, until=until, repeat=repeat)
        try:
            _download(git, url, partial, check, target)
        except (
            OffBranchError
        ) as error:  # pushed away or too far back: never used, the next one may be
            follow.heads.drop(url, target)
            follow.audit.record(
                "plugin", name=name, result="dropped", before=before, after=target, error=str(error)
            )
        else:
            break
    try:
        after, delta = _replace(git, folder, partial, before)
    except PluginError, OSError:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    follow.heads.moved(url, target)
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
        msg = "it is not a marketplace (no .claude-plugin/marketplace.json)"
        raise PluginError(msg) from error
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
            msg = "another plugin update is in progress"
            raise PluginError(msg) from error
        yield
    finally:
        os.close(fd)


def _bring(  # ruff: ignore[too-many-arguments] - one repository: where, from where, whether to move it on
    git: Git,
    name: str,
    folder: Path,
    url: str,
    *,
    follow: Follow | None = None,
    check: Callable[[Path], None] | None = None,
) -> Change:
    """Download a repository when it is missing, else (with `follow`) move it to the newest."""
    try:
        if folder.exists() or folder.is_symlink():
            if follow is None:
                return Change(name, "current", after=git.head(folder)[0])
            return _refresh(git, name, folder, url, check, follow)
        return Change(name, "downloaded", after=_clone(git, url, folder, check))
    except (PluginError, OSError) as error:
        return Change(name, "failed", error=plugins.tidy(str(error), 200))


def _wanted(settings: config.PluginsConfig, root: Path) -> Iterable[tuple[str, Path, str, bool]]:
    """Yield each repository the settings call for: name, folder, address, is it a marketplace."""
    for spec in settings.marketplaces:
        url = plugins.address(spec)
        yield spec, root.joinpath(*plugins.marketplace_parts(spec)), url, True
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
                yield ref, folder, entry.source.url, False


def sync(  # ruff: ignore[too-many-arguments] - the settings, where, how to run Git, the log, whether to update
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
    first saw it, or once the owner accepted it; until then the repository is held.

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
        follow = (
            Follow(pluginheads.load(root), settings.cooldown_days * pluginheads.DAY_S, clock, audit)
            if update
            else None
        )
        urls: set[str] = set()
        for name, folder, url, market in _wanted(settings, root):
            urls.add(url)
            change = _bring(
                git, name, folder, url, follow=follow, check=_is_marketplace if market else None
            )
            changes.append(change)
            if not change.repeat:
                audit.record("plugin", **change.audit())
        if follow is not None:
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
        msg = f"could not record the commits seen ({error.strerror})"
        raise PluginError(msg) from error


def update_all(cfg: config.Config, launch: Launch, audit: AuditLog) -> None:
    """Bring the plugins up to date for `jarvis update --apply`; a failure is said, never raised."""
    if not cfg.plugins.enabled or not cfg.plugins.auto_update:
        return
    try:
        changes = sync(cfg.plugins, cfg.data_dir, launch, audit, update=True)
    except (PluginError, OSError) as error:
        print(f"jarvis: plugins not updated ({error})", file=sys.stderr)
        audit.record("plugin", name="all", result="failed", error=plugins.tidy(str(error), 200))
        return
    for change in changes:
        if change.action == "failed":
            print(f"jarvis: plugin {change.line()}", file=sys.stderr)
        elif change.action not in {"current", "held"}:  # a held one is audited and in `doctor`
            print(f"jarvis: plugin {change.line()}")


# -- the command and doctor ---------------------------------------------------------------------


def _inventory(cfg: config.Config, git: Git) -> list[dict[str, Any]]:
    """Return what is downloaded and enabled, for `jarvis plugins` and its agent format."""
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
    """Return the marketplaces and plugins as `jarvis plugins` shows them."""
    return _inventory(cfg, Git(launch))


def _list(cfg: config.Config, launch: Launch) -> int:
    rows = inventory(cfg, launch)
    if not rows:
        print("No plugin marketplaces are set. See docs/configuration.md, [plugins].")
    for row in rows:
        if not row["downloaded"]:
            print(f"{row['source']}: not downloaded yet (installing one of its plugins does)")
            if row.get("error"):
                print(f"  {row['error']}")
            continue
        when = f" at {row['commit'][:12]} ({row['date'][:10]})" if row.get("commit") else ""
        print(f"{row['name']} ({row['source']}){when}")
        for plugin in row["plugins"]:
            state = (
                f"enabled, {len(plugin['skills'])} skills" if plugin["enabled"] else "not enabled"
            )
            print(f"  {plugin['name']}: {state}")
            if plugin["ignored"]:
                print(f"    never used or run: {', '.join(plugin['ignored'])}")
        for why in row["refused"]:
            print(f"  left out: {why}")
    print(
        "Jarvis uses only a plugin's skills: its hooks, commands, agents, MCP servers and "
        "scripts are never run."
    )
    return 0


def _update(cfg: config.Config, launch: Launch) -> int:
    if not cfg.plugins.enabled:
        print(
            "No plugin is enabled, so nothing is downloaded. `jarvis plugins install` enables one."
        )
        return 0
    audit = AuditLog(paths.audit_file())
    try:
        changes = sync(cfg.plugins, cfg.data_dir, launch, audit, update=True)
    except PluginError as error:
        print(f"jarvis: {error}", file=sys.stderr)
        return 1
    for change in changes:
        print(change.line(), file=sys.stderr if change.action == "failed" else sys.stdout)
    if any(change.action in {"downloaded", "updated"} for change in changes):
        print("A new chat window or `jarvis restart` takes the new plugin text.")
    return int(any(change.action == "failed" for change in changes))


def _hidden(char: str) -> bool:
    """Return whether `char` is a control, format or blank-looking character a person cannot see."""
    return char not in "\n\t" and (
        unicodedata.category(char) in {"Cc", "Cf"}
        or ord(char) in _BLANKS
        or any(low <= ord(char) <= high for low, high in _BLANK_RANGES)
    )


def shown(text: str) -> str:
    """Return `text` with every control, invisible and blank-looking character shown as `?`.

    What a repository's text and file names say reaches only the owner's terminal, and a terminal
    obeys escape sequences, so none is passed on. Characters that print as nothing (a Hangul
    filler, a blank braille cell, variation selectors) are marked too, so text cannot hide.
    """
    return "".join("?" if _hidden(char) else char for char in text)


def text_diff(git: Git, folder: Path, before: str, after: str, *paths: str) -> str:
    """Return the text changes between two commits in `paths` (Git path filters).

    `--text` makes every file text, so a NUL byte or a `diff` attribute in the repository cannot
    turn a change into "Binary files differ"; no external diff or text conversion runs.
    """
    return git.read(
        folder,
        *("diff", "--text", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames"),
        *(before, after, "--", *paths),
    )


@dataclass(frozen=True, slots=True)
class _Waiting:
    """What a waiting commit changes: the files, the skill text and the marketplace file."""

    delta: Delta
    diff: str
    market_diff: str


def _compare(git: Git, folder: Path, url: str, before: str, head: str) -> _Waiting:
    """Return what the remote's `head` changes from the installed `before` in `folder`.

    The commit is cloned beside the installed copy for the comparison and the clone is removed
    again. A commit that does not build on the installed one, or a Git failure, raises
    `PluginError`.
    """
    partial = _partial(folder)
    try:
        _download(git, url, partial, None, head)
        _builds_on(git, partial, folder, before, head)
        return _Waiting(
            _changed(git, folder, partial, before, head),
            text_diff(git, partial, before, head, plugins.SKILL_PATHSPEC),
            text_diff(git, partial, before, head, "/".join(plugins.MARKETPLACE_FILE)),
        )
    finally:
        shutil.rmtree(partial, ignore_errors=True)


def _verdict(row: dict[str, Any], accept: str) -> str:
    """Return why the commit in a held `row` may not be accepted as `accept`, or an empty string."""
    if row["diff_cut"]:
        return (
            "the changes are too long to read here and cannot be accepted; the wait still applies"
        )
    if not row["waiting"].startswith(accept):
        return (
            f"the waiting commit is {row['waiting'][:12]}, not {accept[:12]}; "
            "read what it changes and accept that one"
        )
    return ""


def _review_one(  # ruff: ignore[too-many-arguments] - one repository: what it is called, where, from where
    git: Git, name: str, folder: Path, url: str, follow: Follow, *, accept: str
) -> dict[str, Any]:
    """Return what one repository's waiting commit changes in the skill text.

    With `accept`, the first characters of that commit, the next update takes it at once, if the
    waiting commit is that one and every change could be shown. Nothing in the commit is run or
    read as instructions, and what it says is only shown. A comparison that fails is a row with an
    `error` and accepts nothing.
    """
    before = git.head(folder)[0]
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
        return row | {"state": "failed", "error": plugins.tidy(str(error), 200)}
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
        "diff_cut": max(len(diff), len(market_diff)) > MAX_REVIEW_CHARS,
        "accepted": False,
    }
    why = _verdict(row, accept) if accept else ""
    if accept and not why:
        follow.heads.accept(url, head, now)
        row["accepted"] = True
    elif why:
        row["refused"] = why
    return row


def review(  # ruff: ignore[too-many-arguments] - the settings, how to run Git, the log, which one, what to accept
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
    files that changed. With `accept`, the first 12 or more characters of the commit the owner
    read about, and the name of one repository, the next update takes that commit at once; a row
    whose commit is another, or whose changes were too long to show, is `refused` instead.
    Nothing is changed otherwise.

    Raises:
        UsageError: `accept` is not a commit prefix, or no `only` repository goes with it.
        PluginError: another update is running, no such repository is wanted, or the record could
            not be written.
    """
    if accept and only is None:
        msg = "--accept needs the name of one repository"
        raise UsageError(msg)
    if accept and not _PREFIX.fullmatch(accept):
        msg = "--accept takes the first 12 or more characters of the commit that review shows"
        raise UsageError(msg)
    git = Git(launch)
    root = plugins.plugins_root(cfg.data_dir)
    rows: list[dict[str, Any]] = []
    with _locked():
        plugins.recover_folders(root)
        follow = Follow(
            pluginheads.load(root), cfg.plugins.cooldown_days * pluginheads.DAY_S, clock, audit
        )
        known: list[str] = []
        for name, folder, url, _market in _wanted(cfg.plugins, root):
            known.append(name)
            if (only is None or only == name) and folder.is_dir():
                row = _review_one(git, name, folder, url, follow, accept=accept)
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
            msg = f"no repository named {only} (jarvis plugins lists them: {', '.join(known)})"
            raise PluginError(msg)
        _save_heads(root, follow.heads)
    return rows


def _print_changes(label: str, text: str) -> None:
    print(label)
    for line in text.splitlines():
        print(f"    {line}")


def _show(row: dict[str, Any]) -> None:
    """Print one review row for a person."""
    installed = row["installed"][:12]
    match row["state"]:
        case "current":
            print(f"{row['name']}: nothing waits, it is at {installed}")
        case "failed":
            print(f"{row['name']}: could not be reviewed ({row['error']})", file=sys.stderr)
        case _:
            print(
                f"{row['name']}: {installed} → {row['waiting'][:12]}, "
                f"first seen {row['first_seen']}, used from {row['eligible']}"
            )
            others = [file for file in row["files"] if file not in row["skill_files"]]
            print(
                f"  {len(row['files'])} files changed, {len(row['skill_files'])} of them skills"
                + (f"; others (never read or run): {', '.join(others[:20])}" if others else "")
            )
            if row["new_sources"]:
                print(f"  its marketplace now names: {', '.join(row['new_sources'])}")
                print("  (a repository it names is downloaded without a wait once it is in use)")
            if row["market_diff"]:
                _print_changes("  marketplace file changes:", row["market_diff"])
            _print_changes(
                "  skill text changes:" if row["diff"] else "  no skill text changed", row["diff"]
            )
            if row["diff_cut"]:
                print(f"    … cut after {MAX_REVIEW_CHARS} characters")
            if row["accepted"]:
                print("  accepted: the next `jarvis plugins update` takes it")
            elif row.get("refused"):
                print(f"  not accepted: {row['refused']}", file=sys.stderr)
            elif not row["diff_cut"]:
                print(
                    f"  `jarvis plugins review {row['name']} --accept {row['waiting'][:12]}` "
                    "takes it at the next update"
                )


def _review(args: Namespace, cfg: config.Config, launch: Launch) -> int:
    if not cfg.plugins.enabled:
        print("No plugin is enabled, so there is nothing to review.")
        args.plugin_reviews = []
        return 0
    try:
        rows = review(
            cfg, launch, AuditLog(paths.audit_file()), only=args.target, accept=args.accept or ""
        )
    except UsageError as error:
        print(f"jarvis: {error}", file=sys.stderr)
        return 2
    except PluginError as error:
        print(f"jarvis: {error}", file=sys.stderr)
        return 1
    args.plugin_reviews = rows
    if not rows:
        print("No plugin repository is downloaded yet; `jarvis plugins update` downloads them.")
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
    return f" (Downloaded marketplaces: {', '.join(fetched)}.)" if fetched else ""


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
                held = ", ".join(entry.name for entry in market.entries) or "none"
                msg = f"marketplace {called} lists no plugin {name} (it lists: {held})"
                raise PluginError(msg + _fetched(fetched))
            return spec, market, entry, fetched
    msg = f"no marketplace named {called} is set under [plugins] in config.toml"
    raise PluginError(msg + "".join(f"; {failure}" for failure in failures) + _fetched(fetched))


def _fetch_for(
    cfg: config.Config, ref: str, git: Git, audit: AuditLog
) -> tuple[str, plugins.Marketplace, plugins.Entry, list[str]]:
    """Download what installing `ref` needs: its marketplace and, if apart, its repository.

    Raises:
        PluginError: it could not be found or downloaded.
    """
    with _locked():
        spec, market, entry, fetched = _find(cfg, ref, git, audit)
        if entry.source.url:
            folder = plugins.plugins_root(cfg.data_dir).joinpath(
                *plugins.plugin_parts(spec, entry.source)
            )
            change = _bring(git, ref, folder, entry.source.url)
            if change.action == "failed":
                raise PluginError(change.error)
        audit.record("plugin", name=ref, result="installed")
    return spec, market, entry, fetched


def _install(ref: str, cfg: config.Config, launch: Launch) -> int:
    try:
        spec, market, entry, fetched = _fetch_for(
            cfg, ref, Git(launch), AuditLog(paths.audit_file())
        )
    except PluginError as error:
        print(f"jarvis: {error}", file=sys.stderr)
        return 1
    if fetched:
        print(f"Downloaded marketplaces: {', '.join(fetched)}.")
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
    print(f"{ref} is enabled: {len(held)} skills ({', '.join(held) or 'none'}).")
    ignored = plugins.ignored_parts(
        plugins.plugins_root(cfg.data_dir), plugins.plugin_parts(spec, entry.source)
    )
    if ignored:
        print(f"Never used or run: {', '.join(ignored)}.")
    print(
        "Its text reaches the model only when it reads a skill; to put one in every request add "
        f"it under [plugins.always_on] in config.toml. {market.name} is kept up to date by "
        "`jarvis update --apply` and `jarvis plugins update`."
    )
    return 0


def _uninstall(ref: str, cfg: config.Config) -> int:
    if ref not in cfg.plugins.enabled:
        print(f"jarvis: {ref} is not enabled", file=sys.stderr)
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
    AuditLog(paths.audit_file()).record("plugin", name=ref, result="uninstalled")
    print(f"{ref} is disabled; its skills are gone from the next chat window or `jarvis restart`.")
    return 0


def _change_plugin(args: Namespace, cfg: config.Config, launch: Launch) -> int:
    """Run `jarvis plugins install` or `uninstall`."""
    if not args.target or not _REF.fullmatch(args.target):
        print(f"jarvis: {args.action} takes PLUGIN@MARKETPLACE", file=sys.stderr)
        return 2
    if args.action == "install":
        return _install(args.target, cfg, launch)
    return _uninstall(args.target, cfg)


def command(args: Namespace, launch: Launch) -> int:
    """Run `jarvis plugins`: list, install, uninstall, update or review."""
    cfg = config.load()
    if args.accept is not None and args.action != "review":
        print("jarvis: --accept belongs to `jarvis plugins review`", file=sys.stderr)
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
    """Return `jarvis doctor`'s notes on plugins: commits, failed updates and skills left out."""
    if not cfg.plugins.enabled:
        return []
    git = Git(launch)
    notes: list[str] = []
    for row in _inventory(cfg, git):
        if row["downloaded"] and row.get("commit"):
            notes.append(
                f"note plugin marketplace {row['name']}: {row['commit'][:12]} of {row['date'][:10]}"
            )
        last = last_event(paths.audit_file(), "plugin", name=row["source"])
        if last and last.get("result") == "failed":
            notes.append(
                f"note plugin {row['source']} could not be updated at {last.get('ts')}: "
                f"{last.get('error', 'unknown')}"
            )
    root = plugins.plugins_root(cfg.data_dir)
    for name, _folder, _url, _market in _wanted(cfg.plugins, root):
        last = last_event(paths.audit_file(), "plugin", name=name)
        if last and last.get("result") == "held":
            notes.append(
                f"note plugin {name}: commit {str(last.get('after'))[:12]} is held until "
                f"{last.get('until')}; `jarvis plugins review` shows what changed"
            )
    notes.append(
        "note plugin updates: "
        + (
            "with jarvis update --apply"
            if cfg.plugins.auto_update
            else "only jarvis plugins update"
        )
    )
    return [*notes, *plugins.doctor_notes(cfg.plugins, cfg.data_dir)]
