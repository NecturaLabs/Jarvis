"""Update the installed checkout and its locked environment as one service operation."""

import contextlib
import fcntl
import os
import re
import shutil
import sys
import time
import tomllib
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from jarvis import config, paths
from jarvis.audit import AuditLog, last_event
from jarvis.files import write_atomic, write_atomic_bytes
from jarvis_host import hostprogram, installed, modes, ramguard, services, strataupdate

if TYPE_CHECKING:
    from argparse import Namespace
    from collections.abc import Callable, Generator, Mapping

    type BeforeApply = Callable[[config.Config, AuditLog], None]

TIMER = "jarvis-update.timer"
JOB = "jarvis-update.service"
TIMER_ENV = "JARVIS_UPDATE_TIMER"
UV_ENV = "JARVIS_UPDATE_UV"
BUSY = 75
GIT_S = 120
SYNC_S = 900
SYSTEMCTL_S = 120
HEALTH_S = 60
WAIT_S = 30
BUILD_S = 1800

_TIMER_TEXT = """\
[Unit]
Description=Check for and apply Jarvis updates daily
[Timer]
OnCalendar=daily
RandomizedDelaySec=2h
Persistent=true
[Install]
WantedBy=timers.target
"""
_WORKER = "from jarvis_host.cli import finish_update; raise SystemExit(finish_update())"


class UpdateError(Exception):
    """An update step that could not complete."""


class BusyError(UpdateError):
    """An update or a request is already in progress."""


class NotRunningError(UpdateError):
    """A service that ran before the update is not running, or not answering, after it."""


# These variables can redirect Git to another checkout or rewrite its view of ancestry.
_GIT_CONTEXT = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_GRAFT_FILE",
    "GIT_SHALLOW_FILE",
    "GIT_REPLACE_REF_BASE",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
}


class Finished(Protocol):
    """What a program the update started left behind."""

    @property
    def returncode(self) -> int:
        """Its exit status."""
        ...

    @property
    def stdout(self) -> str:
        """What it wrote to its output, unless it was shown."""
        ...

    @property
    def stderr(self) -> str:
        """What it wrote to its errors, unless they were shown."""
        ...


class Launch(Protocol):
    """Starts one program and waits for it (`jarvis_host.cli` gives the one used).

    It raises `UpdateError` when the program runs past `timeout`.
    """

    def __call__(  # ruff: ignore[too-many-parameters] - the launcher's own keyword options
        self,
        args: tuple[str, ...],
        *,
        cwd: Path,
        timeout: float,
        env: Mapping[str, str],
        show: bool,
        abort_when: Callable[[], bool] | None = None,
    ) -> Finished:
        """Run `args` in `cwd` with exactly `env`; with `show`, its output goes to the terminal.

        With `abort_when`, it is asked about twice a second and the program is stopped, and
        `UpdateError` raised, once it says yes.
        """
        ...


# Programs are started from the CLI, the launcher for its own commands (AGENTS.md, Boundaries).
_LAUNCH: ContextVar[Launch] = ContextVar("jarvis_update_launch")


def _run(args: tuple[str, ...], *, cwd: Path, timeout: float, show: bool = False) -> Finished:
    env = {key: value for key, value in os.environ.items() if key not in _GIT_CONTEXT}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_REPLACE_OBJECTS="1",
        UV_PROJECT_ENVIRONMENT=str(cwd / ".venv"),
    )
    try:
        launch = _LAUNCH.get()
    except LookupError:
        msg = "updates run only through the jarvisctl command"
        raise UpdateError(msg) from None
    return launch(args, cwd=cwd, timeout=timeout, env=env, show=show)


def _git(root: Path, *args: str) -> Finished:
    return _run(("git", *args), cwd=root, timeout=GIT_S)


def _read_git(root: Path, *args: str) -> str:
    done = _git(root, *args)
    if done.returncode:
        msg = f"Git could not read the checkout ({args[0]})"
        raise UpdateError(msg)
    return done.stdout.strip()


def _version_at(root: Path, revision: str) -> str | None:
    """The project version `pyproject.toml` names at `revision`, or None when it names none."""
    done = _git(root, "show", f"{revision}:pyproject.toml")
    if done.returncode:
        return None
    try:
        version = tomllib.loads(done.stdout)["project"]["version"]
    except tomllib.TOMLDecodeError, KeyError:
        return None
    return version if isinstance(version, str) else None


