"""`jarvis-ctl finish`: what a new version does itself of an update, asked by the one before.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`. Which files
are written for what runs here, and how the Rust programs are had, are the library's tests
(`host-rs/services/tests/renew.rs` and `update_programs.rs`).
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from ctl_cases import NAMED, STATUS, environment, keep_file, pytestmark, state, voice_service
from strata_fixture import engine_run_config, install_engine
from test_ctl_doctor import model_server

from jarvis import config_migrate, paths
from jarvis_host import enginelink, services, toolprogram

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

__all__ = ["environment", "pytestmark", "state"]

HERE = Path(sys.prefix).resolve()
OLD = '# mine\nschema_version = 1\n[audio]\nspeech_speed = 1.1\n[strata]\nmode = "{mode}"\n'
REMOTE = '[strata]\nmode = "remote"\nurl = "http://127.0.0.1:9000"\n'


def finish(environment: Path, *words: str) -> subprocess.CompletedProcess[str]:
    """Ask for one phase as the version before does: in the checkout, outside `jarvisctl`."""
    done = subprocess.run(
        [NAMED, "finish", environment, *words],
        cwd=environment.parent,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert "panicked" not in done.stderr
    return done


@pytest.fixture
def called(state: Path, stub_program: Callable[..., Path]) -> Path:
    """The file with what systemd is told. It does all of it."""
    calls = state / "calls"
    stub_program("systemctl", script=f'echo "$*" >>"{calls}"')
    return calls


@pytest.fixture
def loads(environment: Path) -> Path:
    """The environment of a checkout whose Python loads everything, and says nothing."""
    (environment / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    return environment


def test_a_version_that_runs_writes_its_files_and_says_nothing(called: Path) -> None:
    """The Python here loads the code of the services for real."""
    install_engine(Path.home() / "data")
    run = engine_run_config(Path.home())
    of_strata = f'run_config = "{run}"\ncomponents_parent = "{Path.home()}/data"\n'
    settings = OLD.format(mode="backend") + of_strata
    file = keep_file(paths.config_file(), settings)
    keep_file(paths.state_dir() / "strata-backend.env", "STRATA_API_KEY=a-key\n")

    done = finish(HERE, "health")

    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    unit = (services.unit_dir() / services.STRATA_UNIT).read_text(encoding="utf-8")
    assert str(HERE / "bin/python") in unit
    assert services.strata_profile_file().is_file()
    assert not (services.unit_dir() / services.JARVIS_UNIT).exists()
    assert not called.exists()  # nothing speaks here
    # The version before cannot read a newer file, and may have to come back.
    assert file.read_text(encoding="utf-8") == settings


def test_code_that_does_not_load_ends_the_update(called: Path, environment: Path) -> None:
    """A service that is stopped would load it only at its next start."""
    keep_file(paths.config_file(), REMOTE)
    python = environment / "bin" / "python"
    python.write_text("#!/bin/sh\necho ImportError: no such name >&2\nexit 1\n", encoding="utf-8")

    done = finish(environment, "health")

    assert done.returncode == 1
    said = "the code of the services does not load: ImportError: no such name"
    assert said in done.stdout.splitlines()
    assert not called.exists()  # nothing is asked of systemd for a version that does not run


def test_what_the_services_lack_ends_the_update_and_is_named(called: Path, loads: Path) -> None:
    keep_file(paths.config_file(), REMOTE)

    done = finish(loads, "health")

    assert done.returncode == 1
    lines = done.stdout.splitlines()
    assert [line for line in lines if "hey_jarvis" in line or "wake word" in line]
    assert all(line.startswith("FAIL ") for line in lines)
    assert not called.exists()
    # Nothing that runs, or is elsewhere, is asked of a version that has not started yet.
    assert not [line for line in lines if "9000" in line or "active" in line]


def test_an_update_goes_back_when_the_script_would_not_start_the_program(
    called: Path, loads: Path
) -> None:
    """As a build under `umask 002` leaves it: `jarvisctl` and every service would end with 127."""
    checkout = loads.parent
    for name in ("host-rs", "cli-rs"):
        (checkout / name).unlink()
    program = keep_file(checkout / "host-rs/target/release/jarvis-ctl", b"")
    program.parent.chmod(0o775)
    keep_file(paths.config_file(), REMOTE)

    done = finish(loads, "health")

    assert done.returncode == 1
    first = done.stdout.splitlines()[0]
    assert first.startswith("FAIL the Rust program for jarvisctl: other users may write to ")
    assert f"  -> chmod go-w {shlex.quote(str(program.parent))}. " in first
    assert not called.exists()


@pytest.mark.parametrize(
    ("setting", "program"),
    [("[webchat]\nengine_program", enginelink), ("[tools]\nprogram", toolprogram)],
    ids=["web", "voice"],
)
@pytest.mark.parametrize(
    ("said", "is_well"),
    [("protocol {}", True), ("protocol 0", False), ("", False), (None, False)],
    ids=["this", "old", "mute", "missing"],
)
@pytest.mark.usefixtures("called")
def test_a_program_that_the_settings_name_is_of_this_version(
    loads: Path,
    tmp_path: Path,
    setting: str,
    program: ModuleType,
    said: str | None,
    *,
    is_well: bool,
) -> None:
    """An update brings none for a path of the user's own, and nothing answers without."""
    named = tmp_path / program.NAME
    if said is not None:
        said = said.format(program.PROTOCOL)
        keep_file(named, f"#!/bin/sh\necho '{program.NAME} 0.1.0 {said}'\n").chmod(0o755)
    keep_file(paths.config_file(), f'{REMOTE}{setting} = "{named}"\n')

    done = finish(loads, "health")

    lines = [line for line in done.stdout.splitlines() if f"{named}" in line]
    assert bool(lines) is not is_well
    assert all("so Jarvis answers none of them" in line for line in lines)


