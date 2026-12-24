"""`install.sh --programs`: the Rust programs put right in shell alone (ADR 0077).

A made-up checkout with a home of its own, and stand-ins for `curl`, `gh`, `cargo` and `sync`.
Nothing else is to be had: the shell's own programs are linked into a folder that is all of `PATH`.
"""

import copy
import fcntl
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Final

import pack_host_programs
import program_site
import pytest
from program_site import FROM_DEV, NAMES, damage, write_sources

from jarvis_host import hostprogram

ROOT: Final = Path(__file__).resolve().parents[1]
CTL: Final = "jarvis-ctl"
PROGRAMS: Final = (CTL, *NAMES)
USED: Final = [
    "bash",
    "cat",
    "chmod",
    "cp",
    "cut",
    "dirname",
    "env",
    "find",
    "flock",
    "grep",
    "id",
    "ln",
    "mkdir",
    "mktemp",
    "mv",
    "nice",
    "readlink",
    "rm",
    "sha256sum",
    "sleep",
    "sort",
    "stat",
    "tar",
    "timeout",
    "uname",
    "zstd",
]
NEVER: Final = ("python", "python3", "git", "uv", "systemctl", "jarvisctl", "sudo", "pacman")

# Each notes its call. A published file is served by its address; the attestation names what was
# attested, so an option that is left out is an attestation accepted wrongly.
_CURL = """
[ "$1" = --disable ] || exit 90
case " $* " in *" --proto =https --proto-redir =https "*) ;; *) exit 91 ;; esac
[ -e "$SITE/offline" ] && { echo "curl: (6) Could not resolve host" >&2; exit 6; }
while [ $# -gt 1 ]; do [ "$1" = --output ] && to=$2; shift; done
from=$SITE/${1#https://github.com/NecturaLabs/Jarvis/releases/download/}
[ -e "$from" ] || { echo "curl: (22) error: 404" >&2; exit 22; }
[ -e "$SITE/slow" ] && : >"$SITE/begun" && sleep 30
cat "$from" >"$to"
"""
_GH = """
[ "$1 $2" = "attestation verify" ] || exit 90
case " $* " in *" --deny-self-hosted-runners "*) ;; *) exit 91 ;; esac
[ -s "$3" ] || exit 92
shift 3
while [ $# -gt 1 ]; do
  [ "$1" = --bundle ] && bundle=$2
  case $1 in --repo | --cert-identity | --source-ref) said="$said$1 $2
" ;; esac
  shift
done
[ "$said" = "$(cat "$bundle")
" ] || { echo "Error: expected another source" >&2; exit 1; }
"""
_CARGO = """
[ -e "$SITE/no-compile" ] && { echo "error: it does not compile" >&2; exit 101; }
case " $* " in *" build --release --locked "*) ;; *) exit 90 ;; esac
while [ $# -gt 1 ]; do [ "$1" = --target-dir ] && to=$2; shift; done
mkdir -p "$to"
cp -r "$SITE/cargo" "$to/release"
"""


