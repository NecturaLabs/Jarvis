"""What a browser chat's sandboxes show of the PC's programs: only the allowed ones."""

import subprocess
from pathlib import Path

import pytest

from jarvis_host.speechproc import wire
from jarvis_host.webchat import sandbox, usrview


def _usr(tmp_path: Path) -> tuple[Path, Path]:
    """Make a small /usr with allowed tools beside a game, a desktop app and their files."""
    usr = tmp_path / "usr"
    for folder in (
        "bin",
        "lib/python3.14/site-packages/someapp",
        "lib/node_modules/npm",
        "lib/node_modules/pyright",
        "lib/steam",
        "share/zoneinfo",
        "share/applications",
        "include/sys",
        "include/hyprland",
        "local/bin",
    ):
        (usr / folder).mkdir(parents=True)
    for name in ("bash", "python3.14", "steam"):
        (usr / "bin" / name).write_text("program")
    (usr / "bin" / "python3").symlink_to("python3.14")
    (usr / "sbin").symlink_to("bin")
    for name in ("stdio.h", "png.h"):
        (usr / "include" / name).write_text("header")
    records = tmp_path / "records"
    (records / "glibc-2.44-1").mkdir(parents=True)
    (records / "glibc-2.44-1" / "files").write_text(
        "%FILES%\nusr/\nusr/include/\nusr/include/stdio.h\nusr/include/sys/types.h\n"
    )
    return usr, records


def _shown(view: tuple[str, ...]) -> set[str]:
    """Return every path the view puts back into the emptied /usr."""
    shown: set[str] = set()
    for at, part in enumerate(view):
        if part in {"--ro-bind-try", "--symlink"}:
            shown.add(view[at + 2])
    return shown


def test_only_the_allowed_programs_and_their_folders_are_shown(tmp_path: Path) -> None:
    # A tester listed /usr/bin, /usr/lib, /usr/share and /usr/include to learn what the owner
    # installed: games, desktop apps and the libraries behind them.
    usr, records = _usr(tmp_path)

    view = usrview.build(usr, records)
    shown = _shown(view)

    assert view[:2] == ("--tmpfs", str(usr))
    assert {str(usr / path) for path in ("bin/bash", "bin/python3", "lib/python3.14")} <= shown
    assert {str(usr / path) for path in ("share/zoneinfo", "include/stdio.h", "include/sys")} <= (
        shown
    )
    hidden = ("bin/steam", "lib/steam", "share/applications", "include/hyprland", "include/png.h")
    assert not {str(usr / path) for path in hidden} & shown
    assert not [path for path in shown if path.startswith(str(usr / "local"))]


def test_packages_the_owner_added_stay_hidden_but_npm_stays(tmp_path: Path) -> None:
    usr, records = _usr(tmp_path)

    view = usrview.build(usr, records)
    shown = _shown(view)

    emptied = {view[at + 1] for at, part in enumerate(view) if part == "--tmpfs"}
    assert {str(usr / "lib/python3.14/site-packages"), str(usr / "lib/node_modules")} <= emptied
    assert str(usr / "lib/node_modules/npm") in shown
    assert str(usr / "lib/node_modules/pyright") not in shown


def test_a_link_stays_a_link_to_the_same_program(tmp_path: Path) -> None:
    # npm's launcher finds its own files through the link it is started by.
    usr, records = _usr(tmp_path)

    view = usrview.build(usr, records)

    link = view.index(str(usr / "bin" / "python3"))
    assert view[link - 2 : link] == ("--symlink", "python3.14")
    assert view[link + 1 : link + 3] == ("--ro-bind-try", str(usr / "bin" / "python3.14"))
    assert view[view.index(str(usr / "sbin")) - 2] == "--symlink"


def test_jarvis_in_a_browser_chat_sees_the_same_programs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    view = ("--tmpfs", "/usr", "--ro-bind-try", "/usr/bin/bash", "/usr/bin/bash")
    monkeypatch.setattr(sandbox, "view", lambda: view)

    command = sandbox.worker_command(tmp_path / "profile", tmp_path / "workspace")

    at = command.index("--tmpfs")
    assert tuple(command[at : at + len(view)]) == view
    assert command.index("/usr") < at < command.index("/jarvis/src")


