"""Jarvis's workspace folder (ADR 0025): where it is, who may use it, and when it asks first."""

import json
import os
import stat
from typing import TYPE_CHECKING, Any

import pytest
from test_agent import Clock, Counter, ScriptedModel
from told_about import facts, needs_program, told_about

from jarvis import paths
from jarvis.agent import Agent, Hooks, Limits
from jarvis.audit import AuditLog
from jarvis.config import DEFAULT_WORKSPACE, Config, ConfigError, FilesConfig, ShellConfig
from jarvis.operations import (
    Operation,
    OperationError,
    Registry,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.app import files_boundary, no_action_operation, system_prompt
from jarvis_host.cli import doctor as cli_doctor
from jarvis_host.cli import setup as cli_setup
from jarvis_host.pc import files as files_module
from jarvis_host.pc.files import Boundary, FileOps, FileRefusalError
from jarvis_host.pc.shell import ShellOps
from jarvis_host.pc.workspace import workspace_path, workspace_problem

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


__all__ = ["told_about"]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "me"
    (home / "Documents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    return home


def _files(**fields: object) -> FilesConfig:
    return FilesConfig.model_validate(fields)


def _ops(home: Path, config: FilesConfig | None = None) -> FileOps:
    boundary = Boundary.of(config or _files(), home, protected=(paths.state_dir(),))
    return FileOps(boundary, max_chars=2000)


def _write_op(ops: FileOps) -> Operation:
    return Registry(ops.operations()).get("write_file") or pytest.fail("no write_file")


def _run(ops: FileOps, **args: object) -> str:
    op = _write_op(ops)
    bound = ops.bind_write({"mode": "create", **args})
    return op.run(bound).text


# --- the setting ------------------------------------------------------------------------------


def test_the_workspace_is_in_documents_by_default_and_in_both_roots(home: Path) -> None:
    boundary = Boundary.of(_files(), home)

    assert Config().files.workspace == DEFAULT_WORKSPACE == "~/Documents/Jarvis"
    assert boundary.workspace == home / "Documents" / "Jarvis"
    assert boundary.workspace in boundary.read_roots
    assert boundary.workspace in boundary.write_roots


def test_a_custom_workspace_is_in_both_roots_whatever_the_roots_say(home: Path) -> None:
    config = _files(workspace="/data/jarvis-work", read_roots=["~/Projects"], write_roots=[])
    boundary = Boundary.of(config, home)

    assert boundary.workspace is not None
    assert str(boundary.workspace) == "/data/jarvis-work"
    assert boundary.workspace in boundary.read_roots
    assert boundary.workspace in boundary.write_roots


@pytest.mark.parametrize(
    "value",
    [
        "",
        "relative/folder",
        "~",
        "/",
        "~/Documents/../Jarvis",
        "~/.local/state/jarvis",
        "~/.local/state/jarvis/work",
        "~/.local/state",
        "~/.config/jarvis",
        "~/.config/jarvis/work",
        "/proc/work",
        "/sys",
        "~/.jarvis-work",
        "~/.cache/jarvis",
        "~/.local/share/jarvis-work",
        "~/.config/anything",
    ],
)
def test_a_workspace_that_is_home_protected_or_odd_is_refused_by_the_config(
    home: Path, value: str
) -> None:
    del home
    with pytest.raises(ValueError, match=r"workspace|root"):
        _files(workspace=value)


def test_a_workspace_inside_a_folder_the_caller_protects_is_refused(home: Path) -> None:
    secret = home / "Vault"

    with pytest.raises(ConfigError, match="workspace"):
        Boundary.of(_files(workspace="~/Vault/work"), home, protected=(secret,))
    with pytest.raises(ConfigError, match="workspace"):
        Boundary.of(_files(workspace="~/Vault"), home, protected=(secret,))


# --- the folder on disk -----------------------------------------------------------------------


def test_a_missing_workspace_is_made_private(home: Path) -> None:
    folder = workspace_path(_files(), home)
    old = os.umask(0)
    try:
        assert not workspace_problem(folder, create=True)
    finally:
        os.umask(old)

    assert folder.is_dir()
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_checking_does_not_make_the_folder(home: Path) -> None:
    folder = workspace_path(_files(), home)

    assert not workspace_problem(folder, create=False)
    assert not folder.exists()


def test_a_folder_the_owner_made_is_used_as_it_is(home: Path) -> None:
    folder = home / "Documents" / "Jarvis"
    folder.mkdir()
    folder.chmod(0o755)

    assert not workspace_problem(folder, create=True)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755


def test_a_workspace_that_is_a_link_is_refused(home: Path) -> None:
    real = home / "elsewhere"
    real.mkdir()
    folder = home / "Documents" / "Jarvis"
    folder.symlink_to(real)

    assert "link" in workspace_problem(folder, create=True)


def test_a_workspace_that_is_a_file_is_refused(home: Path) -> None:
    folder = home / "Documents" / "Jarvis"
    folder.write_text("hello\n", encoding="utf-8")

    assert "not a folder" in workspace_problem(folder, create=True)


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o777])
def test_a_workspace_others_can_write_to_is_refused(home: Path, mode: int) -> None:
    folder = home / "Documents" / "Jarvis"
    folder.mkdir()
    folder.chmod(mode)

    assert "written by other users" in workspace_problem(folder, create=True)
    assert stat.S_IMODE(folder.stat().st_mode) == mode