def _version_line(root: Path, before: str, target: str) -> str | None:
    """`version 0.1.0 → 0.2.0`, or `version 0.1.0 (unchanged)`; None when either side names none."""
    old, new = _version_at(root, before), _version_at(root, target)
    if old is None or new is None:
        return None
    return f"version {old} → {new}" if old != new else f"version {old} (unchanged)"


def _root() -> Path:
    venv = Path(sys.prefix)
    root = venv.parent
    if venv.name != ".venv" or not (root / ".git").exists():
        msg = "run update from the Jarvis checkout's .venv/bin/jarvisctl"
        raise UpdateError(msg)
    return root.resolve()


@dataclass(frozen=True, slots=True)
class Checkout:
    """The checked-out release branch and its configured upstream."""

    root: Path
    branch: str
    remote: str

    @classmethod
    def installed(cls, branch: str) -> Checkout:
        """Locate the installed checkout and require the requested branch to track itself.

        Raises:
            UpdateError: The checkout does not track the configured upstream.
        """
        root = _root()
        ref = f"refs/heads/{branch}"
        if _git(root, "check-ref-format", ref).returncode:
            msg = "set update.branch to a valid Git branch name"
            raise UpdateError(msg)
        current = _git(root, "symbolic-ref", "--quiet", "HEAD")
        if current.returncode or current.stdout.strip() != ref:
            msg = f"checkout is not on the configured branch {branch}; switch it yourself"
            raise UpdateError(msg)
        remote = _git(root, "config", "--get", f"branch.{branch}.remote").stdout.strip()
        upstream = _git(root, "config", "--get", f"branch.{branch}.merge").stdout.strip()
        if (
            upstream != ref
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", remote)
            or _git(root, "remote", "get-url", remote).returncode
        ):
            msg = f"set {branch} to track the same branch on a named Git remote"
            raise UpdateError(msg)
        return cls(root, branch, remote)

    @property
    def remote_ref(self) -> str:
        """Where Git records the tip of the release branch."""
        return f"refs/remotes/{self.remote}/{self.branch}"

    def clean_head(self) -> str:
        """Return HEAD after checking there are no tracked edits or untracked files.

        Raises:
            UpdateError: The checkout has local edits.
        """
        if _read_git(self.root, "status", "--porcelain", "--untracked-files=all"):
            msg = "checkout is dirty; commit or move your changes before updating"
            raise UpdateError(msg)
        return _read_git(self.root, "rev-parse", "--verify", "HEAD")

    def fetch(self) -> str:
        """Fetch exactly the configured upstream branch, without tags or submodules.

        Raises:
            UpdateError: The remote branch could not be fetched.
        """
        fetched = _git(
            self.root,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-auto-maintenance",
            "--no-write-fetch-head",
            "--refmap=",
            self.remote,
            f"+refs/heads/{self.branch}:{self.remote_ref}",
        )
        if fetched.returncode:
            msg = f"could not fetch {self.remote}/{self.branch}; check its URL and connection"
            raise UpdateError(msg)
        return _read_git(self.root, "rev-parse", "--verify", f"{self.remote_ref}^{{commit}}")

    def fast_forward(self, before: str, target: str) -> None:
        """Require a forward-only update path.

        Raises:
            UpdateError: The checkout has commits absent from the remote branch.
        """
        if _git(self.root, "merge-base", "--is-ancestor", before, target).returncode:
            msg = "the checkout is ahead of or diverged from the remote; fast-forwards only"
            raise UpdateError(msg)


@contextlib.contextmanager
def _locked() -> Generator[None]:
    path = paths.state_dir() / "update.lock"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            msg = "another update is in progress"
            raise BusyError(msg) from exc
        yield
    finally:
        os.close(fd)


def _checked(root: Path, argv: tuple[str, ...], phase: str, timeout: float) -> None:
    result = _run(argv, cwd=root, timeout=timeout)
    if result.returncode:
        for output in (result.stdout, result.stderr):
            if output:
                print(output.rstrip(), file=sys.stderr)
        raise UpdateError(phase)


def _systemctl(root: Path, *args: str) -> None:
    _checked(root, ("systemctl", "--user", *args), f"systemd could not {args[0]}", SYSTEMCTL_S)


