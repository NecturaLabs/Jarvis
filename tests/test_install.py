"""Drive the piped installer with a private home and fake prerequisites."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import program_site
import pytest
from test_install_programs import USED

from jarvis_host import hostprogram

if TYPE_CHECKING:
    from collections.abc import Callable

_INSTALL = Path(__file__).resolve().parents[1] / "install.sh"
_BASH = shutil.which("bash")
_STUB = """#!/bin/bash
set -eu
name=${0##*/}
printf '%s %s\\n' "$name" "$*" >> "$INSTALL_CALLS"
case $name:$1 in
  git:check-ref-format) ;;
  git:clone)
    cp -r -- "$INSTALL_SITE/." "${@: -1}"
    mkdir -- "${@: -1}/.git"
    ;;
  git:-C)
    case $3 in
      rev-parse) printf '%s\\n' "$2" ;;
      remote) echo https://github.com/NecturaLabs/Jarvis.git ;;
      symbolic-ref) echo dev ;;
      status) ;;
      config) printf '%s\\n' refs/heads/dev ;;
      *) exit 90 ;;
    esac
    ;;
  systemctl:--user) ;;
  uv:sync)
    mkdir -p .venv/bin
    ln -sf "$INSTALL_BIN/jarvisctl" .venv/bin/jarvisctl
    rm -f "$INSTALL_CALLS.pulled"
    ln -sf "$INSTALL_BIN/python" .venv/bin/python
    ;;
  jarvisctl:setup)
    # The command of before a pull has no answer to one of now: 1 for a module that is gone, say.
    [[ ! -f "$INSTALL_CALLS.pulled" ]] || exit 1
    program=host-rs/target/release/jarvis-ctl
    [[ -x $program || -x $XDG_STATE_HOME/jarvis-host/checkout/$program ]] || exit 127
    if [[ ${2:-} == --has-run-config ]]; then
      [[ -f "$INSTALL_CALLS.configured" ]]
    else
      touch "$INSTALL_CALLS.configured"
      mkdir -p "$XDG_CONFIG_HOME/jarvis-host"
      touch "$XDG_CONFIG_HOME/jarvis-host/config.toml"
    fi
    ;;
  uv:run)
    if [[ $* == *chrome_found* ]]; then [[ -f "$INSTALL_CALLS.chrome" ]]; fi
    ;;
  agent-browser:install) ;;
  nice:-n) shift 2 && exec "$@" ;;
  sync:--) ;;
  cargo:build)
    while [[ $1 != --target-dir ]]; do shift; done
    mkdir -p -- "$2"
    cp -r -- "$INSTALL_SITE.built" "$2/release"
    ;;
  jarvisctl:doctor|jarvisctl:update) ;;
  curl:--disable) exit 6 ;; # there is no network, so Cargo builds them
  sudo:*|pacman:*|curl:*) exit 91 ;;
  *) exit 90 ;;
