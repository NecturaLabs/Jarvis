"""Pack the built Rust programs of the host for publication, and check a pack as an update does.

`.github/workflows/publish-host-programs.yml` runs it: `tag` before the build, `pack` after it, and
`check` once GitHub's attestation lies beside the archive. The names, and what makes a pack a good
one, come from `jarvis_host/programbuilds.py`, which every installed Jarvis has (ADR 0077).
"""

import argparse
import hashlib
import io
import json
import operator
import subprocess
import sys
import tarfile
import tempfile
from compression.zstd import CompressionParameter
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis_host import hostprogram, programbuilds

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

ROOT = Path(__file__).resolve().parents[1]
TARGET = f"{programbuilds.MACHINE}-unknown-linux-gnu"
TIMEOUT_S = 120.0
SMALL: dict[int, int] = {CompressionParameter.compression_level: 19}
NOTICES = ("licen", "copying", "notice", "copyright", "unlicense")  # how such files' names begin


def build_of(root: Path) -> programbuilds.Build:
    """Return the programs `root` builds and the digest of their sources."""
    return programbuilds.Build(hostprogram.programs(root).names, hostprogram.digest(root))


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

    `BuildError` comes from programs that were not built from the sources `root` has.
    """
    build = build_of(root)
    out.mkdir(parents=True)
    archive = out / programbuilds.ARCHIVE
    with tarfile.open(archive, "w:zst", options=SMALL) as files:
        for name in build.names:
            _add(files, name, (built / name).read_bytes(), 0o755)
        # For who unpacks it without Jarvis: an update writes the same from what it unpacked.
        _add(files, programbuilds.SUMS, programbuilds.sums(built, build.names).encode(), 0o644)
        _add(files, "LICENSE", (root / "LICENSE").read_bytes(), 0o644)
        _add(files, "THIRD-PARTY.txt", third_party.encode(), 0o644)
    with archive.open("rb") as packed:
        digest = hashlib.file_digest(packed, "sha256").hexdigest()
    (out / programbuilds.SUM).write_text(f"{digest}  {archive.name}\n", encoding="ascii")
    with tempfile.TemporaryDirectory() as folder:
        programbuilds.unpack(archive, Path(folder, "programs"), build)


def _add(files: tarfile.TarFile, name: str, content: bytes, mode: int) -> None:
    """Add a file with nothing in it of who packed it, or when."""
    member = tarfile.TarInfo(name)
    member.size, member.mode = len(content), mode
    files.addfile(member, io.BytesIO(content))


def _run(args: tuple[str, ...], *, cwd: Path, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, cwd=cwd, timeout=timeout, capture_output=True, text=True, check=False
    )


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
    except programbuilds.BuildError as exc:
        print(f"pack_host_programs: {exc}", file=sys.stderr)
        return 1
    return 0


def _step(step: str, args: argparse.Namespace) -> None:
    if step == "tag":
        print(programbuilds.tag(build_of(ROOT).digest))
    elif step == "pack":
        pack(ROOT, ROOT / "host-rs" / "target" / "release", args.folder, notices(ROOT))
    else:
        programbuilds.check(args.folder.resolve(), _run, TIMEOUT_S)


if __name__ == "__main__":
    raise SystemExit(main())
