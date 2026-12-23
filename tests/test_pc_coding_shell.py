# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""`run_command`: a sandboxed shell in one project folder, for coding work (ADR 0033)."""

import os
import select
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from run_commands import CodingShell, Ran, command_programs, for_real

from jarvis import contract
from jarvis.config import CodingShellConfig, FilesConfig
from jarvis.operations import (
    REMEMBERED,
    REMEMBERED_LISTING,
    REMEMBERED_OWN,
    REMEMBERED_PRIVATE,
    OperationError,
    OperationRefusedError,
    Result,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.pc.coding_shell import OUTSIDE_TEXT
from jarvis_host.pc.files import Boundary
from jarvis_host.pc.shell import SYSTEMD_RUN

__all__ = ["command_programs"]  # it works beside every test here

SETPRIV = contract.SHELL["programs"]["setpriv"]
SANDBOX_HOME, _FENCE = contract.CODING["home"], contract.CODING["fence"]
PYTHON, LANDLOCK_ABI, FENCED = _FENCE["python"], _FENCE["landlock"], _FENCE["failed"]
FENCE = "".join(f"{line}\n" for line in _FENCE["script"])


@dataclass
class FakeRunner:
    ran: Ran = field(default_factory=lambda: Ran(0, "ok\n"))
    calls: list[list[str]] = field(default_factory=list[list[str]])
    opened: list[dict[str, int]] = field(default_factory=list[dict[str, int]])

    def __call__(
        self,
        argv: list[str],
        unit: str,
        timeout_s: float,
        keep: int,
        *,
        pass_fds: tuple[int, ...] = (),
    ) -> Ran:
        del unit, timeout_s, keep
        self.calls.append(argv)
        self.opened.append(_mounted(argv, pass_fds))
        return self.ran


def _mounted(argv: list[str], given: tuple[int, ...]) -> dict[str, int]:
    """Return the inode mounted at each path by an open file; those are all that is given."""
    named = [(argv[i + 2], int(argv[i + 1])) for i, a in enumerate(argv) if a.endswith("bind-fd")]
    assert sorted(fd for _, fd in named) == sorted(given)
    return {path: os.fstat(fd).st_ino for path, fd in named}


@pytest.fixture
def home(tmp_path: Path) -> Path:
    made = tmp_path / "me"
    (made / "Projects" / "game").mkdir(parents=True)
    (made / "Projects" / "notes.txt").write_text("x", encoding="utf-8")
    (made / "tools" / "bun").mkdir(parents=True)
    return made


def _shell(home: Path, runner: FakeRunner, **config: object) -> CodingShell:
    files = FilesConfig(read_roots=[str(home)], write_roots=[str(home / "Projects")])
    boundary = Boundary.of(files, home, workspace=False)
    settings = CodingShellConfig.model_validate(
        {"tool_paths": [str(home / "tools" / "bun")]} | config
    )
    bwrap = home / "bwrap"
    bwrap.write_text("", encoding="utf-8")
    return CodingShell(settings, boundary, max_chars=4000, runner=runner, bwrap=str(bwrap))


def _run(shell: CodingShell, command: str, folder: str) -> Result:
    op = shell.operations()[0]
    with request_scope(foreign=False, words="build it"):
        assert op.prepare is not None
        bound = op.prepare({"command": command, "folder": folder})
        return op.run(bound)


def test_a_command_runs_in_the_project_folder_inside_the_sandbox(home: Path) -> None:
    runner = FakeRunner()
    project = home / "Projects" / "game"

    result = _run(_shell(home, runner), "bun test", str(project))

    argv = runner.calls[0]
    assert argv[0] == SYSTEMD_RUN
    assert argv[argv.index("--") + 1 : argv.index("--") + 3] == [SETPRIV, "--no-new-privs"]
    assert "--unshare-all" in argv
    assert "--share-net" in argv
    assert "--die-with-parent" in argv
    assert "--clearenv" in argv
    assert "--bind" not in argv
    assert _mounts(argv, "--bind-fd") == [str(project)]  # the only place it can write
    bun = home / "tools" / "bun"
    assert _mounts(argv, "--ro-bind-fd") == [str(bun)]
    assert runner.opened == [{str(path): path.stat().st_ino for path in (project, bun)}]
    usr, home_at = argv.index("/usr"), argv.index("HOME")
    assert argv[usr - 1 : usr + 2] == ["--ro-bind", "/usr", "/usr"]
    assert argv[home_at - 1 : home_at + 2] == ["--setenv", "HOME", SANDBOX_HOME]
    path = argv[argv.index("PATH") + 1]
    assert path.startswith(str(home / "tools" / "bun") + ":")
    fence = argv.index("--", argv.index("--") + 1) + 1  # after bwrap's own options
    assert argv[fence : fence + 5] == [PYTHON, "-I", "-S", "-c", FENCE]
    assert argv[fence + 5 :] == [str(LANDLOCK_ABI), "53,80,443", "bun test"]
    assert "--share-net" in argv
    assert result.origin is Origin.SHELL
    assert result.ok


def _repository(project: Path) -> Path:
    """Make the git folder of a repository with a submodule and a worktree, by hand."""
    git = project / ".git"
    for gitdir in (git, git / "modules" / "lib" / "core", git / "worktrees" / "side"):
        (gitdir / "hooks").mkdir(parents=True)
        (gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (gitdir / "config").write_text("[core]\n", encoding="utf-8")
    (git / "info").mkdir()
    return git


def _mounts(argv: list[str], kind: str) -> list[str]:
    at = 2 if kind.endswith("-fd") else 1
    return [argv[i + at] for i, part in enumerate(argv) if part == kind]


def test_gits_own_configuration_and_hooks_are_read_only_in_the_sandbox(home: Path) -> None:
    # A command could plant `core.fsmonitor` or a hook that runs, unsandboxed, at the owner's
    # next `git status` (the logic audit's MA-1).
    project = home / "Projects" / "game"
    git = _repository(project)
    shell = _shell(home, FakeRunner())

    with shell.command_line("git commit -m x", project, "unit") as (argv, files):
        opened = _mounted(argv, files)

    assert opened == {path: Path(path).stat().st_ino for path in opened}
    assert str(git) in _mounts(argv, "--bind-fd")  # a mount point: it cannot be renamed away
    read_only = _mounts(argv, "--ro-bind-fd")
    for gitdir in (git, git / "modules" / "lib" / "core", git / "worktrees" / "side"):
        assert str(gitdir / "config") in read_only
        assert str(gitdir / "hooks") in read_only
    assert str(git / "info") in read_only
    assert argv.index(str(project)) < argv.index(str(git / "config"))  # laid over the project


def test_a_git_folder_whose_head_is_a_link_is_guarded_too(home: Path) -> None:
    project = home / "Projects" / "game"
    lib = _repository(project) / "modules" / "lib" / "core"
    (lib / "HEAD").unlink()
    (lib / "HEAD").symlink_to("refs/heads/main")  # git's older way to name the branch

    with _shell(home, FakeRunner()).command_line("ls", project, "unit") as (argv, _):
        read_only = _mounts(argv, "--ro-bind-fd")

    assert {str(lib / "config"), str(lib / "hooks")} <= set(read_only)


def test_a_tool_folder_is_mounted_as_opened_through_the_owners_links_alone(home: Path) -> None:
    project, bun = home / "Projects" / "game", home / "tools" / "bun"
    managed, code = home / "tools" / "latest", home / "code"
    managed.symlink_to("bun")  # a tool manager's
    code.symlink_to(home / "Projects")
    inside = project / "node_modules" / ".bin"
    inside.mkdir(parents=True)
    linked = code / "game" / "node_modules" / ".bin"
    paths = [managed, bun, bun, f"{bun}/", inside, linked]
    shell = _shell(home, FakeRunner(), tool_paths=[str(path) for path in paths])

    with shell.command_line("ls", project, "unit") as (argv, files):
        opened = _mounted(argv, files)  # each open file is mounted: none stays open in the command
        assert opened[str(managed)] == opened[str(bun)] == bun.stat().st_ino
        assert opened[str(linked)] == opened[str(inside)] == inside.stat().st_ino

    inside.rmdir()
    inside.symlink_to(home / "tools")  # what a command in the project can do
    with shell.command_line("ls", project, "unit") as (argv, files):
        opened = _mounted(argv, files)
        assert str(managed) in opened
        assert not {str(inside), str(linked)} & {*opened, *_mounts(argv, "--ro-bind")}
        assert argv[argv.index("PATH") + 1].startswith(f"{managed}:{bun}:/")


@pytest.mark.parametrize("target", ["loop", "../nowhere"])
def test_a_tool_folder_that_leads_nowhere_is_left_out(home: Path, target: str) -> None:
    tool = home / "tools" / "loop"
    shell = _shell(home, FakeRunner(), tool_paths=[str(tool)])
    project = home / "Projects" / "game"
    tool.mkdir()
    with shell.command_line("ls", project, "unit") as (argv, files):
        assert str(tool) in _mounted(argv, files)
    tool.rmdir()
    tool.symlink_to(target)

    with shell.command_line("ls", project, "unit") as (argv, files):
        assert str(tool) not in {*_mounted(argv, files), *_mounts(argv, "--ro-bind")}


def test_a_missing_hooks_folder_is_made_read_only_and_empty(home: Path) -> None:
    project = home / "Projects" / "game"
    git = _repository(project)
    (git / "hooks").rmdir()

    with _shell(home, FakeRunner()).command_line("ls", project, "unit") as (argv, _):
        assert str(git / "hooks") in _mounts(argv, "--tmpfs")
        assert str(git / "hooks") in _mounts(argv, "--remount-ro")


def test_a_link_among_gits_folders_is_not_followed(home: Path) -> None:
    project = home / "Projects" / "game"
    git = _repository(project)
    (git / "worktrees" / "side").rename(git / "worktrees" / "real")
    (git / "worktrees" / "side").symlink_to(home / "tools")
    (git / "modules" / "lib" / "keys").symlink_to(home / "tools")
    (git / "config.worktree").symlink_to(home / "Projects" / "notes.txt")

    with _shell(home, FakeRunner()).command_line("ls", project, "unit") as (argv, files):
        opened = _mounted(argv, files)

    assert str(git / "worktrees" / "real" / "config") in opened
    assert not [path for path in opened if "side" in path or "keys" in path]
    assert str(git / "config.worktree") not in opened


def _swapped(project: Path, victim: Path) -> None:
    """Do what a command that still runs in the folder above can do at any moment."""
    project.rename(project.with_name("moved"))
    project.symlink_to(victim)


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize(
    ("other", "why"),
    [
        ("Projects/other", "folder changed after the command was checked"),
        ("tools", "outside the folders that may be written to"),
    ],
)
def test_a_folder_swapped_for_a_link_after_the_check_is_not_opened(
    home: Path, other: str, why: str, *, background: bool
) -> None:
    project, victim, runner = home / "Projects" / "game", home / other, FakeRunner()
    victim.mkdir(exist_ok=True)
    op = _shell(home, runner).operations()[0]
    with request_scope(foreign=False, words="build it"):
        assert op.prepare is not None
        bound = op.prepare({"command": "ls", "folder": str(project), "background": background})
        _swapped(project, victim)
        with pytest.raises(OperationError, match=why):
            op.run(bound)

    assert runner.calls == []


@pytest.mark.local
def test_a_folder_swapped_as_its_sandbox_starts_leads_nowhere_else(tmp_path: Path) -> None:
    project, victim = tmp_path / "Projects" / "game", tmp_path / "private"
    project.mkdir(parents=True)
    victim.mkdir()
    (victim / "key").write_text("secret", encoding="utf-8")
    files = FilesConfig(read_roots=[str(tmp_path)], write_roots=[str(tmp_path / "Projects")])

    def run(*_command: object, **_files: object) -> None:
        _swapped(project, victim)
        for_real()

    shell = CodingShell(
        CodingShellConfig(tool_paths=[]),
        Boundary.of(files, tmp_path, workspace=False),
        max_chars=4000,
        runner=run,
    )

    result = _run(shell, "ls /proc/$$/fd; ls; echo made > made", str(project))

    assert result.ok, result.text
    assert "key" not in result.text
    assert result.text.split() == ["Exit", "status", "0.", "0", "1", "2"]  # nothing left open
    assert [path.name for path in victim.iterdir()] == ["key"]
    assert (project.with_name("moved") / "made").is_file()


def test_a_command_after_outside_text_is_serious(home: Path) -> None:
    # An injected command is serious: refused where nobody can be sure (the audit's CORE-3).
    op = _shell(home, FakeRunner()).operations()[0]
    assert op.serious is not None

    with request_scope(foreign=False, words="fix the build") as request:
        assert not op.serious({"command": "bun test"})
        request.saw(Origin.WEB.value)
        assert op.serious({"command": "bun test"}) == OUTSIDE_TEXT


@pytest.mark.parametrize("where", ["Projects", "secret", "Projects/notes.txt", "Projects/none"])
def test_a_folder_outside_a_project_or_not_a_folder_is_refused(home: Path, where: str) -> None:
    runner = FakeRunner()

    with pytest.raises(OperationError):
        _run(_shell(home, runner), "ls", str(home / where))

    assert runner.calls == []


def test_a_request_heard_in_pc_audio_or_scheduled_runs_nothing(home: Path) -> None:
    runner = FakeRunner()
    op = _shell(home, runner).operations()[0]
    args = {"command": "ls", "folder": str(home / "Projects" / "game")}

    assert op.prepare is not None
    for scope in (
        request_scope(foreign=True),
        request_scope(foreign=True, delegated=True),
        request_scope(foreign=False, scheduled=True),
        # Regression (ADR 0041 review): a request PC audio played over may be the speakers'
        # words; only a serious command was refused, and a quiet upload is not serious.
        request_scope(foreign=False, pc_overlap=True),
    ):
        with scope, pytest.raises(OperationError):
            op.prepare(args)

    assert runner.calls == []


def test_it_has_a_serious_check_and_is_off_without_bwrap(home: Path) -> None:
    runner = FakeRunner()
    shell = _shell(home, runner)
    op = shell.operations()[0]
    assert op.serious is not None
    assert op.serious({"command": "git push"})
    assert not op.serious({"command": "git commit -m x"})
    boundary = Boundary.of(FilesConfig(), home, workspace=False)
    gone = CodingShell(CodingShellConfig(), boundary, max_chars=10, bwrap="/nonexistent/bwrap")
    assert gone.operations() == []
    off = _shell(home, runner, enabled=False)
    assert off.operations() == []


def test_a_command_that_ran_out_of_time_says_so(home: Path) -> None:
    runner = FakeRunner(Ran(None, "partial"))

    result = _run(_shell(home, runner, timeout_s=30), "bun test", str(home / "Projects" / "game"))

    assert not result.ok
    assert "30 seconds" in result.text


def test_a_fence_that_could_not_be_put_up_runs_nothing_and_says_so(home: Path) -> None:
    message = "run_command: this kernel's Landlock (ABI 3) cannot fence the network"
    runner = FakeRunner(Ran(FENCED, message))

    result = _run(_shell(home, runner), "bun test", str(home / "Projects" / "game"))

    assert not result.ok
    assert not result.acted
    assert result.text.startswith("Failed: the command's sandbox could not be set up")
    assert "fence" not in result.spoken


def _fence(tmp_path: Path, first: str, parent: int) -> tuple[list[str], Path, Path]:
    """Return the script that runs first in the sandbox, what its process 1 does and what it runs.

    `first` is the state of process 1: running until it is tied to its parent, asleep from then on.
    `parent` is the pipe that hangs up when that parent ends.
    """
    state, ran = tmp_path / "stat", tmp_path / "ran"
    state.write_text(f"1 (bwrap) {first} 0 1 1", encoding="ascii")
    script = FENCE.replace("/proc/1/stat", str(state))
    # Up to where it puts up the fence, which not every kernel can.
    looks = script[: script.index("libc = ")] + f"open({str(ran)!r}, 'w').close()\n"
    return [PYTHON, "-I", "-S", "-c", looks, "6", "443", "true", str(parent)], state, ran


@pytest.mark.parametrize("there", [True, False])
def test_a_command_begins_in_its_sandbox_only_while_the_sandbox_has_its_parent(
    tmp_path: Path, *, there: bool
) -> None:
    hears, held = os.pipe()
    command, _, ran = _fence(tmp_path, "S", hears)
    if not there:
        os.close(held)

    done = subprocess.run(
        command, pass_fds=(hears,), stderr=subprocess.PIPE, timeout=20, check=False
    )

    os.close(hears)
    if there:
        os.close(held)
    assert done.stderr == b""
    assert ran.exists() is there


def test_a_command_begins_in_its_sandbox_only_once_that_ends_with_its_parent(
    tmp_path: Path,
) -> None:
    hears, held = os.pipe()
    command, state, ran = _fence(tmp_path, "R", hears)
    with subprocess.Popen(command, pass_fds=(hears,)) as process:
        time.sleep(0.4)
        assert process.poll() is None
        assert not ran.exists()

        new = tmp_path / "new"
        new.write_text("1 (bwrap (S) x) S 0 1 1", encoding="ascii")
        new.replace(state)
        assert process.wait(20) == 0

    os.close(hears)
    os.close(held)
    assert ran.exists()


def test_the_pipe_that_the_sandbox_listens_to_hangs_up_when_bwrap_ends(home: Path) -> None:
    runner = FakeRunner()
    _run(_shell(home, runner), "bun test", str(home / "Projects" / "game"))
    argv = runner.calls[0]
    command = argv[argv.index("--no-new-privs") + 1 :]
    # What stands in for bwrap says what it was started with, and stays.
    bwrap = home / "bwrap"
    bwrap.write_text('#!/bin/sh\nprintf "%s\\0" "$@" end\nread -r _\n', encoding="ascii")
    bwrap.chmod(0o755)

    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        heard = b""
        while not heard.endswith(b"\0end\0"):
            heard += os.read(process.stdout.fileno(), 65536) or b"\0end\0"
        said = heard.decode().split("\0")[:-2]
        assert said[0] == "--json-status-fd"  # bwrap keeps this one from the sandbox
        assert said[2:-1] == command[command.index(str(bwrap)) + 1 :]
        hears = os.open(f"/proc/{process.pid}/fd/{said[-1]}", os.O_RDONLY)
        parent = select.poll()
        parent.register(hears, 0)
        assert parent.poll(0) == []

        process.kill()
        process.wait(20)
        assert parent.poll(5000) == [(hears, select.POLLHUP)]
    os.close(hears)


@pytest.mark.local
def test_real_the_fence_refuses_a_loopback_port_and_allows_a_listed_one() -> None:
    # Run the fence itself (no sandbox): a connect to a loopback listener on an unlisted port is
    # refused, the same connect to a port the fence lists (here the listener's own) gets through.
    import socket  # ruff: ignore[import-outside-top-level] - only this real test opens one

    hears, held = os.pipe()
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        probe = (
            "python3 -c 'import socket,sys; s=socket.socket(); "
            f'sys.exit(s.connect_ex(("127.0.0.1", {port})))\''
        )
        fenced, listed = (
            subprocess.run(
                [PYTHON, "-I", "-S", "-c", FENCE, str(LANDLOCK_ABI), ports, probe, str(hears)],
                pass_fds=(hears,),
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            for ports in ("443", f"443,{port}")
        )

    os.close(hears)
    os.close(held)
    assert fenced.returncode != 0, fenced.stderr  # EACCES: refused by the fence
    assert listed.returncode == 0, listed.stderr


@pytest.mark.local
def test_real_the_sandbox_writes_only_the_project_and_sees_no_home(tmp_path: Path) -> None:
    project = tmp_path / "Projects" / "game"
    project.mkdir(parents=True)
    (tmp_path / "secret.txt").write_text("keep out", encoding="utf-8")
    files = FilesConfig(read_roots=[str(tmp_path)], write_roots=[str(tmp_path / "Projects")])
    shell = CodingShell(
        CodingShellConfig(tool_paths=[]),
        Boundary.of(files, tmp_path, workspace=False),
        max_chars=4000,
    )
    command = (
        "echo made > made.txt; "
        f"(echo x > {tmp_path}/outside.txt) 2>/dev/null; "  # lands in its own /tmp, if anywhere
        f"cat {tmp_path}/secret.txt 2>/dev/null && echo SECRET-READ; "
        "(touch /usr/x) 2>/dev/null && echo USR-WRITTEN; "
        'ls -A "$HOME" | wc -l; echo done'
    )

    result = _run(shell, command, str(project))

    assert result.ok, result.text
    assert (project / "made.txt").read_text(encoding="utf-8") == "made\n"
    assert not (tmp_path / "outside.txt").exists()
    for leak in ("SECRET-READ", "USR-WRITTEN", "keep out"):
        assert leak not in result.text
    assert result.text.rstrip().endswith("0\ndone")  # an empty home of its own


def test_the_description_names_no_package_manager(home: Path) -> None:
    op = _shell(home, FakeRunner()).operations()[0]

    assert "bun" not in op.description
    assert "npm" not in op.description


def test_the_summary_shows_the_command_as_written_and_names_the_folder(home: Path) -> None:
    # The owner (2026-12-02): the chat showed "sed space dash i ...". run_command is offered only
    # where questions are read (the chat), so the command is shown as written.
    op = _shell(home, FakeRunner()).operations()[0]
    command = "sed -i 's/^export //' js/game.js && grep -n '^const' js/game.js"

    said = op.spoken_summary({"command": command, "folder": str(home / "Projects" / "game")})

    assert said == f"run this command in the project folder game: {command}"


def test_a_command_for_a_request_that_is_not_the_owners_is_refused_in_the_one_shape(
    home: Path,
) -> None:
    op = _shell(home, FakeRunner()).operations()[0]
    assert op.prepare is not None

    with request_scope(foreign=True), pytest.raises(OperationRefusedError, match="heard in PC"):
        op.prepare({"command": "ls", "folder": str(home / "Projects" / "game")})


def test_a_folder_that_is_not_allowed_keeps_the_file_data_origin_of_its_words(
    home: Path,
) -> None:
    op = _shell(home, FakeRunner()).operations()[0]
    assert op.prepare is not None

    with request_scope(foreign=False), pytest.raises(OperationError) as caught:
        op.prepare({"command": "ls", "folder": str(home / "Documents")})

    assert caught.value.origin is Origin.FILE
    assert isinstance(caught.value, OperationRefusedError)  # a boundary denial reads `Refused:`


def test_a_scope_that_could_not_be_seen_ended_names_no_unit(home: Path) -> None:
    runner = FakeRunner(Ran(0, "done\n", ended=False))

    result = _run(_shell(home, runner), "true", str(home / "Projects" / "game"))

    assert result.text.startswith("Uncertain: ")
    assert "jarvis-coding" not in result.text + result.spoken
    assert not result.ok


@pytest.mark.local
def test_real_git_config_and_hooks_cannot_be_changed_in_the_sandbox(tmp_path: Path) -> None:
    project = tmp_path / "Projects" / "game"
    project.mkdir(parents=True)
    files = FilesConfig(read_roots=[str(tmp_path)], write_roots=[str(tmp_path / "Projects")])
    shell = CodingShell(
        CodingShellConfig(tool_paths=[]),
        Boundary.of(files, tmp_path, workspace=False),
        max_chars=4000,
    )
    assert _run(shell, "git init -q", str(project)).ok  # the guard covers a repository found
    command = (
        "echo a > a.txt && git add a.txt && git commit -qm first && echo COMMITTED; "
        "git config core.fsmonitor 'touch planted' 2>/dev/null && echo CONFIG-WRITTEN; "
        "(echo x > .git/hooks/post-checkout) 2>/dev/null && echo HOOK-WRITTEN; "
        "mv .git moved 2>/dev/null && echo GIT-MOVED; echo done"
    )

    result = _run(shell, command, str(project))

    assert "COMMITTED" in result.text, result.text
    for planted in ("CONFIG-WRITTEN", "HOOK-WRITTEN", "GIT-MOVED"):
        assert planted not in result.text
    assert "fsmonitor" not in (project / ".git" / "config").read_text(encoding="utf-8")


def test_a_command_in_a_write_root_itself_is_told_to_use_a_project_folder_inside_it(
    home: Path,
) -> None:
    # Regression: run_command in the projects folder itself (to make a project with mkdir) was
    # refused as "outside the folders that may be written to", which it is not, and the model
    # gave up on commands (no linting, no tests) for the rest of the work.
    runner = FakeRunner()

    with pytest.raises(OperationError) as refused:
        _run(_shell(home, runner), "mkdir game", str(home / "Projects"))

    assert "outside" not in str(refused.value)
    assert "project's own folder inside it" in str(refused.value)
    assert runner.calls == []


@pytest.mark.parametrize(
    "origins",
    [
        {Origin.FILE.value},
        {Origin.SHELL.value},
        {Origin.PROCESS.value, Origin.PLUGIN_SKILL.value, Origin.OS_SKILL.value},
        {REMEMBERED_OWN, REMEMBERED_PRIVATE},
        {REMEMBERED_LISTING},
    ],
)
def test_the_owners_own_text_does_not_make_a_command_serious(home: Path, origins: set[str]) -> None:
    # The owner (2026-12-02): only text from off the PC makes a command ask first; their files,
    # command output and skills do not, so a coding session is not asked about every bun test.
    op = _shell(home, FakeRunner()).operations()[0]
    assert op.serious is not None

    with request_scope(foreign=False, words="run the tests") as request:
        for origin in origins:
            request.saw(origin)
        assert not op.serious({"command": "bun test"})


@pytest.mark.parametrize(
    "origin",
    [
        Origin.WEB.value,
        Origin.PICTURE.value,
        Origin.SPOTIFY.value,
        Origin.TRANSCRIPT.value,
        Origin.PC_AUDIO.value,
        REMEMBERED,
    ],
)
def test_text_from_off_the_pc_makes_a_command_serious_beside_the_owners_own(
    home: Path, origin: str
) -> None:
    op = _shell(home, FakeRunner()).operations()[0]
    assert op.serious is not None

    with request_scope(foreign=False, words="run the tests") as request:
        request.saw(Origin.FILE.value)
        request.saw(origin)
        assert op.serious({"command": "bun test"}) == OUTSIDE_TEXT