def _unit_state(root: Path, unit: str) -> str:
    result = _run(
        ("systemctl", "--user", "show", "--property=ActiveState", "--value", unit),
        cwd=root,
        timeout=SYSTEMCTL_S,
    )
    state = result.stdout.strip()
    if result.returncode or state not in {"active", "inactive", "failed"}:
        msg = f"could not establish whether {unit} is running (try again once services settle)"
        raise UpdateError(msg)
    return state


def _uv() -> str:
    found = os.environ.get(UV_ENV) if os.environ.get(TIMER_ENV) == "1" else shutil.which("uv")
    if found is None:
        candidate = Path.home() / ".local" / "bin" / "uv"
        if os.access(candidate, os.X_OK):
            return str(candidate)
        msg = "uv is missing; install it with sudo pacman -S uv"
        raise UpdateError(msg)
    return str(Path(found).absolute())


def _sync(root: Path, uv: str) -> None:
    _checked(root, (uv, "sync", "--locked"), "uv sync --locked failed", SYNC_S)


def _worker(root: Path, phase: str, *options: str) -> None:
    python = root / ".venv" / "bin" / "python"
    _checked(
        root,
        (str(python), "-c", _WORKER, phase, *options),
        f"updated Jarvis failed its {phase} check",
        HEALTH_S,
    )


def wait_for[T](check: Callable[[], T | None]) -> T | None:
    """Poll a read-only service check until it returns a value or startup times out."""
    until = time.monotonic() + WAIT_S
    while (found := check()) is None and time.monotonic() < until:
        time.sleep(0.25)
    return found


@dataclass(frozen=True, slots=True)
class SavedFile:
    """Contents of one generated file at the start of the update."""

    path: Path
    contents: bytes | None

    @classmethod
    def read(cls, path: Path) -> SavedFile:
        """Read the old file, or note that it was absent."""
        try:
            return cls(path, path.read_bytes())
        except FileNotFoundError:
            return cls(path, None)

    def changed(self) -> bool:
        """Whether another operation has written different contents."""
        return self.contents != self.read(self.path).contents

    def restore(self) -> None:
        """Put the original contents back if the file changed."""
        if self.changed():
            if self.contents is None:
                self.path.unlink(missing_ok=True)
            else:
                write_atomic_bytes(self.path, self.contents)


_ERROR = (UpdateError, config.ConfigError, OSError)


def no_room_for_the_model() -> bool:
    """Say why the model server is not restarted, and return True, when its model would not fit.

    The restart of an update reloads the model. The server that runs keeps what it loaded: it
    holds memory a restart gives back, which counts as free here, and the files an update wrote
    reach it with the next `jarvisctl restart`. Without a local server or a readable config, nothing
    is refused.
    """
    try:
        cfg = config.load()
        if cfg.strata.mode != "local":
            return False
        why = ramguard.reload_reason(modes.effective(cfg, modes.current()), "update")
    except config.ConfigError, OSError:
        return False
    if why:
        print(
            f"jarvisctl update: the model server was not restarted, so it keeps running what it "
            f"loaded. {why} Run jarvisctl restart when there is room.",
            file=sys.stderr,
        )
    return bool(why)


