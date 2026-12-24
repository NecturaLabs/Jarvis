"""Pack the built Rust programs of the host for publication, and check a pack as an update does.

`.github/workflows/publish-host-programs.yml` runs it: `tag` before the build, `pack` after it, and
`check` once GitHub's attestation lies beside the archive. The names come from
`contracts/updates.json`, which every installed Jarvis has. What makes a pack a good one is what an
update asks of it (`host-rs/services/src/builds.rs`, ADR 0077).
"""

import argparse
import hashlib
import io
import json
import operator
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from compression.zstd import CompressionParameter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    type Run = Callable[[tuple[str, ...], Path], subprocess.CompletedProcess[str]]

ROOT = Path(__file__).resolve().parents[1]
LIST: Final = "contracts/programs.json"  # what `host-rs/` builds, and from what
_FACTS: Final[dict[str, Any]] = contract.UPDATES["programs"]
REPOSITORY: Final[str] = _FACTS["repository"]
WORKFLOW: Final[str] = _FACTS["workflow"]
BRANCH: Final[str] = _FACTS["branch"]
ARCHIVE: Final[str] = _FACTS["archive"]
SUM: Final = f"{ARCHIVE}.sha256"
ATTESTATION: Final = f"{ARCHIVE}.sigstore.json"
SUMS: Final[str] = _FACTS["sums"]  # beside the programs of a build
MOST_BYTES: Final[int] = _FACTS["most_bytes"]  # of each program
TARGET = f"{_FACTS['machine']}-unknown-linux-gnu"
TIMEOUT_S = 120.0
START_S = 10.0  # for a program to say what it was built from
SMALL: dict[int, int] = {CompressionParameter.compression_level: 19}
NOTICES = ("licen", "copying", "notice", "copyright", "unlicense")  # how such files' names begin


class PackError(Exception):
    """The programs cannot be packed, or a pack is not a good one."""


def _said(name: str, **about: object) -> str:
    """Return the sentence of an update about these things."""
    words: str = contract.UPDATES["said"][name]
    return words.format(**about)


@dataclass(frozen=True, slots=True)
class Build:
    """The names of the programs a checkout builds, and the digest of what they are built from."""

    names: tuple[str, ...]
    digest: str

    @property
    def tag(self) -> str:
        """The tag of the release that holds this build."""
        return f"host-programs-{self.digest[:16]}"

    def is_in(self, folder: Path) -> bool:
        """Say whether every program is in `folder`, runs, and is of these sources."""
        return all(_built_from(folder / name) == self.digest for name in self.names)


def build_of(root: Path) -> Build:
    """Return the programs `root` builds and the digest of their sources."""
    listed = json.loads((root / LIST).read_bytes())
    found: dict[bytes, Path] = {}
    for source in listed["sources"]:
        _find(root / source, source, frozenset(listed["left_out"]), found)
    whole = hashlib.sha256()  # as `host-rs/program/src/build.rs` works it out
    for name, path in sorted(found.items()):
        content = path.read_bytes()
        whole.update(b"%b\0%d\0" % (name, len(content)))
        whole.update(content)
    return Build(tuple(listed["programs"]), whole.hexdigest())


def _find(path: Path, name: str, left_out: frozenset[str], found: dict[bytes, Path]) -> None:
    if not path.is_dir():
        found[os.fsencode(name)] = path
        return
    for inner in path.iterdir():
        if not inner.name.startswith(".") and inner.name not in left_out:
            _find(inner, f"{name}/{inner.name}", left_out, found)


def _built_from(program: Path) -> str:
    """Return the digest of the sources a program says it was built from, or ""."""
    try:
        said = subprocess.run(
            [str(program), "--version"],
            capture_output=True,
            text=True,
            timeout=START_S,
            check=True,
            env={},
        ).stdout.split()
    except OSError, subprocess.SubprocessError, ValueError:
        return ""
    return said[5] if said[:1] == [program.name] and said[4:5] == ["sources"] and said[5:] else ""


def _sum_of(path: Path) -> str:
    """Return the line `sha256sum` writes about a file."""
    with path.open("rb") as opened:
        return f"{hashlib.file_digest(opened, 'sha256').hexdigest()}  {path.name}\n"


def notices(root: Path) -> str:
    """Return the licence and the notices of every crate the programs may hold."""
    manifest = root / "host-rs" / "Cargo.toml"
    options = ("--locked", "--format-version", "1", "--filter-platform", TARGET)
    said = subprocess.run(
        ["cargo", "metadata", *options, "--manifest-path", str(manifest)],
        capture_output=True,
        text=True,
        timeout=TIMEOUT_S,
        check=True,
    )
    crates = [one for one in json.loads(said.stdout)["packages"] if one["source"] is not None]
    parts = ["The Rust programs of Jarvis contain these crates, each under its own licence.\n"]
    for crate in sorted(crates, key=operator.itemgetter("name", "version")):
        parts.append(f"\n{'=' * 80}\n{crate['name']} {crate['version']}: {crate['license']}\n")
        parts += [f"\n--- {path.name}\n{text}" for path, text in _texts(crate["manifest_path"])]
    return "".join(parts)


