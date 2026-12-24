"""Made-up builds of the Rust programs, and the site, `gh` and Cargo an update gets them through."""

import json
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pack_host_programs

from jarvis_host import hostprogram

if TYPE_CHECKING:
    from collections.abc import Callable

NAMES = ("jarvis-engine", "jarvis-tools", "jarvis-web")
FROM_DEV = {
    "--repo": pack_host_programs.REPOSITORY,
    "--cert-identity": f"https://github.com/{pack_host_programs.WORKFLOW}@{pack_host_programs.BRANCH}",
    "--source-ref": pack_host_programs.BRANCH,
}


def write_sources(root: Path, change: str = "") -> None:
    """Give `root` the sources of three programs; each `change` makes other ones."""
    listed = {
        "programs": NAMES,
        "sources": ["host-rs/Cargo.toml", "host-rs/web", "cli-rs/engine", "contracts"],
        "left_out": ["cases", "README.md"],
    }
    files = {
        pack_host_programs.LIST: json.dumps(listed),
        "host-rs/Cargo.toml": "[workspace]\n",
        "host-rs/web/main.rs": f"// {change}\n",
        "host-rs/.gitignore": "target/\n",
        "cli-rs/engine/lib.rs": "",
        "LICENSE": "a licence",
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def write_programs(folder: Path, digest: str, names: tuple[str, ...] = NAMES) -> None:
    """Write programs that say they were built from `digest`, and note each time one is run."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        path = folder / name
        path.unlink(missing_ok=True)
        path.write_text(
            f"#!/bin/sh\necho {name} 0.1.0 protocol 1 sources {digest}\n", encoding="utf-8"
        )
        path.chmod(0o755)


def damage(program: Path) -> None:
    """Change one byte that the program does not notice."""
    with program.open("ab") as opened:
        opened.write(b"#")


def _expect(right: bool, args: tuple[str, ...]) -> None:  # ruff: ignore[boolean-annotated-positional-parameter] - reads as a sentence
    if not right:
        raise AssertionError(args)


class Site:
    """Stands for GitHub, `curl`, `gh` and Cargo. Git and `nice` are the caller's.

    A published file is served by its address. An attestation is what the made-up `gh` compares with
    the options it is called with, so an option left out is an attestation accepted wrongly.
    """

    def __init__(self, folder: Path) -> None:
        """Start with nothing published, and no Cargo at fault."""
        super().__init__()
        self.folder = folder
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, ...]] = []
        self.offline = False
        self.cargo_code = 0
        self.slow = ""  # the program that never ends
        self.broken: list[str] = []  # words of the next calls to fail, for the test's own launcher
        self.running: set[str] = set()  # the services that run
        self.failed: set[str] = set()  # the services that crashed
        self.other: Callable[[tuple[str, ...]], int] | None = None  # runs what is not named here

    def publish(self, root: Path, **attested: str) -> Path:
        """Publish the build of the sources in `root`; return the folder of its files."""
        build = pack_host_programs.build_of(root)
        digest, tag = build.digest, build.tag
        built, out = self.folder / f"built-{digest}", self.folder / f"out-{len(self.files)}"
        write_programs(built, digest)
        pack_host_programs.pack(root, built, out, "crates")
        whole = (out / pack_host_programs.ARCHIVE).read_bytes()
        (out / pack_host_programs.ATTESTATION).write_text(
            json.dumps({**FROM_DEV, "size": len(whole), **attested}), encoding="utf-8"
        )
        for file in out.iterdir():
            self.files[f"{tag}/{file.name}"] = file.read_bytes()
        return out

    def names(self) -> list[str]:
        """Return the programs that were called, in order."""
        return [Path(args[3] if args[0] == "nice" else args[0]).name for args in self.calls]

    def answer(self, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        """Do what the program would.

        Raises:
            AssertionError: it is called in another way than it should be.
        """
        self.calls.append(args)
        match self.names()[-1]:
            case "curl":
                return self._curl(args)
            case "gh":
                return self._gh(args)
            case "cargo":
                return self._cargo(args)
            case name:
                raise AssertionError(name)

    def _curl(self, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        _expect(args[1] == "--disable", args)
        _expect(args[args.index("--proto-redir") + 1] == "=https", args)
        if self.offline:
            why = "curl: (6) Could not resolve host: github.com"
            return subprocess.CompletedProcess(args, 6, "000", why)
        start = f"https://github.com/{pack_host_programs.REPOSITORY}/releases/download/"
        _expect(args[-1].startswith(start), args)
        found = self.files.get(args[-1].removeprefix(start))
        if found is None:
            return subprocess.CompletedProcess(args, 22, "404", "curl: (22) error: 404")
        Path(args[args.index("--output") + 1]).write_bytes(found)
        return subprocess.CompletedProcess(args, 0, "200", "")

    @staticmethod
    def _gh(args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        _expect(args[1:3] == ("attestation", "verify"), args)
        _expect("--deny-self-hosted-runners" in args, args)
        bundle = args[args.index("--bundle") + 1]
        attested = json.loads(Path(bundle).read_text(encoding="utf-8"))
        right = attested["size"] == Path(args[3]).stat().st_size and all(
            args[args.index(option) + 1] == attested[option] for option in FROM_DEV
        )
        why = "" if right else "Error: verifying\nexpected another source\n"
        return subprocess.CompletedProcess(args, int(not right), "", why)

    def _cargo(self, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        if self.cargo_code:
            why = "error: it does not compile\n"
            return subprocess.CompletedProcess(args, self.cargo_code, "", why)
        sources = Path(args[args.index("--manifest-path") + 1]).parents[1]
        target = Path(args[args.index("--target-dir") + 1])
        write_programs(target / "release", pack_host_programs.build_of(sources).digest)
        return subprocess.CompletedProcess(args, 0, "", "")


def outdated(checkout: Path) -> list[str]:
    """Return which programs of `checkout` are not there or damaged, or are of other sources."""
    built = checkout / "host-rs" / "target" / "release"
    now = hostprogram.digest(checkout)

    def is_right(path: Path) -> bool:
        if not hostprogram.is_whole(path) or not os.access(path, os.X_OK):
            return False
        done = subprocess.run([path, "--version"], capture_output=True, check=False, timeout=10)
        said = done.stdout.decode().split()
        return said[:1] == [path.name] and said[4:6] == ["sources", now]

    return [name for name in hostprogram.programs(checkout).names if not is_right(built / name)]