class Apply:
    """Keep enough state to restore the prior checkout, files and services on failure."""

    def __init__(
        self, checkout: Checkout, before: str, target: str, *, remote: bool = False
    ) -> None:
        """Capture the current revision, generated files and running services.

        `remote` is a client of a model server on another machine: it waits for none here.
        """
        super().__init__()
        self.remote = remote
        self.checkout = checkout
        self.before = before
        self.target = target
        self.root = checkout.root
        self.uv = _uv()
        self.voice = _unit_state(self.root, services.JARVIS_UNIT) == "active"
        self.strata = _unit_state(self.root, services.STRATA_UNIT) == "active"
        unit_dir = services.unit_dir()
        self.profile = SavedFile.read(services.strata_profile_file())
        self.strata_unit = SavedFile.read(unit_dir / services.STRATA_UNIT)
        self.voice_unit = SavedFile.read(unit_dir / services.JARVIS_UNIT)
        self.speech_unit = SavedFile.read(unit_dir / services.SPEECH_UNIT)
        self.started_voice = False

    def apply(self) -> None:
        """Install and validate the forward update, preserving which services were running."""
        if self.voice:
            _systemctl(self.root, "stop", services.JARVIS_UNIT)
        _checked(
            self.root,
            ("git", "merge", "--ff-only", "--no-overwrite-ignore", self.target),
            "Git could not fast-forward the checkout",
            GIT_S,
        )
        _sync(self.root, self.uv)
        _worker(self.root, "health")
        reload_strata = self.strata and self._strata_stale() and not no_room_for_the_model()
        if self._units_changed() or reload_strata:
            _systemctl(self.root, "daemon-reload")
        if reload_strata:
            _systemctl(self.root, "restart", services.STRATA_UNIT)
        self._start_voice()
        self._ensure_ready()

    def _units_changed(self) -> bool:
        units = (self.strata_unit, self.voice_unit, self.speech_unit)
        return any(unit.changed() for unit in units)

    def _strata_stale(self) -> bool:
        if self.profile.changed() or self.strata_unit.changed():
            return True
        stamp = _run(
            (
                "systemctl",
                "--user",
                "show",
                services.STRATA_UNIT,
                "-p",
                "ActiveEnterTimestamp",
                "--timestamp=us+utc",
                "--value",
            ),
            cwd=self.root,
            timeout=SYSTEMCTL_S,
        )
        started = services.parse_systemd_time(stamp.stdout) if not stamp.returncode else None
        return started is not None and services.strata_changed_since(started)

    def _ensure_ready(self) -> None:
        ready = [
            name
            for name, on in (
                ("strata", not self.remote and (self.strata or self.voice)),
                ("voice", self.voice),
            )
            if on
        ]
        if ready:
            _worker(self.root, "ready", *ready)

    def _start_voice(self) -> None:
        if (services.unit_dir() / services.SPEECH_UNIT).is_file():
            # The web chat may keep it running with the code of before.
            _systemctl(self.root, "try-restart", services.SPEECH_UNIT)
        if self.voice:
            if _unit_state(self.root, services.JARVIS_UNIT) == "failed":
                _systemctl(self.root, "reset-failed", services.JARVIS_UNIT)
            self.started_voice = True
            _systemctl(self.root, "start", services.JARVIS_UNIT)

    def restore(self) -> None:
        """Restore the old checkout and environment without discarding intervening edits.

        A failed sync of the old environment does not keep the services the update stopped from
        starting again: each is tried, and the sync failure is reported with any start failure.

        When the update stopped before it moved HEAD or wrote a generated file (a merge an edit
        blocked, say), there is nothing to undo in the checkout, so a dirty or changed checkout
        cannot keep the services it stopped from coming back.

        Raises:
            UpdateError: The checkout changed or the update could not be undone.
        """
        if self._unmoved():
            self._restore_services()
            return
        if Checkout.installed(self.checkout.branch) != self.checkout:
            msg = "the configured remote changed during the update"
            raise UpdateError(msg)
        head = self.checkout.clean_head()
        if head not in {self.before, self.target}:
            msg = "HEAD changed during the update; restore the previous commit manually"
            raise UpdateError(msg)
        if self.started_voice:
            _systemctl(self.root, "stop", services.JARVIS_UNIT)
        failed: UpdateError | None = None
        if head == self.target:
            _checked(
                self.root,
                ("git", "reset", "--keep", self.before),
                "Git could not restore the previous commit",
                GIT_S,
            )
            try:
                _sync(self.root, self.uv)
            except _ERROR as exc:
                failed = exc if isinstance(exc, UpdateError) else UpdateError(str(exc))
        try:
            self._restore_services()
        except _ERROR as exc:
            if failed is None:
                raise
            msg = f"{failed}; {exc}"
            raise UpdateError(msg) from exc
        if failed is not None:
            raise failed

    def _unmoved(self) -> bool:
        """Whether HEAD is still where it was and no generated file has been rewritten."""
        try:
            head = _read_git(self.root, "rev-parse", "--verify", "HEAD")
        except UpdateError:
            return False
        return head == self.before and not (self.profile.changed() or self._units_changed())

    def _restore_services(self) -> None:
        """Put the generated files back and the services as they were before the update.

        The unit comes back as the old version wrote it, with no memory check (the check belongs
        to the new version), and a restart here only reads back a model the server held before
        the update, so no memory check is made for it either.
        """
        units_changed = self._units_changed()
        strata_changed = self.profile.changed() or self.strata_unit.changed()
        for saved in (self.profile, self.strata_unit, self.voice_unit, self.speech_unit):
            saved.restore()
        if units_changed:
            _systemctl(self.root, "daemon-reload")
        if self.strata:
            state = _unit_state(self.root, services.STRATA_UNIT)
            if state == "failed":
                _systemctl(self.root, "reset-failed", services.STRATA_UNIT)
            if strata_changed or state != "active":
                _systemctl(self.root, "restart", services.STRATA_UNIT)
        elif self.started_voice and _unit_state(self.root, services.STRATA_UNIT) == "active":
            _systemctl(self.root, "stop", services.STRATA_UNIT)
        self._start_voice()
        self._ensure_ready()


