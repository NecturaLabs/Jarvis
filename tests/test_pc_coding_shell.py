# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""`run_command`: a sandboxed shell in one project folder, for coding work (ADR 0033)."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from jarvis.config import CodingShellConfig, FilesConfig
from jarvis.operations import OperationError, OperationRefusedError, Result, request_scope
from jarvis.pc.coding_shell import FENCE, FENCED, LANDLOCK_ABI, PYTHON, SANDBOX_HOME, CodingShell
from jarvis.pc.files import Boundary
from jarvis.pc.shell import SETPRIV, SYSTEMD_RUN, Ran
from jarvis.policy import OpClass, Origin

if TYPE_CHECKING:
    from pathlib import Path


@dataclass
class FakeRunner:
    ran: Ran = field(default_factory=lambda: Ran(0, "ok\n"))
    calls: list[list[str]] = field(default_factory=list[list[str]])

    def __call__(self, argv: list[str], unit: str, timeout_s: float, keep: int) -> Ran:
        del unit, timeout_s, keep
        self.calls.append(argv)
        return self.ran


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
    binds = [argv[i + 1 : i + 3] for i, part in enumerate(argv) if part == "--bind"]
    assert binds == [[str(project), str(project)]]  # the only place it can write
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
    for scope in (request_scope(foreign=True), request_scope(foreign=False, scheduled=True)):
        with scope, pytest.raises(OperationError):
            op.prepare(args)

    assert runner.calls == []


def test_it_is_confirm_with_a_serious_check_and_off_without_bwrap(home: Path) -> None:
    runner = FakeRunner()
    shell = _shell(home, runner)
    op = shell.operations()[0]

    assert op.default_class is OpClass.CONFIRM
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


@pytest.mark.local
def test_real_the_fence_refuses_a_loopback_port_and_allows_a_listed_one() -> None:
    # Run the fence itself (no sandbox): a connect to a loopback listener on an unlisted port is
    # refused, the same connect to a port the fence lists (here the listener's own) gets through.
    import socket  # ruff: ignore[import-outside-top-level] - only this real test opens one
    import subprocess  # ruff: ignore[import-outside-top-level] - only this real test runs the fence

    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        probe = (
            "python3 -c 'import socket,sys; s=socket.socket(); "
            f'sys.exit(s.connect_ex(("127.0.0.1", {port})))\''
        )
        fenced, listed = (
            subprocess.run(
                [PYTHON, "-I", "-S", "-c", FENCE, str(LANDLOCK_ABI), ports, probe],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            for ports in ("443", f"443,{port}")
        )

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
    (op,) = _shell(home, FakeRunner()).operations()

    assert "bun" not in op.description
    assert "npm" not in op.description


def test_the_question_reads_the_command_out_and_names_the_folder_by_its_name(home: Path) -> None:
    (op,) = _shell(home, FakeRunner()).operations()

    said = op.spoken_summary({"command": "git status", "folder": str(home / "Projects" / "game")})

    assert said == "run this command in the project folder game: git space status"
    assert "`" not in said
    assert "/" not in said


def test_a_command_for_a_request_that_is_not_the_owners_is_refused_in_the_one_shape(
    home: Path,
) -> None:
    (op,) = _shell(home, FakeRunner()).operations()
    assert op.prepare is not None

    with request_scope(foreign=True), pytest.raises(OperationRefusedError, match="heard in PC"):
        op.prepare({"command": "ls", "folder": str(home / "Projects" / "game")})


def test_a_folder_that_is_not_allowed_keeps_the_file_data_origin_of_its_words(
    home: Path,
) -> None:
    (op,) = _shell(home, FakeRunner()).operations()
    assert op.prepare is not None

    with request_scope(foreign=False), pytest.raises(OperationError) as caught:
        op.prepare({"command": "ls", "folder": str(home / "Documents")})

    assert caught.value.origin is Origin.FILE


def test_a_scope_that_could_not_be_seen_ended_names_no_unit(home: Path) -> None:
    runner = FakeRunner(Ran(0, "done\n", ended=False))

    result = _run(_shell(home, runner), "true", str(home / "Projects" / "game"))

    assert result.text.startswith("Uncertain: ")
    assert "jarvis-coding" not in result.text + result.spoken
    assert not result.ok
