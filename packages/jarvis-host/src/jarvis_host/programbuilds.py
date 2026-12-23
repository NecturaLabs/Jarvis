"""The builds of the Rust programs that an update puts into a checkout (ADR 0077).

A build is found by the digest of its sources, not by a version: `obtain` works out what the
programs of a commit are built from before that commit is checked out. It gets them from this PC,
from the builds Jarvis's own workflow published, or from Cargo. A download is used only once its
SHA-256 and GitHub's attestation are right: made by that workflow, from the `dev` branch. `use` then
makes a build the one the checkout runs, with one rename, and keeps the one before.

    host-rs/target/programs/<digest>/       a build
    host-rs/target/programs/current         -> <digest>
    host-rs/target/release/<program>        -> ../programs/current/<program>, or what Cargo built

An installed Jarvis updates itself with the code it has. So the addresses, the names and the
workflow below, and the form of `contracts/programs.json`, stay as they are for as long as such
installs exist.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import platform
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

from jarvis_host import hostprogram

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

REPOSITORY: Final = "NecturaLabs/Jarvis"
WORKFLOW: Final = f"{REPOSITORY}/.github/workflows/publish-host-programs.yml"
BRANCH: Final = "refs/heads/dev"
MACHINE: Final = "x86_64"  # the only one that builds are published for
ARCHIVE: Final = f"jarvis-host-programs-{MACHINE}-linux.tar.zst"
SUM: Final = f"{ARCHIVE}.sha256"
ATTESTATION: Final = f"{ARCHIVE}.sigstore.json"
MOST_BYTES: Final = 200 * 2**20  # of the archive, and of each program in it
SMALL_BYTES: Final = 2**20  # of the two files beside it
EXPORT_S: Final = 60.0
PUBLISHED_S: Final = 900.0  # to download a published build and check it
BUILD_S: Final = 1800.0
_NOT_FOUND: Final = "404"


class BuildError(Exception):
    """The programs of a commit could not be had, or not put in place."""


class RefusedError(BuildError):
    """GitHub's attestation does not say that Jarvis's workflow made what was downloaded."""


class Ended(Protocol):
    """A program that was started and ended."""

    @property
    def returncode(self) -> int:
        """Its exit status."""
        ...

    @property
    def stdout(self) -> str:
        """What it wrote to its output."""
        ...

    @property
    def stderr(self) -> str:
        """What it wrote to its errors."""
        ...


class Run(Protocol):
    """Runs one program to its end, with what it writes kept, as `update.py` does."""

    def __call__(self, args: tuple[str, ...], *, cwd: Path, timeout: float) -> Ended:
        """Run `args` in `cwd`: `BuildError` when the program takes longer than `timeout`."""
        ...


@dataclass(frozen=True, slots=True)
class Ways:
    """How `obtain` may get a build."""

    run: Run
    say: Callable[[str], None]  # tells the user what takes time
    warn: Callable[[str], None]  # tells of a refused build, also when Cargo then makes one
    published_s: float = PUBLISHED_S
    compiles: bool = True  # with Cargo, when no published build can be used


@dataclass(frozen=True, slots=True)
class Build:
    """The programs a checkout needs: their names, and the digest of what they are built from."""

    names: tuple[str, ...]
    digest: str

    def is_in(self, folder: Path) -> bool:
        """Say whether every program is in `folder`, runs, and is of these sources."""
        return all(hostprogram.built_from(folder / name) == self.digest for name in self.names)


def tag(digest: str) -> str:
    """Return the tag of the release that holds the build of the sources with this digest."""
    return f"host-programs-{digest[:16]}"


def cargo() -> str | None:
    """Return where Cargo is, or None on a PC without it."""
    found = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
    return found if os.access(found, os.X_OK) else None


def obtain(root: Path, revision: str, ways: Ways) -> str | None:
    """Have the programs of `revision` ready in `root`, and return their digest for `use`.

    Nothing the checkout runs changes. A commit from before the list of programs has none: None.
    `BuildError` says why there is no build to be had.
    """
    listed = ("git", "cat-file", "-e", f"{revision}:{hostprogram.LIST}")
    if ways.run(listed, cwd=root, timeout=EXPORT_S).returncode:
        return None
    with _as_build_errors(), _workplace(root) as work:
        sources = _sources(root, revision, work, ways.run)
        build = Build(hostprogram.programs(sources).names, hostprogram.digest(sources))
        kept = _builds(root) / build.digest
        if not build.is_in(_release(root)) and not build.is_in(kept):
            ready = _got(work, build, ways)
            if kept.exists():  # a part of one, or one that no longer runs
                shutil.rmtree(kept)
            kept.parent.mkdir(exist_ok=True)
            _put(ready, kept)
    return build.digest


def _got(work: Path, build: Build, ways: Ways) -> Path:
    """Return a new folder with the published build, or else with one Cargo made.

    Raises:
        BuildError: neither can be had.
    """
    ways.say("getting the Rust programs")
    try:
        return _published(work, build, ways)
    except BuildError as exc:
        if isinstance(exc, RefusedError):
            ways.warn(str(exc))
        if not ways.compiles:
            raise
        compiler = cargo()
        if compiler is None:
            msg = f"{exc}, and there is no Cargo to build them with"
            raise BuildError(msg) from exc
        ways.say(f"{exc}. Building them with Cargo instead, which can take some minutes")
        return _compiled(work, build, compiler, ways.run)


def in_use(root: Path) -> str:
    """Return the digest of the build that `root` runs, or "" when it has no whole one."""
    try:
        names = hostprogram.programs(root).names
    except OSError:
        return ""
    digest = hostprogram.built_from(_release(root) / names[0]) if names else ""
    return digest if digest and Build(names, digest).is_in(_release(root)) else ""


def save(root: Path) -> str:
    """Keep the build that `root` runs, for the way back, and return its digest ("" without one).

    Called while the checkout still is the one that build belongs to. `BuildError` says why it
    could not be copied.
    """
    digest = in_use(root)
    with _as_build_errors():
        if digest and not (_builds(root) / digest).is_dir():  # Cargo built it in `root`
            _keep(_release(root), _builds(root) / digest, hostprogram.programs(root).names)
    return digest


def use(root: Path, digest: str, before: str) -> None:
    """Make the build with this digest the one that `root` runs, and delete all but it and `before`.

    Raises:
        BuildError: that build is not there, or cannot be put in place.
    """
    with _as_build_errors():
        build = Build(hostprogram.programs(root).names, digest)
        release, builds = _release(root), _builds(root)
        if build.is_in(release):
            return
        if not build.is_in(builds / digest):
            msg = f"the build {digest[:12]} of the Rust programs is not there"
            raise BuildError(msg)
        # The rename of `current` switches every program at once. The links to it are made once.
        _link(builds / "current", Path(digest))
        release.mkdir(exist_ok=True)
        for name in build.names:
            _link(release / name, Path("..", builds.name, "current", name))
        if not build.is_in(release):
            msg = f"the programs in {release} are not the ones put there"
            raise BuildError(msg)
        for other in builds.iterdir():
            if other.is_dir() and not other.is_symlink() and other.name not in {digest, before}:
                shutil.rmtree(other)


def unpack(archive: Path, folder: Path, build: Build) -> None:
    """Put the programs of a checked `archive` into the new `folder`, and see that they run.

    Raises:
        BuildError: one is missing, too large, or built from other sources.
    """
    folder.mkdir(mode=0o755)
    try:
        with tarfile.open(archive, "r:zst") as files:
            for name in build.names:
                _unpack_one(files, name, folder / name)
    except (tarfile.TarError, KeyError, EOFError) as exc:
        msg = "the build could not be unpacked"
        raise BuildError(msg) from exc
    if not build.is_in(folder):
        msg = "the build is not one of these sources, or does not run on this PC"
        raise BuildError(msg)


def _unpack_one(files: tarfile.TarFile, name: str, path: Path) -> None:
    member = files.getmember(name)
    content = files.extractfile(member) if member.isreg() else None
    if content is None or member.size > MOST_BYTES:
        msg = f"the build has no usable {name}"
        raise BuildError(msg)
    with content, path.open("xb") as program:
        shutil.copyfileobj(content, program)
    path.chmod(0o755)


def check(folder: Path, run: Run, timeout: float) -> None:
    """See that the archive in `folder` is whole and that Jarvis's workflow made it from `dev`.

    Raises:
        BuildError: it is not whole.
        RefusedError: it is from somewhere else, or that cannot be found out.
    """
    said = (folder / SUM).read_text(encoding="ascii", errors="replace").split()
    with (folder / ARCHIVE).open("rb") as archive:
        found = hashlib.file_digest(archive, "sha256").hexdigest()
    if said[:1] != [found]:
        msg = "the published build did not arrive whole (its SHA-256 is another)"
        raise BuildError(msg)
    # Without a login, since the attestation is a file here. `gh` gets Sigstore's keys itself.
    done = run(
        (
            _gh(),
            "attestation",
            "verify",
            str(folder / ARCHIVE),
            "--bundle",
            str(folder / ATTESTATION),
            "--hostname",
            "github.com",
            "--repo",
            REPOSITORY,
            "--cert-identity",  # the whole name: `--signer-workflow` was a prefix in older versions
            f"https://github.com/{WORKFLOW}@{BRANCH}",
            "--source-ref",
            BRANCH,
            "--deny-self-hosted-runners",
        ),
        cwd=folder,
        timeout=timeout,
    )
    if done.returncode:
        why = _last_line(done.stderr)
        msg = f"the published build was refused: its attestation did not pass ({why})"
        raise RefusedError(msg)


def _published(work: Path, build: Build, ways: Ways) -> Path:
    """Download the published build, check it, and only then unpack it.

    Raises:
        BuildError: there is none for this PC, or it cannot be had or trusted.
    """
    if platform.machine() != MACHINE:
        msg = f"no build of the Rust programs is published for {platform.machine()} computers"
        raise BuildError(msg)
    _gh()  # before anything is downloaded that could not be checked
    until = time.monotonic() + ways.published_s
    folder, ready = work / "download", work / "ready"
    folder.mkdir()
    for name, most in ((SUM, SMALL_BYTES), (ATTESTATION, SMALL_BYTES), (ARCHIVE, MOST_BYTES)):
        _download(f"{tag(build.digest)}/{name}", folder / name, most, ways.run, _left(until))
    check(folder, ways.run, _left(until))
    try:
        unpack(folder / ARCHIVE, ready, build)
    except BuildError:
        shutil.rmtree(ready)  # for what Cargo builds in its place
        raise
    return ready


def _gh() -> str:
    found = shutil.which("gh")
    if found is None:
        msg = (
            "the published build of the Rust programs cannot be checked without GitHub's gh "
            "(sudo pacman -S github-cli)"
        )
        raise BuildError(msg)
    return found


def _left(until: float) -> float:
    """Return the seconds left of the time for a published build.

    Raises:
        BuildError: none are.
    """
    left = until - time.monotonic()
    if left < 1:
        msg = "getting the published build of the Rust programs took too long"
        raise BuildError(msg)
    return left


def _download(name: str, path: Path, most: int, run: Run, timeout: float) -> None:
    curl = shutil.which("curl")
    if curl is None:
        msg = "the Rust programs cannot be downloaded without curl"
        raise BuildError(msg)
    done = run(
        (
            curl,
            "--disable",  # first, so that no settings of the user's own apply
            "--silent",
            "--show-error",
            "--fail",
            "--location",
            "--max-redirs",
            "5",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--connect-timeout",
            "15",
            "--max-time",
            f"{timeout:.0f}",
            "--retry",
            "2",
            "--retry-max-time",
            f"{timeout / 3:.0f}",
            "--max-filesize",
            str(most),
            "--output",
            str(path),
            "--write-out",
            "%{http_code}",
            f"https://github.com/{REPOSITORY}/releases/download/{name}",
        ),
        cwd=path.parent,
        timeout=timeout,
    )
    if done.returncode and done.stdout.strip() == _NOT_FOUND:
        msg = (
            "no build of the Rust programs of this version is published "
            "(one comes some minutes after a change)"
        )
        raise BuildError(msg)
    if done.returncode or not path.is_file():
        why = _last_line(done.stderr)
        msg = f"the Rust programs could not be downloaded ({why})"
        raise BuildError(msg)


def _compiled(work: Path, build: Build, compiler: str, run: Run) -> Path:
    """Build the exported sources with Cargo, away from the build the checkout runs.

    Raises:
        BuildError: Cargo failed, or built something else.
    """
    target = work / "build"
    done = run(
        (
            "nice",
            "-n",
            "19",
            compiler,
            "build",
            "--release",
            "--locked",
            "--manifest-path",
            str(work / "sources" / "host-rs" / "Cargo.toml"),
            "--target-dir",  # named because the settings of Cargo can move it
            str(target),
        ),
        cwd=work,
        timeout=BUILD_S,
    )
    if done.returncode:
        msg = f"cargo build failed ({_last_line(done.stderr)})"
        raise BuildError(msg)
    if not build.is_in(target / "release"):
        msg = f"cargo did not build {', '.join(build.names)} from these sources"
        raise BuildError(msg)
    _keep(target / "release", work / "ready", build.names)
    return work / "ready"


def _sources(root: Path, revision: str, work: Path, run: Run) -> Path:
    """Write what the programs of `revision` are built from to a folder, and return it.

    Raises:
        BuildError: Git could not.
    """
    packed = work / "sources.tar"
    folders = ("host-rs", "cli-rs", "contracts")
    pack = ("git", "archive", "--format=tar", f"--output={packed}", revision, "--", *folders)
    done = run(pack, cwd=root, timeout=EXPORT_S)
    if done.returncode:
        msg = f"Git could not read the sources of the Rust programs ({_last_line(done.stderr)})"
        raise BuildError(msg)
    sources = work / "sources"
    with tarfile.open(packed) as files:
        files.extractall(sources, filter="data")
    packed.unlink()
    return sources


@contextlib.contextmanager
def _workplace(root: Path) -> Generator[Path]:
    """Give a folder beside the builds, so that a rename can move one there, and delete it after.

    `target` is ignored by Git in every version, so nothing here makes a checkout dirty.
    """
    target = root / "host-rs" / "target"
    target.mkdir(parents=True, exist_ok=True)
    for left in target.glob("update-*"):  # by an update that was killed; one runs at a time
        shutil.rmtree(left, ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix="update-", dir=target) as work:
        yield Path(work)


@contextlib.contextmanager
def _as_build_errors() -> Generator[None]:
    try:
        yield
    except (OSError, tarfile.TarError) as exc:
        msg = f"the Rust programs could not be put in place ({exc})"
        raise BuildError(msg) from exc


def _release(root: Path) -> Path:
    return root / "host-rs" / "target" / "release"


def _builds(root: Path) -> Path:
    return root / "host-rs" / "target" / "programs"


def _keep(folder: Path, kept: Path, names: tuple[str, ...]) -> None:
    """Copy the programs in `folder` to `kept`, which is there whole or not at all."""
    part = kept.with_name(f"{kept.name}.part")
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    for name in names:
        shutil.copy(folder / name, part / name)
    _put(part, kept)


def _put(ready: Path, kept: Path) -> None:
    """Rename a whole build to `kept`, with every byte of it on the drive first.

    Without that, a power cut soon after an update can leave programs that are empty.
    """
    for path in (*ready.iterdir(), ready):
        _written(path)
    ready.rename(kept)
    _written(kept.parent)


def _written(path: Path) -> None:
    """Wait until a file, or the names in a folder, are on the drive."""
    opened = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(opened)
    finally:
        os.close(opened)


def _link(path: Path, to: Path) -> None:
    """Make `path` a link to `to` in one step, whatever file or link was there."""
    if path.is_symlink() and path.readlink() == to:
        return
    fresh = path.with_name(f".{path.name}.new")
    fresh.unlink(missing_ok=True)
    fresh.symlink_to(to)
    fresh.replace(path)


def _last_line(said: str) -> str:
    lines = said.strip().splitlines()
    return lines[-1].strip()[:200] if lines else "it did not say why"
