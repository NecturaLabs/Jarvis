"""Keeping the local Strata current through its own update commands, against a scripted `strata`."""

import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from jarvis import config, paths
from jarvis.audit import AuditLog
from jarvis_host import services, strataupdate

if TYPE_CHECKING:
    from collections.abc import Mapping

ENGINE = "0.1.69-linux-x86_64-hip-rx7900"
OLD_ENGINE = "0.1.66-linux-x86_64-hip-rx7900"


def _check(*, engine: str = "current", control: str = "current") -> dict[str, object]:
    """`strata update --check --json` as Strata 0.2.23 prints it, cut to what Jarvis reads."""
    return {
        "schema_version": 1,
        "ok": True,
        "engine": {
            "installed": {"version": "0.1.66", "folder": OLD_ENGINE},
            "offered": {"version": "0.1.69"},
            "status": engine,
            "previous": None,
        },
        "control": {"installed": "0.1.66", "offered": "0.1.70", "status": control},
    }


def _engine_row(folder: str, **more: bool | str) -> dict[str, object]:
    row: dict[str, object] = {
        "family": "qwen",
        "folder": folder,
        "can_delete": True,
        "active": False,
        "newest": False,
        "running": False,
        "pinned": False,
    }
    return {**row, **more}


class FakeStrata:
    """Answers the `strata` commands Jarvis runs and records them."""

    def __init__(self, answers: dict[str, object]) -> None:
        super().__init__()
        self.answers = answers
        self.calls: list[tuple[str, ...]] = []
        self.envs: list[Mapping[str, str]] = []
        self.test_configs: list[dict[str, object]] = []

    def __call__(
        self,
        args: tuple[str, ...],
        *,
        cwd: Path,
        timeout: float,
        env: Mapping[str, str],
        show: bool,
    ) -> subprocess.CompletedProcess[str]:
        del cwd, timeout, show
        self.calls.append(args[1:])
        self.envs.append(env)
        if "--model-config" in args:
            at = args.index("--model-config") + 1
            self.test_configs.append(json.loads(Path(args[at]).read_text(encoding="utf-8")))
        key = " ".join(args[1:3])
        answer = self.answers.get(key, {"ok": True})
        if isinstance(answer, int):
            return subprocess.CompletedProcess(args, answer, "", "feed unreachable\n")
        return subprocess.CompletedProcess(args, 0, json.dumps(answer) + "\n", "")


@pytest.fixture
def cfg(tmp_path: Path) -> config.Config:
    """A config whose Strata install has Control 0.1.70 in use."""
    made = config.Config(
        strata=config.StrataConfig(home=tmp_path / "strata", components_parent=tmp_path)
    )
    control = services.strata_components(made) / "control"
    (control / "0.1.70" / "data").mkdir(parents=True)
    (control / "active.json").write_text('{"version": "0.1.70", "folder": "0.1.70"}', "utf-8")
    return made


def _runs() -> bool:
    """Say that the model server is not off."""
    return False


def test_a_newer_engine_or_control_in_the_feed_is_out_of_date() -> None:
    behind = strataupdate.parse_check(_check(engine="available", control="available"))
    assert behind.behind
    assert behind.describe() == "engine 0.1.66 → 0.1.69, Control 0.1.66 → 0.1.70"
    current = strataupdate.parse_check(_check())
    assert not current.behind
    assert current.describe() == "engine 0.1.66, Control 0.1.66"


def test_doctor_says_out_of_date_up_to_date_or_why_it_could_not_tell(
    cfg: config.Config,
) -> None:
    behind = FakeStrata({"update --check": _check(engine="available")})
    (note,) = strataupdate.doctor_notes(cfg, behind, _runs)
    assert note.startswith("warning: Strata is out of date (engine 0.1.66 → 0.1.69")
    assert "jarvisctl update --apply" in note
    assert behind.calls == [("update", "--check", "--json")]
    assert behind.envs[0]["STRATA_DATA_DIR"] == str(cfg.strata.home)
    assert behind.envs[0]["PIPEWIRE_REMOTE"] == "/nonexistent"

    (note,) = strataupdate.doctor_notes(cfg, FakeStrata({"update --check": _check()}), _runs)
    assert note.startswith("note Strata: up to date")

    (note,) = strataupdate.doctor_notes(cfg, FakeStrata({"update --check": 3}), _runs)
    assert note.startswith("note Strata update check failed")
    assert "feed unreachable" in note


