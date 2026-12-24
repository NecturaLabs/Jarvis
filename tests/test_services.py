"""The Strata profile and systemd units: their text, their quoting and how they are written."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from strata_fixture import engine_run_config, install_engine, touch

from jarvis.config import Config, StrataConfig
from jarvis_host import services


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))


pytestmark = pytest.mark.usefixtures("home")


def _config(tmp_path: Path, *, engine: bool = True, **strata: object) -> Config:
    """Return a config on the main engine's run config, with an installed engine (`engine`)."""
    if engine:
        install_engine(tmp_path / "components")
    settings: dict[str, object] = {
        "home": tmp_path / "strata-home",
        "components_parent": tmp_path / "components",
        **strata,
    }
    if "run_config" not in settings:
        settings["run_config"] = engine_run_config(tmp_path)
        settings.setdefault("vram_reserve_mib", 12000)  # its engine's cache would fill the card
    return Config(strata=StrataConfig.model_validate(settings))


def test_the_model_name_and_reader_come_from_the_run_config(tmp_path: Path) -> None:
    cfg = _config(tmp_path)

    assert services.read_run_config(cfg).name == "flash-q4"
    assert services.reads_pictures(cfg)
    with pytest.raises(services.StrataSetupError, match="run_config is not set"):
        services.read_run_config(_config(tmp_path, run_config=Path()))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("conversation_cache_slots", -1),
        ("conversation_cache_slots", 65),
        ("conversation_cache_min_tokens", -1),
        ("conversation_cache_min_tokens", 262145),
    ],
)
def test_cache_slots_or_shortest_prompt_out_of_range_is_refused(key: str, value: int) -> None:
    with pytest.raises(ValidationError):
        StrataConfig.model_validate({key: value})


@pytest.mark.parametrize("mib", [-1, 65537])
def test_a_conversation_cache_budget_out_of_range_is_refused(tmp_path: Path, mib: int) -> None:
    with pytest.raises(ValidationError):
        _config(tmp_path, conversation_cache_mib=mib)


@pytest.mark.parametrize("cells", [1, 20479])
def test_kv_resident_below_the_engines_minimum_is_refused(tmp_path: Path, cells: int) -> None:
    with pytest.raises(ValidationError, match="at least 20480"):
        _config(tmp_path, kv_resident=cells)


def test_pictures_stay_on_while_the_models_drive_is_not_mounted(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    (tmp_path / "models" / "q4.gguf").unlink()
    (tmp_path / "models" / "mmproj.gguf").unlink()

    assert services.reads_pictures(cfg)
    assert services.read_run_config(cfg).name == "flash-q4"


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("qwen3.8-flash-next-iq2_xs", "Qwen3.8 Flash Next"),
        ("qwen3.8-flash-next-coder-iq1_m", "Qwen3.8 Flash Next Coder"),
        ("qwen36-ud-q4_k_xl", "Qwen36"),
        ("flash-ud-iq4_xs-v31", "Flash"),
        ("inkling-2-mini-sq-15", "Inkling 2 Mini"),
        ("swift-1.5-q2_0", "Swift 1.5"),
        ("flash-nvfp4-qad", "Flash"),
        ("flash-next", "Flash Next"),
        ("q4", "Q4"),
    ],
)
def test_a_models_title_is_its_name_without_the_quantisation_tag(
    tmp_path: Path, name: str, title: str
) -> None:
    run = engine_run_config(tmp_path)
    data = json.loads(run.read_text(encoding="utf-8")) | {"model_name": name}
    run.write_text(json.dumps(data), encoding="utf-8")

    assert services.model_title(_config(tmp_path, run_config=run)) == title


@pytest.mark.parametrize(
    "written",
    [None, b"{", b"\xff", b"[" * 100_000],
    ids=["missing", "not-json", "not-utf-8", "nested-too-deep"],
)
def test_a_model_without_a_usable_run_config_has_no_title(
    tmp_path: Path, written: bytes | None
) -> None:
    run = tmp_path / "other.json"
    if written is not None:
        run.write_bytes(written)
    cfg = _config(tmp_path, run_config=run)

    assert services.model_title(cfg) is None


def _named(tmp_path: Path, name: object) -> Config:
    """Return a config on a run config that calls its model `name`."""
    run = engine_run_config(tmp_path)
    data = json.loads(run.read_text(encoding="utf-8")) | {"model_name": name}
    run.write_text(json.dumps(data), encoding="utf-8")
    return _config(tmp_path, run_config=run)


def test_a_models_name_is_one_line_with_no_control_characters(tmp_path: Path) -> None:
    cfg = _named(tmp_path, "flash\x1b]0;x\x07\r\nnext-iq2_xs")

    assert services.read_run_config(cfg).name == "flash ]0;x next-iq2_xs"
    assert services.model_title(cfg) == "Flash ]0;x Next"


@pytest.mark.parametrize("name", [None, "", "   ", 7, "-iq2_xs"])
def test_a_run_config_that_names_no_model_is_titled_unnamed(tmp_path: Path, name: object) -> None:
    assert services.model_title(_named(tmp_path, name)) == "Unnamed model"