def _write(path: Path, text: str, mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _sums(folder: Path) -> str:
    """Return what `sha256sum` writes about the programs in `folder`."""
    return "".join(hostprogram.sum_of(folder / name) for name in PROGRAMS)


def _tag(digest: str) -> str:
    """Return the tag of the release with the build of these sources."""
    return f"host-programs-{digest[:16]}"


def _programs(folder: Path, digest: str, *, by: str = "", sums: bool = True) -> Path:
    """Write a build whose programs say they are of these sources, and note each start."""
    for name in PROGRAMS:
        noted = f'echo "{name} $1" >>"${{STARTED:-/dev/null}}"\n' if by == "noted" else ""
        said = f"{name} 0.1.0 protocol 1 sources {digest}"
        _write(folder / name, f"#!/bin/sh\n# {by}\n{noted}[ $1 = --version ] && echo {said}\n")
    if sums:
        text = _sums(folder)
        (folder / pack_host_programs.SUMS).write_text(text, encoding="ascii")
    return folder


class Computer:
    """A checkout whose build in use is `digest`'s, and what is published of it."""

    def __init__(self, folder: Path) -> None:
        super().__init__()
        self.lies_in(folder)
        self.site.mkdir()
        self.root.mkdir(mode=0o755)
        write_sources(self.root)
        listed = json.loads((self.root / hostprogram.LIST).read_text("utf-8"))
        listed["programs"] = PROGRAMS
        (self.root / hostprogram.LIST).write_text(json.dumps(listed, indent=2), "utf-8")
        shutil.copy(ROOT / "contracts" / "updates.json", self.root / "contracts")
        shutil.copy(ROOT / "install.sh", self.root)
        self.digest = hostprogram.digest(self.root)
        _programs(self.builds / self.digest, self.digest, by="published")
        _programs(self.site / "cargo", self.digest, by="cargo", sums=False)
        self.release.mkdir()
        (self.builds / "current").symlink_to(self.digest)
        for name in PROGRAMS:
            (self.release / name).symlink_to(f"../programs/current/{name}")
        self.tools.mkdir()
        for name in USED:
            (self.tools / name).symlink_to(shutil.which(name, path="/usr/bin:/bin") or "missing")
        for name, does in (("curl", _CURL), ("gh", _GH), ("cargo", _CARGO), ("sync", "")):
            self.stub(name, does)
        for name in NEVER:
            self.stub(name, "exit 99")
        self.publish()

    def lies_in(self, folder: Path) -> None:
        self.folder = folder
        self.root = folder / "a check out"
        self.target = self.root / "host-rs" / "target"
        self.builds = self.target / "programs"
        self.release = self.target / "release"
        self.site = folder / "site"
        self.tools = folder / "tools"

    def copy(self, folder: Path) -> Computer:
        """Return the same computer in the new `folder`."""
        shutil.copytree(self.folder, folder, symlinks=True)
        made = copy.copy(self)
        made.lies_in(folder)
        return made

    def stub(self, name: str, does: str) -> None:
        (self.tools / name).unlink(missing_ok=True)
        _write(self.tools / name, f'#!/bin/bash\necho "{name} $*" >>"$SITE/calls"\n{does}\n')

    def publish(self, **attested: str) -> None:
        """Publish what the build in use is, as the workflow does."""
        out = self.folder / "out"
        shutil.rmtree(out, ignore_errors=True)
        pack_host_programs.pack(self.root, self.builds / self.digest, out, "crates")
        said = {**FROM_DEV, **attested}
        text = "".join(
            f"{name} {said[name]}\n" for name in ("--repo", "--cert-identity", "--source-ref")
        )
        (out / pack_host_programs.ATTESTATION).write_text(text, "utf-8")
        to = self.site / _tag(self.digest)
        shutil.rmtree(to, ignore_errors=True)
        out.rename(to)

    @property
    def env(self) -> dict[str, str]:
        home = self.folder / "home"
        return {
            "PATH": str(self.tools),
            "HOME": str(home),
            "XDG_STATE_HOME": str(home / "state"),
            "SITE": str(self.site),
            "STARTED": str(self.site / "started"),
        }

    @property
    def command(self) -> list[str]:
        return [str(self.tools / "bash"), str(self.root / "install.sh"), "--programs"]

    def repair(self, *words: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self.command, *words],
            cwd=self.folder,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            start_new_session=True,
        )

    def calls(self) -> list[str]:
        """Return which stand-ins were called, but for `sync`."""
        noted = self.site / "calls"
        names = (
            [one.split()[0] for one in noted.read_text("utf-8").splitlines()]
            if noted.exists()
            else []
        )
        return [name for name in names if name != "sync"]

    def content(self) -> dict[str, bytes | None]:
        """Return what the checkout runs, by name."""
        paths = {name: self.release / name for name in PROGRAMS}
        return {name: path.read_bytes() if path.is_file() else None for name, path in paths.items()}

    def is_right(self) -> bool:
        return not program_site.outdated(self.root)

    def is_tidy(self) -> bool:
        """Say whether nothing but the builds is left."""
        left = {one.name for one in self.target.iterdir()} | {
            one.name for one in self.builds.iterdir() if one.name.startswith(self.digest)
        }
        return left == {"programs", "release", self.digest}