def test_a_workspace_of_another_user_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = home / "Documents" / "Jarvis"
    folder.mkdir()
    monkeypatch.setattr(os, "geteuid", lambda: folder.stat().st_uid + 1)

    assert "another user" in workspace_problem(folder, create=True)


def test_the_files_boundary_makes_the_workspace_and_drops_an_unsafe_one(home: Path) -> None:
    config = Config()
    first = files_boundary(config, home)

    assert first.workspace == home / "Documents" / "Jarvis"
    assert first.workspace is not None
    assert first.workspace.is_dir()

    first.workspace.chmod(0o777)
    assert files_boundary(config, home).workspace is None


def test_a_link_in_the_way_does_not_lead_the_workspace_out(home: Path) -> None:
    elsewhere = home / "disk"
    elsewhere.mkdir()
    (home / "Documents").rmdir()
    (home / "Documents").symlink_to(elsewhere)

    boundary = files_boundary(Config(), home)

    assert boundary.workspace == elsewhere / "Jarvis"


# --- where things go --------------------------------------------------------------------------


def test_a_bare_name_and_a_relative_path_are_written_in_the_workspace(home: Path) -> None:
    ops = _ops(home)
    workspace = home / "Documents" / "Jarvis"

    _run(ops, path="notes.md", content="one")
    _run(ops, path="drafts/two.md", content="two")

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "one\n"
    assert (workspace / "drafts" / "two.md").read_text(encoding="utf-8") == "two\n"
    assert not (home / "notes.md").exists()


def test_home_and_absolute_paths_are_unchanged(home: Path) -> None:
    ops = _ops(home)

    _run(ops, path="~/Documents/here.md", content="a")
    _run(ops, path=str(home / "Documents" / "there.md"), content="b")

    assert (home / "Documents" / "here.md").is_file()
    assert (home / "Documents" / "there.md").is_file()
    assert not (home / "Documents" / "Jarvis" / "here.md").exists()


def test_a_relative_read_finds_the_workspace_first_then_home(home: Path) -> None:
    ops = _ops(home)
    (home / "Documents" / "Jarvis").mkdir()
    (home / "Documents" / "Jarvis" / "both.md").write_text("in workspace\n", encoding="utf-8")
    (home / "both.md").write_text("in home\n", encoding="utf-8")
    (home / "only-home.md").write_text("only home\n", encoding="utf-8")
    read = Registry(ops.operations()).get("read_file") or pytest.fail("no read_file")

    assert "in workspace" in read.run({"path": "both.md"}).text
    assert "only home" in read.run({"path": "only-home.md"}).text


def test_the_workspace_is_writable_even_when_no_root_covers_it(home: Path) -> None:
    ops = _ops(home, _files(write_roots=[], workspace="~/Elsewhere/Jarvis"))

    _run(ops, path="a.md", content="x")

    assert (home / "Elsewhere" / "Jarvis" / "a.md").is_file()


