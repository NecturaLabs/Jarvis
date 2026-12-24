"""Update the installed checkout and its locked environment as one service operation."""

import contextlib
import fcntl
import os
import re
import shutil
import signal
import sys
import time
import tomllib
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol

from jarvis import config, contract, paths
from jarvis.audit import AuditLog, last_event
from jarvis.files import write_atomic, write_atomic_bytes
from jarvis_host import (
    hostprogram,
    installed,
    modes,
    programbuilds,
    ramguard,
    services,
    strataupdate,
    unfinished,
)

if TYPE_CHECKING:
    from argparse import Namespace
    from collections.abc import Callable, Collection, Generator, Mapping

    type BeforeApply = Callable[[config.Config, AuditLog], None]

_OWN: Final[dict[str, Any]] = contract.UPDATES["own"]
GIT_S: Final[int] = _OWN["git_s"]
SYNC_S: Final[int] = _OWN["sync_s"]
SYSTEMCTL_S: Final[int] = _OWN["systemctl_s"]
HEALTH_S: Final[int] = _OWN["health_s"]
# To download the Rust programs, and to build them if that fails.
PROGRAMS_S: Final[int] = _OWN["programs_s"]
TIMER = services.UPDATE_TIMER
JOB = services.UPDATE_UNIT
TIMER_ENV = "JARVIS_UPDATE_TIMER"
UV_ENV = services.UPDATE_UV_ENV
BUSY = 75
INTERRUPTED = 130
WAIT_S = 30
HURRY_S = 40  # of the `HEALTH_S` that an older Jarvis gives this one


class UpdateError(Exception):
    """An update step that could not complete."""


class BusyError(UpdateError):
    """An update or a request is already in progress."""


class _ServerOffError(Exception):
    """The model server is off, and Strata's update would load the model for its test."""


class NotRunningError(UpdateError):
    """A service that ran before the update is not running, or not answering, after it."""


# These variables can redirect Git to another checkout or rewrite its view of ancestry.
_GIT_CONTEXT = frozenset(_OWN["git_context"])


def _said(name: str, **about: object) -> str:
    """Return the sentence `name` of the contract about these things."""
    words: str = contract.UPDATES["said"][name]
    return words.format(**about)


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


class EndlessError(UpdateError):
    """A program that was stopped because it said too much. `said` has the start of that."""

    def __init__(self, message: str, said: str) -> None:
        """Keep what was said by then."""
        super().__init__(message)
        self.said = said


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
    env.update(_OWN["environment"], UV_PROJECT_ENVIRONMENT=str(cwd / ".venv"))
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
        msg = _said("git_unread", what=args[0])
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
    return _said("newer_version" if old != new else "same_version", old=old, new=new)


def _root() -> Path:
    venv = Path(sys.prefix)
    root = venv.parent
    if venv.name != ".venv" or not (root / ".git").exists():
        msg = _said("no_checkout")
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
            msg = _said("no_branch_name")
            raise UpdateError(msg)
        current = _git(root, "symbolic-ref", "--quiet", "HEAD")
        if current.returncode or current.stdout.strip() != ref:
            msg = _said("other_branch", branch=branch)
            raise UpdateError(msg)
        remote = _git(root, "config", "--get", f"branch.{branch}.remote").stdout.strip()
        upstream = _git(root, "config", "--get", f"branch.{branch}.merge").stdout.strip()
        if (
            upstream != ref
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", remote)
            or _git(root, "remote", "get-url", remote).returncode
        ):
            msg = _said("no_upstream", branch=branch)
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
            msg = _said("edited")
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
            msg = _said("not_fetched", remote=self.remote, branch=self.branch)
            raise UpdateError(msg)
        return _read_git(self.root, "rev-parse", "--verify", f"{self.remote_ref}^{{commit}}")

    def fast_forward(self, before: str, target: str) -> None:
        """Require a forward-only update path.

        Raises:
            UpdateError: The checkout has commits absent from the remote branch.
        """
        if _git(self.root, "merge-base", "--is-ancestor", before, target).returncode:
            msg = _said("not_forward")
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
            msg = _said("another_update")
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
    _checked(
        root, ("systemctl", "--user", *args), _said("systemd_failed", what=args[0]), SYSTEMCTL_S
    )


def _unit_state(root: Path, unit: str) -> str:
    result = _run(
        ("systemctl", "--user", "show", "--property=ActiveState", "--value", unit),
        cwd=root,
        timeout=SYSTEMCTL_S,
    )
    state = result.stdout.strip()
    if result.returncode or state not in {"active", "inactive", "failed"}:
        msg = _said("unit_unclear", unit=unit)
        raise UpdateError(msg)
    return state


def _settled(root: Path, unit: str) -> str:
    """Return the unit's state, "" while it starts or stops or when systemd does not say."""
    try:
        return _unit_state(root, unit)
    except UpdateError:
        return ""


# The two services an update waits for: the updated Jarvis's name for each, and what a person reads.
_WAITED_FOR = {
    services.STRATA_UNIT: ("strata", _said("the_server")),
    services.JARVIS_UNIT: ("voice", _said("the_voice")),
}