def test_no_part_of_the_hosts_runtime_folder_is_in_a_browser_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The speech process's socket and Jarvis's own are there, open to every program of the user.
    monkeypatch.setattr(sandbox, "view", tuple)  # it shows parts of /usr alone, and is slow to make
    command = sandbox.worker_command(tmp_path / "profile", tmp_path / "workspace")

    runtime = wire.socket_path().parent
    shared = [
        Path(command[at + 1])
        for at, word in enumerate(command)
        if word in {"--bind", "--bind-try", "--ro-bind", "--ro-bind-try", "--dev-bind"}
    ]
    assert shared
    for folder in shared:
        assert not runtime.is_relative_to(folder)
        assert not folder.is_relative_to(runtime)
        assert not Path("/run/user").is_relative_to(folder)
        assert not folder.is_relative_to("/run/user")
    assert command[command.index("/run") - 1] == "--tmpfs"


def test_an_update_that_renames_a_library_gets_a_new_view(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A cached bind of a library an update replaced would stop every worker from starting.
    built: list[str] = []

    def build(*_args: object) -> tuple[str, ...]:
        built.append(f"view {len(built)}")
        return (built[-1],)

    monkeypatch.setattr(usrview, "build", build)
    monkeypatch.setattr(usrview, "PACKAGE_RECORDS", tmp_path)

    first = usrview.view()
    assert usrview.view() == first
    (tmp_path / "zlib-1.5-1").mkdir()

    assert usrview.view() != first


def test_usrview_includes_chromium_and_fonts_while_hiding_other_apps(tmp_path: Path) -> None:
    usr, records = _usr(tmp_path)
    (usr / "bin" / "chromium").write_text("#!/bin/bash\n")
    (usr / "lib" / "chromium").mkdir(parents=True)
    (usr / "share" / "fonts").mkdir(parents=True)
    (usr / "share" / "fontconfig").mkdir(parents=True)

    shown = _shown(usrview.build(usr, records))

    assert {
        str(usr / "bin/chromium"),
        str(usr / "lib/chromium"),
        str(usr / "share/fonts"),
        str(usr / "share/fontconfig"),
    } <= shown
    assert str(usr / "bin/steam") not in shown


def test_the_libraries_chromium_opens_while_it_runs_are_shown(tmp_path: Path) -> None:
    # Every page the browser chat opened failed: Chromium stopped at start inside the sandbox,
    # because NSS opens its own modules by name, which no program's list of needs names.
    usr, records = _usr(tmp_path)
    (usr / "lib" / "pkcs11").mkdir()
    (usr / "lib" / "pkcs11" / "p11-kit-trust.so").write_text("library")
    for name in ("libsoftokn3.so", "libfreebl3.so", "libfreeblpriv3.so"):
        (usr / "lib" / name).write_text("library")
    (usr / "lib" / "libnssckbi.so").symlink_to("pkcs11/p11-kit-trust.so")

    shown = _shown(usrview.build(usr, records))

    assert {
        str(usr / "lib" / name)
        for name in ("libsoftokn3.so", "libfreebl3.so", "libfreeblpriv3.so", "libnssckbi.so")
    } <= shown


@pytest.mark.local
def test_chromium_starts_in_a_browser_chats_sandbox(tmp_path: Path) -> None:
    if not all(Path(path).is_file() for path in ("/usr/bin/bwrap", "/usr/bin/chromium")):
        pytest.skip("bwrap or chromium not installed")
    profile, workspace = tmp_path / "profile", tmp_path / "workspace"
    (profile / "home").mkdir(parents=True)
    workspace.mkdir()
    command = sandbox.worker_command(profile, workspace)
    start = command.index("/jarvis/venv/bin/python")
    page = "data:text/html,<title>shown-in-the-sandbox</title>"
    chromium = ["/usr/bin/chromium", "--headless=new", "--dump-dom", page]

    done = subprocess.run(
        [*command[:start], *chromium], capture_output=True, text=True, timeout=60, check=False
    )

    assert "shown-in-the-sandbox" in done.stdout, done.stderr[-2000:]


def test_find_agent_browser_resolves_mise_shim_and_explicit_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mise_bin = tmp_path / "usr" / "bin" / "mise"
    mise_bin.parent.mkdir(parents=True)
    mise_bin.write_text("mise")
    real_ab = tmp_path / "mise" / "installs" / "agent-browser" / "latest" / "agent-browser"
    real_ab.parent.mkdir(parents=True)
    real_ab.write_text("binary")
    shim = tmp_path / "mise" / "shims" / "agent-browser"
    shim.parent.mkdir(parents=True)
    shim.symlink_to(mise_bin)

    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: str(shim))
    assert sandbox.find_agent_browser() == real_ab.resolve()
    assert sandbox.find_agent_browser(real_ab) == real_ab.resolve()
    assert sandbox.find_agent_browser(tmp_path / "missing") is None