@pytest.mark.parametrize("ok", [True, False])
def test_the_voice_service_answers_before_the_update_is_ready(
    state: Path, environment: Path, *, ok: bool
) -> None:
    """The host's own socket and settings are asked, and an old file is written anew only then."""
    del state
    client = keep_file(Path.home() / ".config/jarvis/config.toml", "[broken\n")
    file = keep_file(paths.config_file(), OLD.format(mode="local"))
    with voice_service(json.dumps(STATUS | {"ok": ok}).encode()):
        done = finish(environment, "ready", "voice")

    said = "" if ok else "jarvis: voice service did not open its control socket\n"
    assert (done.returncode, done.stdout, done.stderr) == (int(not ok), "", said)
    text = file.read_text(encoding="utf-8")
    version = config_migrate.file_version(tomllib.loads(text))
    assert version == (config_migrate.SCHEMA_VERSION if ok else 1)
    assert text.startswith("# mine\n")
    assert (text != OLD.format(mode="local")) is ok
    assert client.read_text(encoding="utf-8") == "[broken\n"


@pytest.mark.parametrize("model", ["loading", "failed"])
def test_the_model_server_answers_before_the_update_is_ready(
    state: Path, environment: Path, model: str
) -> None:
    """It loads its model for minutes, which nobody waits for."""
    del state
    keep_file(paths.strata_key_file(), "STRATA_API_KEY=a-key\n")
    with model_server(model) as (port, _):
        keep_file(paths.config_file(), f"[strata]\nport = {port}\n")
        done = finish(environment, "ready", "strata")

    failed = model == "failed"
    said = "jarvis: model server is failed\n" if failed else ""
    assert (done.returncode, done.stdout, done.stderr) == (int(failed), "", said)


@pytest.mark.usefixtures("git")
@pytest.mark.parametrize("quiet", [True, False])
def test_the_programs_are_looked_at_and_their_lack_is_noted(
    state: Path, environment: Path, *, quiet: bool
) -> None:
    """Nothing here can get them."""
    checkout = environment.parent
    for name in ("contracts", "host-rs", "cli-rs"):
        (checkout / name).unlink()
    words = ("programs", *(["--quiet"] if quiet else []))
    done = finish(environment, *words)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")  # it has no list of them

    listed = {"programs": ["jarvis-web"], "sources": ["host-rs/main.rs"], "left_out": []}
    keep_file(checkout / "contracts" / "programs.json", json.dumps(listed))
    keep_file(checkout / "host-rs" / "main.rs", "")
    for args in (["init", "--quiet"], ["add", "contracts", "host-rs"]):
        subprocess.run(["git", *args], cwd=checkout, check=True)
    who = ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.com"]
    commit = ["git", *who, "-c", "commit.gpgsign=false", "commit", "--quiet", "--message", "one"]
    subprocess.run(commit, cwd=checkout, check=True)

    done = finish(environment, *words)

    assert done.returncode == 1
    assert "jarvisctl update --apply tries again" in done.stderr
    assert not (quiet and done.stdout)
    audit = (state / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    noted = [json.loads(line) for line in audit]
    assert [(one["event"], one["result"]) for one in noted] == [("host-programs", "missing")]


def test_a_phase_that_this_version_does_not_know_is_refused(state: Path, environment: Path) -> None:
    del state
    assert finish(environment, "later").returncode == 2
    keep_file(paths.config_file(), "[broken\n")
    done = finish(environment, "ready")
    assert done.returncode == 1
    assert str(paths.config_file()) in done.stderr