def test_nothing_is_asked_of_a_strata_that_is_not_here_or_on_another_machine(
    tmp_path: Path,
) -> None:
    fake = FakeStrata({})
    absent = config.Config(strata=config.StrataConfig(components_parent=tmp_path))
    remote = config.Config(
        strata=config.StrataConfig(mode="remote", url="https://backend.example:18080")
    )
    assert strataupdate.doctor_notes(absent, fake, _runs) == []
    assert strataupdate.doctor_notes(remote, fake, _runs) == []
    assert fake.calls == []


def test_the_test_start_uses_jarvis_limits_and_does_not_write_the_learned_profile(
    cfg: config.Config,
) -> None:
    learned = "/state/learned.bin"
    profile = {
        "exe": "component:strata-engine",
        "args": ["--vram-reserve-mib", "4096", "--expert-profile-save", learned, "--kv", "int8"],
    }
    services.strata_profile_file().parent.mkdir(parents=True, exist_ok=True)
    services.strata_profile_file().write_text(json.dumps(profile), encoding="utf-8")
    result = {
        "ok": True,
        "results": [
            {
                "component": "engine",
                "status": "updated",
                "installed_after": {"version": "0.1.69", "folder": ENGINE},
                "test_start": {"mode": "full"},
            },
            {"component": "control", "status": "updated", "installed_after": "0.1.70"},
        ],
    }
    fake = FakeStrata({"update --yes": result})

    done = strataupdate.update(cfg, fake)

    assert done == strataupdate.Result("0.1.69", "0.1.70", frozenset())
    (test,) = fake.test_configs
    assert test["args"] == ["--vram-reserve-mib", "4096", "--kv", "int8"]
    assert not (paths.state_dir() / "strata-update-test.json").exists()


def test_an_engine_installed_without_a_full_test_start_is_unproven() -> None:
    result = strataupdate.parse_update(
        {
            "results": [
                {
                    "component": "engine",
                    "status": "updated",
                    "installed_after": {"version": "0.1.69", "folder": ENGINE},
                    "test_start": {"mode": "binary-only"},
                }
            ]
        }
    )
    assert result.unproven == {ENGINE}
    assert strataupdate.parse_update(
        {"results": [{"component": "engine", "status": "current"}]}
    ) == (strataupdate.Result("", "", frozenset()))


def test_old_versions_go_and_the_ones_in_use_stay(cfg: config.Config) -> None:
    control = services.strata_components(cfg) / "control"
    (control / "0.1.66" / "data").mkdir(parents=True)
    engines = {
        "ok": True,
        "families": [
            {
                "engines": [
                    _engine_row(ENGINE, active=True, newest=True, can_delete=False),
                    _engine_row(OLD_ENGINE),
                    _engine_row("0.1.64-linux-x86_64-hip-rx7900", pinned=True),
                ]
            }
        ],
    }
    fake = FakeStrata({"components engines": engines})

    removed = strataupdate.remove_old(cfg, fake)

    assert removed == [f"engine {OLD_ENGINE}", "Control 0.1.66"]
    assert ("components", "remove", OLD_ENGINE, "--family", "qwen", "--json") in fake.calls
    assert not any("0.1.64" in " ".join(call) for call in fake.calls)
    assert (control / "0.1.70").is_dir()
    assert not (control / "0.1.66").exists()