class Ran:
    """The services that ran before the update, for each of its steps to bring back.

    A model server that does not come back after Strata's own update looks like one the user turned
    off. So what runs is noted before a step stops anything, and the next step goes by the note.
    """

    def __init__(self) -> None:
        """Begin with nothing noted."""
        super().__init__()
        self._units: frozenset[str] = frozenset()
        self._active: frozenset[str] = frozenset()  # those of them that ran as `note` looked
        self.owed: frozenset[str] = frozenset()  # stopped by a step, and not seen to answer since
        self._away: frozenset[str] = frozenset()  # those of them that did not run after that step

    @property
    def strata(self) -> bool:
        """Whether the model server ran."""
        return services.STRATA_UNIT in self._units

    @property
    def voice(self) -> bool:
        """Whether the voice service ran."""
        return services.JARVIS_UNIT in self._units

    def go_by(self, left: unfinished.Unfinished) -> None:
        """Go by the note of an update that was cut short.

        What it stopped is owed, unless the PC started since, which starts what is to run by itself.
        """
        self._units = frozenset(u for u, (name, _) in _WAITED_FOR.items() if name in left.ran)
        if left.is_of_this_start:
            self.owe_all()

    @property
    def names(self) -> list[str]:
        """The services that ran, by the names the note has for them."""
        return [name for unit, (name, _) in _WAITED_FOR.items() if unit in self._units]

    def note(self, root: Path) -> None:
        """Note what runs, before a step stops it.

        What an earlier step left off ran, and so did what crashed since that step. A service that
        ran after it and is stopped now is off: hours can pass between two steps, and somebody
        stopped it.
        """
        states = {unit: _unit_state(root, unit) for unit in _WAITED_FOR}
        self._active = frozenset(unit for unit, state in states.items() if state == "active")
        self._units = frozenset(
            unit
            for unit, state in states.items()
            if unit in self._active
            or unit in self._away
            or (state == "failed" and unit in self._units)
        )

    def strata_is_down(self, root: Path) -> bool:
        """Whether the model server ran and does not run now, so it is to be started.

        One that ran as `note` looked and is off now was stopped by somebody: it stays off, and
        from here on it is one that did not run. One that an earlier step left off, or that failed,
        still ran.
        """
        unit = services.STRATA_UNIT
        if not self.strata:
            return False
        state = _settled(root, unit)
        if unit in self._active and state == "inactive":
            self._units -= {unit}
            self.owed -= {unit}
        return self.strata and state != "active"

    def strata_is_started(self) -> None:
        """Note that this step starts it itself: from here on, nobody stopped one that is off."""
        self._active -= {services.STRATA_UNIT}

    def owe_all(self) -> None:
        """Owe every service that ran, from before a step stops the first of them."""
        self.owed = self._away = self._units

    def owe(self, root: Path, units: Collection[str]) -> None:
        """Owe only `units`, once a step has started again what it stopped."""
        self.owed = frozenset(units)
        self._away = frozenset(
            unit for unit in _WAITED_FOR if unit in units and _settled(root, unit) != "active"
        )

    def owe_nothing(self) -> None:
        """Owe nothing: each one that ran answers, or it was said that one does not."""
        self.owed = self._away = frozenset()

    def still_owed(self, root: Path) -> list[str]:
        """Return what is owed, without what ran after the step and somebody stopped since."""
        return [
            unit
            for unit in _WAITED_FOR
            if unit in self.owed and (unit in self._away or _settled(root, unit) != "inactive")
        ]

    def missing(self, root: Path) -> str:
        """Name those that ran and do not run now, "" for none."""
        return _left_off(
            [u for u in _WAITED_FOR if u in self._units and _settled(root, u) != "active"]
        )


def _left_off(units: Collection[str]) -> str:
    """Say of these units that they ran before and are not back, "" for none."""
    names = [name for unit, (_phase, name) in _WAITED_FOR.items() if unit in units]
    if not names:
        return ""
    what = _said("both", one=names[0], other=names[1]) if names[1:] else names[0]
    return _said("left_off", what=what)


def _uv() -> str:
    found = os.environ.get(UV_ENV) if os.environ.get(TIMER_ENV) == "1" else shutil.which("uv")
    if found is None:
        candidate = Path.home() / ".local" / "bin" / "uv"
        if os.access(candidate, os.X_OK):
            return str(candidate)
        msg = _said("no_uv")
        raise UpdateError(msg)
    return str(Path(found).absolute())


def _sync(root: Path, uv: str) -> None:
    _checked(root, (uv, "sync", "--locked"), _said("sync_failed"), SYNC_S)


def _own_part(root: Path, phase: str, *options: str) -> tuple[str, ...]:
    """Return how the Jarvis that is in the checkout by now is asked for its part of an update."""
    program = root / "host-rs" / "target" / "release" / "jarvis-ctl"
    return str(program), "finish", str(root / ".venv"), phase, *options