@pytest.fixture
def computer(tmp_path: Path) -> Computer:
    return Computer(tmp_path)


def _break(computer: Computer, how: str) -> None:
    build = computer.builds / computer.digest
    match how:
        case "one byte":
            damage(build / NAMES[1])
        case "no program":
            (build / CTL).unlink()
        case "no right to run":
            (build / CTL).chmod(0o644)
        case "no build":
            shutil.rmtree(build)
        case "no builds":
            shutil.rmtree(computer.builds)
        case "nothing":
            shutil.rmtree(computer.target)
        case "no line":
            (build / pack_host_programs.SUMS).write_text("", "ascii")
        case _:
            raise AssertionError(how)


BROKEN: Final = (
    "one byte",
    "no program",
    "no right to run",
    "no build",
    "no builds",
    "nothing",
    "no line",
)


def test_a_whole_build_asks_nobody_and_changes_nothing(computer: Computer) -> None:
    before = {path: path.lstat().st_ctime_ns for path in computer.target.rglob("*")}

    done = computer.repair()

    assert (done.returncode, done.stderr) == (0, "")
    assert "nothing to repair" in done.stdout
    assert not computer.calls()
    assert {path: path.lstat().st_ctime_ns for path in computer.target.rglob("*")} == before


@pytest.mark.parametrize("how", BROKEN)
def test_the_published_build_takes_the_place_of_a_damaged_one(computer: Computer, how: str) -> None:
    whole = computer.content()
    _break(computer, how)
    assert not computer.is_right()

    done = computer.repair()

    assert (done.returncode, done.stderr) == (0, "")
    assert computer.calls() == ["curl", "curl", "curl", "gh"]
    assert computer.content() == whole
    assert computer.is_right()
    assert computer.is_tidy()
    assert "jarvisctl start" in done.stdout
    assert "nothing to repair" in computer.repair().stdout