def _apply(
    checkout: Checkout, before: str, target: str, audit: AuditLog, *, remote: bool = False
) -> int:
    with modes.locked(), modes.nobody_answering() as free, modes.voice_idle() as idle:
        if not free or not idle:
            msg = "Jarvis is handling a request; try the update again when it is idle"
            raise BusyError(msg)
        if Checkout.installed(checkout.branch) != checkout or checkout.clean_head() != before:
            msg = "the checkout changed while fetching; run the update check again"
            raise UpdateError(msg)
        action = Apply(checkout, before, target, remote=remote)
        try:
            action.apply()
        except (*_ERROR, KeyboardInterrupt) as exc:
            print(f"jarvis: update failed ({str(exc) or 'interrupted'})", file=sys.stderr)
            try:
                action.restore()
            except _ERROR as restore:
                print(
                    f"jarvis: rollback failed ({restore}); previous commit was {before}",
                    file=sys.stderr,
                )
                audit.record(
                    "update",
                    result="rollback failed",
                    before=before,
                    target=target,
                    error=str(restore)[:200],
                )
            else:
                print(f"jarvis: restored {before[:12]}", file=sys.stderr)
                audit.record("update", result="rolled back", before=before, target=target)
            return 1
    print(f"jarvis: updated {before[:12]} to {target[:12]}")
    audit.record("update", result="applied", before=before, target=target)
    return 0


def _programs_step(root: Path, audit: AuditLog, *, quiet: bool) -> None:
    """Have the updated Jarvis build its Rust programs (`build_host_programs`).

    Only its own code knows what they are built from now. The services run again by this time, and
    Python does the programs' work until they are built, so nothing here fails an update.
    """
    python = str(root / ".venv" / "bin" / "python")
    phase = ("programs", *(("--quiet",) if quiet else ()))
    try:
        done = _run(
            (python, "-c", _WORKER, *phase), cwd=root, timeout=2 * BUILD_S + HEALTH_S, show=True
        )
        why = "the updated Jarvis could not check them" if done.returncode else ""
    except (*_ERROR, KeyboardInterrupt) as exc:
        why = str(exc) or "interrupted"
    if why:
        _not_built(why, audit)


def _not_built(why: str, audit: AuditLog) -> None:
    print(
        f"jarvis: the Rust programs are not built ({why}). Python does their work.",
        file=sys.stderr,
    )
    audit.record("host-programs", result="not built", error=why[:200])


def _is_behind(root: Path, workspace: hostprogram.Workspace) -> bool:
    known = (root / workspace.folder / "Cargo.toml").is_file()
    return known and bool(hostprogram.outdated(root, workspace))


def _built(root: Path, workspace: hostprogram.Workspace, cargo: str) -> list[str]:
    """Build the programs of `workspace`, and return those that are still not current."""
    folder = root / workspace.folder
    build = ("build", "--release", "--locked", "--manifest-path", str(folder / "Cargo.toml"))
    package = ("--package", workspace.package) if workspace.package else ()
    # The target folder is named because the settings of Cargo can move it.
    where = ("--target-dir", str(folder / "target"))
    _checked(
        root, ("nice", "-n", "19", cargo, *build, *package, *where), "cargo build failed", BUILD_S
    )
    return hostprogram.outdated(root, workspace)


