"""`jarvisctl uninstall` and the install record, in a throw-away home with a fake `systemctl`."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from strata_fixture import engine_run_config, install_engine

from jarvis import config, contract, paths
from jarvis_host import installed, services, update
from jarvis_host.cli import main
from jarvis_host.cli import setup as cli_setup
from jarvis_host.cli import uninstall as cli_uninstall
from jarvis_host.cli import units as cli_units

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
        """`subprocess.run` as `jarvisctl setup` calls it for its daemon-reload."""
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


def _unit_text(unit: str) -> str:
    """Return the part of Jarvis's `unit` that says whose it is."""
    lines: list[str] = contract.SERVICES["units"][unit]
    return "\n".join(lines[:2]) + "\n"


class Install:
    """A home as install.sh and `jarvisctl setup` leave it, with things Jarvis did not make."""

    def __init__(self, *, record: bool = True) -> None:
        super().__init__()
        self.home = Path.home()
        self.units = services.unit_dir()
        self.checkout = paths.state_dir() / "checkout"
        _touch(self.checkout / ".git" / "HEAD", "ref: refs/heads/main\n")
        _touch(self.checkout / "README.md")
        self.venv = self.checkout / ".venv"
        _touch(self.venv / "pyvenv.cfg", "home = /usr/bin\n")
        _touch(self.venv / "bin" / "jarvisctl", "#!/bin/sh\n")
        self.packages = self.venv / "lib" / "python3.14" / "site-packages"
        _touch(self.packages / "jarvis_host" / "__init__.py", "")
        _touch(self.packages / "jarvis_host" / "__pycache__" / "__init__.cpython-314.pyc")
        _touch(self.packages / "jarvis_host" / "a, b.txt")
        _touch(
            self.packages / "jarvis_host-1.dist-info" / "RECORD",
            "../../../bin/jarvisctl,sha256=x,10\njarvis_host/__init__.py,,\n"
            '"jarvis_host/a, b.txt",,\njarvis_host-1.dist-info/RECORD,,\n',
        )
        for name in (".gitignore", ".lock", "CACHEDIR.TAG", "bin/activate", "bin/activate.fish"):
            _touch(self.venv / name)  # as `uv` makes them
        (self.venv / "bin" / "python3.14").symlink_to("/usr/bin/python3.14")
        (self.venv / "bin" / "python").symlink_to("python3.14")
        (self.venv / "lib64").symlink_to("lib")
        self.link = installed.link_file()
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.venv / "bin" / "jarvisctl")
        for unit in (STRATA, VOICE):
            _touch(self.units / unit, _unit_text(unit))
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


def _content(folder: Path) -> dict[Path, bytes | str | None]:
    """Return all that is in `folder`: what a file holds, where a link leads, None for a folder."""
    return {
        path: str(path.readlink())
        if path.is_symlink()
        else None
        if path.is_dir()
        else path.read_bytes()
        for path in folder.rglob("*")
    }


OLD_OPTIONS = ("--remove-config", "--remove-data", "--remove-models")