def _worker(root: Path, phase: str, *options: str) -> None:
    _checked(
        root,
        _own_part(root, phase, *options),
        _said("check_failed", phase=phase),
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
    rights: int = 0

    @classmethod
    def read(cls, path: Path) -> SavedFile:
        """Read the old file, or note that it was absent."""
        try:
            return cls(path, path.read_bytes(), path.stat().st_mode & 0o777)
        except FileNotFoundError:
            return cls(path, None)

    @classmethod
    def as_kept(cls, path: Path, kept: unfinished.Kept | None) -> SavedFile:
        """Take it from the note of an update that was cut short and may have changed it."""
        return cls.read(path) if kept is None else cls(path, kept.contents, kept.rights & 0o777)

    def changed(self) -> bool:
        """Whether another operation has written different contents."""
        return self.contents != self.read(self.path).contents

    def is_new(self) -> bool:
        """Whether it was absent and is there now."""
        return self.contents is None and self.changed()

    def restore(self) -> None:
        """Put the original contents back if the file changed, for no more eyes than before."""
        if self.changed():
            if self.contents is None:
                self.path.unlink(missing_ok=True)
            else:
                write_atomic_bytes(self.path, self.contents, self.rights)


PROFILE = "profile"  # what the note calls the model server's; it calls each unit by its name
_ERROR = (UpdateError, programbuilds.BuildError, config.ConfigError, OSError)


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
        print(f"jarvis: {_said('server_keeps', why=why)}", file=sys.stderr)
    return bool(why)


def _start_strata(root: Path) -> None:
    """Start the model server on the files it has now, also after it failed."""
    if _settled(root, services.STRATA_UNIT) == "failed":
        _systemctl(root, "reset-failed", services.STRATA_UNIT)
    _systemctl(root, "restart", services.STRATA_UNIT)


class Apply:
    """Keep enough state to restore the prior checkout, files and services on failure."""

    def __init__(  # ruff: ignore[too-many-parameters] - what an update is made of
        self,
        checkout: Checkout,
        before: str,
        target: str,
        *,
        remote: bool = False,
        programs: str | None = None,
        ran: Ran | None = None,
        left: unfinished.Moves | None = None,
    ) -> None:
        """Capture the current revision, generated files, Rust programs and running services.

        `remote` is a client of a model server on another machine: it waits for none here.
        `ran` is what a step before this one noted of the services.
        `programs` is the digest of the build that `target` runs, which is ready to be used.
        `left` is of an update that was cut short, so any part may be of either version.
        """
        super().__init__()
        self.remote = remote
        self.checkout = checkout
        self.before = before
        self.target = target
        self.root = checkout.root
        self.uv = _uv()
        self.ran = ran or Ran()
        self.ran.note(self.root)
        unit_dir = services.unit_dir()
        self.again = left is not None
        kept = {} if left is None else left.files
        units = (services.STRATA_UNIT, services.JARVIS_UNIT, services.SPEECH_UNIT)
        self.profile = SavedFile.as_kept(services.strata_profile_file(), kept.get(PROFILE))
        self.strata_unit, self.voice_unit, self.speech_unit = (
            SavedFile.as_kept(unit_dir / unit, kept.get(unit)) for unit in units
        )
        self.started_voice = self.again and self.ran.voice  # the new version's, by then
        self.programs = programs
        changes = programs is not None and programs != programbuilds.in_use(self.root)
        self.programs_before = left.programs_before or "" if left is not None else ""
        if changes and not self.programs_before:
            self.programs_before = programbuilds.save(self.root)

    def write_down(self) -> None:
        """Write down what it takes to undo this, for the case that it is cut short."""
        saved = {
            PROFILE: self.profile,
            services.STRATA_UNIT: self.strata_unit,
            services.JARVIS_UNIT: self.voice_unit,
            services.SPEECH_UNIT: self.speech_unit,
        }
        files = {name: unfinished.Kept.of(f.contents, f.rights) for name, f in saved.items()}
        moves = unfinished.Moves(self.before, self.target, self.programs_before or None, files)
        unfinished.write(self.ran.names, moves)

    def apply(self) -> None:
        """Install and validate the forward update, preserving which services were running."""
        self.ran.owe_all()  # for an interrupt during the undo, which nobody undoes
        if self.ran.voice:
            _systemctl(self.root, "stop", services.JARVIS_UNIT)
        _checked(
            self.root,
            ("git", "merge", "--ff-only", "--no-overwrite-ignore", self.target),
            _said("not_forwarded"),
            GIT_S,
        )
        if self.programs is not None:
            programbuilds.use(self.root, self.programs, self.programs_before)
        _sync(self.root, self.uv)
        _worker(self.root, "health")
        left_off = self.ran.strata_is_down(self.root)
        reload_strata = (
            self.ran.strata
            and not left_off
            and self._strata_stale()
            and not no_room_for_the_model()
        )
        if self._units_changed() or reload_strata:
            _systemctl(self.root, "daemon-reload")
        if left_off:  # Strata's own update did not bring it back, or it failed since
            self._start_strata()
        elif reload_strata:
            self.ran.strata_is_started()
            _systemctl(self.root, "restart", services.STRATA_UNIT)
        self._start_voice()
        self._ensure_ready()
        self.ran.owe_nothing()

    def _start_strata(self) -> None:
        self.ran.strata_is_started()
        _start_strata(self.root)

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
                ("strata", not self.remote and self.ran.strata),
                ("voice", self.ran.voice),
            )
            if on
        ]
        if ready:
            _worker(self.root, "ready", *ready)

    def _start_voice(self) -> None:
        failed: UpdateError | None = None
        if (services.unit_dir() / services.SPEECH_UNIT).is_file():
            # The web chat may keep it running with the code of before.
            try:
                _systemctl(self.root, "try-restart", services.SPEECH_UNIT)
                # The voice service brings it along, but not every web chat that runs did so yet.
                if not self.ran.voice and _settled(self.root, services.WEBCHAT_UNIT) == "active":
                    _systemctl(self.root, "start", services.SPEECH_UNIT)
            except UpdateError as exc:
                failed = exc  # the voice service starts all the same
        if self.ran.voice:
            if _unit_state(self.root, services.JARVIS_UNIT) == "failed":
                _systemctl(self.root, "reset-failed", services.JARVIS_UNIT)
            self.started_voice = True
            _systemctl(self.root, *services.voice_job("start", model_runs=self.ran.strata))
        if failed is not None:
            raise failed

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
        if not self.again and self._unmoved():
            self._restore_services()
            return
        if Checkout.installed(self.checkout.branch) != self.checkout:
            msg = _said("remote_changed")
            raise UpdateError(msg)
        head = self.checkout.clean_head()
        if head not in {self.before, self.target}:
            msg = _said("head_changed")
            raise UpdateError(msg)
        if self.started_voice:
            _systemctl(self.root, "stop", services.JARVIS_UNIT)
        failed: UpdateError | None = None
        if head == self.target or self.again:
            _checked(
                self.root,
                ("git", "reset", "--keep", self.before),
                _said("not_reset"),
                GIT_S,
            )
            failed = self._restore_builds()
        try:
            self._restore_services()
        except _ERROR as exc:
            if failed is None:
                raise
            msg = f"{failed}; {exc}"
            raise UpdateError(msg) from exc
        if failed is not None:
            raise failed

    def _restore_builds(self) -> UpdateError | None:
        """Bring back the Rust programs and the environment of before; return what failed.

        The new programs stay on this PC, for the next try.
        """
        failed: list[str] = []
        try:
            if self.programs_before:
                programbuilds.use(self.root, self.programs_before, self.programs or "")
        except _ERROR as exc:
            failed.append(str(exc))
        try:
            _sync(self.root, self.uv)
        except _ERROR as exc:
            failed.append(str(exc))
        return UpdateError("; ".join(failed)) if failed else None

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

        The voice service comes back also when the model server cannot be started, which is an
        `UpdateError` all the same.
        """
        units_changed = self._units_changed()
        strata_changed = self.profile.changed() or self.strata_unit.changed()
        if self.speech_unit.is_new():
            # Before its file goes, which names the units that want it. A link that stays leads
            # nowhere and does no harm.
            disable = ("systemctl", "--user", "disable", "--now", services.SPEECH_UNIT)
            with contextlib.suppress(UpdateError):
                _run(disable, cwd=self.root, timeout=SYSTEMCTL_S)
        for saved in (self.profile, self.strata_unit, self.voice_unit, self.speech_unit):
            saved.restore()
        if units_changed:
            _systemctl(self.root, "daemon-reload")
        failed: UpdateError | None = None
        down = self.ran.strata_is_down(self.root)
        if down or (strata_changed and self.ran.strata):
            try:
                self._start_strata()
            except UpdateError as exc:
                failed = exc
        self._start_voice()
        if failed is not None:
            raise failed
        self._ensure_ready()
        self.ran.owe_nothing()


def _finish(cfg: config.Config, audit: AuditLog, args: Namespace, ran: Ran) -> int:
    """Finish an update that was cut short, or go back to the version before it.

    Nothing is fetched for it, so it can be done without a network. When the checkout is at neither
    of its commits or lacks one, somebody changed it: the
    environment, the programs and the services are brought to the commit it is at. Return the exit
    code.
    """
    try:
        left = unfinished.read()
    except unfinished.UnreadableError as exc:
        print(f"jarvis: {_said('note_unread', why=exc)}", file=sys.stderr)
        left = unfinished.UNKNOWN
    if left is None:
        return 0
    if not args.quiet:
        print(f"jarvis: {_said('finishing')}", flush=True)
    ran.go_by(left)
    if left.moves is None:  # the services alone, which are brought back at the end
        return 0
    checkout = Checkout.installed(cfg.update.branch)
    head = checkout.clean_head()
    moves = left.moves
    commits = (moves.before, moves.target)
    known = all(
        not _git(checkout.root, "cat-file", "-e", f"{one}^{{commit}}").returncode for one in commits
    )
    if not known or head not in commits:
        moves = unfinished.Moves(head, head)
    programs: str | UpdateError | None
    try:
        programs = _ready_programs(checkout.root, moves.target, audit, quiet=args.quiet)
    except UpdateError as exc:
        programs = exc
    remote = cfg.strata.mode == "remote"
    return _apply(
        checkout, head, moves, audit, remote=remote, programs=programs, ran=ran, again=True
    )


def _apply(  # ruff: ignore[too-many-parameters] - what `Apply` needs, and the audit log
    checkout: Checkout,
    head: str,
    moves: unfinished.Moves,
    audit: AuditLog,
    *,
    remote: bool = False,
    programs: str | UpdateError | None = None,
    ran: Ran | None = None,
    again: bool = False,
) -> int:
    """Move the checkout, which has to be at `head`. `programs` may be why there are none.

    Raises:
        BusyError: Jarvis is handling a request.
        UpdateError: the checkout changed, or a service is starting or stopping.
    """
    before, target = moves.before, moves.target
    with modes.locked(), modes.nobody_answering() as free, modes.voice_idle() as idle:
        if not free or not idle:
            msg = _said("answering")
            raise BusyError(msg)
        if Checkout.installed(checkout.branch) != checkout or checkout.clean_head() != head:
            msg = _said("checkout_changed")
            raise UpdateError(msg)
        action = Apply(
            checkout,
            before,
            target,
            remote=remote,
            programs=None if isinstance(programs, UpdateError) else programs,
            ran=ran,
            left=moves if again else None,
        )
        action.write_down()
        try:
            if isinstance(programs, UpdateError):
                raise programs
            action.apply()
        except (*_ERROR, KeyboardInterrupt) as exc:
            why = str(exc) or _said("interrupted")
            print(f"jarvis: {_said('update_failed', why=why)}", file=sys.stderr)
            code = INTERRUPTED if isinstance(exc, KeyboardInterrupt) else 1
            try:
                action.restore()
            except _ERROR as exc:
                missing = action.ran.missing(checkout.root)
                restore = f"{missing}; {exc}" if missing else str(exc)
                action.ran.owe_nothing()  # said here, and not tried once more
                code = 1
                print(
                    f"jarvis: {_said('not_restored', why=restore, before=before)}",
                    file=sys.stderr,
                )
                audit.record(
                    "update",
                    result="rollback failed",
                    before=before,
                    target=target,
                    error=restore[:200],
                )
            else:
                _no_note()
                print(f"jarvis: {_said('restored', commit=before[:12])}", file=sys.stderr)
                audit.record("update", result="rolled back", before=before, target=target)
            return code
        _no_note()
    said = "finished" if before == target else "updated"
    print(f"jarvis: {_said(said, before=before[:12], target=target[:12])}")
    audit.record("update", result="applied", before=before, target=target)
    return 0


def _no_note() -> None:
    """Take the note of this update away, which is done or undone."""
    try:
        unfinished.remove()
    except OSError as exc:
        print(f"jarvis: {_said('note_stays', why=exc.strerror)}", file=sys.stderr)


def _programs_step(root: Path, audit: AuditLog, *, quiet: bool) -> int:
    """Have the updated Jarvis see that its Rust programs are there.

    Return 1 when they are not. The services run by this time, and nothing is undone: only its own
    code knows for sure what it needs, and the next `--apply` tries again.
    """
    asked = _own_part(root, "programs", *(("--quiet",) if quiet else ()))
    try:
        done = _run(asked, cwd=root, timeout=PROGRAMS_S + HEALTH_S, show=True)
    except (*_ERROR, KeyboardInterrupt) as exc:
        _no_programs(str(exc) or _said("interrupted"), audit)
        return 1
    return int(bool(done.returncode))  # it has said why


def _no_programs(why: str, audit: AuditLog) -> None:
    print(
        f"jarvis: {_said('programs_missing', why=why)}\njarvis: {_said('tried_again')}",
        file=sys.stderr,
    )
    audit.record("host-programs", result="missing", error=why[:200])


def _ways(audit: AuditLog, *, quiet: bool, hurry: bool = False) -> programbuilds.Ways:
    """Return how the Rust programs may be had, and who hears of it."""

    def run(args: tuple[str, ...], *, cwd: Path, timeout: float) -> Finished:
        try:
            return _run(args, cwd=cwd, timeout=timeout)
        except UpdateError as exc:  # it ran too long
            raise programbuilds.BuildError(str(exc)) from exc

    def say(what: str) -> None:
        if not quiet:
            print(f"jarvis: {what}", flush=True)

    def warn(what: str) -> None:
        print(f"jarvis: {what}", file=sys.stderr)
        audit.record("host-programs", result="refused", error=what[:200])

    if hurry:
        return programbuilds.Ways(run, say, warn, published_s=HURRY_S, compiles=False)
    return programbuilds.Ways(run, say, warn)


def finish_host_programs(
    root: Path, launch: Launch, audit: AuditLog, *, quiet: bool = False, hurry: bool = False
) -> bool:
    """Get the Rust programs of `root` when one is damaged or not built from the sources it has.

    An update has them ready before it moves the checkout. This is for a new installation, for one
    that was pulled by hand, and for an update made by a Jarvis from before that. Such a Jarvis
    waits a minute for this one's `health` check: with `hurry` nothing is built, and where Cargo is
    they are left to the `programs` phase. Return whether the programs are there, or will be.
    """
    token = _LAUNCH.set(launch)
    ways = _ways(audit, quiet=quiet, hurry=hurry)
    try:
        if not hostprogram.outdated(root) and not programbuilds.damaged(root):
            programbuilds.note_sums(root)
            return True
        if hurry and programbuilds.cargo() is not None:
            return True
        why = _bring_programs(root, ways)
    except (*_ERROR, KeyboardInterrupt) as exc:
        why = str(exc) or _said("interrupted")
    finally:
        _LAUNCH.reset(token)
    if why:
        _no_programs(why, audit)
        return False
    ways.say("the Rust programs are ready. Jarvis Web uses the new ones after a restart")
    audit.record("host-programs", result="ready")
    return True


def _bring_programs(root: Path, ways: programbuilds.Ways) -> str:
    """Get and use the programs of the commit `root` has; return what is still wrong with them."""
    digest = programbuilds.obtain(root, "HEAD", ways)
    if digest is not None:
        programbuilds.use(root, digest, programbuilds.save(root))
    left = " and ".join(hostprogram.outdated(root))
    return left and f"{left} did not come from the sources of this checkout"


def _strata_step(cfg: config.Config, audit: AuditLog, args: Namespace, ran: Ran) -> None:
    """Update Strata with `--apply`, else say whether it is behind (unless `--quiet`)."""
    if args.apply:
        _update_strata(cfg, audit, ran, quiet=args.quiet)
    elif not args.quiet:
        _show_strata(cfg)


def _show_strata(cfg: config.Config) -> None:
    """Say whether the local Strata is behind, for `jarvisctl update` without `--apply`."""
    if not strataupdate.installed(cfg):
        return
    try:
        versions = strataupdate.check(cfg, _LAUNCH.get())
    except (strataupdate.StrataUpdateError, UpdateError) as exc:
        print(f"jarvis: {_said('strata_not_checked', why=exc)}", file=sys.stderr)
        return
    name = "strata_offered" if versions.behind else "strata_is_current"
    if versions.behind and _settled(Path.home(), services.STRATA_UNIT) in {"inactive", "failed"}:
        name = "strata_offered_off"
    print(f"jarvis: {_said(name, versions=versions.describe())}")


def _update_strata(cfg: config.Config, audit: AuditLog, ran: Ran, *, quiet: bool) -> None:
    """Bring the local Strata up to date and remove the versions it replaced (ADR 0032).

    The model server and the voice loop are stopped only while Strata installs a newer version,
    and only when no request is being handled; each comes back as it was. Old versions nothing
    runs from are removed at every apply. A failure is said and recorded, and the rest of the
    update goes ahead. What ran and did not come back stays owed in `ran`.

    Raises:
        BusyError: a request is in flight, which holds the whole update off.
    """
    if not strataupdate.installed(cfg):
        return
    launch = _LAUNCH.get()
    try:
        versions = strataupdate.check(cfg, launch)
        result = _install_strata(cfg, launch, ran) if versions.behind else None
    except BusyError:
        raise
    except NotRunningError as exc:
        print(f"jarvis: {_said('strata_not_running', why=exc)}", file=sys.stderr)
        audit.record("strata-update", result="not running", error=str(exc)[:200])
        return
    except (_ServerOffError, strataupdate.NoRoomError) as exc:
        off = isinstance(exc, _ServerOffError)
        waits = _said("strata_waits_off" if off else "strata_waits", why=exc)
        print(f"jarvis: {waits}", file=sys.stderr)
        result = "server off" if off else "waiting"
        audit.record("strata-update", result=result, error=str(exc)[:200])
        return
    except (strataupdate.StrataUpdateError, services.StrataSetupError, *_ERROR) as exc:
        print(f"jarvis: {_said('strata_not_updated', why=exc)}", file=sys.stderr)
        audit.record("strata-update", result="failed", error=str(exc)[:200])
        return
    if result is not None and result.changed:
        print(f"jarvis: {_said('strata_updated', versions=versions.describe())}")
        audit.record("strata-update", result="applied", versions=versions.describe())
    elif not quiet:
        print(f"jarvis: {_said('strata_is_current', versions=versions.describe())}")
    _remove_old_strata(cfg, audit, result.unproven if result else frozenset())


def _remove_old_strata(cfg: config.Config, audit: AuditLog, new: frozenset[str]) -> None:
    """Remove the versions nothing uses. `new` are those installed now that have not run yet."""
    try:
        removed = strataupdate.remove_old(cfg, _LAUNCH.get(), new)
        if removed:
            services.write_strata_profile(modes.effective(cfg, modes.current()))
    except (strataupdate.StrataUpdateError, services.StrataSetupError, *_ERROR) as exc:
        print(f"jarvis: {_said('strata_not_removed', why=exc)}", file=sys.stderr)
        audit.record("strata-update", result="not removed", error=str(exc)[:200])
        return
    if removed:
        print(f"jarvis: {_said('strata_removed', names=', '.join(removed))}")
        audit.record("strata-update", result="removed", removed=removed)


def _install_strata(cfg: config.Config, launch: Launch, ran: Ran) -> strataupdate.Result:
    """Run `strata update` with Jarvis's services stopped, then start the ones that ran.

    The served profile is written again first, so the server starts on the new version's files.
    Each service that ran is started on its own, and the install counts only once the model
    server answers (a start the unit's memory check skips still exits 0).

    The model the test start loads must fit in the free memory (`strataupdate.require_room`): it is
    checked before anything stops, and again once the services are down, right before Strata
    starts. Without room it raises `strataupdate.NoRoomError`, and the update waits for the next
    apply.

    With the model server off nothing is installed, for that test would load the model.

    Whether Strata installed something or not, only what does not answer afterwards stays owed.

    Raises:
        BusyError: Jarvis is handling a request.
        _ServerOffError: the model server does not run.
        StrataUpdateError: Strata did not install it, or there is no room for its test.
        StrataSetupError: the profile for the new version could not be written.
        NotRunningError: a service that ran did not start again or does not answer.
    """
    root = Path.home()
    checkout = _root()  # the updated Jarvis's ready check runs from there
    with modes.locked(), modes.nobody_answering() as free, modes.voice_idle() as idle:
        if not free or not idle:
            msg = _said("answering")
            raise BusyError(msg)
        ran.note(root)
        if not ran.strata:
            raise _ServerOffError(_said("strata_until_on"))
        strataupdate.require_room(cfg, "strata update")
        unfinished.write(ran.names, None)  # one that is cut short from here on leaves both off
        ran.owe_all()
        try:
            result = _with_services_stopped(cfg, launch, root, ran)
        except (strataupdate.StrataUpdateError, services.StrataSetupError, *_ERROR):
            _look(root, checkout, ran)
            raise
        if _look(root, checkout, ran):
            msg = _said("strata_no_answer")
            raise NotRunningError(msg)
        _no_note()
        return result


def _with_services_stopped(
    cfg: config.Config, launch: Launch, root: Path, ran: Ran
) -> strataupdate.Result:
    """Run `strata update` between the stop and the start of the services that ran."""
    try:
        if ran.voice:
            _systemctl(root, "stop", services.JARVIS_UNIT)
        _systemctl(root, "stop", services.STRATA_UNIT)
        strataupdate.require_room(cfg, "strata update test start")
        result = strataupdate.update(cfg, launch)
        if result.changed:
            services.write_strata_profile(modes.effective(cfg, modes.current()))
        return result
    finally:
        _start_again(root, ran.owed)
        ran.owe(root, ran.owed)  # from here on, one that is off was stopped by somebody


def _look(root: Path, checkout: Path, ran: Ran) -> list[str]:
    """Wait for what a step started again; owe and return what does not answer.

    A started unit can still be skipped by its memory check, so `systemctl start` is no proof.
    """
    left = [unit for unit in _WAITED_FOR if unit in ran.owed and not _is_back(checkout, unit)]
    ran.owe(root, left)
    return left


def _start_again(root: Path, units: Collection[str]) -> None:
    """Start `units`, each on its own, so one that fails does not hold back the other.

    Each failure is said on stderr.
    """
    voice = services.voice_job("start", model_runs=services.STRATA_UNIT in units)
    for unit, start in (
        (services.STRATA_UNIT, ("start", services.STRATA_UNIT)),
        (services.JARVIS_UNIT, voice),
    ):
        if unit not in units:
            continue
        try:
            if _settled(root, unit) == "failed":
                _systemctl(root, "reset-failed", unit)
            _systemctl(root, *start)
        except UpdateError as exc:
            print(f"jarvis: {_said('not_started_again', unit=unit, why=exc)}", file=sys.stderr)


def _bring_back(ran: Ran, why: str = "") -> None:
    """Try what an earlier step still owes once more, and fail when it does not come back.

    While another command holds the lock of the mode nothing is started, and what is off is named
    all the same. `why` is what else failed, which is said first.

    Raises:
        NotRunningError: a service that ran does not answer.
    """
    root = Path.home()
    owed = ran.still_owed(root)
    if not owed:
        return
    checkout = _root()
    try:
        with modes.locked():
            _start_again(root, owed)
    except (config.ConfigError, OSError) as exc:
        held = str(exc)
        why = f"{why}; {held}" if why and why != held else held
    left = [unit for unit in owed if not _is_back(checkout, unit)]
    if left:
        msg = _said("doctor_says", why=f"{why and why + '; '}{_left_off(left)}")
        raise NotRunningError(msg)
    ran.owe_nothing()


def _is_back(checkout: Path, unit: str) -> bool:
    """Whether a unit that was just started runs and answers."""
    if _settled(Path.home(), unit) in {"inactive", "failed"}:  # its memory check skipped it, say
        return False
    phase, _name = _WAITED_FOR[unit]
    try:
        _worker(checkout, "ready", phase)
    except UpdateError:
        return False
    return True


def _is_old(job: Path, text: str) -> bool:
    """Whether `job` holds something else than `text`. Somebody's own job is refused."""
    if job.read_text(encoding="utf-8") == text:
        return False
    services.require_ours(JOB)
    return True


def _renew_job(cfg: config.Config) -> None:
    """Write the timer's job anew when an older Jarvis wrote it. It holds for a job that runs."""
    job = services.unit_dir() / JOB
    if not job.exists():
        return
    try:
        root = Checkout.installed(cfg.update.branch).root
        text = services.update_units(root, _uv())[JOB]
        if _is_old(job, text):
            write_atomic(job, text)
            _systemctl(root, "daemon-reload")
    except _ERROR as exc:  # the update goes on without
        print(f"jarvis: {_said('job_not_renewed', unit=JOB, why=exc)}", file=sys.stderr)


def _timer(cfg: config.Config, *, on: bool) -> None:
    directory = services.unit_dir()
    timer, job = directory / TIMER, directory / JOB
    if on:
        root = Checkout.installed(cfg.update.branch).root
        services.require_ours(JOB, TIMER)
        texts = services.update_units(root, _uv())
        write_atomic(job, texts[JOB])
        write_atomic(timer, texts[TIMER])
        _recorded(installed.record, units=(TIMER, JOB))
        _systemctl(root, "daemon-reload")
        _systemctl(root, "enable", "--now", TIMER)
    elif timer.exists() or job.exists() or cfg.update.auto:
        services.require_ours(JOB, TIMER)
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
        print(f"jarvis: {services.said('record_not_updated', why=exc)}", file=sys.stderr)


def command(args: Namespace, launch: Launch, before_apply: BeforeApply | None = None) -> int:
    """Check for updates, apply one, or manage the automatic update timer.

    Every program it needs (git, uv, systemctl, the updated Jarvis) is started by `launch`.
    `before_apply` runs first when an update is applied (the plugins', which `jarvis_host.cli`
    gives).
    """
    token = _LAUNCH.set(launch)
    try:
        with _term_as_interrupt():
            return _logged(args, before_apply)
    finally:
        _LAUNCH.reset(token)


@contextlib.contextmanager
def _term_as_interrupt() -> Generator[None]:
    """Have a first SIGTERM (`systemctl stop` of the timer's job) do what Ctrl+C does.

    What the update stopped then comes back. Later ones do not cut that short.
    """
    before = signal.getsignal(signal.SIGTERM)
    if before is not signal.SIG_DFL:
        yield
        return

    def later(_number: int, _frame: object) -> None:
        """Go on: the update is ending."""

    def first(_number: int, _frame: object) -> None:
        signal.signal(signal.SIGTERM, later)
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, first)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)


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
    except NotRunningError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        audit.record("update", result="not running", error=str(exc)[:200])
        return 1
    except _ERROR as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        audit.record("update", result="refused")
        return 1
    except KeyboardInterrupt:
        print(f"jarvis: {_said('stopped')}", file=sys.stderr)
        audit.record("update", result="stopped")
        return INTERRUPTED