def build_host_programs(root: Path, launch: Launch, audit: AuditLog, *, quiet: bool) -> None:
    """Build the Rust programs of `root` that are not built from the sources it has now.

    Without Cargo, or when the build fails, it says that Python goes on doing their work.
    """
    behind = [one for one in (hostprogram.HOST, hostprogram.ENGINE) if _is_behind(root, one)]
    if not behind:
        return
    cargo = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
    if not os.access(cargo, os.X_OK):
        if not quiet:
            print(
                "jarvis: the Rust programs are not built: there is no cargo. "
                "Python does their work."
            )
        return
    print("jarvis: building the Rust programs with cargo, which can take some minutes", flush=True)
    token = _LAUNCH.set(launch)
    try:
        left = [name for one in behind for name in _built(root, one, cargo)]
        why = f"cargo built no current {' and '.join(left)}" if left else ""
    except _ERROR as exc:
        why = str(exc)
    finally:
        _LAUNCH.reset(token)
    if why:
        _not_built(why, audit)
        return
    print("jarvis: built the Rust programs. Jarvis Web takes its own when it starts again.")
    audit.record("host-programs", result="built")


def _strata_step(cfg: config.Config, audit: AuditLog, args: Namespace) -> None:
    """Update Strata with `--apply`, else say whether it is behind (unless `--quiet`)."""
    if args.apply:
        _update_strata(cfg, audit, quiet=args.quiet)
    elif not args.quiet:
        _show_strata(cfg)


def _show_strata(cfg: config.Config) -> None:
    """Say whether the local Strata is behind, for `jarvisctl update` without `--apply`."""
    if not strataupdate.installed(cfg):
        return
    try:
        versions = strataupdate.check(cfg, _LAUNCH.get())
    except (strataupdate.StrataUpdateError, UpdateError) as exc:
        print(f"jarvis: Strata update check failed ({exc})", file=sys.stderr)
        return
    if versions.behind:
        print(f"jarvis: Strata {versions.describe()} (jarvisctl update --apply installs it)")
    else:
        print(f"jarvis: Strata up to date ({versions.describe()})")


def _update_strata(cfg: config.Config, audit: AuditLog, *, quiet: bool) -> None:
    """Bring the local Strata up to date and remove the versions it replaced (ADR 0032).

    The model server and the voice loop are stopped only while Strata installs a newer version,
    and only when no request is being handled; each comes back as it was. Old versions nothing
    runs from are removed at every apply. A failure is said and recorded, and the rest of the
    update goes ahead.

    Raises:
        BusyError: a request is in flight, which holds the whole update off.
    """
    if not strataupdate.installed(cfg):
        return
    launch = _LAUNCH.get()
    try:
        versions = strataupdate.check(cfg, launch)
        result = _install_strata(cfg, launch) if versions.behind else None
        removed = strataupdate.remove_old(cfg, launch, result.unproven if result else frozenset())
        if removed:
            services.write_strata_profile(modes.effective(cfg, modes.current()))
    except BusyError:
        raise
    except NotRunningError as exc:
        print(f"jarvis: Strata installed, but {exc}; the old versions stay", file=sys.stderr)
        audit.record("strata-update", result="not running", error=str(exc)[:200])
        return
    except strataupdate.NoRoomError as exc:
        print(f"jarvis: Strata update waits for free memory. {exc}", file=sys.stderr)
        audit.record("strata-update", result="waiting", error=str(exc)[:200])
        return
    except (strataupdate.StrataUpdateError, services.StrataSetupError, *_ERROR) as exc:
        print(f"jarvis: Strata not updated ({exc})", file=sys.stderr)
        audit.record("strata-update", result="failed", error=str(exc)[:200])
        return
    if result is not None and result.changed:
        print(f"jarvis: Strata updated ({versions.describe()})")
        audit.record("strata-update", result="applied", versions=versions.describe())
    elif not quiet:
        print(f"jarvis: Strata up to date ({versions.describe()})")
    if removed:
        print(f"jarvis: removed old Strata versions: {', '.join(removed)}")
        audit.record("strata-update", result="removed", removed=removed)