def test_the_engine_before_an_unproven_one_stays_to_fall_back_to(cfg: config.Config) -> None:
    engines = {
        "ok": True,
        "families": [{"engines": [_engine_row(ENGINE, newest=True), _engine_row(OLD_ENGINE)]}],
    }
    fake = FakeStrata({"components engines": engines})

    assert strataupdate.remove_old(cfg, fake, keep=frozenset({ENGINE})) == []
    assert all(call[:2] != ("components", "remove") for call in fake.calls)


def test_a_run_config_path_into_a_removed_version_moves_to_the_one_in_use(
    cfg: config.Config,
) -> None:
    root = services.strata_components(cfg)
    (root / "control" / "0.1.70" / "data" / "profile.bin").touch()
    reader = root / "engine" / ENGINE / services.READER
    reader.parent.mkdir(parents=True)
    reader.touch()
    shape = root / "shapes" / "inkling2" / "engine" / "0.1.70-linux-x86_64-hip-rx7900"
    shape.mkdir(parents=True)
    current = services._current_path  # the mapping itself

    assert current(cfg, f"{root}/control/0.1.66/data/profile.bin") == str(
        root / "control" / "0.1.70" / "data" / "profile.bin"
    )
    assert current(cfg, f"{root}/engine/{OLD_ENGINE}/strata-vision") == str(reader)
    assert current(cfg, f"{root}/shapes/inkling2/engine/0.1.66-linux-x86_64-hip-rx7900") == str(
        shape
    )
    missing = f"{root}/control/0.1.66/data/not-in-the-new-one.bin"
    assert current(cfg, missing) == missing
    assert current(cfg, "/elsewhere/control/0.1.66") == "/elsewhere/control/0.1.66"


def test_a_scaled_vector_in_a_removed_version_moves_with_its_scale(cfg: config.Config) -> None:
    # Strata's setup writes `--control-vector-scaled <control>/data/v.gguf:1.0`; the scale kept the
    # whole value from moving, so the run config named a file that was gone after an update.
    root = services.strata_components(cfg)
    vector = root / "control" / "0.1.70" / "data" / "v.gguf"
    vector.touch()
    old = f"{root}/control/0.1.66/data/v.gguf"
    current = services._current_path  # the mapping itself

    assert current(cfg, f"{old}:1.0") == f"{vector}:1.0"
    assert current(cfg, f"{old}:1.0,{old}:-0.5") == f"{vector}:1.0,{vector}:-0.5"
    assert current(cfg, f"{old}:x") == f"{old}:x"


def test_the_picture_reader_comes_from_the_highest_version_not_the_last_in_text_order(
    cfg: config.Config,
) -> None:
    root = services.strata_components(cfg) / "engine"
    for folder in ("0.1.69-linux-x86_64-hip-rx7900", "0.1.100-linux-x86_64-hip-rx7900"):
        (root / folder).mkdir(parents=True)
        (root / folder / services.READER).touch()

    found = services._reader(cfg)  # the choice itself

    assert found.parent.name == "0.1.100-linux-x86_64-hip-rx7900"


def test_doctor_says_when_the_last_update_waited_for_memory(cfg: config.Config) -> None:
    AuditLog(paths.audit_file()).record("strata-update", result="waiting")
    behind = FakeStrata({"update --check": _check(engine="available")})

    (note,) = strataupdate.doctor_notes(cfg, behind, _runs)

    assert "waited for free memory" in note


def test_doctor_says_that_an_update_waits_while_the_model_server_is_off(cfg: config.Config) -> None:
    AuditLog(paths.audit_file()).record("strata-update", result="server off")
    behind = FakeStrata({"update --check": _check(engine="available")})

    (off,) = strataupdate.doctor_notes(cfg, behind, lambda: True)
    (runs,) = strataupdate.doctor_notes(cfg, behind, _runs)

    assert "it waits while the model server is off" in off
    assert "memory" not in off
    assert "off" not in runs  # somebody started it since the last update