def test_the_folder_itself_is_not_a_file_to_write(home: Path) -> None:
    ops = _ops(home)

    with pytest.raises(FileRefusalError):
        ops.bind_write({"path": "~/Documents/Jarvis", "content": "x"})


def test_a_hidden_name_is_allowed_in_the_workspace_only(home: Path) -> None:
    ops = _ops(home)

    _run(ops, path=".scratch/todo.md", content="x")

    assert (home / "Documents" / "Jarvis" / ".scratch" / "todo.md").is_file()
    with pytest.raises(FileRefusalError, match="hidden"):
        ops.bind_write({"path": "~/Documents/.scratch.md", "content": "x"})


@pytest.mark.parametrize(
    "path",
    ["api-secret.txt", ".env", "keys/id_ed25519", "my password list.txt", "site/.git/hooks/x"],
)
def test_secret_names_and_version_control_folders_are_refused_inside_the_workspace(
    home: Path, path: str
) -> None:
    ops = _ops(home)

    with pytest.raises(FileRefusalError):
        ops.bind_write({"path": path, "content": "x"})


def test_the_owners_deny_list_still_applies_in_the_workspace(home: Path) -> None:
    ops = _ops(home, _files(deny=["private*"]))

    with pytest.raises(FileRefusalError, match="private"):
        ops.bind_write({"path": "private-notes.md", "content": "x"})


# --- when it asks -----------------------------------------------------------------------------


def _agent(ops: FileOps, replies: list[dict[str, Any]], **overrides: str) -> tuple[Agent, AuditLog]:
    audit = AuditLog(None)
    counter = Counter()
    registry = Registry(
        [
            *ops.operations(),
            counter.op("page", origin=Origin.WEB, side_effect=False),
            no_action_operation(),
        ]
    )
    agent = Agent(
        ScriptedModel(replies),
        registry,
        "system",
        audit,
        dict(overrides),
        clock=Clock(),
        limits=Limits(),
    )
    return agent, audit


def _write(
    path: str, content: str = "x", mode: str = "create", call_id: str = "c1"
) -> dict[str, Any]:
    args = {"path": path, "content": content, "mode": mode}
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": "write_file", "arguments": json.dumps(args)},
            }
        ],
    }


DONE = {"role": "assistant", "content": "Done."}


def _ask(agent: Agent, text: str = "save it") -> None:
    agent.handle(text, Hooks())


def _verdict(audit: AuditLog) -> tuple[str, str]:
    call = next(e for e in audit.events if e["event"] == "tool_call" and e["op"] == "write_file")
    return str(call["verdict"]), str(call["reason"])


# --- what the model and the owner are told ----------------------------------------------------


@pytest.mark.usefixtures("home")
def test_the_prompt_tells_the_model_where_the_workspace_is() -> None:
    custom = Config(files=_files(workspace="~/Work/Jarvis"))

    assert "Bare file names save in your workspace, ~/Documents/Jarvis" in system_prompt(Config())
    assert "your workspace, ~/Work/Jarvis" in system_prompt(custom, "chat")


def test_the_prompt_stays_silent_about_a_workspace_that_cannot_be_used(home: Path) -> None:
    folder = home / "Documents" / "Jarvis"
    folder.mkdir()
    folder.chmod(0o777)

    assert "in your workspace" not in system_prompt(Config())


def test_doctor_checks_the_workspace(home: Path) -> None:
    cfg = Config()
    ok, what, _ = cli_doctor._workspace_check(cfg)  # the doctor's own check
    assert ok
    assert "made when Jarvis starts" in what

    folder = home / "Documents" / "Jarvis"
    folder.mkdir()
    folder.chmod(0o700)
    ok, what, _ = cli_doctor._workspace_check(cfg)  # same
    assert (ok, what) == (True, f"workspace {folder}")

    folder.chmod(0o777)
    ok, what, fix = cli_doctor._workspace_check(cfg)  # same
    assert not ok
    assert "written by other users" in what
    assert "files.workspace" in fix