def _install_strata(cfg: config.Config, launch: Launch) -> strataupdate.Result:
    """Run `strata update` with Jarvis's services stopped, then start the ones that ran.

    The served profile is written again first, so the server starts on the new version's files.
    Each service that ran is started on its own, and the install counts only once the model
    server answers (a start the unit's memory check skips still exits 0).

    The model the test start loads must fit in the free memory (`strataupdate.require_room`): it is
    checked before anything stops, and again once the services are down, right before Strata
    starts. Without room it raises `strataupdate.NoRoomError`, and the update waits for the next
    apply.

    Raises:
        BusyError: Jarvis is handling a request.
        NotRunningError: a service that ran did not start again or does not answer.
    """
    root = Path.home()
    checkout = _root()  # the updated Jarvis's ready check runs from there
    with modes.locked(), modes.nobody_answering() as free, modes.voice_idle() as idle:
        if not free or not idle:
            msg = "Jarvis is handling a request; try the update again when it is idle"
            raise BusyError(msg)
        voice = _unit_state(root, services.JARVIS_UNIT) == "active"
        strata = _unit_state(root, services.STRATA_UNIT) == "active"
        strataupdate.require_room(cfg, "strata update")
        try:
            if voice:
                _systemctl(root, "stop", services.JARVIS_UNIT)
            if strata:
                _systemctl(root, "stop", services.STRATA_UNIT)
            strataupdate.require_room(cfg, "strata update test start")
            result = strataupdate.update(cfg, launch)
            if result.changed:
                services.write_strata_profile(modes.effective(cfg, modes.current()))
        finally:
            started = _start_again(root, strata=strata, voice=voice)
        if not started:
            msg = "a service that ran before the update did not start again"
            raise NotRunningError(msg)
        _answers(checkout, strata=strata, voice=voice)
        return result


def _start_again(root: Path, *, strata: bool, voice: bool) -> bool:
    """Start the services that ran, each on its own, so one that fails does not hold back the other.

    Return whether every start went through; each failure is said on stderr.
    """
    started = True
    for unit, ran in ((services.STRATA_UNIT, strata), (services.JARVIS_UNIT, voice)):
        if not ran:
            continue
        try:
            _systemctl(root, "start", unit)
        except UpdateError as exc:
            print(f"jarvis: {unit} did not start again ({exc})", file=sys.stderr)
            started = False
    return started


def _answers(checkout: Path, *, strata: bool, voice: bool) -> None:
    """Wait until the model server (and the voice service, if it ran) answers.

    A started unit can still be skipped by its memory check, so `systemctl start` is no proof.

    Raises:
        NotRunningError: a service that ran does not answer.
    """
    if not (strata or voice):
        return
    try:
        _worker(checkout, "ready", "strata", *(["voice"] if voice else []))
    except UpdateError as exc:
        msg = "the model server or the voice service does not answer (jarvisctl doctor says why)"
        raise NotRunningError(msg) from exc


def _timer(cfg: config.Config, *, on: bool) -> None:
    directory = services.unit_dir()
    timer, job = directory / TIMER, directory / JOB
    if on:
        root = Checkout.installed(cfg.update.branch).root
        exe = services.exec_program(str(root / ".venv" / "bin" / "jarvisctl"))
        uv = services.environment_line(UV_ENV, _uv())
        job_text = f"""\
[Unit]
Description=Update Jarvis when idle
[Service]
Type=oneshot
Environment={TIMER_ENV}=1
{services.xdg_environment()}{uv}
ExecStart={exe} update --apply --quiet
SuccessExitStatus={BUSY}
"""
        write_atomic(job, job_text)
        write_atomic(timer, _TIMER_TEXT)
        _recorded(installed.record, units=(TIMER, JOB))
        _systemctl(root, "daemon-reload")
        _systemctl(root, "enable", "--now", TIMER)
    elif timer.exists() or job.exists() or cfg.update.auto:
        root = Path.home()
        if timer.exists():
            _systemctl(root, "disable", "--now", TIMER)
        timer.unlink(missing_ok=True)
        job.unlink(missing_ok=True)
        _recorded(installed.drop_units, TIMER, JOB)
        _systemctl(root, "daemon-reload")
    saved = config.load()
    config.save(
        saved.model_copy(update={"update": saved.update.model_copy(update={"auto": on})}),
        base=saved,
    )


def _recorded(change: Callable[..., None], *args: object, **kwargs: object) -> None:
    """Change the install record; one that cannot be written is said, not a failed update."""
    try:
        change(*args, **kwargs)
    except OSError as exc:
        print(f"jarvis: the install record could not be written: {exc}", file=sys.stderr)


def command(args: Namespace, launch: Launch, before_apply: BeforeApply | None = None) -> int:
    """Check for updates, apply one, or manage the automatic update timer.

    Every program it needs (git, uv, systemctl, the updated Jarvis) is started by `launch`.
    `before_apply` runs first when an update is applied (the plugins', which `jarvis_host.cli`
    gives).
    """
    token = _LAUNCH.set(launch)
    try:
        return _logged(args, before_apply)
    finally:
        _LAUNCH.reset(token)


