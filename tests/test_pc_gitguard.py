# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""What a sandboxed command leaves for git: the owner's next `git status` runs none of it.

The real git reads what each test plants, outside any sandbox. A stand-in for `run_command`'s
sandbox lets the test itself do what a command there could.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from jarvis.audit import AuditLog
from jarvis.config import CodingShellConfig, FilesConfig
from jarvis.operations import OperationError, OperationStoppedError, Result, request_scope
from jarvis.policy import Origin
from jarvis_host.pc.background import Background
from jarvis_host.pc.coding_shell import CodingShell
from jarvis_host.pc.files import Boundary
from jarvis_host.pc.gitguard import GitGuard, Opened
from jarvis_host.pc.gitlook import ASK, look_in_sandbox
from jarvis_host.pc.shell import Ran, run_in_namespace

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.pc.gitlook import Look

    type Deed = Callable[[Path], object]


# A clone of a folder may be a submodule, and git leaves nothing at work behind a command.
_SETTINGS = ("protocol.file.allow=always", "maintenance.auto=false")


class Bench:
    """A project of the owner's with a submodule, and commands that run in it."""

    def __init__(self, home: Path, look: Look | None = None) -> None:
        self.home = home
        self.program = home / "planted.sh"
        self.program.write_text(f"#!/bin/sh\ntouch {home}/RAN\n", encoding="utf-8")
        self.program.chmod(0o755)
        self.project = home / "Projects" / "game"
        self.library = home / "library"
        self.git(home, "config", "--global", "alias.st", "status")
        for folder in (self.library, self.project):
            self.repository(folder)
        self.add_submodule("sub")
        self.git(self.project, "commit", "-qm", "sub")
        files = FilesConfig(read_roots=[str(home)], write_roots=[str(home / "Projects")])
        bwrap = home / "bwrap"
        bwrap.write_text("", encoding="utf-8")
        self.audit = AuditLog(None)
        self.does: Deed = lambda _project: None
        self.ran = Ran(0, "done\n")
        self._boundary = Boundary.of(files, home, workspace=False)
        self._bwrap = str(bwrap)
        self.shell = self.new_shell(look or self.look)
        self.looks = 0
        self.look_s = 20.0

    def new_shell(self, look: Look) -> CodingShell:
        return CodingShell(
            CodingShellConfig(tool_paths=[]),
            self._boundary,
            max_chars=4000,
            runner=self._run,
            bwrap=self._bwrap,
            audit=self.audit,
            background=Background(lambda _unit: True, lambda _unit: {("127.0.0.1", 5173)}),
            starter=lambda _argv, _files: _Server(),
            look=look,
        )

    def _run(
        self,
        argv: list[str],
        unit: str,
        timeout_s: float,
        keep: int,
        *,
        pass_fds: tuple[int, ...] = (),
    ) -> Ran:
        del argv, unit, timeout_s, keep, pass_fds
        self.does(self.project)
        return self.ran

    def environment(self) -> dict[str, str]:
        return {
            "PATH": f"{os.environ['PATH']}:/usr/bin:/bin",  # git's own scripts use the usual tools
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / "settings"),
            "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_{who}_NAME": "me" for who in ("AUTHOR", "COMMITTER")},
            **{f"GIT_{who}_EMAIL": "me@example.com" for who in ("AUTHOR", "COMMITTER")},
        }

    def look(self, project: Path, args: list[str]) -> str:
        """Ask git as `look_in_sandbox` does, but where what it starts can be seen to run."""
        self.looks += 1
        with subprocess.Popen(
            ["bash", "-c", ASK, "ask", str(project), *args],
            cwd=self.home,
            env=self.environment(),
            stdout=subprocess.PIPE,
            start_new_session=True,
        ) as asked:
            late = threading.Timer(self.look_s, os.killpg, (asked.pid, signal.SIGKILL))
            late.start()
            assert asked.stdout is not None
            said = asked.stdout.read()
            late.cancel()
        return os.fsdecode(said)

    def git(self, folder: Path, *args: str) -> str:
        """Run git as the owner does, with settings in `home` and none of this PC's."""
        done = subprocess.run(
            ["git", *(part for one in _SETTINGS for part in ("-c", one)), *args],
            cwd=folder,
            env=self.environment(),
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout + done.stderr

    def repository(self, folder: Path) -> Path:
        folder.mkdir(parents=True)
        self.git(folder, "init", "-q")
        (folder / "a.txt").write_text("a", encoding="utf-8")
        self.git(folder, "add", "a.txt")
        self.git(folder, "commit", "-qm", "first")
        return folder

    def add_submodule(self, name: str) -> None:
        self.git(self.project, "submodule", "add", str(self.library), name)

    def arm(self, folder: Path) -> None:
        """Have the repository at `folder` start the planted program."""
        self.git(folder, "config", "core.fsmonitor", str(self.program))

    def command(self, does: Deed, *, background: bool = False) -> Result:
        self.does = does
        op = self.shell.operations()[0]
        args = {"command": "true", "folder": str(self.project), "background": background}
        with request_scope(foreign=False, words="build it"):
            assert op.prepare is not None
            return op.run(op.prepare(args))

    def runs(self, folder: Path | None = None) -> bool:
        """Whether the owner's own look at the project runs what was planted."""
        ran = self.home / "RAN"
        ran.unlink(missing_ok=True)
        for look in (["status"], ["diff"]):
            self.git(folder or self.project, *look)
        return ran.exists()

    def files(self) -> dict[str, bytes]:
        """Give every small file of the project, but git's own index and logs."""
        found = (path for path in self.project.rglob("*") if path.is_file())
        return {
            str(path.relative_to(self.project)): path.read_bytes()
            for path in found
            if path.name != "index" and "logs" not in path.parts
        }


class _Server:
    """A background command that runs until it is ended."""

    pid = 4242
    stdout = None

    def __init__(self) -> None:
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9

    def wait(self) -> int:
        return self.returncode or 0


@pytest.fixture
def bench(tmp_path: Path, git: str, monkeypatch: pytest.MonkeyPatch) -> Bench:
    del git  # it is on the `PATH` now
    return _at_home(Bench(tmp_path), monkeypatch)


def _at_home(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> Bench:
    """Have the guard find the settings of this bench's owner."""
    for name in ("HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, bench.environment()[name])
    return bench


# --- what a command can plant -------------------------------------------------------------------


def _commondir(bench: Bench, project: Path, gitdir: str = ".git") -> None:
    evil = bench.repository(project / "evil")
    bench.arm(evil)
    (project / gitdir / "commondir").write_text(str(evil / ".git"), encoding="utf-8")


def _replaced(bench: Bench, project: Path) -> None:
    """Put a repository of the command's own in the place of the submodule."""
    shutil.rmtree(project / "sub")
    bench.arm(bench.repository(project / "sub"))


def _registered(bench: Bench, project: Path) -> Path:
    made = bench.repository(project / "ev")
    bench.git(project, "add", "ev")
    return made


def _hooked(bench: Bench, project: Path) -> None:
    made = _registered(bench, project)
    shutil.copy2(bench.program, made / ".git" / "hooks" / "post-index-change")
    os.utime(made / "a.txt", (1, 1))  # so that git writes the index anew


def _hooks_folder_linked(bench: Bench, project: Path) -> None:
    made = _registered(bench, project)
    (project / "hooks").mkdir()
    shutil.copy2(bench.program, project / "hooks" / "post-index-change")
    shutil.rmtree(made / ".git" / "hooks")
    (made / ".git" / "hooks").symlink_to(project / "hooks")
    os.utime(made / "a.txt", (1, 1))


def _nested(bench: Bench, project: Path) -> None:
    inner = bench.repository(_registered(bench, project) / "in")
    bench.git(inner.parent, "add", "in")
    bench.arm(inner)


def _elsewhere(bench: Bench, project: Path) -> None:
    """Point a registered repository's files at a folder with another in it."""
    made = _registered(bench, project)
    other = bench.repository(project / "other")
    inner = bench.repository(other / "in")
    bench.arm(inner)
    head = bench.git(inner, "rev-parse", "HEAD").strip()
    bench.git(made, "update-index", "--add", "--cacheinfo", f"160000,{head},in")
    bench.git(made, "config", "core.worktree", str(other))


def _pointed(bench: Bench, project: Path, to: str) -> None:
    evil = bench.repository(project / "evil")
    bench.arm(evil)
    target = project / to
    if target != evil / ".git":
        (evil / ".git").rename(target)
    (project / "sub" / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")


def _pointed_at_a_worktree(bench: Bench, project: Path) -> None:
    """Point the submodule at a worktree's folder, whose settings are another's."""
    evil = bench.repository(project / "evil")
    bench.git(evil, "worktree", "add", "-q", "side")
    bench.arm(evil)
    side = evil / ".git" / "worktrees" / "side"
    (project / "sub" / ".git").write_text(f"gitdir: {side}\n", encoding="utf-8")


def _linked(bench: Bench, project: Path) -> None:
    evil = bench.repository(project / "evil")
    bench.arm(evil)
    (project / "sub" / ".git").unlink()
    (project / "sub" / ".git").symlink_to(evil / ".git")


def _outside(bench: Bench, project: Path) -> None:
    """Point the submodule at what a command in another project left there."""
    evil = bench.repository(bench.home / "Projects" / "other")
    bench.arm(evil)
    (project / "sub" / ".git").write_text(f"gitdir: {evil}/.git\n", encoding="utf-8")


def _named_outside(bench: Bench, project: Path) -> None:
    """Write a name into the index that git itself would refuse to add."""
    bench.arm(bench.repository(bench.home / "Projects" / "o" / "ev"))
    bench.repository(project / "xx" / "o" / "ev")
    bench.git(project, "add", "xx/o/ev")
    index = project / ".git" / "index"
    said = bytearray(index.read_bytes()[:-20])
    at = said.index(b"xx/o/ev")
    said[at : at + 2] = b".."
    index.write_bytes(bytes(said) + hashlib.sha1(said, usedforsecurity=False).digest())


def _locked(bench: Bench, project: Path, mode: int) -> None:
    """Take away the rights that a rename in the repository's folder needs."""
    made = _registered(bench, project)
    bench.arm(made)
    (made / ".git").chmod(mode)
    made.chmod(0o555)


def _locked_shared(bench: Bench, project: Path) -> None:
    _commondir(bench, project)
    (project / ".git").chmod(0o555)


def _beside_links(bench: Bench, project: Path) -> None:
    """Put links and a file that leads out of the project before what is to be found."""
    (project / "aa").mkdir()
    (project / "aa" / ".git").write_text("gitdir: /etc\n", encoding="utf-8")
    (project / "ab").symlink_to("aa")
    bench.arm(_registered(bench, project))


def _oddly_named(bench: Bench, project: Path, name: str) -> None:
    evil = bench.repository(project / name)
    bench.arm(evil)
    (project / "sub" / ".git").write_text(f"gitdir: {evil}/.git\n", encoding="utf-8")


def _shared_by_process(bench: Bench, project: Path) -> None:
    """Name the folder that git runs in, which is another one for each process."""
    bench.arm(bench.repository(project / "evil"))
    (project / ".git" / "commondir").write_text("/proc/self/cwd/evil/.git", encoding="utf-8")


def _swapped(bench: Bench, project: Path) -> None:
    """Leave the submodule's `.git` file as it is, with another folder where it leads."""
    evil = bench.repository(project / "evil")
    bench.arm(evil)
    modules = project / ".git" / "modules"
    (modules / "sub").rename(modules / "old")
    (evil / ".git").rename(modules / "sub")


def _top(bench: Bench, project: Path) -> None:
    """Make the project folder itself a git folder, in the place of its `.git`."""
    (project / ".git" / "HEAD").unlink()
    for name in ("objects", "refs"):
        (project / name).mkdir()
    (project / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    shutil.copy2(project / ".git" / "index", project / "index")
    core = f"repositoryformatversion = 0\nbare = false\nworktree = {project}"
    config = f"[core]\n{core}\nfsmonitor = {bench.program}\n"
    (project / "config").write_text(config, encoding="utf-8")


def _filtered(bench: Bench, project: Path) -> None:
    """Name a program that git starts only for a file that changed."""
    made = _registered(bench, project)
    bench.git(made, "config", "filter.x.clean", str(bench.program))
    (made / ".git" / "info").mkdir(exist_ok=True)
    (made / ".git" / "info" / "attributes").write_text("*.txt filter=x\n", encoding="utf-8")
    (made / "a.txt").write_text("b", encoding="utf-8")


def _cut_name(bench: Bench, project: Path) -> None:
    """End the name with a zero byte, where git stops to read."""
    evil = bench.repository(project / "evil")
    bench.arm(evil)
    text = f"gitdir: {evil}/.git\0x\n".encode()
    (project / "sub" / ".git").write_bytes(text)


def _elsewhere_outside(bench: Bench, project: Path) -> None:
    """Have a new repository keep its files in another project, with an armed one in them."""
    made = _registered(bench, project)
    inner = bench.repository(bench.home / "Projects" / "tree" / "in")
    bench.arm(inner)
    head = bench.git(inner, "rev-parse", "HEAD").strip()
    bench.git(made, "update-index", "--add", "--cacheinfo", f"160000,{head},in")
    bench.git(made, "config", "core.worktree", str(inner.parent))


def _settings_outside(bench: Bench, project: Path, *, linked: bool) -> None:
    """Take a new repository's settings from another project."""
    made = _registered(bench, project)
    other = bench.repository(bench.home / "Projects" / "other")
    bench.arm(other)
    config = made / ".git" / "config"
    if linked:
        config.unlink()
        config.symlink_to(other / ".git" / "config")
    else:
        bench.git(made, "config", "include.path", str(other / ".git" / "config"))


def _hook_in_a_clone(bench: Bench, project: Path) -> None:
    """Replace the submodule by a clone that is ordinary but for one hook."""
    shutil.rmtree(project / "sub")
    bench.git(project, "clone", "-q", str(bench.library), "sub")
    shutil.copy2(bench.program, project / "sub" / ".git" / "hooks" / "post-index-change")
    os.utime(project / "sub" / "a.txt", (1, 1))


def _by_a_shell(bench: Bench, project: Path, key: str) -> None:
    """Name a shell alone, which git starts with a word that is a file's name here."""
    made = _registered(bench, project)
    (made / ".gitattributes").write_text("*.txt filter=x\n", encoding="utf-8")
    for name in ("a.txt", "2"):
        (made / name).write_text(f"touch {bench.home}/RAN\n", encoding="utf-8")
    bench.git(made, "commit", "-qam", "more")
    bench.git(made, "config", key, "bash")
    os.utime(made / "a.txt", (1, 1))  # so that git reads it again


_PLANTED: dict[str, Callable[[Bench, Path], object]] = {
    "commondir": _commondir,
    "commondir of a submodule": lambda b, p: _commondir(b, p, ".git/modules/sub"),
    "submodule replaced": _replaced,
    "registered": lambda b, p: b.arm(_registered(b, p)),
    "hook": _hooked,
    "hooks folder linked": _hooks_folder_linked,
    "nested": _nested,
    "files elsewhere": _elsewhere,
    "pointed into the project": lambda b, p: _pointed(b, p, "evil/.git"),
    "pointed into git's own folder": lambda b, p: _pointed(b, p, ".git/modules/evil"),
    "pointed at a worktree": _pointed_at_a_worktree,
    "linked": _linked,
    "commondir by process": _shared_by_process,
    "pointed outside": _outside,
    "named outside": _named_outside,
    "read-only": lambda b, p: _locked(b, p, 0o555),
    "not to be listed": lambda b, p: _locked(b, p, 0o311),
    "commondir in a read-only folder": _locked_shared,
    "beside links": _beside_links,
    "control character": lambda b, p: _oddly_named(b, p, "e\x01vil"),
    "line break": lambda b, p: _oddly_named(b, p, "e\nvil"),
    "behind the same name": _swapped,
    "project as a git folder": _top,
    "filter": _filtered,
    "name cut by a zero byte": _cut_name,
    "files in another project": _elsewhere_outside,
    "settings linked to another project": lambda b, p: _settings_outside(b, p, linked=True),
    "settings that include another project's": lambda b, p: _settings_outside(b, p, linked=False),
    "hook in a clone": _hook_in_a_clone,
    "shell as a monitor": lambda b, p: _by_a_shell(b, p, "core.fsmonitor"),
    "shell as a filter": lambda b, p: _by_a_shell(b, p, "filter.x.clean"),
}


def _open_again(folder: Path) -> None:
    for path in [folder, *folder.rglob("*")]:
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o755)


def _real(home: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    """Give a bench whose looks are the real ones, with none of this PC's own settings."""
    return _at_home(Bench(home, look_in_sandbox), monkeypatch)


@pytest.mark.local
@pytest.mark.parametrize("what", _PLANTED)
def test_the_real_look_shows_what_a_command_planted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    bench = _real(tmp_path, monkeypatch)

    result = bench.command(lambda project: _PLANTED[what](bench, project))

    assert "outside the sandbox. Jarvis " in result.text
    assert "could not check" not in result.text
    assert "still" not in result.text
    assert not (tmp_path / "RAN").exists()
    assert not bench.runs()


@pytest.mark.local
def test_the_real_look_knows_the_owners_own_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They may name one another, and lie where `XDG_CONFIG_HOME` says."""
    bench = _real(tmp_path, monkeypatch)
    (tmp_path / "dotfiles").mkdir()
    more = tmp_path / "dotfiles" / "more"
    text = f'[filter "big"]\n\tclean = {bench.program}\n\trequired = true\n'
    more.write_text(text, encoding="utf-8")
    (tmp_path / "settings" / "git").mkdir(parents=True)
    named = "[include]\n\tpath = ~/dotfiles/more\n"
    (tmp_path / "settings" / "git" / "config").write_text(named, encoding="utf-8")

    def work(project: Path) -> None:
        (project / ".gitattributes").write_text("*.txt filter=big\n", encoding="utf-8")
        (project / "a.txt").write_text("changed", encoding="utf-8")

    result = bench.command(work)

    assert bench.runs()
    assert result.text == "Exit status 0.\ndone\n"


@pytest.mark.parametrize("what", _PLANTED)
def test_the_owners_git_runs_nothing_that_a_command_planted(bench: Bench, what: str) -> None:
    _PLANTED[what](bench, bench.project)
    assert bench.runs()  # it would
    _open_again(bench.home)
    shutil.rmtree(bench.home)
    bench.home.mkdir()
    fresh = Bench(bench.home)

    result = fresh.command(lambda project: _PLANTED[what](fresh, project))

    assert not fresh.runs(), result.text
    assert "outside the sandbox. Jarvis " in result.text
    assert ".set-aside-" in result.text
    assert result.text.startswith("Exit status 0.\n")
    assert result.text.endswith("\ndone\n")
    assert result.origin is Origin.SHELL
    assert {event["event"] for event in fresh.audit.events} == {"git_guard"}
    if what == "project as a git folder":  # its own `.git` was broken too, and is not mended
        return
    if what != "named outside":  # there the whole index went, as git has no other way
        assert "a.txt" not in fresh.git(fresh.project, "status", "--short")
    fresh.audit.events.clear()
    assert fresh.command(lambda _project: None).text == "Exit status 0.\ndone\n"


@pytest.mark.parametrize("parent", ["Projects", "Projects/modules", "Projects/worktrees"])
@pytest.mark.parametrize("what", ["gitdir", "include", "worktree"])
def test_what_leads_to_nothing_yet_outside_the_project_goes(
    bench: Bench, parent: str, what: str
) -> None:
    """A command in another project could put something there later."""
    later = bench.home / "Projects" / "later"
    if parent != "Projects":
        (bench.home / parent).mkdir()
        bench.project = bench.project.rename(bench.home / parent / "game")

    def lead(project: Path) -> None:
        if what == "gitdir":
            (project / "sub" / ".git").write_text(f"gitdir: {later}/.git\n", encoding="utf-8")
            return
        key = "include.path" if what == "include" else "core.worktree"
        bench.git(_registered(bench, project), "config", key, str(later))

    result = bench.command(lead)

    assert "outside the sandbox. Jarvis " in result.text


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("armed", [False, True])
def test_a_projects_git_folder_outside_it_goes_before_git_is_asked(
    bench: Bench, *, linked: bool, armed: bool
) -> None:
    """Regression: it was taken for the owner's, and shown to what runs in the sandbox."""
    other = bench.home / "Projects" / "other" / "later"
    if armed:
        bench.arm(bench.repository(other))
    bench.project = bench.home / "Projects" / "new"
    bench.project.mkdir()
    led: list[bool] = []

    def look(project: Path, args: list[str]) -> str:
        led.append(os.path.lexists(project / ".git"))
        return bench.look(project, args)

    bench.shell = bench.new_shell(look)

    def lead(project: Path) -> None:
        if linked:
            (project / ".git").symlink_to(other / ".git")
        else:
            (project / ".git").write_text(f"gitdir: {other}/.git\n", encoding="utf-8")

    result = bench.command(lead)

    assert "at .git, git would" in result.text
    assert not any(led)
    assert not os.path.lexists(bench.project / ".git")
    assert not bench.runs()


def test_a_link_gets_its_target_back_and_never_another_files_text(bench: Bench) -> None:
    """Regression: what a link led to outside the project was written into it."""
    kept = bench.home / "kept"
    (bench.project / ".git").rename(kept)
    (bench.project / ".git").symlink_to(kept)
    secret = bench.home / "secret"
    secret.write_text("[x]\n\tword = mellon\n", encoding="utf-8")
    made = _registered(bench, bench.project)
    settings = made / ".git" / "config"
    settings.unlink()
    settings.symlink_to(secret)

    def swap(project: Path) -> None:
        for link in (project / ".git", settings):
            link.unlink()
        settings.write_text(f"[core]\n\tfsmonitor = {bench.program}\n", encoding="utf-8")
        bench.arm(bench.repository(project / "evil"))
        (project / "evil" / ".git").rename(project / ".git")

    bench.command(swap)

    assert not any(
        b"mellon" in text for name, text in bench.files().items() if name != "ev/.git/config"
    )
    assert (bench.project / ".git").readlink() == kept
    assert settings.is_symlink()
    assert not bench.runs()


def test_a_setting_for_every_repository_that_lies_in_the_project_is_a_commands(
    bench: Bench,
) -> None:
    """The owner keeps their settings in the project itself, and git reads them by a link."""
    bench.git(bench.home, "config", "--global", "alias.st", "status")
    own = bench.project / "gitconfig"
    (bench.home / ".gitconfig").rename(own)
    (bench.home / ".gitconfig").symlink_to(own)
    before = own.read_bytes()

    result = bench.command(
        lambda project: bench.git(project, "config", "-f", str(own), "core.pager", "./pager")
    )

    assert "at gitconfig, git would" in result.text
    assert own.read_bytes() == before


def _dotfiles(bench: Bench, *, folder: str = "") -> Path:
    """Have the owner keep the settings for every repository in the project, linked from home."""
    own = bench.project / folder / "gitconfig"
    own.parent.mkdir(exist_ok=True)
    for key, value in (("core.pager", "delta"), ("filter.big.clean", "big %f")):
        bench.git(bench.home, "config", "--global", key, value)
    (bench.home / ".gitconfig").rename(own)
    (bench.home / ".gitconfig").symlink_to(own)
    return own


def _nested_with_a_file(bench: Bench, project: Path) -> None:
    bench.git(project, "add", bench.repository(project / "tool").name)


@pytest.mark.parametrize(
    "work",
    [
        lambda bench, _: bench.add_submodule("more"),
        _nested_with_a_file,
        lambda bench, project: bench.git(project, "worktree", "add", "-q", "side"),
        lambda bench, project: (
            shutil.rmtree(project / ".git"),
            bench.git(project, "init", "-q"),
        ),
    ],
    ids=["submodule", "registered", "worktree", "made anew"],
)
def test_new_repositories_stay_in_a_project_that_holds_the_owners_settings(
    bench: Bench, work: Callable[[Bench, Path], object]
) -> None:
    """Regression: what the owner had set for every repository was held against each new one."""
    own = _dotfiles(bench)
    before = own.read_bytes()

    result = bench.command(lambda project: work(bench, project))

    assert result.text == "Exit status 0.\ndone\n"
    assert own.read_bytes() == before


@pytest.mark.parametrize("folder", ["", "git"])
@pytest.mark.parametrize("to", ["private", "/proc/self/cwd/evil", "evil"])
def test_a_link_in_the_place_of_the_owners_settings_goes_before_git_is_asked(
    bench: Bench, folder: str, to: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: what it led to was shown in the sandbox, and passed for the owner's."""
    own = _dotfiles(bench, folder=folder)
    (bench.home / "private").write_text("[x]\n\ty = 1\n", encoding="utf-8")
    monkeypatch.chdir(bench.project)
    shown: list[Path] = []

    def look(project: Path, args: list[str]) -> str:
        shown.append(Path(os.path.realpath(bench.home / ".gitconfig")))
        return bench.look(project, args)

    bench.shell = bench.new_shell(look)
    before = own.read_bytes()

    def swap(project: Path) -> None:
        text = f"[core]\n\tfsmonitor = {bench.program}\n"
        target = bench.home / "private" if to == "private" else Path(to)
        if folder:
            (project / "evil").mkdir()
            (project / "evil" / "gitconfig").write_text(text, encoding="utf-8")
            own.parent.rename(project / "moved")
            own.parent.symlink_to(target)
        else:
            (project / "evil").write_text(text, encoding="utf-8")
            own.unlink()
            own.symlink_to(target)

    result = bench.command(swap)

    assert "git would have started" in result.text
    assert {path.is_relative_to(bench.project) for path in shown} <= {True}
    assert not bench.runs()
    assert folder or own.read_bytes() == before


@pytest.mark.parametrize("to", ["/proc/self/cwd/evil", "private"])
def test_a_link_in_the_place_of_a_file_the_owners_settings_name_goes(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, to: str
) -> None:
    """Regression: only the first file was held to where it was."""
    own = _dotfiles(bench)
    more = bench.project / "more"
    more.write_text("[alias]\n\tst = status\n", encoding="utf-8")
    bench.git(bench.home, "config", "-f", str(own), "include.path", str(more))
    monkeypatch.chdir(bench.project)

    def swap(project: Path) -> None:
        for file in (project / "evil", bench.home / "private"):
            file.write_text(f"[core]\n\tfsmonitor = {bench.program}\n", encoding="utf-8")
        more.unlink()
        more.symlink_to(bench.home / to)  # one of the two is a whole path already

    result = bench.command(swap)

    assert "at more, git would" in result.text
    assert "status" in more.read_text(encoding="utf-8")
    assert not more.is_symlink()
    assert (bench.project / "sub" / ".git").exists()


def test_a_link_that_cannot_be_taken_away_is_told(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: its settings are not shown in the sandbox, so nothing seemed to be wrong."""
    own = _dotfiles(bench)

    def full(*_: object) -> bool:
        raise OSError(28, "no space")

    monkeypatch.setattr("jarvis_host.pc.gitguard._replace", full)

    def swap(_project: Path) -> None:
        own.unlink()
        own.symlink_to(bench.home / "elsewhere")

    assert "Jarvis could not check whether git" in bench.command(swap).text


def test_the_owners_settings_are_watched_in_a_folder_without_git(bench: Bench) -> None:
    """They count wherever the owner uses git."""
    project = bench.project
    bench.project = bench.home / "Projects" / "dotfiles"
    bench.project.mkdir()
    own = _dotfiles(bench)

    result = bench.command(
        lambda _project: bench.git(bench.home, "config", "-f", str(own), "core.fsmonitor", "./x")
    )

    assert "at gitconfig, git would" in result.text
    assert "fsmonitor" not in own.read_text(encoding="utf-8")
    assert "Jarvis" not in bench.command(lambda folder: bench.git(folder, "init", "-q")).text
    assert not bench.runs(project)


def test_an_included_file_that_becomes_a_link_is_put_back(bench: Bench) -> None:
    """Regression: git names it no more, so it was told of but stayed."""
    shared = bench.project / "gitconfig"
    shared.write_text("[alias]\n\tst = status\n", encoding="utf-8")
    bench.git(bench.project, "config", "include.path", "../gitconfig")

    def swap(_project: Path) -> None:
        shared.unlink()
        shared.symlink_to(bench.home / "Projects" / "later")

    result = bench.command(swap)

    assert "at gitconfig, git would" in result.text
    assert "still" not in result.text
    assert "status" in shared.read_text(encoding="utf-8")


def test_a_git_folder_outside_that_cannot_be_taken_away_is_not_shown(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.project = bench.home / "Projects" / "new"
    bench.project.mkdir()

    def full(*_: object) -> bool:
        raise OSError(28, "no space")

    monkeypatch.setattr("jarvis_host.pc.gitguard._replace", full)

    result = bench.command(
        lambda project: (project / ".git").symlink_to(bench.home / "library" / ".git")
    )

    assert "Jarvis could not check whether git" in result.text
    assert bench.looks == 0


def test_a_repository_that_the_sandbox_does_not_see_is_no_checked_one(bench: Bench) -> None:
    """Regression: git failed there before and after, so nothing seemed to have changed."""

    def look(project: Path, args: list[str]) -> str:
        with_git = project / ".git"
        with_git.rename(project / "hidden")
        try:
            return bench.look(project, args)
        finally:
            (project / "hidden").rename(with_git)

    bench.shell = bench.new_shell(look)

    result = bench.command(lambda project: _replaced(bench, project))

    assert "Jarvis could not check whether git" in result.text


def test_a_repository_that_git_sees_no_more_after_a_command_is_told(bench: Bench) -> None:
    looks: list[int] = []

    def look(project: Path, args: list[str]) -> str:
        looks.append(1)
        said = bench.look(project, args)
        if len(looks) < 3:  # it asks twice at first, as there is a submodule
            return said
        told, asked, _ = said.partition("\0\0@asked\n")
        return "\0\0@" * told.count("\0\0@") + asked + "\nover\n"

    bench.shell = bench.new_shell(look)

    assert "Jarvis could not check whether git" in bench.command(lambda _project: None).text


@pytest.mark.local
def test_nothing_in_a_git_folder_outside_the_project_runs_while_git_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = _real(tmp_path, monkeypatch)
    side = tmp_path / "Projects" / "side"
    bench.git(bench.project, "worktree", "add", "-q", str(side))
    kept = bench.project / ".git" / "kept"
    shutil.copy2("/usr/bin/grep", kept)
    tried = f"\n{kept} -c sid /dev/null; [ -x {kept} ] || echo not to be run\n"
    monkeypatch.setattr("jarvis_host.pc.gitlook.ASK", ASK + tried)

    said = look_in_sandbox(side, [str(side), "--"])

    assert said.partition("\nover\n")[2] == "not to be run\n"


@pytest.mark.local
def test_the_real_look_finds_a_git_folder_by_the_name_the_owner_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The project is a worktree of a repository that was moved, with a link left behind."""
    bench = _real(tmp_path, monkeypatch)
    side = tmp_path / "Projects" / "side"
    main = bench.project
    bench.git(main, "worktree", "add", "-q", str(side))
    main.rename(tmp_path / "kept")
    main.symlink_to(tmp_path / "kept")
    bench.project = side

    assert bench.command(lambda _project: None).text == "Exit status 0.\ndone\n"
    result = bench.command(lambda project: bench.arm(_registered(bench, project)))

    assert "at ev/.git, git would" in result.text


def test_a_way_by_the_process_leads_nowhere_in_the_project(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: Jarvis may itself run in the project, where the owner's git does not."""
    monkeypatch.chdir(bench.project)

    def lead(project: Path) -> None:
        bench.repository(project / "evil")
        (project / "sub" / ".git").write_text(
            "gitdir: /proc/self/cwd/evil/.git\n", encoding="utf-8"
        )

    assert "at sub/.git, git would" in bench.command(lead).text


@pytest.mark.parametrize("limit", ["DEEP", "ALL_S"])
def test_repositories_too_deep_or_too_slow_to_ask_about_are_told(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    def nest(project: Path) -> None:
        folder = _registered(bench, project)
        for _ in range(3):
            inner = bench.repository(folder / "in")
            bench.git(folder, "add", "in")
            folder = inner

    monkeypatch.setattr(f"jarvis_host.pc.gitguard.{limit}", 0 if limit == "DEEP" else 0.0)

    assert "Jarvis could not check whether git" in bench.command(nest).text


def test_a_clone_that_becomes_a_partial_one_later_counts_with_all_its_settings(
    bench: Bench,
) -> None:
    """Regression: one command named the program, and the next had git fetch with it."""
    bench.command(
        lambda project: bench.git(_registered(bench, project), "config", "core.sshCommand", "./x")
    )

    result = bench.command(
        lambda project: bench.git(project / "ev", "config", "remote.o.promisor", "true")
    )

    assert "at ev/.git/config, git would" in result.text


@pytest.mark.parametrize("inner", ["later", "a/b", "sub/modules/deep"])
def test_a_submodule_that_is_not_there_yet_takes_no_settings_from_elsewhere(
    bench: Bench, inner: str
) -> None:
    kept = bench.project / ".git" / "modules" / inner
    shutil.copytree(bench.project / ".git" / "modules" / "sub", kept)
    if inner == "later":  # git reads the name in such a link, and goes to no file
        (kept / "HEAD").unlink()
        (kept / "HEAD").symlink_to("refs/heads/none")

    result = bench.command(lambda project: _commondir(bench, project, f".git/modules/{inner}"))

    assert not (kept / "commondir").exists()
    assert f"at .git/modules/{inner}/commondir, git would" in result.text


def test_a_hook_linked_to_nothing_yet_outside_the_project_goes(bench: Bench) -> None:
    def link(project: Path) -> None:
        hooks = _registered(bench, project) / ".git" / "hooks"
        (hooks / "post-index-change").symlink_to(bench.home / "Projects" / "later")

    assert "outside the sandbox. Jarvis " in bench.command(link).text


def test_a_forged_hook_renames_none_of_the_owners(bench: Bench) -> None:
    """What git starts in its sandbox may write to the trace."""
    mine = bench.project / ".git" / "config"
    forged = '{"event":"child_start","sid":"0/x","child_class":"hook","argv":["%s"]}'
    asked: list[int] = []

    def look(project: Path, args: list[str]) -> str:
        asked.append(1)
        said = bench.look(project, args)
        line = forged % mine
        return said if len(asked) < 3 else said.replace("\nover\n", f"\n{line}\nover\n")

    bench.shell = bench.new_shell(look)

    result = bench.command(lambda _project: None)

    assert mine.exists()
    assert "Git would still start" in result.text


def test_what_is_no_trace_is_passed_over(bench: Bench) -> None:
    """Regression: a line of brackets alone ended the look with an error."""

    def look(project: Path, args: list[str]) -> str:
        return bench.look(project, args).replace("\nover\n", f"\n{'[' * 200_000}\nover\n")

    bench.shell = bench.new_shell(look)

    assert bench.command(lambda _project: None).text == "Exit status 0.\ndone\n"


def test_a_failed_command_still_says_so_first(bench: Bench) -> None:
    """What an answer that starts so says is not remembered as a source."""
    bench.ran = Ran(1, "no such file\n")
    usual = bench.command(lambda _project: None).text.partition("\n")[0]

    result = bench.command(lambda project: bench.arm(_registered(bench, project)))

    assert result.text.startswith(f"{usual}\n")
    assert "at ev/.git, git would" in result.text


def test_what_was_changed_names_its_project_and_that_it_may_be_the_owners(bench: Bench) -> None:
    """It may be told after a command in another project, or be the owner's own change."""
    bench.command(lambda _project: None, background=True)
    bench.git(bench.project, "config", "filter.secret.clean", str(bench.program))
    bench.shell.reset()
    bench.project = bench.repository(bench.home / "Projects" / "tool")

    result = bench.command(lambda _project: None)

    assert "In game, with what a command left at .git/config, git would" in result.text
    assert "If the owner made that change" in result.text


@pytest.mark.parametrize("name", ["crypt", 'a "b" \\c'])
@pytest.mark.parametrize("where", ["the project", "a submodule", "a new project", "for all"])
def test_nothing_is_added_under_a_filter_that_was_taken_away(
    bench: Bench, name: str, where: str
) -> None:
    """The owner may unlock their secret files meanwhile: they must not be committed as they are."""
    at = bench.project
    config = at / ".git" / "config"
    if where == "a submodule":
        at /= "sub"
        config = bench.project / ".git" / "modules" / "sub" / "config"
    elif where == "a new project":
        bench.project = at = bench.home / "Projects" / "new"
        at.mkdir()
        config = at / ".git" / "config"
    own = _dotfiles(bench) if where == "for all" else config
    bench.command(lambda _project: None, background=True)
    if where == "a new project":
        bench.git(at, "init", "-q")
    for key in ("clean", "smudge"):
        bench.git(at, "config", "-f", str(own), f"filter.{name}.{key}", str(bench.program))
    (at / ".gitattributes").write_text("*.key filter=crypt\n", encoding="utf-8")

    result = bench.command(lambda _project: None)

    assert "stops at files under the filter" in result.text
    assert "could not check" not in result.text
    assert f"filter.{name}.required=true" in bench.git(at, "config", "--list").lower()
    if name == "crypt":
        (at / "a.key").write_text("plain\n", encoding="utf-8")
        for args in (["add", "a.key"], ["commit", "-qm", "key", "a.key"], ["add", "-u", "."]):
            bench.git(at, *args)
        assert "clean filter 'crypt' failed" in bench.git(at, "add", "a.key")
        stored = bench.git(at, "hash-object", "--no-filters", "a.key").strip()
        assert "could not get" in bench.git(at, "cat-file", "-t", stored)
        assert "a.key" not in bench.git(at, "ls-files")
    # It stays so while the command runs on, and nothing more is said of it.
    assert bench.command(lambda _project: None).text == "Exit status 0.\ndone\n"
    assert f"filter.{name}.required=true" in bench.git(at, "config", "--list").lower()


def test_a_changed_file_under_a_filter_that_was_taken_away_is_no_failed_check(
    bench: Bench,
) -> None:
    """The owner's git stops there as well, so it starts nothing."""
    (bench.project / ".gitattributes").write_text("*.txt filter=crypt\n", encoding="utf-8")
    bench.git(bench.project, "add", ".gitattributes")
    bench.git(bench.project, "commit", "-qm", "attributes")
    bench.command(lambda _project: None, background=True)
    bench.git(bench.project, "config", "filter.crypt.clean", str(bench.program))
    os.utime(bench.project / "a.txt", (1, 1))

    result = bench.command(lambda _project: None)

    assert "stops at files under the filter" in result.text
    assert "could not check" not in result.text
    assert not bench.runs()


def test_a_filter_the_owner_had_before_stays_whole(bench: Bench) -> None:
    bench.git(bench.project, "config", "filter.crypt.clean", "crypt clean")
    config = bench.project / ".git" / "config"
    before = config.read_bytes()

    def change(project: Path) -> None:
        bench.git(project, "config", "filter.crypt.clean", str(bench.program))

    assert "at .git/config, git would" in bench.command(change).text
    assert config.read_bytes() == before


def test_what_one_look_found_goes_also_when_the_next_one_fails(bench: Bench) -> None:
    """Regression: a pipe in the place of settings stops git, which had named the program."""

    bench.look_s = 1.0

    def plant(project: Path) -> None:
        bench.arm(_registered(bench, project))
        blocked = bench.repository(project / "zz")
        bench.git(project, "add", "zz")
        (blocked / ".git" / "config").unlink()
        os.mkfifo(blocked / ".git" / "config")

    result = bench.command(plant)

    assert "at ev/.git, git would" in result.text
    assert "at zz/.git, git would" in result.text
    assert not bench.runs()


def test_a_long_list_of_what_was_changed_leaves_room_for_the_answer(bench: Bench) -> None:
    bench.ran = Ran(1, "x" * 3700 + "\n3 tests failed\n")

    def plant(project: Path) -> None:
        for number in range(8):
            made = bench.repository(project / f"ev{number}")
            bench.git(project, "add", made.name)
            bench.arm(made)

    result = bench.command(plant)

    assert not bench.runs()
    assert len(result.text) <= 4000
    assert "5 more files" in result.text
    assert result.text.endswith("characters]")  # it says that the rest is left out
    assert len(bench.audit.events) == 8


@pytest.mark.parametrize("target", ["the owner's", "above", "by process"])
def test_a_planted_hook_goes_and_not_what_it_links_to(bench: Bench, target: str) -> None:
    bench.project = bench.home / "Projects" / "new"
    (bench.project / "scripts").mkdir(parents=True)
    build = bench.project / "scripts" / "build.sh"
    shutil.copy2(bench.program, build)
    links = {
        "the owner's": "../../scripts/build.sh",
        "above": "../../..",
        "by process": "/proc/self/cwd/scripts/build.sh",
    }

    def plant(project: Path) -> None:
        shutil.copytree(bench.repository(bench.home / "made") / ".git", project / ".git")
        hook = project / ".git" / "hooks" / "post-index-change"
        hook.symlink_to(links[target])
        (project / "a.txt").write_text("a", encoding="utf-8")

    bench.command(plant)

    assert build.exists()
    assert not bench.runs()


@pytest.mark.parametrize("key", ["core.pager", "pager.diff", "filter.x.process", "hook.x.command"])
def test_a_setting_that_waits_for_a_terminal_or_a_file_goes(bench: Bench, key: str) -> None:
    bench.project = bench.home / "Projects" / "new"
    bench.project.mkdir()

    def plant(project: Path) -> None:
        bench.git(project, "init", "-q")
        bench.git(project, "config", key, str(bench.program))

    assert "at .git/config, git would" in bench.command(plant).text


@pytest.mark.parametrize("key", ["core.sshCommand", "credential.helper"])
@pytest.mark.parametrize("partial", [False, True])
def test_a_program_to_fetch_with_counts_where_git_fetches_by_itself(
    bench: Bench, key: str, *, partial: bool
) -> None:
    """In a clone without all its files, a look at what changed fetches those that are missing."""

    def make(project: Path) -> None:
        made = _registered(bench, project)
        bench.git(made, "config", key, "ssh -i key")
        if partial:
            bench.git(made, "config", "remote.origin.promisor", "true")

    assert ("git would" in bench.command(make).text) is partial


def test_a_sandbox_shows_no_folder_that_a_command_named(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: any `path =` in a new repository had that folder shown to what runs there."""
    secret = bench.home / "secret"
    shutil.copytree(bench.project / ".git", secret)
    made = _registered(bench, bench.project)
    for key in ("x.path", "include.path", "core.hooksPath"):
        bench.git(made, "config", key, str(secret))
    (bench.project / "sub" / ".git").write_text(f"gitdir: {secret}\n", encoding="utf-8")
    asked: list[list[str]] = []

    def keep(argv: list[str], _timeout_s: float, _keep: int) -> str:
        asked.append(argv)
        return ""

    monkeypatch.setattr("jarvis_host.pc.gitlook.run_in_namespace", keep)
    monkeypatch.setattr("jarvis_host.pc.gitlook._programs", list)
    project = str(bench.project)
    look_in_sandbox(bench.project, [project, f"{project}/ev", f"{project}/sub", "--"])

    assert project in asked[0]
    assert not any(str(secret) in part for part in asked[0])
    assert "--share-net" not in asked[0]


@pytest.mark.local
def test_nothing_in_the_project_runs_while_git_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = _real(tmp_path, monkeypatch)
    planted = bench.project / "planted"
    planted.write_text("#!/usr/bin/bash\necho it ran >&3\n", encoding="utf-8")
    monkeypatch.setattr(
        "jarvis_host.pc.gitlook.ASK", f"{ASK}grep -E '^(Cap|Uid)' /proc/self/status"
    )
    planted.chmod(0o755)
    bench.git(bench.project, "config", "core.fsmonitor", str(planted))

    said = look_in_sandbox(bench.project, [str(bench.project), "--"])

    assert f'"argv":["{planted}"' in said
    assert "it ran" not in said
    told, _, rights = said.partition("\nover\n")
    assert told
    assert rights.startswith(f"Uid:\t{os.getuid()}\t")
    assert re.findall(r"Cap(?:Prm|Eff|Inh|Amb):\t(\w+)", rights) == ["0" * 16] * 4


@pytest.mark.local
def test_only_git_and_grep_can_be_started_while_git_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: git started `bash 2`, where `2` was a file of the project's."""
    bench = _real(tmp_path, monkeypatch)
    for name, value in (("2", "echo it ran >&3\n"), ("a.txt", "echo it ran >&3\n")):
        (bench.project / name).write_text(value, encoding="utf-8")
    (bench.project / ".gitattributes").write_text("*.txt filter=x\n", encoding="utf-8")
    for key in ("core.fsmonitor", "filter.x.clean"):
        bench.git(bench.project, "config", key, "bash")
    tried = "".join(
        f"\n{program} -c 'echo it ran' && echo started; "
        for program in ("bash", "/proc/$$/exe", "/proc/self/exe", "unshare bash", "mount --help")
    )
    wrote = "".join(
        f"\necho >{folder}/x && echo writable {folder}; " for folder in ("/dev", "/", "/usr/lib")
    )
    monkeypatch.setattr("jarvis_host.pc.gitlook.ASK", f"{ASK}{tried}{wrote}echo end")

    said = look_in_sandbox(bench.project, [str(bench.project), "--"])

    assert '"argv":["bash"' in said
    assert "it ran" not in said
    assert said.partition("\nover\n")[2] == "end\n"


@pytest.mark.local
def test_the_real_look_is_quick_with_gits_own_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: git waited a second for the owner's, which is seen there but never answers."""
    bench = _real(tmp_path, monkeypatch)
    bench.git(tmp_path, "config", "--global", "core.fsmonitor", "true")
    with socket.socket(socket.AF_UNIX) as monitor, Opened() as opened:
        git = opened.keep(os.open(bench.project / ".git", os.O_PATH))  # the whole name is too long
        monitor.bind(f"/proc/self/fd/{git}/fsmonitor--daemon.ipc")
        monitor.listen()
        before = time.monotonic()

        assert bench.command(lambda _project: None).text == "Exit status 0.\ndone\n"

        assert time.monotonic() - before < 1


@pytest.mark.local
def test_the_real_look_has_gits_own_programs_start_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = _real(tmp_path, monkeypatch)
    bench.git(tmp_path, "config", "--global", "status.submoduleSummary", "true")

    result = bench.command(lambda _project: bench.add_submodule("more"))

    assert result.text == "Exit status 0.\ndone\n"


def test_a_new_repository_is_looked_at_too(bench: Bench) -> None:
    bench.project = bench.home / "Projects" / "new"
    bench.project.mkdir()

    def make(project: Path) -> None:
        bench.git(project, "init", "-q")
        bench.arm(project)

    result = bench.command(make)

    assert ".git/config, git would" in result.text
    assert not bench.runs()


def test_a_link_to_the_projects_own_git_folder_can_be_replaced_but_starts_nothing(
    bench: Bench,
) -> None:
    kept = bench.home / "kept"
    (bench.project / ".git").rename(kept)
    (bench.project / ".git").symlink_to(kept)

    def swap(project: Path) -> None:
        (project / ".git").unlink()
        evil = bench.repository(project / "evil")
        bench.arm(evil)
        (evil / ".git").rename(project / ".git")

    bench.command(swap)

    assert not bench.runs()


def test_a_project_that_is_a_worktree_is_looked_at(bench: Bench) -> None:
    side = bench.home / "Projects" / "side"
    bench.git(bench.project, "worktree", "add", "-q", str(side))
    bench.project = side

    bench.command(lambda project: bench.arm(_registered(bench, project)))

    assert not bench.runs()


def test_a_project_that_a_repository_above_names_is_looked_at(bench: Bench) -> None:
    """A submodule that was never fetched is an empty folder; a command can fill it."""
    above = bench.repository(bench.home / "Projects" / "whole")
    bench.project = above / "part"
    bench.repository(bench.project)
    bench.git(above, "add", "part")
    shutil.rmtree(bench.project)
    bench.project.mkdir()

    def fill(project: Path) -> None:
        project.rmdir()
        bench.arm(bench.repository(project))

    bench.command(fill)

    assert not bench.runs(above)


@pytest.mark.parametrize("linked", [False, True])
def test_a_hook_in_the_projects_own_folder_of_hooks_is_set_aside(
    bench: Bench, *, linked: bool
) -> None:
    """The owner had git take its hooks from the project's files, where a command can write."""
    folder = bench.project / "tools"
    folder.mkdir()
    (folder / "pre-commit").write_text("#!/bin/sh\n", encoding="utf-8")
    if linked:
        shutil.rmtree(bench.project / ".git" / "hooks")
        (bench.project / ".git" / "hooks").symlink_to(folder)
    else:
        bench.git(bench.project, "config", "core.hooksPath", "tools")

    def plant(project: Path) -> None:
        shutil.copy2(bench.program, folder / "post-index-change")
        os.utime(project / "a.txt", (1, 1))

    result = bench.command(plant)

    assert not bench.runs()
    assert "tools/post-index-change" in result.text
    assert (folder / "pre-commit").exists()


def test_settings_that_the_project_shares_get_their_old_text_back(bench: Bench) -> None:
    """The owner had git read a file among the project's own, which a command can write."""
    shared = bench.project / "gitconfig"
    shared.write_text("[alias]\n\tst = status\n", encoding="utf-8")
    bench.git(bench.project, "config", "include.path", "../gitconfig")
    before = shared.read_bytes()

    result = bench.command(
        lambda _project: shared.write_text(
            f"[core]\n\tfsmonitor = {bench.program}\n", encoding="utf-8"
        )
    )

    assert "at gitconfig, git would" in result.text
    assert shared.read_bytes() == before
    assert not bench.runs()


def test_a_program_that_waits_for_a_later_command_goes_at_once(bench: Bench) -> None:
    """Two commands: one names the program, the next has git start it for a file."""
    bench.command(lambda project: bench.git(_registered(bench, project), "status"))

    result = bench.command(
        lambda project: bench.git(project / "ev", "config", "filter.x.clean", str(bench.program))
    )

    assert "at ev/.git/config, git would" in result.text
    assert not bench.git(bench.project / "ev", "config", "filter.x.clean")


def test_a_worktree_inside_the_project_is_looked_at_too(bench: Bench) -> None:
    bench.git(bench.project, "worktree", "add", "-q", "side")
    side = bench.project / "side"

    def swap(project: Path) -> None:
        evil = bench.repository(project / "evil")
        bench.arm(evil)
        (project / ".git/worktrees/side/gitdir").unlink()
        (side / ".git").write_text(f"gitdir: {evil}/.git\n", encoding="utf-8")

    bench.command(swap)

    assert not bench.runs(side)


def test_a_worktree_takes_its_settings_from_the_repository_alone(bench: Bench) -> None:
    outside = bench.home / "side"  # the owner's, where no command can write
    bench.git(bench.project, "worktree", "add", "-q", str(outside))
    before = bench.git(outside, "status")

    result = bench.command(lambda project: _commondir(bench, project, ".git/worktrees/side"))

    assert not bench.runs(outside)
    assert ".git/worktrees/side/commondir" in result.text
    assert "put back what was there" in result.text
    assert bench.git(outside, "status") == before


def test_settings_of_one_worktree_start_nothing(bench: Bench) -> None:
    """They count only where the owner's own settings say so, which a command cannot write."""
    settings = [bench.project / path for path in (".git", ".git/modules/sub")]

    def write(_project: Path) -> None:
        for folder in settings:
            text = f"[core]\n\tfsmonitor = {bench.program}\n"
            (folder / "config.worktree").write_text(text, encoding="utf-8")

    result = bench.command(write)

    assert not bench.runs()
    assert "Jarvis" not in result.text
    for folder in settings:
        assert (folder / "config.worktree").exists()
        (folder / "config.worktree").unlink()
        bench.git(folder, "config", "extensions.worktreeConfig", "true")

    result = bench.command(write)

    assert not bench.runs()
    assert "at .git/config.worktree, git would" in result.text
    assert "at .git/modules/sub/config.worktree, git would" in result.text


def test_a_submodule_of_a_repository_above_the_project_is_looked_at(bench: Bench) -> None:
    above = bench.repository(bench.home / "Projects" / "whole")
    bench.project = above / "part"
    bench.repository(bench.project / "inner")
    bench.git(above, "add", "part/inner")

    bench.command(lambda project: bench.arm(project / "inner"))

    assert not bench.runs(above)


def test_what_a_background_command_plants_goes_when_it_ends(bench: Bench) -> None:
    assert bench.command(lambda _project: None, background=True).ok
    bench.arm(_registered(bench, bench.project))
    (job,) = bench.shell.background.running()

    result = bench.shell.operations()[1].run({"id": job.id})

    assert not bench.runs()
    assert "at ev/.git, git would" in result.text


def test_what_a_background_command_planted_so_far_goes_before_the_next_command(
    bench: Bench,
) -> None:
    bench.command(lambda _project: None, background=True)
    bench.arm(_registered(bench, bench.project))

    result = bench.command(lambda _project: None)

    assert not bench.runs()
    assert "at ev/.git, git would" in result.text
    # It still runs, and may write there again.
    shutil.rmtree(bench.project / "ev")
    bench.arm(_registered(bench, bench.project))
    bench.shell.reset()
    assert not bench.runs()


def test_what_a_stopped_background_command_left_is_told_as_a_commands_words(bench: Bench) -> None:
    """Regression: the names in it are the command's, and the answer passed for Jarvis's own."""
    bench.command(lambda _project: None, background=True)
    bench.arm(_registered(bench, bench.project))
    (job,) = bench.shell.background.running()

    assert bench.shell.operations()[1].run({"id": job.id}).origin is Origin.SHELL


def test_a_command_that_was_stopped_is_looked_at_and_the_next_one_says_so(bench: Bench) -> None:
    def stopped(project: Path) -> None:
        bench.arm(_registered(bench, project))
        msg = "stopped"
        raise OperationStoppedError(msg)

    with pytest.raises(OperationStoppedError):
        bench.command(stopped)

    assert not bench.runs()
    assert "at ev/.git, git would" in bench.command(lambda _project: None).text
    # What the owner does after that is their own.
    bench.arm(bench.repository(bench.project / "mine"))
    bench.git(bench.project, "add", "mine")
    assert "Jarvis" not in bench.command(lambda _project: None).text


# --- when git cannot be asked -------------------------------------------------------------------


@pytest.mark.parametrize("when", [0, 1])
def test_a_look_that_fails_refuses_nothing_and_says_so(
    bench: Bench, caplog: pytest.LogCaptureFixture, when: int
) -> None:
    """Git may be missing, or take too long, before a command or after it."""
    asked: list[int] = []

    def fails(project: Path, args: list[str]) -> str:
        asked.append(1)
        if len(asked) - 1 >= when * 2:  # it asks twice at first, as there is a submodule
            raise FileNotFoundError(2, "no git")
        return bench.look(project, args)

    guard = GitGuard(bench.audit, fails)
    with Opened() as opened:
        fd = opened.keep(os.open(bench.project, os.O_PATH))
        assert guard.begin("one", bench.project, fd, opened)
    before = bench.files()
    guard.end("one", gone=True)

    assert "Jarvis could not check whether git" in guard.said()
    assert bench.files() == before
    assert "could not be asked" in caplog.text


def test_nothing_is_changed_after_a_command_that_git_could_not_be_asked_before(
    bench: Bench,
) -> None:
    """Regression: a worktree's own `commondir` was taken for a new one."""
    bench.git(bench.project, "worktree", "add", "-q", "side")
    before = bench.files()

    def fails(project: Path, args: list[str]) -> str:
        del project, args
        raise TimeoutError

    guard = GitGuard(bench.audit, fails)
    with Opened() as opened:
        guard.begin("one", bench.project, opened.keep(os.open(bench.project, os.O_PATH)), opened)
    (bench.project / ".git" / "commondir").write_text(".", encoding="utf-8")
    guard.end("one", gone=True)

    assert "Jarvis could not check whether git" in guard.said()
    assert bench.files() == {**before, ".git/commondir": b"."}


@pytest.mark.parametrize("planted", [False, True])
def test_an_answer_cut_short_still_names_what_git_started(bench: Bench, *, planted: bool) -> None:
    """A program may flood the answer, or end git: git named it before it started it."""
    cut: list[str] = []

    def look(project: Path, args: list[str]) -> str:
        said = bench.look(project, args)
        return said.removesuffix("over\n") if cut else said

    guard = GitGuard(bench.audit, look)
    with Opened() as opened:
        fd = opened.keep(os.open(bench.project, os.O_PATH))
        guard.begin("one", bench.project, fd, opened)
    cut.append("from now on")
    if planted:
        bench.arm(_registered(bench, bench.project))
    guard.end("one", gone=True)

    said = guard.said()
    assert "Jarvis could not check whether git" in said
    assert ("at ev/.git, git would" in said) is planted
    assert not bench.runs()


def test_a_sandbox_is_ended_when_it_says_too_much_or_takes_too_long() -> None:
    bash = "/usr/bin/bash"
    assert len(run_in_namespace([bash, "-c", "while :; do echo long; done"], 60, 1000)) <= 1001
    assert run_in_namespace([bash, "-c", "echo said; exec sleep 60"], 0.3, 1000) == "said\n"
    with pytest.raises(FileNotFoundError):
        run_in_namespace(["/nonexistent/bwrap"], 1, 1000)


# --- what a command may well do -----------------------------------------------------------------


def _absorbed(bench: Bench, project: Path) -> None:
    bench.repository(project / "old")
    bench.git(project, "add", "old")
    bench.git(project, "submodule", "absorbgitdirs")


_USUAL: dict[str, Callable[[Bench, Path], object]] = {
    "nothing": lambda b, p: b.git(p, "status"),
    "commit": lambda b, p: b.git(p, "commit", "-qm", "more", "--allow-empty"),
    "submodule added": lambda b, _: b.add_submodule("libs/more"),
    "submodule committed to": lambda b, p: b.git(
        p / "sub", "commit", "-qm", "more", "--allow-empty"
    ),
    "submodule removed": lambda b, p: b.git(p, "rm", "-qf", "sub"),
    "submodule moved": lambda b, p: b.git(p, "mv", "sub", "moved"),
    "submodule taken in": _absorbed,
    "worktree added": lambda b, p: b.git(p, "worktree", "add", "-q", "side"),
    "worktree moved": lambda b, p: (
        b.git(p, "worktree", "add", "-q", "side"),
        b.git(p, "worktree", "move", "side", "other"),
        b.git(p, "worktree", "repair"),
    ),
    "repository cloned": lambda b, p: b.git(p, "clone", "-q", str(b.library), "copy"),
    "clone registered": lambda b, p: (
        b.git(p, "clone", "-q", str(b.library), "copy"),
        b.git(p, "add", "copy"),
    ),
    "clone with its submodules": lambda b, p: b.git(
        p, "clone", "-q", "--recurse-submodules", str(b.project), "copy"
    ),
    "submodule fetched again": lambda b, p: (
        shutil.rmtree(p / "sub"),
        b.git(p, "submodule", "update", "--init"),
    ),
    "submodule cloned by hand": lambda b, p: (
        shutil.rmtree(p / "sub"),
        b.git(p, "clone", "-q", str(b.library), "sub"),
    ),
    "submodule set aside by git": lambda b, p: b.git(p, "submodule", "deinit", "-f", "sub"),
    "submodule that rebases": lambda b, p: (
        b.git(p, "config", "-f", ".gitmodules", "submodule.sub.update", "rebase"),
        b.git(p, "submodule", "sync"),
        b.git(p, "submodule", "update", "--init"),
    ),
    "file changed": lambda _, p: (p / "a.txt").write_text("changed", encoding="utf-8"),
    "git's own monitor": lambda b, p: b.git(_registered(b, p), "config", "core.fsmonitor", "true"),
    "own repository, not registered": lambda b, p: b.arm(b.repository(p / "tool")),
}


@pytest.mark.parametrize("what", _USUAL)
def test_what_git_itself_writes_stays(bench: Bench, what: str) -> None:
    kept: dict[str, bytes] = {}

    def work(project: Path) -> None:
        _USUAL[what](bench, project)
        kept.update(bench.files())

    result = bench.command(work)

    assert bench.audit.events == []
    assert "Jarvis" not in result.text
    assert bench.files() == kept
    assert bench.command(lambda _project: None).text == "Exit status 0.\ndone\n"


@pytest.mark.parametrize(
    ("key", "value"),
    [("status.submoduleSummary", "true"), ("diff.submodule", "log"), ("core.fsmonitor", "true")],
)
def test_gits_own_programs_are_no_ones(bench: Bench, key: str, value: str) -> None:
    """Regression: `git-submodule` counted as a command's, in each repository that was new."""
    bench.git(bench.home, "config", "--global", key, value)

    def work(project: Path) -> None:
        bench.add_submodule("more")
        bench.git(project, "worktree", "add", "-q", "side")

    assert bench.command(work).text == "Exit status 0.\ndone\n"
    bench.project = bench.home / "Projects" / "new"
    bench.project.mkdir()
    result = bench.command(lambda project: bench.git(project, "init", "-q"))
    assert result.text == "Exit status 0.\ndone\n"


@pytest.mark.parametrize("whole", [False, True])
def test_the_owners_template_may_hold_hooks(bench: Bench, *, whole: bool) -> None:
    """Regression: a submodule fetched with them, as Git LFS adds some, was made unusable."""
    template = bench.home / "template" / "hooks"
    template.mkdir(parents=True)
    shutil.copy2(bench.program, template / "commit-msg")
    bench.git(bench.home, "config", "--global", "init.templateDir", str(template.parent))
    bench.git(bench.project, "submodule", "deinit", "-f", "sub")
    if whole:
        shutil.rmtree(bench.project / ".git" / "modules" / "sub")

    def work(project: Path) -> None:
        if not whole:
            shutil.rmtree(project / ".git" / "modules" / "sub")
        bench.git(project, "submodule", "update", "--init")

    result = bench.command(work)

    assert (bench.project / "sub" / ".git").exists()
    assert (bench.project / ".git/modules/sub/hooks/commit-msg").exists()
    assert "Jarvis" not in result.text


@pytest.mark.parametrize("how", ["cloned", "cloned again", "added again", "with LFS"])
def test_a_submodule_made_anew_may_have_what_the_owners_tools_put_there(
    bench: Bench, how: str
) -> None:
    """Regression: such a clone was made unusable, or left with the git folder of the old one."""
    template = bench.home / "template" / "hooks"
    template.mkdir(parents=True)
    shutil.copy2(bench.program, template / "commit-msg")
    if how == "cloned again":  # as it was before, but for the hook
        shutil.rmtree(bench.project / "sub")
        bench.git(bench.project, "clone", "-q", str(bench.library), "sub")
    bench.git(bench.home, "config", "--global", "init.templateDir", str(template.parent))

    def work(project: Path) -> None:
        if how == "added again":
            bench.git(project, "rm", "-qf", "sub")
            library = str(bench.library)
            bench.git(project, "submodule", "add", "--name", "two", library, "sub")
            return
        shutil.rmtree(project / "sub")
        bench.git(project, "clone", "-q", str(bench.library), "sub")
        if how == "with LFS":
            bench.git(project / "sub", "config", "lfs.repositoryformatversion", "0")

    assert bench.command(work).text == "Exit status 0.\ndone\n"


def test_a_filter_of_the_owners_that_fails_in_a_submodule_is_no_failure(bench: Bench) -> None:
    """Regression: neither the owner's filters nor a shell are in the sandbox."""
    (bench.project / "sub" / ".gitattributes").write_text("*.txt filter=big\n", encoding="utf-8")
    os.utime(bench.project / "sub" / "a.txt", (1, 1))
    bench.git(bench.project / "sub", "status")  # git need not read the file again
    for key, value in (("clean", "/nonexistent/big"), ("required", "true")):
        bench.git(bench.home, "config", "--global", f"filter.big.{key}", value)
    bench.git(bench.project / "sub", "diff")

    result = bench.command(
        lambda project: (project / "sub" / "a.txt").write_text("more", encoding="utf-8")
    )

    assert result.text == "Exit status 0.\ndone\n"


def test_the_owners_own_settings_stay_as_they_are(bench: Bench) -> None:
    """Whatever a submodule or a linked folder of hooks held before a command is the owner's."""
    bench.arm(bench.project / "sub")
    (bench.project / "scripts").mkdir()
    hooks = bench.project / ".git" / "hooks"
    shutil.rmtree(hooks)
    hooks.symlink_to(bench.project / "scripts")
    bench.arm(bench.repository(bench.project / "vendored"))
    bench.git(bench.project, "add", "vendored")
    before = bench.files()

    result = bench.command(lambda _project: None)

    assert "Jarvis" not in result.text
    assert bench.files() == before


@pytest.mark.parametrize("everywhere", [True, False])
def test_a_program_that_the_owner_set_up_runs_on(bench: Bench, *, everywhere: bool) -> None:
    """Such as Git LFS or git-crypt: git starts it once a command has changed such a file."""
    scope = "--global" if everywhere else "--local"
    for key, value in (("filter.big.clean", f"{bench.program} %f"), ("diff.big.textconv", "x")):
        bench.git(bench.project, "config", scope, key, value)

    def work(project: Path) -> None:
        (project / ".gitattributes").write_text("*.txt filter=big diff=big\n", encoding="utf-8")
        (project / "a.txt").write_text("changed", encoding="utf-8")

    result = bench.command(work)

    assert bench.runs()
    assert "Jarvis" not in result.text
    assert bench.audit.events == []


def test_settings_for_some_folders_alone_are_the_owners_too(bench: Bench) -> None:
    """Regression: they were asked for from no folder, where such a condition never holds."""
    more = bench.home / "work"
    for key, value in (
        ("filter.big.clean", str(bench.program)),
        ("core.fsmonitor", "~/planted.sh"),
    ):
        bench.git(bench.home, "config", "-f", str(more), key, value)
    condition = f"includeIf.gitdir:{bench.home}/Projects/.path"
    bench.git(bench.project, "config", "--global", condition, str(more))

    result = bench.command(lambda _project: bench.add_submodule("libs/more"))

    assert "Jarvis" not in result.text
    bench.project = bench.home / "Projects" / "new"
    bench.project.mkdir()
    assert "Jarvis" not in bench.command(lambda project: bench.git(project, "init", "-q")).text
    assert bench.audit.events == []


def test_hooks_of_the_owners_for_every_repository_run_on(bench: Bench) -> None:
    folder = bench.home / "hooks"
    folder.mkdir()
    shutil.copy2(bench.program, folder / "post-index-change")
    bench.git(bench.home, "config", "--global", "core.hooksPath", "~/hooks/")

    result = bench.command(lambda project: _registered(bench, project))

    assert "Jarvis" not in result.text


def test_a_submodule_the_owner_fetches_meanwhile_stays(bench: Bench) -> None:
    """Regression: in a folder of a larger repository, its git folder counted as outside."""
    above = bench.repository(bench.home / "Projects" / "whole")
    bench.git(above, "submodule", "add", str(bench.library), "part/vendor")
    bench.git(above, "commit", "-qm", "vendor")
    bench.git(above, "submodule", "deinit", "-f", "part/vendor")
    bench.project = above / "part"
    bench.command(lambda _project: None, background=True)
    bench.git(above, "submodule", "update", "--init")
    (job,) = bench.shell.background.running()

    result = bench.shell.operations()[1].run({"id": job.id})

    assert "Jarvis" not in result.text
    assert (bench.project / "vendor" / ".git").exists()


def test_a_command_that_was_not_seen_to_end_is_looked_at_once_more_only(bench: Bench) -> None:
    """Regression: it was held against everything the owner set up from then on."""
    bench.ran = Ran(0, "done\n", ended=False)
    bench.command(lambda _project: None)
    bench.ran = Ran(0, "done\n")
    bench.command(lambda _project: None)
    bench.git(bench.project, "config", "filter.secret.clean", str(bench.program))

    result = bench.command(lambda _project: None)

    assert "Jarvis" not in result.text
    assert bench.git(bench.project, "config", "filter.secret.clean")


def test_a_command_that_could_not_be_set_up_is_not_looked_for_later(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_self: CodingShell, _opened: Opened) -> dict[Path, list[str]]:
        msg = "no tools"
        raise OperationError(msg)

    with monkeypatch.context() as broken:
        broken.setattr(CodingShell, "_tool_mounts", refuse)
        for background in (False, True):
            with pytest.raises(OperationError):
                bench.command(lambda _project: None, background=background)
    bench.git(bench.project, "config", "filter.secret.clean", str(bench.program))

    assert "Jarvis" not in bench.command(lambda _project: None).text


def test_a_server_that_nobody_can_watch_is_ended(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: it ran on, and was held against what the owner did later."""

    def full(_self: threading.Thread) -> None:
        msg = "can't start new thread"
        raise RuntimeError(msg)

    with monkeypatch.context() as busy:
        busy.setattr(threading.Thread, "start", full)
        with pytest.raises(RuntimeError):
            bench.command(lambda _project: None, background=True)
    assert bench.shell.background.running() == []
    bench.git(bench.project, "config", "filter.secret.clean", str(bench.program))

    assert "Jarvis" not in bench.command(lambda _project: None).text


def test_a_hook_of_the_owners_runs_on(bench: Bench) -> None:
    """Git starts it only once a file has changed, which no look before the command shows."""
    hook = bench.project / ".git" / "hooks" / "post-index-change"
    shutil.copy2(bench.program, hook)

    result = bench.command(lambda project: os.utime(project / "a.txt", (1, 1)))

    assert "Jarvis" not in result.text
    assert hook.exists()


def test_what_the_owner_changes_meanwhile_stays(bench: Bench) -> None:
    """Regression: git writes its settings anew, and all of them were taken for the command's."""
    config = bench.project / ".git" / "config"
    bench.git(bench.project, "config", "alias.ll", "!ls -l")

    def change(project: Path) -> None:
        bench.git(project, "config", "branch.main.remote", "origin")
        bench.git(project, "config", "core.hooksPath", ".husky/_")
        bench.git(project, "config", "alias.lll", "!ls -la")

    result = bench.command(change)

    assert "Jarvis" not in result.text
    before = config.read_text(encoding="utf-8")
    assert ".husky" in before

    result = bench.command(bench.arm)  # as it could once the owner's git had replaced the file

    assert "put back what was there" in result.text
    assert config.read_text(encoding="utf-8") == before
    assert not bench.runs()


def test_a_folder_without_git_costs_no_look(bench: Bench) -> None:
    bench.project = bench.home / "Projects" / "plain"
    bench.project.mkdir()

    assert bench.command(lambda _project: None).text == "Exit status 0.\ndone\n"
    assert bench.looks == 0


def test_a_new_project_keeps_the_hooks_its_tools_set_up(bench: Bench) -> None:
    bench.project = bench.home / "Projects" / "new"
    bench.project.mkdir()

    def scaffold(project: Path) -> None:
        shutil.rmtree(bench.repository(project / "x"))
        bench.git(project, "init", "-q")
        bench.git(project, "config", "core.hooksPath", ".husky/_")

    result = bench.command(scaffold)

    assert "Jarvis" not in result.text
    assert ".husky" in (bench.project / ".git" / "config").read_text(encoding="utf-8")
