"""How a case of `contracts/cases/builds.json` is put to `programbuilds.py`.

A checkout has two commits, `first` and `second`, each with other sources of three programs. The
builds of both are published, and the checkout is at the first one and runs its build, unless the
case says otherwise. `does` lists what is asked for, step by step, and `answers` what came of each.
`program_site.Site` stands for GitHub, `curl`, `gh` and Cargo; `host-rs/services/tests/builds.rs`
has the same one and puts the same cases to the Rust version.
"""

import json
import re
import subprocess
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from program_site import NAMES, Site, damage, write_programs, write_sources

from jarvis_host import hostprogram, programbuilds

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

type Case = dict[str, Any]
WAIT = ("--max-time", "--retry-max-time")  # what is left of the time, which differs a little


def _git(root: Path, *args: str) -> str:
    who = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com")
    done = subprocess.run(
        ["git", "-C", str(root), *who, *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


class Computer:
    """The checkout of one case, and what it has around it."""

    def __init__(self, folder: Path, patch: pytest.MonkeyPatch, case: Case) -> None:
        """Lay out what `case` says."""
        super().__init__()
        self.case, self.root, self.tools = case, folder / "checkout", folder / "tools"
        self.site = Site(folder)
        self.said: list[str] = []
        self.warned: list[str] = []
        self.commits: dict[str, str] = {}
        self.digests: dict[str, str] = {"none": "", "other": "0" * 64}
        self.root.mkdir()
        self.tools.mkdir()
        (self.tools / "cargo").touch(0o755)
        self._find_tools(patch)
        _git(self.root, "init", "--initial-branch=dev")
        for name in ("first", "second"):
            write_sources(self.root, name)
            _git(self.root, "add", "contracts", "host-rs", "cli-rs", "LICENSE")
            _git(self.root, "commit", "-m", name)
            self.commits[name] = _git(self.root, "rev-parse", "HEAD")
            self.digests[name] = hostprogram.digest(self.root)
            self.site.publish(self.root, **case.get("attested", {}).get(name, {}))
        self._prepare()

    def _find_tools(self, patch: pytest.MonkeyPatch) -> None:
        really = programbuilds.shutil.which
        has = self.case.get("has", ["curl", "gh"])

        def which(command: str) -> str | None:
            if command in {"curl", "gh", "cargo"}:
                return str(self.tools / command) if command in has else None
            return really(command)

        patch.setattr(programbuilds.shutil, "which", which)
        patch.setattr(programbuilds.platform, "machine", lambda: self.case.get("machine", "x86_64"))

    def _prepare(self) -> None:
        """Bring the checkout to the first commit and its programs, then change the site."""
        _git(self.root, "reset", "--keep", self.commits["first"])
        first = self.digests["first"]
        if self.case.get("runs", "published") == "published":
            write_programs(self.target / "programs" / first, first)
            programbuilds.use(self.root, first, "")
        elif self.case["runs"] == "cargo":
            write_programs(self.target / "release", first)
        for name, programs in self.case.get("kept", {}).items():
            digest = self.digests[name]
            write_programs(self.target / "programs" / digest, digest, tuple(programs))
        for name in self.case.get("folders", []):
            (self.target / name).mkdir(parents=True)
        tag = programbuilds.tag(self.digests["second"])
        archive = f"{tag}/{programbuilds.ARCHIVE}"
        match self.case.get("site"):
            case "cut":
                self.site.files[archive] = self.site.files[archive][:-1]
            case "empty":
                self.site.files.clear()
            case "swapped":
                old = programbuilds.tag(first)
                for path in [path for path in self.site.files if path.startswith(old)]:
                    self.site.files[path.replace(old, tag)] = self.site.files[path]
            case _:
                pass
        self.site.offline = self.case.get("site") == "offline"
        self.site.cargo_code = self.case.get("cargo_code", 0)
        self.site.calls.clear()

    @property
    def target(self) -> Path:
        """Where builds lie."""
        return self.root / "host-rs" / "target"

    def run(
        self, args: tuple[str, ...], *, cwd: Path, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        """Run Git, and ask the site for the rest."""
        if args[0] != "git":
            return self.site.answer(args)
        return subprocess.run(
            args, cwd=cwd, timeout=timeout, capture_output=True, text=True, check=False
        )

    def do(self, step: list[str]) -> str | None:
        """Do one step and return what came of it: a digest, nothing, or the reason why not."""
        try:
            return self._done(step)
        except programbuilds.BuildError as exc:
            return f"{type(exc).__name__}: {exc}"

    def _done(self, step: list[str]) -> str | None:
        match step:
            case ["obtain", revision]:
                ways = programbuilds.Ways(
                    self.run,
                    self.said.append,
                    self.warned.append,
                    published_s=self.case.get("published_s", programbuilds.PUBLISHED_S),
                    compiles=self.case.get("compiles", True),
                )
                return programbuilds.obtain(self.root, self.commits[revision], ways)
            case ["save"]:
                return programbuilds.save(self.root)
            case ["in use"]:
                return programbuilds.in_use(self.root)
            case ["at", revision]:
                _git(self.root, "reset", "--keep", self.commits[revision])
            case ["use", digest, before]:
                programbuilds.use(self.root, self.digests[digest], self.digests[before])
            case ["without a list"]:
                _git(self.root, "rm", "-q", hostprogram.LIST)
                _git(self.root, "commit", "-m", "no list")
                self.commits["unlisted"] = _git(self.root, "rev-parse", "HEAD")
            case _:
                return self._damaged(step)
        return None

    def _damaged(self, step: list[str]) -> str | None:
        """Do a step about builds that are no longer what they were.

        Raises:
            AssertionError: there is no such step.
        """
        match step:
            case ["damaged"]:
                return "yes" if programbuilds.damaged(self.root) else "no"
            case ["damage", program]:
                damage(self.target / "release" / program)
            case ["without sums", digest]:
                (self.target / "programs" / self.digests[digest] / programbuilds.SUMS).unlink()
            case ["note sums"]:
                programbuilds.note_sums(self.root)
            case _:
                raise AssertionError(step)
        return None

    def left(self) -> list[str]:
        """Return what is below the folder with the builds, each program with what it says.

        A file of sums has the names of the programs it is right about.
        """
        found: list[str] = []
        for path in self.target.rglob("*"):
            name = str(path.relative_to(self.target))
            if path.is_symlink():
                name += f" -> {path.readlink()}"
            elif path.is_dir():
                name += "/"
            if path.name in NAMES:
                name += f" = {hostprogram.built_from(path)}"
            if path.name == programbuilds.SUMS:
                name += f" = {'|'.join(sorted(_right(path)))}"
            found.append(name)
        return sorted(found)

    def masked(self, found: object) -> Any:  # ruff: ignore[any-type] - JSON
        """Return `found` with names for what differs from run to run."""
        text = json.dumps(found)
        for name in ("first", "second"):
            digest = self.digests[name]
            for part, shown in (
                (digest, name),
                (digest[:16], f"{name}:16"),
                (digest[:12], f"{name}:12"),
            ):
                text = text.replace(part, f"{{{shown}}}")
        for name, commit in self.commits.items():
            text = text.replace(commit, f"{{commit {name}}}")
        text = text.replace(str(self.root), "{root}").replace(str(self.tools), "{tools}")
        return json.loads(re.sub(r"/update-[^/\"]+", "/update-*", text))


def _right(sums: Path) -> list[str]:
    """Return the programs of which `sums` says what they are now."""
    said = [line.split("  ") for line in sums.read_text(encoding="utf-8").splitlines()]
    found = {path.name: sha256(path.read_bytes()).hexdigest() for path in sums.parent.iterdir()}
    return [name for digest, name in said if found[name] == digest]


def _calls(calls: list[tuple[str, ...]]) -> list[list[str]]:
    return [
        ["…" if at and args[at - 1] in WAIT else arg for at, arg in enumerate(args)]
        for args in calls
    ]


def answer(folder: Path, patch: pytest.MonkeyPatch, case: Case) -> Case:
    """Return what came of each step of `case`, what was called and said, and what is left."""
    computer = Computer(folder, patch, case)
    found = {
        "answers": [computer.do(step) for step in case["does"]],
        "calls": _calls(computer.site.calls),
        "said": computer.said,
        "warned": computer.warned,
        "left": computer.left(),
    }
    answered: Case = computer.masked(found)
    return answered