def _logged(args: Namespace, before_apply: BeforeApply | None) -> int:
    audit = AuditLog(paths.audit_file())
    try:
        with _locked():
            return _command(args, audit, before_apply)
    except BusyError as exc:
        if not args.quiet:
            print(f"jarvis: {exc}", file=sys.stderr)
        audit.record("update", result="busy")
        return BUSY
    except _ERROR as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        audit.record("update", result="refused")
        return 1


def _command(args: Namespace, audit: AuditLog, before_apply: BeforeApply | None) -> int:
    cfg = config.load()
    if args.auto is not None:
        _timer(cfg, on=args.auto == "on")
        audit.record("update", result=f"auto {args.auto}")
        if not args.quiet:
            print(f"jarvis: automatic updates {args.auto}")
        return 0
    if os.environ.get(TIMER_ENV) == "1" and not cfg.update.auto:
        audit.record("update", result="auto disabled")
        return 0
    if args.apply and before_apply is not None:
        before_apply(cfg, audit)  # before Jarvis's own update, whose restart then reads its result
    _strata_step(cfg, audit, args)
    code = _jarvis_step(cfg, audit, args)
    if args.apply and not code:  # also with nothing to pull: after a pull by hand or a failed build
        _programs_step(_root(), audit, quiet=args.quiet)
    return code


def _jarvis_step(cfg: config.Config, audit: AuditLog, args: Namespace) -> int:
    """Update Jarvis itself with `--apply`, else say what an update would bring."""
    checkout = Checkout.installed(cfg.update.branch)
    before = checkout.clean_head()
    target = checkout.fetch()
    checkout.fast_forward(before, target)
    if before == target:
        if not args.quiet:
            print(f"jarvis: up to date at {before[:12]}")
        audit.record("update", result="up to date", before=before)
        return 0
    if not args.quiet:
        print(f"jarvis: {checkout.remote}/{checkout.branch} {before[:12]} → {target[:12]}")
        if version := _version_line(checkout.root, before, target):
            print(f"jarvis: {version}")
        print(_read_git(checkout.root, "log", "--oneline", f"{before}..{target}"))
        print(_read_git(checkout.root, "diff", "--stat", before, target))
    if args.apply:
        return _apply(checkout, before, target, audit, remote=cfg.strata.mode == "remote")
    audit.record("update", result="available", before=before, target=target)
    return 0


def _available(cfg: config.Config) -> str:
    try:
        checkout = Checkout.installed(cfg.update.branch)
        before = _read_git(checkout.root, "rev-parse", "HEAD")
        known = _read_git(checkout.root, "rev-parse", "--verify", checkout.remote_ref)
        checkout.fast_forward(before, known)
    except _ERROR as exc:
        return f"unknown ({exc})"
    return "up to date as of the last fetch" if before == known else f"yes ({known[:12]})"


def _last_result() -> str:
    row = last_event(paths.audit_file(), "update")
    return (
        f"{row.get('result', 'unknown')} ({row.get('ts', 'unknown time')})"
        if row
        else "none recorded"
    )


def doctor_notes(cfg: config.Config, launch: Launch) -> list[str]:
    """Report cached update availability, the opt-in flag, the most recent audit result and Strata.

    Jarvis's own availability comes from the last fetch; Strata's from its update feed.
    """
    token = _LAUNCH.set(launch)
    try:
        available = _available(cfg)
    finally:
        _LAUNCH.reset(token)
    state = "off"
    if cfg.update.auto:
        state = (
            "on"
            if (services.unit_dir() / TIMER).is_file()
            else "on (run jarvisctl update --auto on to install timer)"
        )
    return [
        f"note update available: {available}",
        f"note automatic updates: {state}",
        f"note last update result: {_last_result()}",
        *strata_notes(cfg, launch),
    ]


def strata_notes(cfg: config.Config, launch: Launch) -> list[str]:
    """Say whether the local Strata is behind, for `jarvisctl doctor` (none for a remote client)."""
    try:
        return strataupdate.doctor_notes(cfg, launch)
    except UpdateError as exc:  # the launcher stopped the check at its timeout
        return [f"note Strata update check failed: {exc}"]