def _command(args: Namespace, audit: AuditLog, before_apply: BeforeApply | None) -> int:
    cfg = config.load()
    if args.auto is not None:
        _timer(cfg, on=args.auto == "on")
        audit.record("update", result=f"auto {args.auto}")
        if not args.quiet:
            print(f"jarvis: {_said('auto_set', what=args.auto)}")
        return 0
    if os.environ.get(TIMER_ENV) == "1" and not cfg.update.auto:
        audit.record("update", result="auto disabled")
        return 0
    if args.apply:
        _renew_job(cfg)
    ran = Ran()
    try:
        code = _all_steps(cfg, audit, args, ran, before_apply)
    except (*_ERROR, KeyboardInterrupt) as exc:
        _end(args, ran, str(exc) or _said("interrupted"))
        raise
    _end(args, ran)
    if args.apply and not code:  # also with nothing to pull: after a pull by hand
        code = _programs_step(_root(), audit, quiet=args.quiet)
    return code


def _end(args: Namespace, ran: Ran, why: str = "") -> None:
    """Start again what this update stopped. One that only looks stopped nothing."""
    if args.apply:
        _bring_back(ran, why)
        unfinished.services_are_back()


def _all_steps(
    cfg: config.Config, audit: AuditLog, args: Namespace, ran: Ran, before_apply: BeforeApply | None
) -> int:
    """Finish an update that was cut short, and then make this one."""
    if unfinished.file().exists() and not args.apply:
        print(f"jarvis: {_said('cut_short')}", file=sys.stderr)
    elif args.apply and (code := _finish(cfg, audit, args, ran)):
        return code
    if args.apply and before_apply is not None:
        before_apply(cfg, audit)  # before Jarvis's own update, whose restart then reads its result
    _strata_step(cfg, audit, args, ran)
    return _jarvis_step(cfg, audit, args, ran)