def test_an_overlong_title_is_cut_with_an_ellipsis(tmp_path: Path) -> None:
    title = services.model_title(_named(tmp_path, "-".join(["flash"] * 30)))

    assert title is not None
    assert len(title) == 26
    assert title.endswith("\N{HORIZONTAL ELLIPSIS}")


def test_the_speed_projection_is_on_by_default() -> None:
    assert StrataConfig().speed_projection is True


OLD = "0.1.66-linux-x86_64-hip-rx7900"  # an engine an update has removed since


def _updated(tmp_path: Path, *named: str) -> tuple[Config, tuple[str, ...]]:
    """Return the config after an update of Strata, and what its run config's arguments became.

    `named` are the arguments, with `{at}` for the folder of Strata's components.
    """
    root = tmp_path / "components" / "strata" / "components"
    touch(root / "control" / "0.1.70" / "data" / "v.gguf")
    for version in ("0.1.69", "0.1.100"):
        touch(root / "engine" / f"{version}-linux-x86_64-hip-rx7900" / "strata-vision")
    touch(root / "engine" / "0.1.200-linux-x86_64-cpu" / "strata-vision")
    touch(root / "shapes" / "inkling2" / "engine" / "0.1.70-linux-x86_64-hip-rx7900" / "lib.so")
    active = touch(root / "control" / "active.json")
    active.write_text(json.dumps({"folder": "0.1.70"}), encoding="utf-8")
    run = touch(tmp_path / "strata.json")
    args = [arg.format(at=root) for arg in named]
    run.write_text(json.dumps({"exe": "component:strata-engine", "args": args}), encoding="utf-8")
    config = _config(tmp_path, run_config=run)
    moved = services.read_run_config(config).args
    return config, tuple(arg.replace(str(root), "{at}") for arg in moved)


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("{at}/control/0.1.66/data/v.gguf", "{at}/control/0.1.70/data/v.gguf"),
        (
            f"{{at}}/engine/{OLD}/strata-vision",  # the same build, by number and not by letter
            "{at}/engine/0.1.100-linux-x86_64-hip-rx7900/strata-vision",
        ),
        (
            f"{{at}}/shapes/inkling2/engine/{OLD}/lib.so",
            "{at}/shapes/inkling2/engine/0.1.70-linux-x86_64-hip-rx7900/lib.so",
        ),
        (  # Strata's setup writes a vector with its scale
            "{at}/control/0.1.66/data/v.gguf:1.0,{at}/control/0.1.66/data/v.gguf:-0.5",
            "{at}/control/0.1.70/data/v.gguf:1.0,{at}/control/0.1.70/data/v.gguf:-0.5",
        ),
    ],
)
def test_a_path_into_a_removed_version_is_read_as_the_one_in_use(
    tmp_path: Path, written: str, read: str
) -> None:
    assert _updated(tmp_path, "--file", written)[1] == ("--file", read)


@pytest.mark.parametrize(
    "written",
    [
        "{at}/control/0.1.66/data/not-in-the-new-one.bin",
        "{at}/control/0.1.66/data/v.gguf:x",
        "{at}/engine/0.1.69-linux-x86_64-hip-rx7900/strata-vision",  # still there
        "{at}/engine/0.1.66/strata-vision",  # of no build
        "{at}/engine/0.1.66-another-build/strata-vision",
        "{at}/engine",
        "{at}/models/0.1.66/data/v.gguf",
        "/elsewhere/control/0.1.66/data/v.gguf",
    ],
)
def test_a_path_nothing_stands_in_for_is_read_as_it_was_written(
    tmp_path: Path, written: str
) -> None:
    assert _updated(tmp_path, written)[1] == (written,)


@pytest.mark.parametrize("active", ["", "[]", '{"folder": 7}', '{"folder": "../0.1.70"}'])
def test_without_a_known_control_a_path_into_a_removed_one_stays(
    tmp_path: Path, active: str
) -> None:
    config, _ = _updated(tmp_path, "{at}/control/0.1.66/data/v.gguf")
    root = services.strata_components(config)
    (root / "control" / "active.json").write_text(active, encoding="utf-8")

    assert services.read_run_config(config).args == (f"{root}/control/0.1.66/data/v.gguf",)


@pytest.mark.parametrize(
    ("args", "why"),
    [
        (["--host", "0.0.0.0"], "--host"),  # ruff: ignore[hardcoded-bind-all-interfaces]
        (["--port=9"], "--port"),
        (["--native", "models/q4.gguf"], "models/q4.gguf"),
        ("--native", "run config"),
    ],
)
def test_a_run_config_that_would_not_mean_the_same_everywhere_is_refused(
    tmp_path: Path, args: object, why: str
) -> None:
    run = tmp_path / "strata.json"
    run.write_text(json.dumps({"exe": "component:strata-engine", "args": args}), encoding="utf-8")

    with pytest.raises(services.StrataSetupError, match=why):
        services.read_run_config(_config(tmp_path, run_config=run))