def test_setup_makes_the_workspace_and_says_where(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli_setup._setup_workspace(Config())  # the setup step itself

    assert (home / "Documents" / "Jarvis").is_dir()
    assert f"workspace: {home / 'Documents' / 'Jarvis'}" in capsys.readouterr().out


def test_a_shell_command_starts_in_the_workspace_with_home_unchanged(home: Path) -> None:
    folder = home / "Documents" / "Jarvis"
    folder.mkdir()
    ops = ShellOps(ShellConfig(enabled=True), home, max_chars=1000, workspace=folder)
    argv = ops.command_line("pwd", "jarvis-shell-1")

    assert f"--working-directory={folder}" in argv
    assert f"HOME={home}" in argv
    plain = ShellOps(ShellConfig(enabled=True), home, max_chars=1000).command_line("pwd", "u")
    assert f"--working-directory={home}" in plain


# --- review fixes: floor, bound verdict, re-judging, hidden names, links ---


def test_a_write_is_bound_to_its_file_and_a_file_that_appeared_is_not_touched(
    home: Path,
) -> None:
    workspace = home / "Documents" / "Jarvis"
    workspace.mkdir()
    ops = _ops(home)
    write = _write_op(ops)
    # Changed on purpose (ADR 0041): an append may add to a file the owner put there, as one
    # bound after the file appeared may, so only a whole-file write is checked here.
    for mode in ("create", "replace"):
        name = f"{mode}.md"
        args = {"path": name, "content": "ai", "mode": mode}
        bound = ops.bind_write(args)  # the file is not there yet
        (workspace / name).write_text("the owner's\n", encoding="utf-8")  # then it appears

        with pytest.raises(FileRefusalError, match=r"already exists|changed"):
            write.run(bound)

        assert (workspace / name).read_text(encoding="utf-8") == "the owner's\n"


def test_a_workspace_made_writable_by_others_after_start_stops_writes(home: Path) -> None:
    ops = _ops(home)
    workspace = home / "Documents" / "Jarvis"
    workspace.mkdir()
    workspace.chmod(0o700)
    first, _ = _agent(ops, [_write("a.md"), DONE])
    first.handle("save it", Hooks())
    assert (workspace / "a.md").is_file()
    workspace.chmod(0o770)
    with pytest.raises(FileRefusalError, match="written by other users"):
        _write_op(ops).run(ops.bind_write({"path": "b.md", "content": "x"}))

    assert not (workspace / "b.md").exists()


def test_a_workspace_that_went_missing_is_made_private_again(home: Path) -> None:
    ops = _ops(home)
    workspace = home / "Documents" / "Jarvis"
    old = os.umask(0)
    try:
        agent, _ = _agent(ops, [_write("sub/a.md"), DONE])
        agent.handle("save it", Hooks())
    finally:
        os.umask(old)

    assert stat.S_IMODE(workspace.stat().st_mode) == 0o700
    assert (workspace / "sub" / "a.md").is_file()


def test_a_workspace_below_a_folder_others_can_write_to_is_refused(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    folder = shared / "Jarvis"

    assert "folder above it" in workspace_problem(folder, create=True)

    shared.chmod(0o1777)  # sticky, like /tmp: others cannot rename what is not theirs
    assert not workspace_problem(folder, create=True)


@pytest.mark.parametrize("name", [".envrc", ".vscode/tasks.json", "src/.mise.toml", ".mine.md"])
def test_a_hidden_name_in_the_workspace_is_written_at_once(home: Path, name: str) -> None:
    # Changed on purpose (owner, 2026-12-02: never ask); before, it waited for a yes.
    agent, audit = _agent(_ops(home), [_write(name), DONE])

    _ask(agent)

    assert _verdict(audit)[0] == "run"
    assert (home / "Documents" / "Jarvis" / name).is_file()


@pytest.mark.parametrize("mode", ["append", "replace"])
def test_a_hard_link_in_a_workspace_outside_home_is_not_written_through(
    home: Path, tmp_path: Path, mode: str
) -> None:
    # Regression (ADR 0041): this was asked about; with nothing asking, the write went through to
    # a file outside the write roots that shares the workspace name's inode.
    workspace = tmp_path / "work" / "jarvis"
    owner = tmp_path / "owner.md"
    owner.write_text("owner's\n", encoding="utf-8")
    workspace.mkdir(parents=True)
    workspace.chmod(0o700)
    os.link(owner, workspace / "linked.md")
    ops = _ops(home, _files(workspace=str(workspace)))
    agent, _ = _agent(ops, [_write("linked.md", "x", mode), DONE])

    _ask(agent)

    assert owner.read_text(encoding="utf-8") == "owner's\n"


@pytest.mark.parametrize("regex", [False, True])
def test_a_hard_link_in_a_workspace_outside_home_is_not_searched(
    home: Path, tmp_path: Path, *, regex: bool
) -> None:
    """Regression: `read_file` refused it, and a search showed its lines."""
    workspace, owner = tmp_path / "work" / "jarvis", tmp_path / "owner.md"
    owner.write_text("the owner's words\n", encoding="utf-8")
    workspace.mkdir(parents=True)
    workspace.chmod(0o700)
    os.link(owner, workspace / "linked.md")
    (workspace / "mine.md").write_text("my words\n", encoding="utf-8")
    (search,) = (
        op
        for op in _ops(home, _files(workspace=str(workspace))).operations()
        if op.name == "search_files"
    )

    text = search.run({"path": str(workspace), "pattern": "words", "regex": regex}).text

    assert "my words" in text
    assert "owner" not in text


def test_the_files_boundary_keeps_the_config_folder_shut(home: Path) -> None:
    config_dir = paths.config_dir()
    (config_dir / "skills").mkdir(parents=True)
    boundary = files_boundary(Config(), home)

    for raw in ("~/.config/jarvis/config.toml", "~/.config/jarvis/skills/mine.md"):
        with pytest.raises(FileRefusalError):
            boundary.writable(raw)
        with pytest.raises(FileRefusalError):
            boundary.readable(raw)


@needs_program
@pytest.mark.usefixtures("home")
def test_the_facts_tell_the_model_where_the_workspace_is() -> None:
    custom = Config(files=_files(workspace="~/Work/Jarvis"))

    said = facts(custom, "voice", Limits())

    assert "workspace ~/Work/Jarvis is always readable and writable" in said


@needs_program
def test_the_facts_say_when_the_workspace_is_not_in_use(home: Path) -> None:
    assert "always readable and writable" in facts(Config(), "voice", Limits())
    folder = home / "Documents" / "Jarvis"
    folder.mkdir(exist_ok=True)
    folder.chmod(0o777)

    said = facts(Config(), "voice", Limits())

    assert "always readable and writable" not in said
    assert "not in use" in said


def _shell(home: Path) -> tuple[ShellOps, Operation, Path]:
    folder = home / "Documents" / "Jarvis"
    ops = ShellOps(ShellConfig(enabled=True), home, max_chars=1000, workspace=folder)
    return ops, Registry(ops.operations()).get("pc_shell") or pytest.fail("no pc_shell"), folder


def _prepared(op: Operation) -> dict[str, Any]:
    with request_scope(foreign=False, words="run ls"):
        return (op.prepare or pytest.fail("no prepare"))({"command": "ls"})


def test_a_shell_command_binds_its_start_folder_and_the_summary_and_run_name_it(
    home: Path,
) -> None:
    ops, op, folder = _shell(home)
    assert _prepared(op)["start"] == str(home)
    assert op.spoken_summary(_prepared(op)).endswith("in your home folder")

    folder.mkdir()
    bound = _prepared(op)

    assert bound["start"] == str(folder)
    assert op.spoken_summary(bound).endswith("in your workspace folder")
    assert f"--working-directory={folder}" in ops.command_line("ls", "u", folder)


def test_a_workspace_that_is_a_link_is_not_a_place_to_start_a_command(home: Path) -> None:
    ops, op, folder = _shell(home)
    elsewhere = home / "elsewhere"
    elsewhere.mkdir()
    folder.symlink_to(elsewhere)

    assert _prepared(op)["start"] == str(home)
    assert f"--working-directory={home}" in ops.command_line("ls", "u")


def test_a_shell_command_is_not_run_if_its_start_folder_changed_after_it_was_bound(
    home: Path,
) -> None:
    _unused, op, folder = _shell(home)
    folder.mkdir()
    bound = _prepared(op)
    folder.rmdir()

    with (
        request_scope(foreign=False, words="run ls"),
        pytest.raises(OperationError, match="changed"),
    ):
        op.run(bound)


# --- second review: checks that every guard is exercised -----------------------------------------


def test_a_workspace_moved_since_start_is_no_longer_judged_in_use(home: Path) -> None:
    boundary = files_boundary(Config(), home)
    assert not boundary.workspace_trouble()
    (home / "Documents").rename(home / "Docs-real")
    (home / "Documents").symlink_to(home / "Docs-real")

    assert "not where it was" in boundary.workspace_trouble()


def test_the_folders_above_a_workspace_are_judged_whether_it_exists_or_not(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    folder = shared / "Jarvis"
    shared.chmod(0o777)

    assert "folder above it" in workspace_problem(folder, create=False)  # missing
    folder.mkdir(mode=0o700)
    assert "folder above it" in workspace_problem(folder, create=False)  # existing
    assert "folder above it" in workspace_problem(folder, create=True)
    shared.chmod(0o755)
    assert not workspace_problem(folder, create=False)


def test_the_message_for_a_group_writable_folder_says_why_and_how_to_fix_it(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o775)  # a private group (umask 002) looks just like a shared one

    said = workspace_problem(shared / "Jarvis", create=False)

    assert f"chmod go-w {shared}" in said
    assert "move the workspace away" in said
    assert "group of only you" in said


def test_a_folder_above_the_workspace_owned_by_another_user_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "Jarvis"
    assert not workspace_problem(folder, create=False)
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)  # the folders above are now "theirs"

    assert "belongs to another user" in workspace_problem(folder, create=False)


@pytest.mark.parametrize(
    "extra",
    [
        {"made": True},
        {"new_folders": 3},
        {"old_size": 1},
        {"old_file": [1, 2, 3]},
    ],
)
def test_arguments_the_model_sends_that_are_only_for_jarvis_are_rejected(
    home: Path, extra: dict[str, Any]
) -> None:
    call = _write("a.md")
    call["tool_calls"][0]["function"]["arguments"] = json.dumps(
        {"path": "a.md", "content": "x"} | extra
    )
    agent, audit = _agent(_ops(home), [call, DONE])

    agent.handle("save it", Hooks())

    assert not (home / "Documents" / "Jarvis" / "a.md").exists()
    assert any(e["event"] == "tool_rejected" and e["op"] == "write_file" for e in audit.events)


def test_a_workspace_made_writable_between_judging_and_opening_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = home / "Documents" / "Jarvis"
    ops = _ops(home)
    workspace.mkdir()
    workspace.chmod(0o700)
    bound = ops.bind_write({"path": "a.md", "content": "x"})
    real = files_module.open_folder  # the seam under test

    def opened(
        folder: Path, *, create: int = 0, vet: tuple[int, Callable[[int], None]] | None = None
    ) -> int:
        workspace.chmod(0o777)  # after the judging, before the folder is opened
        return real(folder, create=create, vet=vet)

    monkeypatch.setattr(files_module, "open_folder", opened)

    with pytest.raises(FileRefusalError, match="written by other users"):
        _write_op(ops).run(bound)
    assert not (workspace / "a.md").exists()


def test_a_workspace_swapped_for_another_folder_between_judging_and_opening_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = home / "Documents" / "Jarvis"
    ops = _ops(home)
    workspace.mkdir()
    workspace.chmod(0o700)
    bound = ops.bind_write({"path": "a.md", "content": "x"})
    real = files_module.open_folder  # the seam under test

    def opened(
        folder: Path, *, create: int = 0, vet: tuple[int, Callable[[int], None]] | None = None
    ) -> int:
        workspace.rename(home / "Documents" / "Jarvis-away")
        workspace.mkdir(mode=0o700)  # another folder, as private as the first
        return real(folder, create=create, vet=vet)

    monkeypatch.setattr(files_module, "open_folder", opened)

    with pytest.raises(FileRefusalError, match="not the folder it was"):
        _write_op(ops).run(bound)
    assert not (workspace / "a.md").exists()