esac
"""

type Install = Callable[..., subprocess.CompletedProcess[str]]


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Install:
    """Test piped bash with no terminal and a PATH that contains only safe tools."""
    folder = tmp_path / "bin"
    folder.mkdir()
    stub = folder / "stub"
    stub.write_text(_STUB, encoding="utf-8")
    stub.chmod(0o755)
    for name in (
        "git",
        "uv",
        "systemctl",
        "jarvisctl",
        "sudo",
        "pacman",
        "curl",
        "agent-browser",
        "cargo",
        "nice",
        "python",
        "sync",
    ):
        (folder / name).symlink_to(stub)
    for name in (
        "python3.14",
        "omarchy-version",
        "voxtype",
        "strata",
        "pw-play",
        "pw-record",
        "pw-dump",
        "wpctl",
        "gh",
    ):
        (folder / name).symlink_to("/usr/bin/true")
    for name in ("touch", *(one for one in USED if one not in {"bash", "nice"})):
        (folder / name).symlink_to(Path("/usr/bin") / name)
    site = tmp_path / "site"
    listed = {
        "programs": ["jarvis-ctl"],
        "sources": ["host-rs", "contracts"],
        "left_out": ["target"],
    }
    (site / "contracts").mkdir(parents=True)
    (site / "host-rs").mkdir()
    (site / "host-rs/Cargo.toml").touch()
    (site / "contracts/programs.json").write_text(json.dumps(listed), encoding="utf-8")
    shutil.copy(_INSTALL, site)
    shutil.copy(_INSTALL.with_name("contracts") / "updates.json", site / "contracts")
    program_site.write_programs(
        tmp_path / "site.built", hostprogram.digest(site), tuple(listed["programs"])
    )
    monkeypatch.setenv("INSTALL_SITE", str(site))
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setenv("INSTALL_BIN", str(folder))
    monkeypatch.setenv("INSTALL_CALLS", str(tmp_path / "calls"))
    monkeypatch.delenv("STRATA_DATA_DIR", raising=False)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        assert _BASH is not None
        return subprocess.run(
            [_BASH, "-s", "--", *args],
            input=_INSTALL.read_text(encoding="utf-8"),
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
            start_new_session=True,
            timeout=10,
        )

    return run


def _strata_config() -> Path:
    folder = Path(os.environ["XDG_DATA_HOME"]) / "strata" / "install"
    folder.mkdir(parents=True)
    run = folder / "strata-example.json"
    run.write_text("{}", encoding="utf-8")
    return run


def test_fresh_and_repeat_install_use_one_checkout(tmp_path: Path, install: Install) -> None:
    run = _strata_config()
    for _ in range(2):
        done = install("--non-interactive")
        assert done.returncode == 0, done.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert calls.count("git clone ") == 1
    assert calls.count("uv run --no-sync tools/get_models.py") == 2
    assert calls.count("jarvisctl doctor --no-service") == 2
    assert calls.count(f"--run-config {run}") == 1
    assert "jarvisctl update --apply" in calls
    assert "--enable" not in calls


def test_enable_is_explicit_and_download_precedes_it(tmp_path: Path, install: Install) -> None:
    run = _strata_config()
    done = install("--enable", "--non-interactive", "--run-config", str(run))
    assert done.returncode == 0, done.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert calls.index("uv run --no-sync tools/get_models.py") < calls.index(
        "jarvisctl setup --enable"
    )
    assert calls.rstrip().endswith("jarvisctl doctor --wait --essential")


def test_missing_prerequisite_prints_command_and_never_runs_sudo(
    tmp_path: Path, install: Install
) -> None:
    (tmp_path / "bin" / "pw-play").unlink()
    done = install("--non-interactive")
    assert done.returncode != 0
    assert "pw-play" in done.stderr
    assert "sudo pacman -S pipewire" in done.stderr
    assert not (tmp_path / "calls").exists()


def test_without_gh_the_programs_need_cargo(tmp_path: Path, install: Install) -> None:
    (tmp_path / "bin" / "gh").unlink()
    cargo = (tmp_path / "bin" / "cargo").rename(tmp_path / "bin" / "no-cargo")
    run = _strata_config()
    done = install("--run-config", str(run))
    assert done.returncode == 1
    assert "Missing gh. Run: sudo pacman -S github-cli" in done.stderr

    cargo.rename(tmp_path / "bin" / "cargo")
    done = install("--run-config", str(run))
    assert done.returncode == 0, done.stderr


def _checkout() -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / "jarvis-host" / "checkout"


def test_the_programs_come_before_anything_is_asked_of_them(
    tmp_path: Path, install: Install
) -> None:
    done = install("--run-config", str(_strata_config()))

    assert done.returncode == 0, done.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert calls.index("cargo build") < calls.index("jarvisctl setup --update-branch")
    assert "The Rust programs are ready." in done.stdout
    assert "repaired" not in done.stdout
    target = _checkout() / "host-rs" / "target"
    assert not program_site.outdated(_checkout())
    assert {one.name for one in target.iterdir()} == {"programs", "release"}  # nothing is left
    assert not target.stat().st_mode & 0o022


def test_without_the_programs_nothing_is_set_up(tmp_path: Path, install: Install) -> None:
    shutil.rmtree(tmp_path / "site.built")  # so Cargo fails

    done = install("--run-config", str(_strata_config()))

    assert done.returncode == 1
    assert "the Rust programs were not repaired: cargo build failed" in done.stderr
    assert "jarvisctl" not in (tmp_path / "calls").read_text(encoding="utf-8")


def test_an_install_whose_programs_are_gone_gets_them_and_keeps_its_config(
    tmp_path: Path, install: Install
) -> None:
    assert install("--run-config", str(_strata_config())).returncode == 0
    shutil.rmtree(_checkout() / "host-rs" / "target")
    (tmp_path / "calls").unlink()

    done = install("--non-interactive")

    assert done.returncode == 0, done.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert calls.index("cargo build") < calls.index("jarvisctl update --apply")
    assert "--run-config" not in calls.replace("--has-run-config", "")


def test_after_a_pull_by_hand_the_environment_and_the_programs_come_first(
    tmp_path: Path, install: Install
) -> None:
    """Neither the command nor the program of before may know what the new code asks them."""
    assert install("--run-config", str(_strata_config())).returncode == 0
    (tmp_path / "calls.pulled").touch()
    program = _checkout() / "host-rs/target/release/jarvis-ctl"
    program.unlink()
    (tmp_path / "calls").unlink()

    done = install("--non-interactive")

    assert done.returncode == 0, done.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    steps = ("uv sync --locked", "jarvisctl setup --has-run-config", "jarvisctl update --apply")
    assert [calls.index(step) for step in steps] == sorted(calls.index(step) for step in steps)
    sources = hostprogram.digest(_checkout())
    for name in hostprogram.programs(_checkout()).names:
        built = program.with_name(name)
        assert hostprogram.is_whole(built)
        said = subprocess.run([built, "--version"], capture_output=True, text=True, check=True)
        assert said.stdout.split()[-1] == sources
    assert "--run-config" not in calls.replace("--has-run-config", "")


@pytest.mark.parametrize("code", [2, 127])
def test_a_command_that_never_answers_ends_the_install_with_why(
    tmp_path: Path, install: Install, code: int
) -> None:
    assert install("--run-config", str(_strata_config())).returncode == 0
    refuses = tmp_path / "bin" / "jarvisctl"
    refuses.unlink()
    refuses.write_text(f"#!/bin/bash\necho why not >&2\nexit {code}\n", encoding="utf-8")
    refuses.chmod(0o755)

    done = install("--non-interactive")

    assert done.returncode == 1
    assert done.stderr == ("why not\njarvis install: could not read the existing Jarvis config.\n")


def test_a_missing_browser_stops_the_install_with_how_to_get_it(
    tmp_path: Path, install: Install
) -> None:
    (tmp_path / "bin" / "agent-browser").unlink()
    done = install("--non-interactive")
    assert done.returncode != 0
    assert "agent-browser" in done.stderr
    assert not (tmp_path / "calls").exists()


def test_the_browser_gets_its_chrome_when_it_has_none(tmp_path: Path, install: Install) -> None:
    run = _strata_config()
    done = install("--non-interactive", "--run-config", str(run))
    assert done.returncode == 0, done.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert calls.index("agent-browser install") < calls.index("jarvisctl doctor")
    assert "--with-deps" not in calls  # that one runs sudo


def test_a_browser_with_its_chrome_is_left_as_it_is(tmp_path: Path, install: Install) -> None:
    run = _strata_config()
    (tmp_path / "calls.chrome").touch()
    done = install("--non-interactive", "--run-config", str(run))
    assert done.returncode == 0, done.stderr
    assert "agent-browser install" not in (tmp_path / "calls").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("where", "found"),
    [("", 1), ("bin/chromium", 0), (".agent-browser/browsers/chrome-150.0/chrome", 0)],
    ids=["none", "on-path", "its-own"],
)
def test_the_installer_asks_this_python_for_the_chrome(
    tmp_path: Path, where: str, found: int
) -> None:
    """The other tests answer for Python, and would not see that its part is gone."""
    lines = _INSTALL.read_text(encoding="utf-8").splitlines()
    (line,) = (line for line in lines if line.startswith("  local chrome_found="))
    if where:
        (tmp_path / where).parent.mkdir(parents=True)
        (tmp_path / where).touch(0o755)
    home = {"HOME": str(tmp_path), "PATH": str(tmp_path / "bin")}

    done = subprocess.run(
        [sys.executable, "-c", line.split("'")[1]],
        env=home,
        capture_output=True,
        text=True,
        check=False,
    )

    assert (done.returncode, done.stderr) == (found, "")


def test_pipe_without_tty_explains_missing_answer(tmp_path: Path, install: Install) -> None:
    done = install()
    assert done.returncode != 0
    assert "--run-config" in done.stderr
    assert "git clone " not in (tmp_path / "calls").read_text(encoding="utf-8")
    assert not (Path(os.environ["XDG_STATE_HOME"]) / "jarvis-host").exists()


def test_dry_run_leaves_home_and_tools_untouched(tmp_path: Path, install: Install) -> None:
    _strata_config()
    done = install("--dry-run", "--enable", "--non-interactive")
    assert done.returncode == 0, done.stderr
    assert all(
        command in done.stdout
        for command in (
            "git clone",
            "uv sync",
            "uv run --no-sync tools/get_models.py",
            "jarvisctl setup --enable",
            "jarvisctl doctor",
        )
    )
    assert not (tmp_path / "calls").exists()
    assert not (Path(os.environ["XDG_STATE_HOME"]) / "jarvis-host").exists()


@pytest.mark.usefixtures("install")
def test_truncated_script_executes_nothing(tmp_path: Path) -> None:
    assert _BASH is not None
    script = _INSTALL.read_text(encoding="utf-8").rstrip().removesuffix(")")
    done = subprocess.run(
        [_BASH],
        input=script,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert done.returncode != 0
    assert not (tmp_path / "calls").exists()


def test_setup_records_what_the_installer_made_and_the_end_names_the_command(
    tmp_path: Path, install: Install
) -> None:
    run = _strata_config()
    checkout = Path(os.environ["XDG_STATE_HOME"]) / "jarvis-host" / "checkout"
    done = install("--non-interactive", "--run-config", str(run))
    assert done.returncode == 0, done.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert f"jarvisctl setup --update-branch dev --from-installer --run-config {run}" in calls
    assert f"run {checkout}/.venv/bin/jarvisctl setup --enable" in done.stdout  # no link made
    assert "uninstall (your config, data and models stay)" in done.stdout

    link = Path.home() / ".local" / "bin" / "jarvisctl"
    link.parent.mkdir(parents=True)
    link.symlink_to(
        checkout / ".venv" / "bin" / "jarvisctl"
    )  # as `setup --from-installer` makes it
    done = install("--non-interactive")
    assert done.returncode == 0, done.stderr
    assert "When ready, run jarvisctl setup --enable, then jarvisctl doctor." in done.stdout