def test_worker_command_binds_agent_browser_binary_only_never_host_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ab = tmp_path / "fake-home" / ".local" / "share" / "mise" / "agent-browser"
    ab.parent.mkdir(parents=True)
    ab.write_text("binary")
    monkeypatch.setattr(sandbox, "view", lambda: ("--tmpfs", "/usr"))

    cmd = sandbox.worker_command(tmp_path / "profile", tmp_path / "workspace", agent_browser=ab)

    at = cmd.index("/jarvis/bin/agent-browser")
    assert cmd[at - 2 : at + 1] == ["--ro-bind", str(ab), "/jarvis/bin/agent-browser"]
    path_idx = cmd.index("PATH")
    assert cmd[path_idx + 1] == "/jarvis/bin:/usr/bin"
    assert "/dev/shm" in cmd  # ruff: ignore[hardcoded-temp-file] - sandbox mount
    assert "/etc/fonts" in cmd
    assert str(tmp_path / "fake-home") not in cmd


def test_usrview_trims_disallowed_tools_and_includes_supported_toolchains(tmp_path: Path) -> None:
    usr, records = _usr(tmp_path)
    for name in (
        "git",
        "perl",
        "ruby",
        "gem",
        "sqlite3",
        "dotnet",
        "rustc",
        "cargo",
        "go",
        "ruff",
        "ty",
        "tsc",
        "shellcheck",
        "shfmt",
        "clang-format",
    ):
        (usr / "bin" / name).write_text("program")
    (usr / "share" / "dotnet").mkdir(parents=True)
    (usr / "lib" / "rustlib").mkdir(parents=True)
    (usr / "lib" / "go").mkdir(parents=True)
    (usr / "lib" / "git-core").mkdir(parents=True)
    (usr / "share" / "git-core").mkdir(parents=True)
    (usr / "lib" / "perl5").mkdir(parents=True)
    (usr / "lib" / "ruby").mkdir(parents=True)

    shown = _shown(usrview.build(usr, records))

    for kept in (
        "bin/git",
        "lib/git-core",
        "share/git-core",
        "bin/sqlite3",
        "bin/dotnet",
        "bin/rustc",
        "bin/cargo",
        "bin/go",
        "bin/ruff",
        "bin/ty",
        "bin/tsc",
        "bin/shellcheck",
        "bin/shfmt",
        "bin/clang-format",
        "share/dotnet",
        "lib/rustlib",
        "lib/go",
    ):
        assert str(usr / kept) in shown
    for trimmed in (
        "bin/perl",
        "bin/ruby",
        "bin/gem",
        "lib/perl5",
        "lib/ruby",
    ):
        assert str(usr / trimmed) not in shown


def test_worker_loads_both_packages_without_importing_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "view", tuple)
    cmd = sandbox.worker_command(tmp_path / "profile", tmp_path / "workspace")
    paths = cmd[cmd.index("PYTHONPATH") + 1].split(":")
    for package in ("jarvis", "jarvis_host"):
        assert any(
            cmd[cmd.index(path) - 2] == "--ro-bind"
            and (Path(cmd[cmd.index(path) - 1]) / package / "__init__.py").is_file()
            for path in paths
        )
    assert "-P" in cmd[cmd.index("/jarvis/venv/bin/python") :]