def test_a_repaired_build_is_one_that_jarvisctl_starts(computer: Computer) -> None:
    script = ROOT / "packages" / "jarvis-host" / "scripts" / "jarvisctl"
    text = '[ "$1" != command ] || echo started\n'
    build = computer.builds / computer.digest
    (build / CTL).write_text((build / CTL).read_text("utf-8") + text, "utf-8")
    (build / pack_host_programs.SUMS).write_text(_sums(build), "ascii")
    computer.publish()
    command = _write(computer.root / ".venv/bin/jarvisctl", script.read_text("utf-8"))
    (computer.root / ".venv").chmod(0o755)

    def start() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [command, "status"], capture_output=True, text=True, check=False, timeout=10, env={}
        )

    assert start().stdout == "started\n"
    damage(build / CTL)
    refused = start()
    assert refused.returncode == 127
    line = refused.stderr.partition("Repair it with: ")[2]
    mended = subprocess.run(
        [computer.tools / "bash", "-c", line],
        env=computer.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert mended.returncode == 0, mended.stderr
    assert start().stdout == "started\n"


@pytest.mark.parametrize("wrong", ["current", "a link", "all links"])
def test_a_wrong_link_to_a_whole_build_needs_no_network(computer: Computer, wrong: str) -> None:
    match wrong:
        case "current":
            (computer.builds / "current").unlink()
        case "a link":
            (computer.release / CTL).unlink()
        case _:
            shutil.rmtree(computer.release)

    done = computer.repair()

    assert (done.returncode, done.stderr) == (0, "")
    assert computer.is_right()
    assert computer.is_tidy()
    assert not computer.calls()


def test_after_a_pull_by_hand_the_other_build_stays(computer: Computer) -> None:
    """A service that still runs may start the programs of the build before."""
    old = "0" * 64
    _programs(computer.builds / old, old)
    (computer.builds / "current").unlink()
    (computer.builds / "current").symlink_to(old)
    damage(computer.builds / computer.digest / CTL)

    assert computer.repair().returncode == 0
    assert computer.is_right()
    assert (computer.builds / old / CTL).is_file()


def _kept_build(computer: Computer, repairs: str) -> Path:
    """Keep an older build whose `jarvis-ctl repair` does this."""
    old = computer.builds / ("0" * 64)
    _programs(old, "0" * 64)
    text = f'#!/bin/bash\necho "older $*" >>"$SITE/calls"\n{repairs}\n'
    _write(old / CTL, text)
    (old / pack_host_programs.SUMS).write_text(_sums(old), "ascii")
    return old


def test_a_whole_build_that_is_kept_does_the_repair(computer: Computer) -> None:
    whole = _programs(computer.folder / "whole", computer.digest)
    kept = computer.builds / computer.digest
    lock = computer.folder / "home/state/jarvis-host/update.lock"
    old = _kept_build(
        computer,
        f'[ "$1" = repair ] || exit 2\nexec 9<"{lock}" && flock -n 9 || exit 75\n'
        f'rm -r "{kept}"; cp -r "{whole}" "{kept}"',
    )
    damage(kept / CTL)

    done = computer.repair()

    assert (done.returncode, done.stderr) == (0, "")
    assert computer.is_right()
    assert computer.is_tidy()
    assert (computer.site / "calls").read_text("utf-8") == f"older repair {computer.root}/.venv\n"
    assert old.is_dir()


@pytest.mark.parametrize(
    ("repairs", "says"),
    [
        ("echo not me >&2; exit 2", ""),  # from before it could
        ("echo no network >&2; exit 1", "no network"),
        ("exit 0", ""),  # it says it did, and did not
        ('rm -rf "$SITE"/../a*/host-rs/target/update-*; exit 1', ""),
    ],
)
def test_without_its_help_the_published_build_is_fetched(
    computer: Computer, repairs: str, says: str
) -> None:
    _kept_build(computer, repairs)
    damage(computer.builds / computer.digest / CTL)

    done = computer.repair()

    assert done.returncode == 0
    assert done.stderr.strip() == says
    assert computer.is_right()
    assert computer.calls() == ["older", "curl", "curl", "curl", "gh"]


@pytest.mark.parametrize("fault", ["damaged", "no sums", "open to others", "a link"])
def test_a_kept_build_that_is_not_known_to_be_whole_is_never_started(
    computer: Computer, fault: str
) -> None:
    old = _kept_build(computer, "exit 0")
    match fault:
        case "damaged":
            damage(old / CTL)
        case "no sums":
            (old / pack_host_programs.SUMS).unlink()
        case "open to others":
            old.chmod(0o777)
        case _:
            old.rename(computer.folder / "elsewhere")
            old.symlink_to(computer.folder / "elsewhere")
    damage(computer.builds / computer.digest / CTL)

    assert computer.repair().returncode == 0
    assert "older" not in computer.calls()


def _swap(computer: Computer, name: str, content: bytes) -> None:
    (computer.site / _tag(computer.digest) / name).write_bytes(content)


UNUSABLE: Final = {
    "not published": "could not be downloaded",
    "offline": "could not be downloaded",
    "cut short": "did not arrive whole",
    "of another repository": "refused",
    "of another workflow": "refused",
    "of another branch": "refused",
    "of other sources": "not one of these sources",
    "without its sums": "could not be unpacked",
    "with a wrong sum": "not one of these sources",
    "with a link for a program": "not one of these sources",
    "no curl": "without curl",
    "no gh": "without gh",
    "no zstd": "without zstd",
    "another processor": "published for aarch64",
}


def _make_unusable(computer: Computer, how: str) -> None:
    site = computer.site / _tag(computer.digest)
    match how:
        case "not published":
            shutil.rmtree(site)
        case "offline":
            (computer.site / "offline").touch()
        case "cut short":
            _swap(
                computer,
                pack_host_programs.ARCHIVE,
                (site / pack_host_programs.ARCHIVE).read_bytes()[:-1],
            )
        case "of another repository":
            computer.publish(**{"--repo": "someone/Jarvis"})
        case "of another workflow":
            computer.publish(**{"--cert-identity": "https://github.com/x/ci.yml@refs/heads/dev"})
        case "of another branch":
            computer.publish(**{"--source-ref": "refs/heads/feature/x"})
        case "no curl" | "no gh" | "no zstd":
            (computer.tools / how.removeprefix("no ")).unlink()
        case "another processor":
            computer.stub("uname", "echo aarch64")
        case _:
            _repack(computer, how)


def _repack(computer: Computer, how: str) -> None:
    """Publish an archive that is attested and whole, and yet not right."""
    folder = _programs(computer.folder / "other", computer.digest)
    match how:
        case "of other sources":
            _programs(folder, "f" * 64)
        case "without its sums":
            (folder / pack_host_programs.SUMS).unlink()
        case "with a wrong sum":
            damage(folder / NAMES[0])
        case _:
            (folder / CTL).unlink()
            (folder / CTL).symlink_to("/usr/bin/true")
    site = computer.site / _tag(computer.digest)
    subprocess.run(
        [
            "/usr/bin/tar",
            "--zstd",
            "-cf",
            site / pack_host_programs.ARCHIVE,
            *(one.name for one in folder.iterdir()),
        ],
        cwd=folder,
        check=True,
        timeout=20,
        env={"PATH": "/usr/bin:/bin"},
    )
    line = hostprogram.sum_of(site / pack_host_programs.ARCHIVE)
    _swap(computer, pack_host_programs.SUM, line.encode())


@pytest.mark.parametrize(
    ("how", "cargo"),
    [
        *((how, "with") for how in UNUSABLE),
        *(
            (how, cargo)
            for how in ("not published", "of another branch", "no gh")
            for cargo in ("without", "that fails")
        ),
    ],
)
def test_without_a_usable_published_build_cargo_makes_one_or_nothing_changes(
    computer: Computer, how: str, cargo: str
) -> None:
    _make_unusable(computer, how)
    damage(computer.builds / computer.digest / NAMES[0])
    if cargo == "without":
        (computer.tools / "cargo").unlink()
    elif cargo == "that fails":
        (computer.site / "no-compile").touch()
    before = computer.content()

    done = computer.repair()

    assert UNUSABLE[how] in done.stderr
    assert computer.is_tidy()
    if cargo == "with":
        assert done.returncode == 0
        assert computer.is_right()
        assert b"# cargo" in (computer.content()[CTL] or b"")
        assert (computer.builds / computer.digest / pack_host_programs.SUMS).is_file()
    else:
        assert done.returncode == 1
        assert ("no Cargo" if cargo == "without" else "cargo build failed") in done.stderr
        assert "What was there is unchanged" in done.stderr
        assert computer.content() == before


@pytest.mark.parametrize("changes", [True, False])
def test_what_a_kept_build_put_in_place_is_not_called_unchanged(
    computer: Computer, *, changes: bool
) -> None:
    """Sources that were edited are of no build, so it puts there what it was made for."""
    (computer.tools / "cargo").unlink()
    (computer.site / "offline").touch()
    other = _programs(computer.folder / "other", "e" * 64)
    puts = f'cp -r "{other}" "{computer.builds}/new"\n'
    turns = f'ln -sfn new "{computer.builds}/current"\n'
    _kept_build(computer, f"{puts}{turns}exit 0" if changes else "echo no network >&2; exit 1")
    damage(computer.builds / computer.digest / CTL)

    done = computer.repair()

    assert done.returncode == 1
    assert ("What was there is unchanged." in done.stderr) is not changes
    assert ("A build that is kept here put others in place" in done.stderr) is changes


@pytest.mark.parametrize("how", ["cut short", "of another branch"])
def test_nothing_of_a_refused_build_is_unpacked_or_started(computer: Computer, how: str) -> None:
    computer.stub("tar", "exit 0")
    _programs(computer.builds / computer.digest, computer.digest, by="noted")
    computer.publish()
    _make_unusable(computer, how)
    (computer.tools / "cargo").unlink()
    damage(computer.builds / computer.digest / CTL)
    for name in PROGRAMS:
        damage(computer.builds / computer.digest / name)
    (computer.site / "started").unlink(missing_ok=True)

    assert computer.repair().returncode == 1

    assert "tar" not in computer.calls()
    assert not (computer.site / "started").exists()  # nor any of the damaged ones


def test_a_cargo_that_builds_other_sources_puts_nothing_in_place(computer: Computer) -> None:
    (computer.site / "offline").touch()
    _programs(computer.site / "cargo", "e" * 64, sums=False)
    damage(computer.builds / computer.digest / CTL)
    before = computer.content()

    done = computer.repair()

    assert (done.returncode, computer.content()) == (1, before)
    assert "not of these sources" in done.stderr


def test_what_cargo_leaves_running_does_not_hold_the_lock(computer: Computer) -> None:
    (computer.site / "offline").touch()
    left = '/usr/bin/sleep 20 >/dev/null 2>&1 & echo $! >"$SITE/pid"\n'
    computer.stub("cargo", left + _CARGO)
    damage(computer.builds / computer.digest / CTL)

    assert computer.repair().returncode == 0
    again = computer.repair()

    os.kill(int((computer.site / "pid").read_text("ascii")), signal.SIGKILL)
    assert (again.returncode, again.stderr) == (0, "")


def test_what_cargo_built_in_the_checkout_is_left_as_it_is(computer: Computer) -> None:
    shutil.rmtree(computer.target)
    _programs(computer.release, computer.digest, sums=False)

    done = computer.repair()

    assert done.returncode == 0
    assert "no sums to compare them with" in done.stdout
    assert not computer.calls()


def test_another_update_or_repair_keeps_this_one_out(computer: Computer) -> None:
    damage(computer.builds / computer.digest / CTL)
    before = computer.content()
    path = computer.folder / "home/state/jarvis-host/update.lock"
    path.parent.mkdir(parents=True)
    left = computer.target / "update-of-the-other"
    left.mkdir()
    with path.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        done = computer.repair()
        assert (done.returncode, computer.content()) == (75, before)
        assert "in progress" in done.stderr
        assert left.is_dir()
    assert computer.repair().returncode == 0
    assert computer.is_right()
    assert computer.is_tidy()


def test_of_two_repairs_at_once_one_does_it(computer: Computer) -> None:
    damage(computer.builds / computer.digest / CTL)
    computer.stub("sync", "sleep 0.3")
    both = [
        subprocess.Popen(
            computer.command,
            env=computer.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(2)
    ]
    codes = sorted(one.wait(30) for one in both)

    assert codes in ([0, 0], [0, 75])
    assert computer.calls() == ["curl", "curl", "curl", "gh"]
    assert computer.is_right()
    assert computer.is_tidy()


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_stop_during_the_download_leaves_no_trace(
    computer: Computer, sent: signal.Signals
) -> None:
    damage(computer.builds / computer.digest / CTL)
    before = computer.content()
    (computer.site / "slow").touch()
    hears = ["/usr/bin/env", f"--default-signal={sent.name.removeprefix('SIG')}"]
    with subprocess.Popen(
        [*hears, *computer.command],
        env=computer.env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as started:
        until = time.monotonic() + 20
        while not (computer.site / "begun").exists() and time.monotonic() < until:
            time.sleep(0.01)
        os.killpg(started.pid, sent)  # as a terminal does
        code = started.wait(20)

        until = time.monotonic() + 20  # the shell inside the shell may end after it
        while not computer.is_tidy() and time.monotonic() < until:
            time.sleep(0.01)

    assert code in {128 + sent, -sent}
    assert computer.content() == before
    assert computer.is_tidy()


CHANGES: Final = ("mkdir", "mktemp", "mv", "ln", "cp", "rm", "chmod", "sync", "tar", "flock")


def _at_call(computer: Computer, number: int, does: str) -> None:
    """Have the call with this number, of those that change files, go wrong."""
    for name in CHANGES:
        real = shutil.which(name, path="/usr/bin:/bin")
        text = (
            f'#!/bin/bash\nexec 8>>"$SITE/count" && printf x >&8\n'
            f'read -r n < <(/usr/bin/wc -c <"$SITE/count")\n'
            f'[ "$n" = {number} ] || exec {real} "$@"\n{does.format(real=real)}\n'
        )
        _write(computer.tools / name, text)


STRIDE: Final = 4  # the steps are shared among so many tests, for each takes a while
ENDS: Final = {
    "killed": '{real} "$@"; kill -KILL -- "-$(/usr/bin/ps -o pgid= $$ | /usr/bin/tr -d " ")"',
    "a full disk": 'echo "No space left on device" >&2; exit 1',
}


def _set_out(computer: Computer, state: str) -> None:
    old = "0" * 64
    match state:
        case "damaged":
            damage(computer.builds / computer.digest / NAMES[1])
        case "of before":  # a whole build of other sources runs, and there is none of these
            _programs(computer.builds / old, old)
            shutil.rmtree(computer.builds / computer.digest)
            (computer.builds / "current").unlink()
            (computer.builds / "current").symlink_to(old)
        case _:
            shutil.rmtree(computer.target)
            _programs(computer.release, old, by="cargo", sums=False)


@pytest.mark.parametrize("state", ["damaged", "of before", "of Cargo's"])
@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("first_step", range(1, STRIDE + 1))
def test_wherever_a_repair_ends_the_build_in_use_is_as_it_was_or_right(
    tmp_path: Path, end: str, state: str, first_step: int
) -> None:
    """At each step in turn. The next repair, with nothing in its way, then does it."""
    (tmp_path / "first").mkdir()
    first = Computer(tmp_path / "first")
    (first.tools / "cargo").unlink()
    whole = first.content()
    _set_out(first, state)
    before = first.content()
    seen: set[str] = set()
    for number in range(first_step, 60, STRIDE):
        computer = first.copy(tmp_path / str(number))
        _at_call(computer, number, ENDS[end])

        done = computer.repair()

        count = len((computer.site / "count").read_text("ascii"))
        found = computer.content()
        now = {name for name, one in (("before", before), ("whole", whole)) if found == one}
        if state == "of Cargo's":  # its files give way to links one by one
            assert all(found[name] in {before[name], whole[name]} for name in PROGRAMS), number
        else:
            assert now, number
        seen |= now
        if count >= number and (end == "killed" or found == before):
            assert done.returncode, number

        shutil.rmtree(computer.tools)
        shutil.copytree(first.tools, computer.tools, symlinks=True)
        again = computer.repair()
        assert again.returncode == 0, (number, again.stderr)
        assert computer.content() == whole, number
        assert computer.is_right(), number
        assert computer.is_tidy(), number
        shutil.rmtree(computer.folder)
        if count < number:
            assert seen == {"before", "whole"}
            return
    pytest.fail("it has more steps than were tried")


@pytest.mark.parametrize("part", ["host-rs/target", "host-rs/target/programs"])
@pytest.mark.parametrize("change", ["open", "led outside"])
def test_folders_that_others_can_write_to_are_not_used(
    computer: Computer, part: str, change: str
) -> None:
    path = computer.root / part
    damage(computer.builds / computer.digest / CTL)
    if change == "open":
        path.chmod(0o777)
    else:
        path.rename(computer.folder / "elsewhere")
        path.symlink_to(computer.folder / "elsewhere")
    before = computer.content()

    done = computer.repair()

    assert (done.returncode, computer.content()) == (1, before)
    assert part in done.stderr
    assert not computer.calls()


def test_the_command_that_shuts_the_folders_names_each_that_is_open(computer: Computer) -> None:
    """As a clone under `umask 002` leaves them. Run as it is said, it is enough."""
    damage(computer.builds / computer.digest / CTL)
    places = [computer.root, computer.root / "host-rs", computer.root / "host-rs/target"]
    for place in places:
        place.chmod(0o775)

    said = computer.repair().stderr

    command = said.partition("Forbid that first: ")[2]
    subprocess.run(["/usr/bin/bash", "-c", command], check=True, env={"PATH": "/usr/bin"})
    assert not [place for place in places if place.stat().st_mode & 0o022]
    assert computer.repair().returncode == 0


def test_a_dry_run_only_looks(computer: Computer) -> None:
    damage(computer.builds / computer.digest / CTL)
    before = {path: path.lstat().st_ctime_ns for path in computer.folder.rglob("*")}

    done = computer.repair("--dry-run")

    assert done.returncode == 0
    assert _tag(computer.digest) in done.stdout
    assert {path: path.lstat().st_ctime_ns for path in computer.folder.rglob("*")} == before


def test_piped_it_repairs_the_checkout_that_is_named(computer: Computer) -> None:
    damage(computer.builds / computer.digest / CTL)
    text = (ROOT / "install.sh").read_text("utf-8")

    def piped(*words: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [computer.tools / "bash", "-s", "--", "--programs", *words],
            input=text,
            cwd=computer.folder,
            env=computer.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    nowhere = piped()
    assert nowhere.returncode == 1
    assert "no Jarvis checkout" in nowhere.stderr
    assert piped("--install-dir", str(computer.root)).returncode == 0
    assert computer.is_right()


SHELL: Final = """
source /dev/stdin <<<"$(grep -v '^(main ' "$1")"
set -euo pipefail
shopt -s nullglob dotglob
checkout=$2
digest_of_sources
"""


def _in_shell(checkout: Path) -> str:
    done = subprocess.run(
        ["/usr/bin/bash", "-c", SHELL, "bash", ROOT / "install.sh", checkout],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={"PATH": "/usr/bin:/bin"},
    )
    return done.stdout.strip() if not done.returncode else ""


def test_the_shell_works_out_the_digest_that_python_and_rust_do(tmp_path: Path) -> None:
    """`host-rs/program/src/build.rs` has the test of Rust with the same case."""
    case = json.loads((ROOT / "contracts/cases/sources.json").read_text(encoding="utf-8"))
    for name, content in case["files"].items():
        _write(tmp_path / name, content, 0o644)
    assert _in_shell(tmp_path) == case["digest"]
    assert _in_shell(ROOT) == hostprogram.digest(ROOT)


def test_the_digest_holds_for_awkward_files(computer: Computer) -> None:
    web = computer.root / "host-rs" / "web"
    for name in (
        "b/c.rs",
        "b.rs",
        "b-c.rs",
        "B.rs",
        "two  words\nand a line.rs",
        "é.rs",
        "-n",
        "*",
    ):
        _write(web / name, f"{name}\0\n", 0o644)
    for name in (".hidden", ".git/config", "cases/x", "README.md", "b/README.md"):
        _write(web / name, "left out", 0o644)
    (web / "empty").touch()
    (web / "a folder").mkdir()
    (web / "link.rs").symlink_to("b.rs")
    (web / "linked").symlink_to("b")
    assert _in_shell(computer.root) == hostprogram.digest(computer.root)

    (web / "gone.rs").symlink_to("nowhere")
    assert not _in_shell(computer.root)