def _jarvis_step(cfg: config.Config, audit: AuditLog, args: Namespace, ran: Ran) -> int:
    """Update Jarvis itself with `--apply`, else say what an update would bring."""
    checkout = Checkout.installed(cfg.update.branch)
    before = checkout.clean_head()
    target = checkout.fetch()
    checkout.fast_forward(before, target)
    if before == target:
        if not args.quiet:
            print(f"jarvis: {_said('up_to_date', commit=before[:12])}")
        audit.record("update", result="up to date", before=before)
        return 0
    if not args.quiet:
        names = {"remote": checkout.remote, "branch": checkout.branch}
        print(f"jarvis: {_said('offered', **names, before=before[:12], target=target[:12])}")
        if version := _version_line(checkout.root, before, target):
            print(f"jarvis: {version}")
        print(_read_git(checkout.root, "log", "--oneline", f"{before}..{target}"))
        print(_read_git(checkout.root, "diff", "--stat", before, target))
    if args.apply:
        remote = cfg.strata.mode == "remote"
        programs = _ready_programs(checkout.root, target, audit, quiet=args.quiet)
        moves = unfinished.Moves(before, target)
        return _apply(checkout, before, moves, audit, remote=remote, programs=programs, ran=ran)
    audit.record("update", result="available", before=before, target=target)
    return 0