@pytest.mark.parametrize("more", [(), ("--yes",), ("--agent",), ("--yes", "--agent")])
@pytest.mark.parametrize("old", [*((one,) for one in OLD_OPTIONS), OLD_OPTIONS])
def test_an_option_that_deleted_the_owners_files_stops_the_whole_command(
    systemd: FakeSystemd,
    old: tuple[str, ...],
    more: tuple[str, ...],
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = Install()
    before = _content(home.home.parent)

    assert _uninstall(*more, *old) == 2

    assert _content(home.home.parent) == before
    assert systemd.changes() == []
    said = capsys.readouterr()
    words = " or ".join(old) + " any more: uninstalling never deletes your settings, data or models"
    assert words in (said.out if "--agent" in more else said.err)
    assert "Nothing was removed." in said.out + said.err


@pytest.mark.parametrize("short", ["--remove", "--remove-", "--remove-models=yes", "--remove-all"])
def test_no_other_spelling_of_such_an_option_goes_on(systemd: FakeSystemd, short: str) -> None:
    home = Install()
    before = _content(home.home.parent)

    with pytest.raises(SystemExit) as stopped:
        _uninstall("--yes", short)

    assert stopped.value.code == 2
    assert _content(home.home.parent) == before
    assert systemd.changes() == []


def test_the_help_names_no_option_that_deletes(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        _uninstall("--help")

    assert "--remove" not in capsys.readouterr().out


@pytest.mark.parametrize("flags", [("--yes",), ("--yes", "--agent"), ("--agent",), ()])
@pytest.mark.parametrize("where", ["state", "default", "shared", "link", "config", "broken"])
def test_no_form_of_the_command_touches_models_data_or_settings(
    systemd: FakeSystemd, where: str, flags: tuple[str, ...]
) -> None:
    del systemd
    home = Install()
    models = {
        "default": paths.default_data_dir(),
        "shared": home.home / "shared",
        "link": home.home / "short",
        "config": paths.config_dir() / "models",
    }.get(where, home.models)
    real = home.home / "far" if where == "link" else models
    for name in ("wake/hey_jarvis.onnx", "voices/mine.json", "plugins/m/x", "big-00001-of-2.gguf"):
        _touch(real / name, name)
    if where == "link":
        models.symlink_to(real)
    config.save(config.load().model_copy(update={"data_dir": models}))
    installed.record()
    _touch(paths.state_dir() / "strata.env", "k")
    if where == "broken":
        _touch(paths.config_file(), "[strata\n")
    own = {installed.record_file(), home.venv}
    kept = {
        path: held
        for folder in (paths.config_dir(), paths.state_dir(), real)
        for path, held in _content(folder).items()
        if not own & {path, *path.parents}
    }

    _uninstall(*flags)

    now = {path: held for path in kept if path.parent.exists() for held in [_content_of(path)]}
    assert now == kept
    assert models.is_symlink() == (where == "link")


def _content_of(path: Path) -> bytes | str | None:
    return _content(path.parent).get(path)


def test_the_last_lines_say_where_settings_data_and_models_are(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    del systemd
    home = Install()
    for _ in range(2):  # the second time there is nothing left to uninstall
        assert _uninstall("--yes") == 0
        last = capsys.readouterr().out.partition("Uninstalling never deletes these.")[2]
        for folder in (paths.config_dir(), paths.state_dir(), home.models):
            assert f"  {folder}  (" in last


@pytest.mark.parametrize("named", ["lib/models", "lib/gone/../models"])
def test_an_environment_with_the_models_in_it_stays(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str], named: str
) -> None:
    del systemd
    home = Install()
    model = _touch(home.venv / "lib" / "models" / "wake" / "hey_jarvis.onnx")
    config.save(config.load().model_copy(update={"data_dir": home.venv / named}))

    assert _uninstall("--yes") == 0

    assert model.exists()
    assert f"{home.venv} stays: 'lib/models/" in capsys.readouterr().out
    assert installed.record_file().exists()  # for a second run


@pytest.mark.parametrize(
    "named",
    [
        ["--native", "{model}"],
        ["--mmproj={model}"],
        ["--control-vector-scaled", "/far/a.gguf:1,{model}:0.5"],
        None,  # the run config cannot be read
    ],
)
@pytest.mark.parametrize("key", ["run_config", "coding_run_config"])
def test_an_environment_with_a_file_of_a_run_config_stays(
    systemd: FakeSystemd, tmp_path: Path, named: list[str] | None, key: str
) -> None:
    del systemd
    home = Install()
    model = _touch(home.venv / "lib" / "llm" / "m.gguf")
    run = tmp_path / "run.json"
    args = [arg.format(model=model) for arg in named or []]
    run.write_text("{" if named is None else json.dumps({"args": args}), encoding="utf-8")
    old = config.load()
    strata = old.strata.model_copy(update={key: run})
    config.save(old.model_copy(update={"strata": strata}))

    assert _uninstall("--yes") == 0

    assert model.exists()


def test_an_environment_with_a_file_of_the_user_stays(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    del systemd
    home = Install()
    model = _touch(home.venv / "model.gguf")

    assert _uninstall("--yes") == 0

    assert model.exists()
    assert "'model.gguf' in it did not come with Jarvis" in capsys.readouterr().out


def test_an_environment_as_uv_makes_it_goes(systemd: FakeSystemd) -> None:
    del systemd
    home = Install()
    for name in ("activate.nu", "activate.ps1", "activate_this.py", "deactivate.bat", "pydoc.bat"):
        _touch(home.venv / "bin" / name)
    _touch(home.packages / "_virtualenv.py")
    _touch(home.packages / "other-2.dist-info" / "RECORD", "../../../COPYING,,\n__x.so,,\n")
    _touch(home.packages / "other-2.dist-info" / "INSTALLER")
    _touch(home.venv / "COPYING")  # some packages put a file there
    with (home.packages / "other-2.dist-info" / "RECORD").open("a", encoding="utf-8") as listed:
        listed.write("other-2.dist-info/RECORD,,\nother-2.dist-info/INSTALLER,,\n")

    assert _uninstall("--yes") == 0

    assert not home.venv.exists()


def test_an_environment_with_a_file_that_the_settings_name_stays(systemd: FakeSystemd) -> None:
    del systemd
    home = Install()
    model = _touch(home.venv / "lib" / "whisper" / "mine.bin")
    old = config.load()
    audio = old.audio.model_copy(update={"transcribe_model": str(model)})
    config.save(old.model_copy(update={"audio": audio}))

    assert _uninstall("--yes") == 0

    assert model.exists()


@pytest.mark.parametrize("broken", [False, True])
def test_a_model_in_the_environment_that_the_settings_do_not_tell_of_stays(
    systemd: FakeSystemd, *, broken: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    del systemd
    home = Install()
    folder = home.venv / ("lib" if broken else "llm")
    model = _touch(folder / "m.gguf")
    if broken:
        _touch(paths.config_file(), "[strata\n")

    assert _uninstall("--yes") == 0

    assert model.exists()
    assert not home.link.is_symlink()
    assert f"{home.venv} stays: " in capsys.readouterr().out


def test_without_systemd_it_says_so_and_removes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = Install()
    before = _content(home.home.parent)

    def missing(command: list[str], **_kwargs: object) -> object:
        raise FileNotFoundError(2, "No such file or directory", command[0])

    monkeypatch.setattr(cli_units.subprocess, "run", missing)

    assert _uninstall("--yes") == 1

    assert _content(home.home.parent) == before
    assert "could not reach the systemd user manager" in capsys.readouterr().err


OWN_FILES = (
    "share/voices/me.npz",
    "share/m.gguf",
    "bin/my-script",
    "etc/recordings/a.wav",
    "lib/python3.14/site-packages/notes/diary.md",
    "lib/python3.14/site-packages/jarvis_host/mine.py",
    "lib/m.gguf",
    "share/checkout/.git/HEAD",
    "bin/python3.14.bak",
    "bin/activate.txt",
    ".lock2",
    "share/two\nlines",
)


@pytest.mark.parametrize("name", OWN_FILES)
def test_an_environment_with_a_file_of_the_users_stays_as_it_is(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    del systemd
    home = Install()
    _touch(home.venv / name, "mine")
    before = _content(home.venv)

    assert _uninstall("--yes") == 0

    assert _content(home.venv) == before
    out = capsys.readouterr().out
    assert f"{home.venv} stays: {name!r} in it did not come with Jarvis" in out
    assert not (home.units / VOICE).exists()
    (home.venv / name).unlink()
    assert _uninstall("--yes") == 0  # the record is still there for this
    assert not home.venv.exists()
    assert not installed.record_file().exists()


@pytest.mark.parametrize("to", ["model.gguf", "models"])
def test_a_link_of_the_users_in_the_environment_keeps_it(systemd: FakeSystemd, to: str) -> None:
    del systemd
    home = Install()
    _touch(home.home / "models" / "a.gguf")
    _touch(home.home / "model.gguf")
    link = home.venv / "lib" / "mine"
    link.symlink_to(home.home / to)
    before = _content(home.venv)

    assert _uninstall("--yes") == 0

    assert _content(home.venv) == before


@pytest.mark.parametrize("shut", ["lib/shut", "lib/python3.14/site-packages"])
def test_an_environment_that_cannot_be_looked_through_stays(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str], shut: str
) -> None:
    del systemd
    home = Install()
    folder = home.venv / shut
    folder.mkdir(exist_ok=True)
    # A package's file that is seen before any folder is: it is not taken for somebody else's.
    _touch(home.venv / "tool")
    with (home.packages / "jarvis_host-1.dist-info" / "RECORD").open("a") as listed:
        listed.write("../../../tool,,\n")
    before = _content(home.venv)
    folder.chmod(0)
    try:
        assert _uninstall("--yes") == 0
    finally:
        folder.chmod(0o755)

    assert _content(home.venv) == before
    assert "it cannot be looked through" in capsys.readouterr().out


@pytest.mark.parametrize("record", [b"a\xff,,\n", None])
def test_an_environment_whose_packages_are_not_listed_stays(
    systemd: FakeSystemd, record: bytes | None
) -> None:
    del systemd
    home = Install()
    listed = home.packages / "jarvis_host-1.dist-info" / "RECORD"
    if record is None:
        listed.unlink()
    else:
        listed.write_bytes(record)
    before = _content(home.venv)

    assert _uninstall("--yes") == 0

    assert _content(home.venv) == before


@pytest.mark.parametrize("variable", ["XDG_STATE_HOME", "XDG_CONFIG_HOME"])
def test_an_environment_with_the_state_or_settings_in_it_stays(
    systemd: FakeSystemd, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    del systemd
    venv = Path.home() / "jarvis" / ".venv"
    monkeypatch.setenv(variable, str(venv / "lib" / "mine"))
    home = Install(record=False)
    _touch(venv / "pyvenv.cfg")
    installed.record(units=(VOICE,), venv=venv)
    before = _content(venv)

    assert _uninstall("--yes") == 0

    before.pop(home.units / VOICE, None)  # a unit goes wherever it is
    assert _content(venv) == before
    assert installed.record_file().exists()
    assert (paths.state_dir() / "memory.sqlite").exists()
    assert (paths.config_dir() / "skills" / "mine" / "SKILL.md").exists()


@pytest.mark.parametrize("when", ["question", "stop"])
def test_what_is_put_there_after_the_question_stays(
    systemd: FakeSystemd,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    when: str,
) -> None:
    home = Install()
    model = home.venv / "share" / "model.gguf"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def meanwhile() -> None:
        _touch(model, "mine")
        home.link.unlink()
        _touch(home.link, "#!/bin/sh\n# mine\n")

    def typed(_prompt: str) -> str:
        if when == "question":
            meanwhile()
        return "yes"

    def systemctl(*args: str) -> int:
        if when == "stop" and args[0] == "disable" and not model.exists():
            meanwhile()
        return systemd.systemctl(*args)

    monkeypatch.setattr("builtins.input", typed)
    monkeypatch.setattr(cli_uninstall, "systemctl", systemctl)

    assert _uninstall() == 1

    assert model.read_text(encoding="utf-8") == "mine"
    assert home.link.read_text(encoding="utf-8").endswith("# mine\n")
    assert (home.venv / "bin" / "jarvisctl").exists()
    assert installed.record_file().exists()
    out = capsys.readouterr().out
    assert "'share/model.gguf' in it did not come with Jarvis" in out
    assert "it no longer links to Jarvis's environment" in out


def test_what_is_put_there_while_the_environment_goes_stays(
    systemd: FakeSystemd, monkeypatch: pytest.MonkeyPatch
) -> None:
    del systemd
    home = Install()
    model = home.venv / "share" / "model.gguf"
    unlink = Path.unlink

    def unlinked(path: Path, *, missing_ok: bool = False) -> None:
        if path.name == "jarvisctl" and home.venv in path.parents:
            _touch(model, "mine")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlinked)

    assert _uninstall("--yes") == 1

    assert model.read_text(encoding="utf-8") == "mine"
    assert (home.venv / "pyvenv.cfg").exists()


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


def test_an_install_without_a_record_goes_by_the_known_names_and_prints_each(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    home = Install(record=False)
    for unit in (update.TIMER, update.JOB):
        _touch(home.units / unit, _unit_text(unit))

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


def test_setup_records_its_units_and_the_installers_files_and_makes_the_model_folder(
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
    assert record.units == (STRATA, VOICE, services.SPEECH_UNIT)
    assert models.is_dir()
    assert str(models) not in installed.record_file().read_text(encoding="utf-8")
    assert record.venv == Path(sys.prefix)
    assert record.link == installed.link_file()
    assert installed.link_file().readlink() == Path(sys.prefix) / "bin" / "jarvisctl"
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


pytestmark = pytest.mark.usefixtures("host_namespace")