def _served(cfg: config.Config, tmp_path: Path, *names: str, coding: bool = False) -> config.Config:
    """Return `cfg` serving a run config that names `names` as `--control-vector-scaled` files."""
    run = tmp_path / ("coding.json" if coding else "normal.json")
    args = [a for name in names for a in ("--control-vector-scaled", f"{name}:1.0")]
    run.write_text(json.dumps({"exe": "component:strata-engine", "args": args}), encoding="utf-8")
    key = "coding_run_config" if coding else "run_config"
    return cfg.model_copy(update={"strata": cfg.strata.model_copy(update={key: run})})


@pytest.mark.parametrize("coding", [False, True])
def test_an_old_control_that_a_run_config_still_needs_is_not_removed(
    cfg: config.Config, tmp_path: Path, *, coding: bool
) -> None:
    root = services.strata_components(cfg)
    old = root / "control" / "0.1.66"
    (old / "data").mkdir(parents=True)
    (old / "data" / "only-here.gguf").touch()
    cfg = _served(cfg, tmp_path, str(old / "data" / "only-here.gguf"), coding=coding)

    removed = strataupdate.remove_old(cfg, FakeStrata({"components engines": {"ok": True}}))

    assert removed == []
    assert (old / "data" / "only-here.gguf").exists()


def test_an_engine_for_one_kind_of_model_goes_by_its_own_folder(
    cfg: config.Config, tmp_path: Path
) -> None:
    shape = services.strata_components(cfg) / "shapes" / "small" / "engine"
    rows = [
        _engine_row(folder, family="shape:small", path=str(shape / folder))
        for folder in (OLD_ENGINE, "0.1.64-linux-x86_64-hip-rx7900")
    ]
    fake = FakeStrata({"components engines": {"ok": True, "families": [{"engines": rows}]}})
    cfg = _served(cfg, tmp_path, str(shape / OLD_ENGINE / "tokenizer.bin"))

    removed = strataupdate.remove_old(cfg, fake)

    assert removed == ["engine 0.1.64-linux-x86_64-hip-rx7900"]  # a model needs the other
    # Strata's `--family` does not take such a name.
    assert ("components", "remove", "0.1.64-linux-x86_64-hip-rx7900", "--json") in fake.calls


def test_an_old_control_goes_when_the_one_in_use_has_what_the_run_config_names(
    cfg: config.Config, tmp_path: Path
) -> None:
    root = services.strata_components(cfg)
    old = root / "control" / "0.1.66"
    (old / "data").mkdir(parents=True)
    (old / "data" / "v.gguf").touch()
    (root / "control" / "0.1.70" / "data" / "v.gguf").touch()
    cfg = _served(cfg, tmp_path, str(old / "data" / "v.gguf"))

    removed = strataupdate.remove_old(cfg, FakeStrata({"components engines": {"ok": True}}))

    assert removed == ["Control 0.1.66"]