def _texts(manifest: str) -> Iterator[tuple[Path, str]]:
    for path in sorted(Path(manifest).parent.iterdir()):
        if path.is_file() and path.name.lower().startswith(NOTICES):
            yield path, path.read_text(encoding="utf-8", errors="replace").rstrip() + "\n"


def pack(root: Path, built: Path, out: Path, third_party: str) -> None:
    """Write the archive of the programs in `built`, and its SHA-256, into the new folder `out`.

    `PackError` comes from programs that were not built from the sources `root` has.
    """
    build = build_of(root)
    out.mkdir(parents=True)
    archive = out / ARCHIVE
    with tarfile.open(archive, "w:zst", options=SMALL) as files:
        for name in build.names:
            _add(files, name, (built / name).read_bytes(), 0o755)
        # For who unpacks it without Jarvis: an update writes the same from what it unpacked.
        sums = "".join(_sum_of(built / name) for name in build.names)
        _add(files, SUMS, sums.encode(), 0o644)
        _add(files, "LICENSE", (root / "LICENSE").read_bytes(), 0o644)
        _add(files, "THIRD-PARTY.txt", third_party.encode(), 0o644)
    (out / SUM).write_text(_sum_of(archive), encoding="ascii")
    with tempfile.TemporaryDirectory() as folder:
        unpack(archive, Path(folder, "programs"), build)


def _add(files: tarfile.TarFile, name: str, content: bytes, mode: int) -> None:
    """Add a file with nothing in it of who packed it, or when."""
    member = tarfile.TarInfo(name)
    member.size, member.mode = len(content), mode
    files.addfile(member, io.BytesIO(content))


def unpack(archive: Path, folder: Path, build: Build) -> None:
    """Put the programs of `archive` into the new `folder`, and see that they run.

    Raises:
        PackError: one is missing, too large, or built from other sources.
    """
    folder.mkdir()
    with tarfile.open(archive, "r:zst") as files:
        for name in build.names:
            member = files.getmember(name) if name in files.getnames() else None
            content = files.extractfile(member) if member and member.isreg() else None
            if member is None or content is None or member.size > MOST_BYTES:
                raise PackError(_said("no_program", program=name))
            with content, (folder / name).open("xb") as program:
                shutil.copyfileobj(content, program)
            (folder / name).chmod(0o755)
    if not build.is_in(folder):
        raise PackError(_said("not_of_sources"))


def _run(args: tuple[str, ...], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, cwd=cwd, timeout=TIMEOUT_S, capture_output=True, text=True, check=False
    )


def check(folder: Path, run: Run = _run) -> None:
    """See that the archive in `folder` is whole and that Jarvis's workflow made it from `dev`.

    Raises:
        PackError: it is not, or that cannot be found out.
    """
    said = (folder / SUM).read_text(encoding="ascii", errors="replace").split()
    if said[:1] != _sum_of(folder / ARCHIVE).split()[:1]:
        raise PackError(_said("not_whole"))
    # Without a login, since the attestation is a file here. `gh` gets Sigstore's keys itself.
    asked = (
        "gh",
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
    )
    try:
        done = run(asked, folder)
    except FileNotFoundError as exc:
        raise PackError(_said("no_gh")) from exc
    if done.returncode:
        lines = done.stderr.strip().splitlines()
        why = lines[-1].strip()[:200] if lines else _said("silent")
        raise PackError(_said("refused", why=why))


def main(argv: Sequence[str] | None = None) -> int:
    """Run one of the three steps."""
    parser = argparse.ArgumentParser(description="Pack the Rust programs of the host, or check it.")
    steps = parser.add_subparsers(dest="step", required=True)
    steps.add_parser("tag", help="print the tag of the release for these sources")
    steps.add_parser("pack", help="pack what Cargo built").add_argument("folder", type=Path)
    steps.add_parser("check", help="check a pack as an update does").add_argument(
        "folder", type=Path
    )
    args = parser.parse_args(argv)
    try:
        _step(args.step, args)
    except PackError as exc:
        print(f"pack_host_programs: {exc}", file=sys.stderr)
        return 1
    return 0


def _step(step: str, args: argparse.Namespace) -> None:
    if step == "tag":
        print(build_of(ROOT).tag)
    elif step == "pack":
        pack(ROOT, ROOT / "host-rs" / "target" / "release", args.folder, notices(ROOT))
    else:
        check(args.folder.resolve())


if __name__ == "__main__":
    raise SystemExit(main())
