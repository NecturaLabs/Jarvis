"""Which build of the Rust programs an update takes and refuses, and the way back (ADR 0077)."""

import ctypes
import errno
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from program_site import NAMES, Site, damage, write_programs, write_sources

from jarvis_host import hostprogram, programbuilds
from jarvis_host.programbuilds import BuildError, Ways

if TYPE_CHECKING:
    from collections.abc import Callable

SHA256SUM = shutil.which("sha256sum") or "sha256sum"  # before a test takes the PATH away


def _git(folder: Path, *args: str) -> str:
    who = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com")
    done = subprocess.run(
        ["git", "-C", str(folder), *who, *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return done.stdout.strip()


def _commit(root: Path, change: str) -> str:
    write_sources(root, change)
    _git(root, "add", "contracts", "host-rs", "cli-rs", "LICENSE")
    _git(root, "commit", "-m", change)
    return _git(root, "rev-parse", "HEAD")


class Computer:
    """A checkout at its first commit with the second one fetched, and the programs on the PC."""

    def __init__(self, folder: Path) -> None:
        super().__init__()
        self.root = folder / "checkout"
        self.root.mkdir()
        _git(self.root, "init", "--initial-branch=dev")
        self.site = Site(folder)
        self.said: list[str] = []
        self.warned: list[str] = []
        self.first = _commit(self.root, "first")
        self.old = hostprogram.digest(self.root)
        self.second = _commit(self.root, "second")
        self.new = hostprogram.digest(self.root)

    @property
    def target(self) -> Path:
        return self.root / "host-rs" / "target"

    def at(self, revision: str) -> None:
        _git(self.root, "reset", "--keep", revision)

    def run(
        self, args: tuple[str, ...], *, cwd: Path, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if args[0] == "git":
            return subprocess.run(
                args, cwd=cwd, timeout=timeout, capture_output=True, text=True, check=False
            )
        return self.site.answer(args)

    def obtain(self, revision: str, *, compiles: bool = True) -> str | None:
        ways = Ways(self.run, self.said.append, self.warned.append, compiles=compiles)
        return programbuilds.obtain(self.root, revision, ways)

    def runs(self) -> set[str]:
        """Return the digests of what the checkout runs now."""
        return {hostprogram.built_from(self.target / "release" / name) for name in NAMES}


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: Path) -> set[str]:
    """Give the programs this PC has; a test takes one away."""
    del git
    has = {"curl", "gh"}
    really = programbuilds.shutil.which

    def which(command: str) -> str | None:
        if command in {"curl", "gh", "cargo"}:
            return str(tmp_path / "tools" / command) if command in has else None
        return really(command)

    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "cargo").touch(0o755)
    monkeypatch.setattr(programbuilds.shutil, "which", which)
    return has


@pytest.fixture
def computer(tmp_path: Path, tools: set[str]) -> Computer:
    """Return the computer with both builds published, and the older one in use."""
    del tools
    made = Computer(tmp_path)
    made.site.publish(made.root)
    made.at(made.first)
    made.site.publish(made.root)
    assert made.obtain("HEAD") == made.old
    programbuilds.use(made.root, made.old, "")
    assert made.runs() == {made.old}
    made.site.calls.clear()
    made.said.clear()
    return made


def test_the_build_of_a_commit_is_ready_before_the_checkout_has_that_commit(
    computer: Computer,
) -> None:
    assert computer.obtain(computer.second) == computer.new

    assert computer.site.names() == ["curl", "curl", "curl", "gh"]
    assert computer.runs() == {computer.old}
    assert not list(computer.target.glob("update-*"))
    assert not _git(computer.root, "status", "--porcelain", "--untracked-files=all")

    before = programbuilds.save(computer.root)
    computer.at(computer.second)
    programbuilds.use(computer.root, computer.new, before)
    assert computer.runs() == {computer.new}
    assert not hostprogram.outdated(computer.root)
    path = computer.target / "release" / NAMES[0]
    assert not hostprogram.problem(path, NAMES[0], 1)


def test_the_way_back_asks_nobody(computer: Computer) -> None:
    computer.obtain(computer.second)
    before = programbuilds.save(computer.root)
    computer.at(computer.second)
    programbuilds.use(computer.root, computer.new, before)
    computer.site.calls.clear()

    computer.at(computer.first)
    programbuilds.use(computer.root, before, computer.new)

    assert computer.runs() == {computer.old}
    assert not hostprogram.outdated(computer.root)
    assert computer.obtain(computer.second) == computer.new  # and the new one is still here
    assert not computer.site.calls


def test_what_cargo_built_in_the_checkout_is_kept_for_the_way_back(computer: Computer) -> None:
    release = computer.target / "release"
    for name in NAMES:
        (release / name).unlink()
    programbuilds.shutil.rmtree(computer.target / "programs")
    write_programs(release, computer.old)
    computer.obtain(computer.second)

    before = programbuilds.save(computer.root)
    computer.at(computer.second)
    programbuilds.use(computer.root, computer.new, before)
    assert computer.runs() == {computer.new}
    computer.at(computer.first)
    programbuilds.use(computer.root, before, computer.new)

    assert before == computer.old
    assert computer.runs() == {computer.old}


def test_only_the_build_in_use_and_the_one_before_are_kept(computer: Computer) -> None:
    write_programs(computer.target / "programs" / ("0" * 64), "0" * 64)
    computer.obtain(computer.second)
    computer.at(computer.second)
    programbuilds.use(computer.root, computer.new, computer.old)
    kept = {one.name for one in (computer.target / "programs").iterdir() if not one.is_symlink()}
    assert kept == {computer.old, computer.new}


def test_a_change_that_touches_no_program_asks_for_nothing(computer: Computer) -> None:
    (computer.root / "notes").write_text("words", encoding="utf-8")
    _git(computer.root, "add", "notes")
    _git(computer.root, "commit", "-m", "words")
    assert computer.obtain("HEAD") == computer.old
    assert not computer.site.calls
    assert not computer.said


def test_a_commit_from_before_the_list_has_no_programs(tmp_path: Path, tools: set[str]) -> None:
    del tools
    computer = Computer(tmp_path)
    _git(computer.root, "rm", "-q", hostprogram.LIST)
    _git(computer.root, "commit", "-m", "no list")
    assert computer.obtain("HEAD") is None
    assert not hostprogram.outdated(computer.root)


@pytest.mark.parametrize(
    ("option", "other"),
    [
        ("--repo", "someone/Jarvis"),
        ("--cert-identity", "https://github.com/NecturaLabs/Jarvis/.github/workflows/ci.yml@x"),
        ("--source-ref", "refs/heads/feature/x"),
    ],
)
def test_a_build_that_another_one_attested_is_refused_and_never_run(
    computer: Computer, monkeypatch: pytest.MonkeyPatch, option: str, other: str
) -> None:
    computer.at(computer.second)
    computer.site.publish(computer.root, **{option: other})
    computer.at(computer.first)
    unpacked: list[object] = []
    monkeypatch.setattr(programbuilds, "unpack", lambda *args: unpacked.append(args))

    with pytest.raises(BuildError, match=r"refused.*expected another source.*no Cargo"):
        computer.obtain(computer.second)

    assert not unpacked
    assert len(computer.warned) == 1
    assert computer.runs() == {computer.old}
    assert not (computer.target / "programs" / computer.new).exists()


def test_a_download_that_is_not_whole_is_refused_before_anyone_vouches(computer: Computer) -> None:
    name = f"{programbuilds.tag(computer.new)}/{programbuilds.ARCHIVE}"
    computer.site.files[name] = computer.site.files[name][:-1]
    with pytest.raises(BuildError, match="did not arrive whole"):
        computer.obtain(computer.second)
    assert "gh" not in computer.site.names()


def test_a_refused_build_is_told_also_when_cargo_makes_one(
    computer: Computer, tools: set[str]
) -> None:
    tools.add("cargo")
    computer.at(computer.second)
    computer.site.publish(computer.root, **{"--source-ref": "refs/heads/x"})
    computer.at(computer.first)
    assert computer.obtain(computer.second) == computer.new
    assert "was refused" in computer.warned[0]


def test_a_published_build_that_takes_too_long_is_given_up(computer: Computer) -> None:
    ways = Ways(computer.run, computer.said.append, computer.warned.append, published_s=0.5)
    with pytest.raises(BuildError, match="took too long"):
        programbuilds.obtain(computer.root, computer.second, ways)
    assert not computer.site.calls


def test_an_attested_build_of_other_sources_is_refused(computer: Computer) -> None:
    old, new = programbuilds.tag(computer.old), programbuilds.tag(computer.new)
    for name in (programbuilds.ARCHIVE, programbuilds.SUM, programbuilds.ATTESTATION):
        computer.site.files[f"{new}/{name}"] = computer.site.files[f"{old}/{name}"]
    with pytest.raises(BuildError, match="not one of these sources"):
        computer.obtain(computer.second)
    assert not (computer.target / "programs" / computer.new).exists()


def _unpublished(computer: Computer, _tools: set[str], _patch: pytest.MonkeyPatch) -> None:
    computer.site.files.clear()


def _offline(computer: Computer, _tools: set[str], _patch: pytest.MonkeyPatch) -> None:
    computer.site.offline = True


def _without_gh(_computer: Computer, tools: set[str], _patch: pytest.MonkeyPatch) -> None:
    tools.remove("gh")


def _without_curl(_computer: Computer, tools: set[str], _patch: pytest.MonkeyPatch) -> None:
    tools.remove("curl")


def _another_processor(_computer: Computer, _tools: set[str], patch: pytest.MonkeyPatch) -> None:
    patch.setattr(programbuilds.platform, "machine", lambda: "aarch64")


@pytest.mark.parametrize(
    ("happens", "why"),
    [
        (_unpublished, "no build of the Rust programs of this version is published"),
        (_offline, "could not be downloaded .*resolve host"),
        (_without_gh, r"without GitHub's gh \(sudo pacman -S github-cli\)"),
        (_without_curl, "without curl"),
        (_another_processor, "is published for aarch64 computers"),
    ],
    ids=lambda value: value.__name__ if callable(value) else "",
)
@pytest.mark.parametrize("with_cargo", [False, True])
def test_without_a_build_cargo_makes_one_or_the_update_is_refused(
    computer: Computer,
    tools: set[str],
    monkeypatch: pytest.MonkeyPatch,
    happens: Callable[[Computer, set[str], pytest.MonkeyPatch], None],
    why: str,
    *,
    with_cargo: bool,
) -> None:
    happens(computer, tools, monkeypatch)
    if not with_cargo:
        with pytest.raises(BuildError, match=f"{why}.*, and there is no Cargo"):
            computer.obtain(computer.second)
        assert computer.runs() == {computer.old}
        return
    tools.add("cargo")

    assert computer.obtain(computer.second) == computer.new

    assert "Building them with Cargo instead" in computer.said[-1]
    args = computer.site.calls[-1]
    assert args[:3] == ("nice", "-n", "19")
    assert "--locked" in args
    assert computer.runs() == {computer.old}  # which services may be running
    assert not list(computer.target.glob("update-*"))
    computer.at(computer.second)
    programbuilds.use(computer.root, computer.new, computer.old)
    assert computer.runs() == {computer.new}


def test_a_build_that_cargo_cannot_make_is_refused_with_its_reason(
    computer: Computer, tools: set[str]
) -> None:
    tools.add("cargo")
    computer.site.files.clear()
    computer.site.cargo_code = 101
    with pytest.raises(BuildError, match=r"cargo build failed .*does not compile"):
        computer.obtain(computer.second)


def test_an_update_in_a_hurry_builds_nothing(computer: Computer, tools: set[str]) -> None:
    tools.add("cargo")
    computer.site.files.clear()
    with pytest.raises(BuildError, match="is published"):
        computer.obtain(computer.second, compiles=False)
    assert "cargo" not in computer.site.names()


def test_a_broken_build_on_this_pc_is_replaced(computer: Computer) -> None:
    write_programs(computer.target / "programs" / computer.new, computer.new, NAMES[:1])
    (computer.target / "update-left").mkdir()
    assert computer.obtain(computer.second) == computer.new
    build = computer.target / "programs" / computer.new
    assert {one.name for one in build.iterdir()} == {*NAMES, "SHA256SUMS"}
    assert not (computer.target / "update-left").exists()


def test_a_build_has_the_sums_that_sha256sum_checks(computer: Computer) -> None:
    computer.obtain(computer.second)
    build = computer.target / "programs" / computer.new

    def right() -> bool:
        check = [SHA256SUM, "--check", "--status", "--strict", "SHA256SUMS"]
        return not subprocess.run(check, cwd=build, check=False, timeout=10).returncode

    assert right()
    assert [line.split()[1] for line in (build / "SHA256SUMS").read_text().splitlines()] == [*NAMES]
    damage(build / NAMES[1])
    assert not right()


def test_a_build_with_one_wrong_byte_is_had_again(computer: Computer) -> None:
    computer.obtain(computer.second)
    computer.at(computer.second)
    programbuilds.use(computer.root, computer.new, programbuilds.save(computer.root))
    computer.site.calls.clear()
    damage(computer.target / "release" / NAMES[1])

    assert programbuilds.damaged(computer.root)
    assert not programbuilds.in_use(computer.root)
    with pytest.raises(BuildError, match="is not there"):
        programbuilds.use(computer.root, computer.new, computer.old)
    assert computer.obtain(computer.second) == computer.new

    assert "gh" in computer.site.names()
    assert not programbuilds.damaged(computer.root)
    assert programbuilds.in_use(computer.root) == computer.new


def test_a_build_from_before_the_sums_is_whole_and_gets_them(computer: Computer) -> None:
    computer.obtain(computer.second)
    computer.at(computer.second)
    sums = computer.target / "programs" / computer.new / "SHA256SUMS"
    whole = sums.read_text()
    sums.unlink()
    programbuilds.use(computer.root, computer.new, computer.old)

    assert not programbuilds.damaged(computer.root)
    programbuilds.note_sums(computer.root)

    assert sums.read_text() == whole
    damage(computer.target / "release" / NAMES[0])
    programbuilds.note_sums(computer.root)
    assert programbuilds.damaged(computer.root)


def _renames(monkeypatch: pytest.MonkeyPatch, computer: Computer) -> list[bool]:
    """Note before and after each rename whether the checkout has all its programs."""
    there: list[bool] = []
    release = computer.target / "release"

    def look() -> None:
        there.append(all((release / name).is_file() for name in NAMES))

    swapped, rename = programbuilds._swapped, Path.rename

    def looked_at(one: Path, other: Path) -> bool:
        look()
        done = swapped(one, other)
        look()
        return done

    def renamed(self: Path, target: Path) -> Path:
        look()
        done = rename(self, target)
        look()
        return done

    monkeypatch.setattr(programbuilds, "_swapped", looked_at)
    monkeypatch.setattr(Path, "rename", renamed)
    return there


def test_a_damaged_build_and_the_new_one_change_places_in_one_step(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kill between two renames would leave a checkout that has no programs."""
    damage(computer.target / "release" / NAMES[1])
    there = _renames(monkeypatch, computer)

    assert computer.obtain("HEAD") == computer.old

    assert there
    assert all(there)
    assert not programbuilds.damaged(computer.root)
    assert {one.name for one in computer.target.iterdir()} == {"programs", "release"}


def test_a_drive_that_cannot_swap_gets_the_new_build_too(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(programbuilds, "_RENAME_EXCHANGE", 1 << 30)  # no such way to rename
    damage(computer.target / "release" / NAMES[1])

    assert computer.obtain("HEAD") == computer.old

    assert not programbuilds.damaged(computer.root)
    assert computer.runs() == {computer.old}
    assert {one.name for one in computer.target.iterdir()} == {"programs", "release"}


def test_a_drive_that_cannot_swap_keeps_a_build_when_the_new_one_finds_no_room(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(programbuilds, "_RENAME_EXCHANGE", 1 << 30)
    program = computer.target / "release" / NAMES[1]
    damage(program)
    damaged = program.read_bytes()
    kept, rename = computer.target / "programs" / computer.old, Path.rename

    def renamed(self: Path, target: Path) -> Path:
        if target == kept and self.name == "ready":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", renamed)
    with pytest.raises(BuildError, match="No space"):
        computer.obtain("HEAD")

    assert program.read_bytes() == damaged


def test_a_swap_that_fails_for_want_of_room_is_not_tried_in_another_way(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object) -> int:
        ctypes.set_errno(errno.ENOSPC)
        return -1

    program = computer.target / "release" / NAMES[1]
    damage(program)
    damaged = program.read_bytes()
    monkeypatch.setattr(
        programbuilds.ctypes, "CDLL", lambda *_, **__: SimpleNamespace(renameat2=full)
    )

    with pytest.raises(BuildError, match="No space"):
        computer.obtain("HEAD")

    assert program.read_bytes() == damaged


def test_a_drive_that_cannot_swap_can_keep_the_way_back_again_and_again(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(programbuilds, "_RENAME_EXCHANGE", 1 << 30)
    builds = computer.target / "programs"
    shutil.rmtree(computer.target / "release")
    write_programs(computer.target / "release", computer.old)

    for _ in range(2):
        damage(builds / computer.old / NAMES[0])
        assert programbuilds.save(computer.root) == computer.old
        assert programbuilds.Build(NAMES, computer.old).is_in(builds / computer.old)
        assert {one.name for one in builds.iterdir()} == {computer.old, "current"}


def test_nobody_else_can_write_the_sums(computer: Computer) -> None:
    before = os.umask(0)
    try:
        digest = computer.obtain(computer.second)
    finally:
        os.umask(before)

    sums = computer.target / "programs" / str(digest) / programbuilds.SUMS
    assert sums.stat().st_mode & 0o777 == 0o644


def test_the_way_back_is_kept_whole_though_a_damaged_copy_is_there(computer: Computer) -> None:
    kept = computer.target / "programs" / computer.old
    shutil.rmtree(computer.target / "release")
    write_programs(computer.target / "release", computer.old)
    damage(kept / NAMES[0])

    assert programbuilds.save(computer.root) == computer.old

    assert programbuilds.Build(NAMES, computer.old).is_in(kept)
    computer.obtain(computer.second)
    computer.at(computer.second)
    programbuilds.use(computer.root, computer.new, computer.old)
    computer.at(computer.first)
    programbuilds.use(computer.root, computer.old, computer.new)
    assert computer.runs() == {computer.old}


@pytest.mark.parametrize("said", ["", "x", "\xff", "0" * 64 + "  jarvis-engine\n"])
def test_sums_that_do_not_name_each_program_vouch_for_none(computer: Computer, said: str) -> None:
    computer.obtain(computer.second)
    sums = computer.target / "programs" / computer.new / "SHA256SUMS"
    sums.write_text(said, encoding="latin-1")
    computer.at(computer.second)
    with pytest.raises(BuildError, match="is not there"):
        programbuilds.use(computer.root, computer.new, computer.old)


def test_what_cargo_built_in_the_checkout_has_no_sums(computer: Computer, tools: set[str]) -> None:
    del tools
    computer.at(computer.first)
    write_programs(computer.target / "release", computer.old)
    programbuilds.note_sums(computer.root)
    assert not programbuilds.damaged(computer.root)
    assert not (computer.target / "release" / "SHA256SUMS").exists()


def test_a_build_that_is_not_there_is_not_used(computer: Computer) -> None:
    computer.at(computer.second)
    with pytest.raises(BuildError, match="is not there"):
        programbuilds.use(computer.root, computer.new, computer.old)
    assert computer.runs() == {computer.old}


def test_the_programs_are_all_switched_by_one_rename(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    computer.obtain(computer.second)
    computer.at(computer.second)
    seen: list[set[str]] = []
    really = Path.replace

    def replace(path: Path, to: os.PathLike[str]) -> Path:
        seen.append(computer.runs())
        done = really(path, to)
        seen.append(computer.runs())
        return done

    monkeypatch.setattr(Path, "replace", replace)
    programbuilds.use(computer.root, computer.new, computer.old)
    assert seen == [{computer.old}, {computer.new}]


@pytest.mark.parametrize("compiled", [False, True])
def test_a_build_is_on_the_drive_before_it_has_its_name(
    computer: Computer, monkeypatch: pytest.MonkeyPatch, *, compiled: bool
) -> None:
    """A power cut then leaves the build before, and no empty programs."""
    done: list[str] = []
    rename = Path.rename

    def renamed(path: Path, to: Path) -> Path:
        done.append(f"rename to {to.name}")
        return rename(path, to)

    def written(opened: int) -> None:
        done.append(Path(f"/proc/self/fd/{opened}").readlink().name)

    monkeypatch.setattr(Path, "rename", renamed)
    monkeypatch.setattr(os, "fsync", written)
    if compiled:  # by Cargo in the checkout, and kept for the way back
        for name in NAMES:
            (computer.target / "release" / name).unlink()
        programbuilds.shutil.rmtree(computer.target / "programs")
        write_programs(computer.target / "release", computer.old)
        digest = programbuilds.save(computer.root)
    else:
        digest = computer.obtain(computer.second)

    named = done.index(f"rename to {digest}")
    assert set(NAMES) < set(done[:named])
    assert done[named - 1] not in NAMES  # the folder that holds them
    assert done[named + 1] == "programs"


def test_an_archive_cannot_put_a_link_in_the_place_of_a_program(tmp_path: Path) -> None:
    archive = tmp_path / "a.tar.zst"
    with programbuilds.tarfile.open(archive, "w:zst") as files:
        link = programbuilds.tarfile.TarInfo(NAMES[0])
        link.type, link.linkname = programbuilds.tarfile.SYMTYPE, "/bin/sh"
        files.addfile(link)
    with pytest.raises(BuildError, match="no usable jarvis-engine"):
        programbuilds.unpack(archive, tmp_path / "out", programbuilds.Build(NAMES, "0" * 64))


@pytest.mark.parametrize("name", ["../jarvis-web", "/bin/sh", ".."])
def test_a_list_that_leads_out_of_the_checkout_is_not_read(tmp_path: Path, name: str) -> None:
    write_sources(tmp_path)
    path = tmp_path / hostprogram.LIST
    for wrong in (NAMES[0], "cli-rs/engine"):
        write_sources(tmp_path)
        path.write_text(path.read_text(encoding="utf-8").replace(wrong, name), encoding="utf-8")
        with pytest.raises(OSError, match="outside the checkout"):
            hostprogram.programs(tmp_path)