def _ready_programs(root: Path, target: str, audit: AuditLog, *, quiet: bool) -> str | None:
    """Have the Rust programs of `target` ready while the services still run.

    Raises:
        UpdateError: they cannot be had, so the update is refused before it touches the checkout.
    """
    try:
        return programbuilds.obtain(root, target, _ways(audit, quiet=quiet))
    except programbuilds.BuildError as exc:
        audit.record("host-programs", result="missing", target=target, error=str(exc)[:200])
        msg = _said("not_updated", why=exc)
        raise UpdateError(msg) from exc


def _available(cfg: config.Config) -> str:
    try:
        checkout = Checkout.installed(cfg.update.branch)
        before = _read_git(checkout.root, "rev-parse", "HEAD")
        known = _read_git(checkout.root, "rev-parse", "--verify", checkout.remote_ref)
        checkout.fast_forward(before, known)
    except _ERROR as exc:
        return _said("is_unknown", why=exc)
    return _said("is_current") if before == known else _said("is_newer", commit=known[:12])


def _last_result() -> str:
    row = last_event(paths.audit_file(), "update")
    if not row:
        return _said("no_result")
    at = row.get("ts", "unknown time")
    return _said("last_result", result=row.get("result", "unknown"), at=at)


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
        state = "on" if (services.unit_dir() / TIMER).is_file() else _said("no_timer")
    return [
        _said("note_available", what=available),
        _said("note_auto", what=state),
        _said("note_last", what=_last_result()),
        *strata_notes(cfg, launch),
        *([_said("note_cut_short", what=_said("cut_short"))] if unfinished.is_left() else []),
    ]


def strata_notes(cfg: config.Config, launch: Launch) -> list[str]:
    """Say whether the local Strata is behind, for `jarvisctl doctor` (none for a remote client)."""

    def is_off() -> bool:
        token = _LAUNCH.set(launch)
        try:
            return _settled(Path.home(), services.STRATA_UNIT) in {"inactive", "failed"}
        finally:
            _LAUNCH.reset(token)

    try:
        return strataupdate.doctor_notes(cfg, launch, is_off)
    except UpdateError as exc:  # the launcher stopped the check at its timeout
        return [_said("strata_unread", why=exc)]