@pytest.mark.parametrize("name", ["models/mine.gguf", "data/Mine.SafeTensors", "pytorch_model.bin"])
def test_an_old_control_with_a_model_in_it_is_not_removed(
    cfg: config.Config, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    control = services.strata_components(cfg) / "control"
    model = control / "0.1.66" / name
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_bytes(b"somebody's")
    (control / "0.1.65" / "data").mkdir(parents=True)

    removed = strataupdate.remove_old(cfg, FakeStrata({"components engines": {"ok": True}}))

    assert removed == ["Control 0.1.65"]
    assert model.read_bytes() == b"somebody's"
    assert f"kept control 0.1.66: it holds a model, {name}" in capsys.readouterr().err


def test_an_old_engine_with_a_model_in_it_is_not_removed(
    cfg: config.Config, capsys: pytest.CaptureFixture[str]
) -> None:
    root = services.strata_components(cfg)
    model = root / "engine" / OLD_ENGINE / "mine.gguf"
    model.parent.mkdir(parents=True)
    model.touch()
    (root / "engine" / ENGINE).mkdir(exist_ok=True)
    (root / "engine" / ENGINE / "mine.gguf").touch()  # an engine never comes with a model
    engines = {
        "ok": True,
        "families": [{"engines": [_engine_row(ENGINE, newest=True), _engine_row(OLD_ENGINE)]}],
    }
    fake = FakeStrata({"components engines": engines})

    assert strataupdate.remove_old(cfg, fake) == []
    assert all(call[:2] != ("components", "remove") for call in fake.calls)
    assert f"kept engine {OLD_ENGINE}: it holds a model, mine.gguf" in capsys.readouterr().err


def test_an_old_version_that_cannot_be_looked_through_is_not_removed(
    cfg: config.Config, capsys: pytest.CaptureFixture[str]
) -> None:
    shut = services.strata_components(cfg) / "control" / "0.1.66" / "shut"
    shut.mkdir(parents=True)
    shut.chmod(0)
    try:
        removed = strataupdate.remove_old(cfg, FakeStrata({"components engines": {"ok": True}}))
    finally:
        shut.chmod(0o700)

    assert removed == []
    assert "kept control 0.1.66: it cannot be read" in capsys.readouterr().err


def test_an_old_control_that_is_a_link_of_the_user_stays_and_stops_nothing(
    cfg: config.Config, tmp_path: Path
) -> None:
    control = services.strata_components(cfg) / "control"
    (tmp_path / "elsewhere").mkdir()
    (control / "0.1.65").symlink_to(tmp_path / "elsewhere")
    (control / "0.1.66").mkdir()

    removed = strataupdate.remove_old(cfg, FakeStrata({"components engines": {"ok": True}}))

    assert removed == ["Control 0.1.66"]
    assert (control / "0.1.65").is_symlink()


def test_an_old_engine_that_a_run_config_still_names_is_not_removed(
    cfg: config.Config, tmp_path: Path
) -> None:
    root = services.strata_components(cfg)
    named = root / "engine" / OLD_ENGINE / "tokenizer.bin"
    named.parent.mkdir(parents=True)
    named.touch()
    cfg = _served(cfg, tmp_path, str(named))
    engines = {
        "ok": True,
        "families": [{"engines": [_engine_row(ENGINE, newest=True), _engine_row(OLD_ENGINE)]}],
    }
    fake = FakeStrata({"components engines": engines})

    assert strataupdate.remove_old(cfg, fake) == []
    assert all(call[:2] != ("components", "remove") for call in fake.calls)


def test_the_engine_before_an_unproven_one_stays_across_later_updates(cfg: config.Config) -> None:
    result = {
        "ok": True,
        "results": [
            {
                "component": "engine",
                "status": "updated",
                "installed_after": {"version": "0.1.69", "folder": ENGINE},
                "test_start": {"mode": "binary-only"},
            }
        ],
    }
    strataupdate.update(cfg, FakeStrata({"update --yes": result}))
    engines = {
        "ok": True,
        "families": [{"engines": [_engine_row(ENGINE, newest=True), _engine_row(OLD_ENGINE)]}],
    }
    fake = FakeStrata({"components engines": engines})

    # The next apply knows nothing of that install but its file: the old engine still stays.
    assert strataupdate.remove_old(cfg, fake) == []
    assert strataupdate.remove_old(cfg, fake) == []
    assert all(call[:2] != ("components", "remove") for call in fake.calls)

    # Once the new engine has run on a later apply, it is proven and the old one can go.
    running = {
        "ok": True,
        "families": [
            {
                "engines": [
                    _engine_row(ENGINE, newest=True, running=True),
                    _engine_row(OLD_ENGINE),
                ]
            }
        ],
    }
    assert strataupdate.remove_old(cfg, FakeStrata({"components engines": running})) == [
        f"engine {OLD_ENGINE}"
    ]


def test_the_unproven_list_in_the_format_before_versions_still_loads() -> None:
    path = paths.state_dir() / "strata-unproven.json"  # as releases before the helper wrote it
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"engines": [ENGINE]}, indent=1, sort_keys=True), encoding="utf-8")
    path.chmod(0o600)

    assert strataupdate.unproven_engines() == {ENGINE}
