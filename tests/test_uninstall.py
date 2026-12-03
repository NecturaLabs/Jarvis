"""`jarvis uninstall` and the install record, in a throw-away home with a fake `systemctl`."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from strata_fixture import engine_run_config, install_engine

from jarvis import config, installed, paths, services, update
from jarvis.cli import main
from jarvis.cli import setup as cli_setup
from jarvis.cli import uninstall as cli_uninstall
from jarvis.cli import units as cli_units

STRATA = services.STRATA_UNIT
VOICE = services.JARVIS_UNIT


class FakeSystemd:
    """A stand-in for `systemctl --user`: its calls, unit states, and a unit that will not stop."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.states: dict[str, str] = {}
        self.fails = ""

    def run(self, unit: str) -> None:
        self.states[unit] = "active"

    def state(self, unit: str) -> str:
        return self.states.get(unit, "inactive")

    def systemctl(self, *args: str) -> int:
        self.calls.append(" ".join(args))
        if args[0] in {"disable", "stop"}:
            if args[-1] == self.fails:
                return 1
            self.states[args[-1]] = "inactive"
        return 0

    def run_command(self, command: list[str], **_kwargs: object) -> SimpleNamespace:
        """`subprocess.run` as `jarvis setup` calls it for its daemon-reload."""
        assert command[:2] == ["systemctl", "--user"]
        return SimpleNamespace(returncode=self.systemctl(*command[2:]), stdout="")

    def changes(self) -> list[str]:
        """Every call but the `is-active` questions."""
        return self.calls


@pytest.fixture
def systemd(monkeypatch: pytest.MonkeyPatch) -> FakeSystemd:
    fake = FakeSystemd()
    for module in (cli_units, cli_uninstall):
        monkeypatch.setattr(module, "systemctl", fake.systemctl)
        monkeypatch.setattr(module, "unit_state", fake.state)
    monkeypatch.setattr(cli_setup.subprocess, "run", fake.run_command)
    return fake


def _touch(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class Install:
    """A home as install.sh and `jarvis setup` leave it, with things Jarvis did not make beside."""

    def __init__(self, *, record: bool = True) -> None:
        super().__init__()
        self.home = Path.home()
        self.units = services.unit_dir()
        self.checkout = paths.state_dir() / "checkout"
        _touch(self.checkout / ".git" / "HEAD", "ref: refs/heads/main\n")
        _touch(self.checkout / "README.md")
        self.venv = self.checkout / ".venv"
        _touch(self.venv / "pyvenv.cfg", "home = /usr/bin\n")
        _touch(self.venv / "bin" / "jarvis", "#!/bin/sh\n")
        self.link = installed.link_file()
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.venv / "bin" / "jarvis")
        for unit in (STRATA, VOICE):
            _touch(self.units / unit, "[Service]\n")
        self.models = paths.state_dir() / "models"
        config.save(config.Config(data_dir=self.models))
        _touch(self.models / "wake" / "hey_jarvis.onnx")
        _touch(self.models / "voices" / "kokoro" / "voices-v1.0.bin")
        _touch(paths.state_dir() / "memory.sqlite")
        _touch(paths.state_dir() / "transcripts" / "2026-12-03.jsonl")
        _touch(paths.config_dir() / "skills" / "mine" / "SKILL.md")
        # Not Jarvis's: none of these may change.
        self.foreign = [
            _touch(self.units / "other.service", "[Service]\n"),
            _touch(self.home / ".local" / "bin" / "other-tool"),
            _touch(paths.xdg_config_home() / "voxtype" / "config.toml"),
            _touch(paths.xdg_data_home() / "strata" / "models" / "big.gguf"),
            _touch(self.home / "Documents" / "notes.txt"),
        ]
        if record:
            installed.record(units=(STRATA, VOICE), venv=self.venv, link=self.link)

    def files(self) -> set[Path]:
        """Every file, folder and link under the test's folders."""
        root = self.home.parent
        return {p for p in root.rglob("*") if "systemd-fake" not in p.parts}