def test_rea_exposes_only_the_installed_package_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usr, records = _usr(tmp_path)
    package = tmp_path / "node_modules" / "rea-agents"
    monkeypatch.setattr(usrview, "REA_PACKAGE", package)
    assert str(usr / "bin/rea") not in _shown(usrview.build(usr, records))
    (package / "scripts").mkdir(parents=True)
    (package / "scripts/rea.mjs").write_text("fixture")
    view = usrview.build(usr, records)
    dest = str(usr / "lib/jarvis-rea")
    at = view.index(dest)
    assert view[at - 2 : at] == ("--ro-bind-try", str(package))
    link = view.index(str(usr / "bin/rea"))
    assert view[link - 2 : link] == ("--symlink", f"{dest}/scripts/rea.mjs")
    assert link < view.index("--remount-ro")
    assert str(package.parent) not in view
    package.rename(tmp_path / "elsewhere")
    package.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert str(usr / "bin/rea") not in _shown(usrview.build(usr, records))


@pytest.mark.local
def test_rea_reads_a_workspace_file_inside_the_nested_web_shell(tmp_path: Path) -> None:
    profile, workspace = tmp_path / "profile", tmp_path / "workspace"
    (profile / "home").mkdir(parents=True)
    workspace.mkdir()
    (workspace / "sample build").write_bytes(Path("/usr/bin/true").read_bytes())
    command = sandbox.worker_command(profile, workspace)
    script = """
from jarvis.operations import request_scope
from jarvis_host.webchat.shell import operation

with request_scope(foreign=False, words="inspect the sample"):
    result = operation().run({"command": '''
        test ! -w /usr/lib/jarvis-rea/package.json &&
        test ! -e /profile &&
        rea inspect-artifact "$PWD/sample build" --json --filter-output subject.identity,operation
    '''})
    print(result.text)
    assert result.ok
"""
    done = subprocess.run(
        [*command[: command.index("-m")], "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert '"format":"elf"' in done.stdout


@pytest.mark.local
def test_git_and_sqlite_work_inside_the_nested_web_shell(tmp_path: Path) -> None:
    profile, workspace = tmp_path / "profile", tmp_path / "workspace"
    (profile / "home").mkdir(parents=True)
    workspace.mkdir()
    command = sandbox.worker_command(profile, workspace)
    script = """
from jarvis.operations import request_scope
from jarvis_host.webchat.shell import operation

with request_scope(foreign=False, words="work on the project"):
    result = operation().run({"command": '''
        set -e
        git init app && cd app
        echo one > a.txt && git add . && git commit -m first
        git switch -c topic && echo two >> a.txt && git commit -am second
        git switch main && echo b > b.txt && git add . && git commit -m third
        git merge topic
        echo dirty >> a.txt && git diff | grep dirty && git stash && git stash pop
        git log -1 --format="author %an"
        git config --global user.name "Someone Else"
        git commit -qam fourth && git log -1 --format="author %an"
        cd .. && git clone -q app copy && test -f copy/b.txt
        sqlite3 t.db "create table t(a); insert into t values(42); select a from t;"
        ! git clone git@example.com:a/b.git
        ! git clone http://127.0.0.1:9/x.git
    '''})
    print(result.text)
    assert result.ok
"""
    done = subprocess.run(
        [*command[: command.index("-m")], "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "author Jarvis Web" in done.stdout
    assert "author Someone Else" in done.stdout
    assert "42" in done.stdout
    assert "cannot run ssh" in done.stdout


def test_profile_includes_pdf_readers_but_excludes_unrelated_programs(tmp_path: Path) -> None:
    usr, records = _usr(tmp_path)
    programs = {"pdftoppm", "pdftotext", "pdfimages"}
    for name in programs | {"pdfunite"}:
        (usr / "bin" / name).write_text("reader")
    shown = _shown(usrview.build(usr, records))
    assert {str(usr / "bin" / name) for name in programs} <= shown
    assert str(usr / "bin/pdfunite") not in shown