def _uninstall(*flags: str) -> int:
    return main(["uninstall", *flags])


def test_uninstall_removes_exactly_what_was_recorded_and_keeps_the_data(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    home = Install()
    systemd.run(VOICE)
    systemd.run(STRATA)
    before = home.files()

    assert _uninstall("--yes") == 0

    gone = before - home.files()
    venv_files = {p for p in before if p == home.venv or home.venv in p.parents}
    assert gone == {
        home.units / STRATA,
        home.units / VOICE,
        home.link,
        installed.record_file(),
        *venv_files,
    }
    assert systemd.changes() == [
        f"disable --now {VOICE}",
        f"disable --now {STRATA}",
        "daemon-reload",
    ]
    assert systemd.state(VOICE) == systemd.state(STRATA) == "inactive"
    out = capsys.readouterr().out
    for kept in (paths.config_dir(), paths.state_dir(), home.models, home.checkout):
        assert kept.is_dir()
        assert str(kept) in out  # said, before it went on
    assert all(path.exists() for path in home.foreign)
    assert "Jarvis is uninstalled." in out


@pytest.mark.parametrize(
    ("flag", "folder"),
    [
        ("--remove-config", "config"),
        ("--remove-data", "state"),
        ("--remove-models", "models"),
    ],
)
def test_each_flag_removes_its_own_folder_and_only_that(
    systemd: FakeSystemd, flag: str, folder: str, capsys: pytest.CaptureFixture[str]
) -> None:
    del systemd
    home = Install()
    folders = {"config": paths.config_dir(), "state": paths.state_dir(), "models": home.models}
    before = home.files()

    assert _uninstall("--yes", flag) == 0

    out = capsys.readouterr().out
    gone = before - home.files()
    if folder == "state":
        # The checkout and the model folder live in the state folder; neither goes with it.
        assert (paths.state_dir() / "memory.sqlite") in gone
        assert (paths.state_dir() / "transcripts") in gone
        assert home.checkout / "README.md" not in gone
        assert home.models / "wake" / "hey_jarvis.onnx" not in gone
        assert f"{paths.state_dir() / 'memory.sqlite'}  (state)" in out
    else:
        assert not folders[folder].exists()
        assert f"{folders[folder]}  ({folder})" in out
    for name, path in folders.items():
        if name != folder:
            assert path.is_dir(), name
    assert all(path.exists() for path in home.foreign)
    assert (home.checkout / ".git" / "HEAD").exists()


def test_every_flag_together_leaves_only_the_checkout_and_others_files(
    systemd: FakeSystemd,
) -> None:
    del systemd
    home = Install()

    assert _uninstall("--yes", "--remove-config", "--remove-data", "--remove-models") == 0

    assert not paths.config_dir().exists()
    assert sorted(p.name for p in paths.state_dir().iterdir()) == ["checkout"]
    assert sorted(p.name for p in home.checkout.iterdir()) == [".git", "README.md"]
    assert all(path.exists() for path in home.foreign)


def test_without_a_yes_it_refuses_and_changes_nothing(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    home = Install()
    before = home.files()

    assert _uninstall() == 2  # no terminal to type at, and no --yes

    assert home.files() == before
    assert systemd.changes() == []
    captured = capsys.readouterr()
    assert "--yes" in captured.err
    assert str(home.venv) in captured.out  # what would go is still shown


def test_at_a_terminal_only_a_typed_yes_goes_on(
    systemd: FakeSystemd, monkeypatch: pytest.MonkeyPatch
) -> None:
    del systemd
    home = Install()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    answers = iter(["y", "yes"])

    def typed(_prompt: str) -> str:
        return next(answers)

    monkeypatch.setattr("builtins.input", typed)
    before = home.files()

    assert _uninstall() == 1  # "y" is not a typed yes
    assert home.files() == before
    assert _uninstall() == 0
    assert not home.venv.exists()


def test_a_second_uninstall_finds_nothing_and_changes_nothing(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    home = Install()
    assert _uninstall("--yes") == 0
    after = home.files()
    calls = len(systemd.changes())
    capsys.readouterr()

    assert _uninstall("--yes") == 0

    assert home.files() == after
    assert len(systemd.changes()) == calls
    assert "nothing was removed" in capsys.readouterr().out


def test_it_never_touches_what_the_record_names_but_jarvis_did_not_make(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    del systemd
    home = Install(record=False)
    home.link.unlink()
    _touch(home.link, "#!/bin/sh\n# the owner's own script now\n")
    other_venv = home.home / "elsewhere" / "env"
    _touch(other_venv / "pyvenv.cfg")
    installed.record(units=(VOICE, "other.service"), venv=other_venv, link=home.link)
    before = home.files()

    assert _uninstall("--yes") == 0

    gone = before - home.files()
    assert gone == {home.units / VOICE, installed.record_file()}
    out = capsys.readouterr().out
    assert "'other.service', not a unit Jarvis writes" in out
    assert "not a Python environment the installer made" in out
    assert "no longer links to Jarvis's environment" in out


def test_model_files_the_owner_put_in_the_model_folder_stay(systemd: FakeSystemd) -> None:
    del systemd
    home = Install()
    speech = _touch(home.models / "stt" / "own-speech-model.gguf")
    config.save(
        config.load().model_copy(
            update={
                "audio": config.AudioConfig(transcribe_engine="gguf", transcribe_model=str(speech))
            }
        )
    )

    assert _uninstall("--yes", "--remove-models") == 0

    assert speech.exists()
    assert not (home.models / "wake").exists()
    assert not (home.models / "voices").exists()


def test_a_model_folder_of_the_owners_loses_only_jarvis_own_folders(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    del systemd
    home = Install()
    shared = Path.home() / "shared-models"
    for name in ("wake/hey_jarvis.onnx", "vad/silero_vad.onnx", "plugins/m/x", "photos/a.png"):
        _touch(shared / name)
    config.save(config.load().model_copy(update={"data_dir": shared}))

    assert _uninstall("--yes", "--remove-models") == 0

    assert sorted(p.name for p in shared.iterdir()) == ["photos"]
    assert "is a folder of your own" in capsys.readouterr().out
    assert (home.models / "wake" / "hey_jarvis.onnx").exists()  # no longer the model folder


def test_an_install_without_a_record_goes_by_the_known_names_and_prints_each(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    home = Install(record=False)
    _touch(home.units / update.TIMER, "[Timer]\n")
    _touch(home.units / update.JOB, "[Service]\n")

    assert _uninstall("--yes") == 0

    out = capsys.readouterr().out
    assert "No install record" in out
    for unit in (update.TIMER, update.JOB, VOICE, STRATA):
        assert not (home.units / unit).exists()
        assert f"{home.units / unit}  (unit {unit})" in out
    assert systemd.changes()[:2] == [
        f"disable --now {update.TIMER}",
        f"disable --now {update.JOB}",
    ]
    assert not home.venv.exists()
    assert home.link.is_symlink()  # a link Jarvis did not record making stays, and is said
    assert f"{home.link} links to Jarvis, but the installer did not make it" in out
    assert all(path.exists() for path in home.foreign)


def test_a_unit_that_will_not_stop_leaves_everything_in_place(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    home = Install()
    systemd.run(STRATA)
    systemd.fails = STRATA
    before = home.files()

    assert _uninstall("--yes") == 1

    assert home.files() == before
    assert "could not remove jarvis-strata.service" in capsys.readouterr().out


def test_an_open_chat_window_stops_the_uninstall(systemd: FakeSystemd) -> None:
    del systemd
    home = Install()
    from jarvis.cli.frontends import chat_window_lock  # ruff: ignore[import-outside-top-level] - only this test

    lock = chat_window_lock()
    assert lock is not None
    try:
        before = home.files() - {paths.state_dir() / "chat-window.lock"}
        assert _uninstall("--yes") == 2
        assert home.files() - {paths.state_dir() / "chat-window.lock"} == before
    finally:
        os.close(lock)


def test_an_agent_sees_what_would_go_and_must_give_yes(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    del systemd
    home = Install()

    assert _uninstall("--agent") == 2
    asked = json.loads(capsys.readouterr().out)
    assert _uninstall("--agent", "--yes") == 0
    done = json.loads(capsys.readouterr().out)

    assert (asked["command"], asked["exit"], asked["done"]) == ("uninstall", 2, False)
    assert {item["path"] for item in asked["remove"]} >= {str(home.venv), str(home.link)}
    assert {item["path"] for item in asked["keep"]} >= {str(paths.config_dir()), str(home.checkout)}
    assert asked["units"] == [VOICE, STRATA]
    assert (done["ok"], done["done"], done["failed"]) == (True, True, [])
    assert done["stopped"] == [VOICE, STRATA]
    assert str(home.venv) in done["removed"]


def test_setup_records_its_units_the_model_folder_it_made_and_the_installers_files(
    tmp_path: Path, systemd: FakeSystemd
) -> None:
    del systemd
    run = engine_run_config(tmp_path)
    install_engine(paths.xdg_data_home())
    config.save(config.Config(strata=config.StrataConfig(vram_reserve_mib=12000)))
    models = tmp_path / "new-models"

    assert (
        main(["setup", "--run-config", str(run), "--data-dir", str(models), "--from-installer"])
        == 0
    )

    record = installed.read()
    assert record is not None
    assert record.units == (STRATA, VOICE)
    assert record.folders == (models,)
    assert models.is_dir()
    assert record.venv == Path(sys.prefix)
    assert record.link == installed.link_file()
    assert installed.link_file().readlink() == Path(sys.prefix) / "bin" / "jarvis"
    first = installed.record_file().read_text(encoding="utf-8")

    assert main(["setup", "--from-installer"]) == 0  # a second run adds nothing
    assert installed.record_file().read_text(encoding="utf-8") == first


def test_setup_as_the_installer_runs_it_twice_changes_no_config_unit_or_record(
    tmp_path: Path, systemd: FakeSystemd
) -> None:
    del systemd
    run = engine_run_config(tmp_path)
    install_engine(paths.xdg_data_home())
    models = paths.state_dir() / "models"
    command = [
        "setup",
        "--update-branch",
        "main",
        "--from-installer",
        "--run-config",
        str(run),
        "--data-dir",
        str(models),
        "--strata-vram-reserve-mib",
        "12000",
    ]

    def written() -> dict[Path, bytes]:
        folders = (paths.config_dir(), services.unit_dir())
        found = [p for folder in folders for p in folder.rglob("*") if p.is_file()]
        return {p: p.read_bytes() for p in (*found, installed.record_file())}

    assert main(command) == 0
    first = written()
    assert services.unit_dir() / STRATA in first
    assert paths.config_file() in first

    assert main(command) == 0  # install.sh runs it again on every rerun

    assert written() == first


def test_setup_leaves_a_jarvis_command_of_the_owners_alone(systemd: FakeSystemd) -> None:
    del systemd
    own = _touch(installed.link_file(), "#!/bin/sh\n# the owner's\n")

    assert main(["setup", "--from-installer"]) == 0

    assert not own.is_symlink()
    record = installed.read()
    assert record is not None
    assert record.link is None


def test_a_record_that_is_not_the_owners_private_file_is_not_trusted(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    del systemd
    home = Install()
    installed.record_file().chmod(0o644)

    assert _uninstall("--yes") == 0

    out = capsys.readouterr().out
    assert "the known names are used instead" in out
    assert not (home.units / VOICE).exists()
    assert home.link.is_symlink()  # the link is only removed on the record's word
