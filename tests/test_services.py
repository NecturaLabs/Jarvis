"""The Strata profile and systemd units: their text, their quoting and how they are written."""

import json
import logging
import stat
import sys
from pathlib import Path
from typing import cast

import pytest
from pydantic import ValidationError
from strata_fixture import engine_run_config, inkling_run_config, install_engine

from jarvis import logline, paths
from jarvis.config import AudioConfig, Config, ConfigError, StrataConfig
from jarvis.pictures import PICTURE_TOKENS
from jarvis_host import modes, services
from jarvis_host.cli.common import pinned_bytes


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


def _lines(text: str) -> list[str]:
    return text.splitlines()


def test_the_strata_unit_for_a_normal_config(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    key = tmp_path / "state" / "jarvis" / "strata.env"

    text = services.strata_unit(cfg, key)

    lines = _lines(text)
    assert f"ConditionPathExists={tmp_path}/models/q4.gguf" in lines
    assert f"Environment=STRATA_DATA_DIR={tmp_path}/strata-home" in lines
    assert f"Environment=XDG_DATA_HOME={tmp_path}/components" in lines
    assert f"EnvironmentFile={key}" in lines
    assert "Environment=PIPEWIRE_REMOTE=/nonexistent" in lines
    assert "MemoryHigh=44G" in lines
    assert "MemoryMax=51969104282" in lines
    assert any(line.startswith("ExecStart=") and " serve --profile " in line for line in lines)
    assert text.endswith("WantedBy=graphical-session.target\n")


def test_the_strata_unit_clears_a_ready_file_a_killed_server_left(tmp_path: Path) -> None:
    # A server killed outright (systemd-oomd, SIGKILL) leaves its ready file, and `strata serve`
    # refuses to start beside one, so every restart failed until the start limit stopped it.
    cfg = _config(tmp_path)
    ready = services.strata_ready_file()

    lines = _lines(services.strata_unit(cfg, tmp_path / "strata.env"))

    clear = f"ExecStartPre=-/bin/rm -f -- {ready}"
    assert clear in lines
    start = next(i for i, line in enumerate(lines) if line.startswith("ExecStart="))
    assert lines.index(clear) < start


def test_the_strata_unit_loads_the_model_outside_the_apps_slice(tmp_path: Path) -> None:
    # The model load's reclaim must not count as app.slice pressure (systemd-oomd kills there).
    lines = _lines(services.strata_unit(_config(tmp_path), tmp_path / "strata.env"))

    assert "Slice=background.slice" in lines


def test_the_strata_unit_keeps_the_model_in_ram_unless_told_not_to(tmp_path: Path) -> None:
    key = tmp_path / "state" / "jarvis" / "strata.env"
    kept = _config(tmp_path)

    plain = _lines(services.strata_unit(_config(tmp_path, keep_in_ram=False), key))
    in_ram = _lines(services.strata_unit(kept, key))

    asked = ["LimitMEMLOCK=infinity", "MemorySwapMax=0"]
    assert not [line for line in plain if line.startswith(("LimitMEMLOCK", "MemorySwapMax"))]
    assert [line for line in in_ram if line in asked] == asked
    assert [line for line in in_ram if line not in asked] == plain  # nothing else changes
    assert in_ram.index("MemorySwapMax=0") < in_ram.index("[Install]")  # in [Service]
    assert in_ram.index("[Service]") < in_ram.index("LimitMEMLOCK=infinity")


def test_a_strata_program_that_is_not_an_absolute_path_never_reaches_the_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path, home=Path("relative-strata"))

    def nowhere(_name: str) -> str | None:
        return None

    monkeypatch.setattr(services.shutil, "which", nowhere)

    with pytest.raises(ConfigError, match="absolute path"):
        services.strata_unit(cfg, tmp_path / "strata.env")


def test_a_jarvis_program_that_is_not_an_absolute_path_never_reaches_the_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "executable", "venv/bin/python")

    with pytest.raises(ConfigError, match="absolute path"):
        services.jarvis_unit()


def test_the_strata_unit_keeps_the_servers_own_notes_in_the_journal(tmp_path: Path) -> None:
    """Strata's per-request timings and its notes (an ignored prefix pin) are on its stdout."""
    text = services.strata_unit(_config(tmp_path), tmp_path / "strata.env")

    assert "--quiet" not in text


def test_paths_with_spaces_are_quoted_for_systemd(tmp_path: Path) -> None:
    spaced = tmp_path / "my models"
    run = engine_run_config(tmp_path, model=spaced / "q4 k.gguf")
    cfg = _config(tmp_path, home=spaced / "strata home", run_config=run)
    key = tmp_path / "my keys" / "strata.env"

    lines = _lines(services.strata_unit(cfg, key))

    assert f"ConditionPathExists={spaced}/q4 k.gguf" in lines
    assert f'Environment="STRATA_DATA_DIR={spaced}/strata home"' in lines
    assert f"EnvironmentFile={key}" in lines


def test_the_exec_line_quotes_a_program_path_with_a_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = tmp_path / "my apps" / "venv" / "bin" / "python"
    monkeypatch.setattr(sys, "executable", str(program))

    assert f'ExecStart="{program.parent}/jarvisctl" run' in _lines(services.jarvis_unit())


@pytest.mark.parametrize(
    ("raw", "written"),
    [
        ("/a b", '"/a b"'),
        ('/a"b', '"/a\\"b"'),
        ("/a\\b", '"/a\\\\b"'),
        ("/a$HOME", "/a$$HOME"),
        ("/a%h", "/a%%h"),
        ("/a;b", '"/a;b"'),
        ("/plain/path", "/plain/path"),
    ],
)
def test_exec_words_are_escaped_per_systemd_rules(raw: str, written: str) -> None:
    assert services.exec_word(raw) == written


@pytest.mark.parametrize(
    "program", ["-/bin/x", "@/bin/x", "+/bin/x", "!/bin/x", ":/bin/x", "bin/x", ""]
)
def test_a_program_that_is_not_an_absolute_path_never_starts_a_unit_line(program: str) -> None:
    with pytest.raises(ConfigError, match="absolute path"):
        services.exec_program(program, "program")


def test_an_absolute_program_is_written_as_an_exec_word() -> None:
    assert services.exec_program("/my apps/jarvis", "program") == '"/my apps/jarvis"'


@pytest.mark.parametrize("bad", ["/a\nExecStartPre=/bin/evil", "/a\rb", "/a\x00b", "/a\x7fb"])
def test_a_control_character_never_reaches_a_unit(tmp_path: Path, bad: str) -> None:
    cfg = _config(tmp_path)
    unchecked = cfg.model_copy(update={"strata": cfg.strata.model_copy(update={"home": Path(bad)})})

    with pytest.raises(ConfigError, match="control character"):
        services.strata_unit(unchecked, tmp_path / "strata.env")
    with pytest.raises(ConfigError, match="control character"):
        services.strata_unit(cfg, Path(bad))


def test_a_refused_value_writes_no_unit_at_all(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    unchecked = cfg.model_copy(
        update={"strata": cfg.strata.model_copy(update={"memory_max": "40G\nExecStart=/bin/evil"})}
    )

    with pytest.raises(ConfigError, match="memory_max"):
        services.write_units(unchecked, tmp_path / "strata.env")

    assert not services.unit_dir().exists() or list(services.unit_dir().iterdir()) == []


def test_a_value_ending_in_a_backslash_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="backslash"):
        services.strata_unit(_config(tmp_path), Path("/keys/strata.env\\"))


def test_the_model_condition_is_omitted_when_no_run_config_is_set(tmp_path: Path) -> None:
    cfg = Config(strata=StrataConfig(home=tmp_path / "s"))

    text = services.strata_unit(cfg, tmp_path / "strata.env")

    assert "ConditionPathExists" not in text


def test_a_setup_error_is_not_restarted() -> None:
    lines = _lines(services.jarvis_unit())

    assert "RestartPreventExitStatus=2 127" in lines
    assert "Restart=on-failure" in lines


def test_the_strata_profile_content(tmp_path: Path) -> None:
    cfg = _config(tmp_path, port=9100, context=4096, idle_unload_s=120)

    profile = json.loads(services.write_strata_profile(cfg).read_text(encoding="utf-8"))

    assert profile["port"] == 9100
    assert profile["host"] == "127.0.0.1"
    assert profile["lazy_load"] is True
    assert profile["idle_unload_s"] == 120
    assert profile["model_name"] == "flash-q4"
    assert profile["tokenizer"] == str(tmp_path / "packs" / "q4" / "tokenizer")
    assert profile["args"][profile["args"].index("--native") + 1] == str(
        tmp_path / "models" / "q4.gguf"
    )
    assert profile["args"][profile["args"].index("--max-context") + 1] == "4096"
    assert "api_key" not in json.dumps(profile)


def test_the_profile_keeps_the_models_own_settings_and_sets_jarvis_limits(tmp_path: Path) -> None:
    profile = json.loads(json.dumps(services.strata_profile(_config(tmp_path))))

    assert profile["exe"] == "component:strata-engine"
    assert profile["backend"] == "hip"
    args = profile["args"]
    for flag, value in (("--pack", str(tmp_path / "packs" / "q4")), ("--kv", "int8")):
        assert args[args.index(flag) + 1] == value  # Strata's own flags, untouched
    assert args[args.index("--prefill") + 1] == "auto"
    assert profile["args_written"] == args
    assert "args_derived" not in profile  # one launch's record, not the model's
    assert "engine_ready_s" not in profile
    assert profile["parallel"] == 1
    assert profile["log"] != "/strata/install/strata-q4.log"
    # Regression: Jarvis replaced it with `terminal/current`, an older Strata's folder.
    assert profile["cwd"] == "/strata/control/0.1.66"  # the run config's own


def test_a_run_config_without_a_folder_runs_in_stratas_terminal(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    run = json.loads(cfg.strata.run_config.read_text(encoding="utf-8"))
    del run["cwd"]
    cfg.strata.run_config.write_text(json.dumps(run), encoding="utf-8")

    profile = services.strata_profile(cfg)

    assert profile["cwd"] == str(tmp_path / "strata-home" / "terminal" / "current")


def test_where_a_raised_effort_goes_is_the_models_own_unless_set(tmp_path: Path) -> None:
    # "end" lets a raised effort reuse the pinned prompt; how well a model follows it there is
    # its own to measure, so Jarvis writes it only when told.
    assert "effort_position" not in services.strata_profile(_config(tmp_path))
    profile = services.strata_profile(_config(tmp_path, effort_position="end"))
    assert profile["effort_position"] == "end"


def test_the_effort_position_strata_wrote_stays_unless_set(tmp_path: Path) -> None:
    run = engine_run_config(tmp_path)
    data = json.loads(run.read_text(encoding="utf-8"))
    run.write_text(json.dumps({**data, "effort_position": "end"}), encoding="utf-8")

    kept = _config(tmp_path, run_config=run, vram_reserve_mib=12000)
    assert services.strata_profile(kept)["effort_position"] == "end"
    started = _config(tmp_path, run_config=run, vram_reserve_mib=12000, effort_position="start")
    assert services.strata_profile(started)["effort_position"] == "start"


def test_an_engine_whose_cache_fills_the_card_is_held_back_by_the_reserve(tmp_path: Path) -> None:
    args = _args(services.strata_profile(_config(tmp_path, vram_reserve_mib=12000)))

    assert args[args.index("--expert-cache") + 1] == "auto"
    assert args[args.index("--vram-reserve-mib") + 1] == "12000"


def test_inklings_experts_on_the_card_follow_expert_vram_gib(tmp_path: Path) -> None:
    cfg = _config(tmp_path, run_config=inkling_run_config(tmp_path), expert_vram_gib=4)

    profile = json.loads(json.dumps(services.strata_profile(cfg)))

    args = profile["args"]
    assert profile["exe"] == "component:strata-inkling"
    assert (profile["arch"], profile["drafting"], profile["parallel"]) == (
        "inkling2_loop",
        "dspark",
        1,
    )
    assert args[args.index("--vram-experts-gb") + 1] == "4"
    assert "--ram-experts-gb" not in args  # the rest is the planner's, in RAM
    assert args[args.index("--vision") + 1] == str(tmp_path / "models" / "inkling-vision.strata")
    assert "vision" not in profile  # this engine reads pictures itself


def test_pictures_off_drops_the_reader_of_either_engine(tmp_path: Path) -> None:
    engine = json.loads(json.dumps(services.strata_profile(_config(tmp_path, pictures=False))))
    inkling = _config(tmp_path, run_config=inkling_run_config(tmp_path), pictures=False)
    inkling_args = _args(services.strata_profile(inkling))

    assert "--vision" not in engine["args"]
    assert "vision" not in engine
    assert "--vision" not in inkling_args
    assert str(tmp_path / "models" / "inkling-vision.strata") not in inkling_args
    assert not services.reads_pictures(_config(tmp_path, pictures=False))


def test_without_a_run_config_there_is_no_profile(tmp_path: Path) -> None:
    with pytest.raises(services.StrataSetupError, match="run_config is not set"):
        services.strata_profile(_config(tmp_path, run_config=Path()))


def test_a_run_config_naming_a_missing_file_is_a_setup_error(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    (tmp_path / "models" / "q4.gguf").unlink()

    with pytest.raises(services.StrataSetupError, match=r"missing: .*q4\.gguf.*strata launch"):
        services.strata_profile(cfg)


@pytest.mark.parametrize(
    "text",
    ["not json", "[]", '{"exe": "something-else", "args": []}', '{"exe": "component:strata-x"}'],
)
def test_a_file_that_is_not_a_strata_run_config_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / "bad.json"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(services.StrataSetupError, match=r"bad\.json"):
        services.strata_profile(_config(tmp_path, run_config=path))


def test_the_model_name_and_reader_come_from_the_run_config(tmp_path: Path) -> None:
    cfg = _config(tmp_path)

    assert services.model_name(cfg) == "flash-q4"
    assert services.reads_pictures(cfg)
    assert "run_config is not set" in services.model_name(_config(tmp_path, run_config=Path()))


def test_units_are_written_atomically_and_leave_no_temp_file(tmp_path: Path) -> None:
    written = services.write_units(_config(tmp_path), tmp_path / "strata.env")

    assert [p.name for p in written] == [services.STRATA_UNIT, services.JARVIS_UNIT]
    assert sorted(p.name for p in services.unit_dir().iterdir()) == sorted(
        [services.JARVIS_UNIT, services.STRATA_UNIT]
    )
    assert stat.S_IMODE(written[0].stat().st_mode) == 0o644
    assert written[1].read_text(encoding="utf-8") == services.jarvis_unit()


def test_rewriting_a_unit_replaces_it_whole(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    first = services.write_units(cfg, tmp_path / "strata.env")[0]
    first.write_text(first.read_text(encoding="utf-8") + "stale\n", encoding="utf-8")

    services.write_units(cfg, tmp_path / "strata.env")

    assert "stale" not in first.read_text(encoding="utf-8")


def test_unchanged_strata_files_are_not_rewritten(tmp_path: Path) -> None:
    """jarvisctl restart restarts Strata when these files are newer; same text is no change."""
    cfg = _config(tmp_path)
    unit = services.write_units(cfg, tmp_path / "strata.env")[0]
    profile = services.write_strata_profile(cfg)
    before = (unit.stat().st_ino, profile.stat().st_ino)

    services.write_units(cfg, tmp_path / "strata.env")
    services.write_strata_profile(cfg)

    assert (unit.stat().st_ino, profile.stat().st_ino) == before


def test_a_failed_write_leaves_the_old_file_and_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "unit" / "x.service"
    target.parent.mkdir()
    target.write_text("old\n", encoding="utf-8")

    def refuse(_self: Path, _target: object) -> None:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr(Path, "replace", refuse)

    with pytest.raises(OSError, match="disk full"):
        services.write_atomic(target, "new\n")

    assert target.read_text(encoding="utf-8") == "old\n"
    assert [p.name for p in target.parent.iterdir()] == ["x.service"]


def test_the_profile_is_written_atomically(tmp_path: Path) -> None:
    path = services.write_strata_profile(_config(tmp_path))

    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]


def _engine(tmp_path: Path, *versions: str) -> Path:
    root = tmp_path / "components" / "strata" / "components" / "engine"
    for version in versions:
        (root / version).mkdir(parents=True)
        (root / version / "strata").write_bytes(b"")
        (root / version / "strata-vision").write_bytes(b"")
    return root


def test_the_picture_reader_runs_on_the_processor_when_asked_and_only_when_a_picture_comes(
    tmp_path: Path,
) -> None:
    engine = _engine(tmp_path, "0.1.60-x", "0.1.62-x")
    reader = tmp_path / "models" / "mmproj.gguf"
    cfg = _config(tmp_path, vision_idle_s=90, picture_reader="cpu")

    profile = json.loads(json.dumps(services.strata_profile(cfg)))

    assert "--vision" in profile["args"]
    vision = profile["vision"]
    assert vision["exe"] == str(engine / "0.1.62-x" / "strata-vision")
    assert vision["mmproj"] == str(reader)
    assert vision["model"] == str(tmp_path / "models" / "q4.gguf")
    assert vision["gpu"] is False  # in RAM, as asked
    assert vision["elastic"] is True  # started by the first picture, stopped when idle
    assert vision["elastic_idle_s"] == 90
    # Jarvis's budget, the number it counts each picture as, whatever the run config says (#160)
    assert vision["max_tokens"] == PICTURE_TOKENS
    assert "cpu_exe" not in vision
    assert 1 <= vision["threads"] <= 16


def test_the_picture_reader_runs_on_the_card_by_default(tmp_path: Path) -> None:
    engine = _engine(tmp_path, "0.1.62-x")
    (engine / "0.1.62-x" / "strata-vision-hip").write_bytes(b"")
    cfg = _config(tmp_path)

    vision = json.loads(json.dumps(services.strata_profile(cfg)))["vision"]

    assert vision["exe"] == str(engine / "0.1.62-x" / "strata-vision-hip")
    assert vision["gpu"] is True
    assert vision["cpu_exe"] == str(engine / "0.1.62-x" / "strata-vision")  # Strata's fallback
    assert vision["elastic"] is True  # the card's memory is given back when idle
    assert vision["max_tokens"] == PICTURE_TOKENS


def test_an_engine_without_the_card_reader_reads_on_the_processor(tmp_path: Path) -> None:
    engine = _engine(tmp_path, "0.1.62-x")
    cfg = _config(tmp_path, picture_reader="gpu")

    vision = json.loads(json.dumps(services.strata_profile(cfg)))["vision"]

    assert vision["exe"] == str(engine / "0.1.62-x" / "strata-vision")
    assert vision["gpu"] is False


def test_a_picture_reader_without_the_engine_program_is_a_setup_error(tmp_path: Path) -> None:
    cfg = _config(tmp_path, engine=False)

    with pytest.raises(services.StrataSetupError, match="picture reader"):
        services.strata_profile(cfg)


def test_both_units_start_only_once_their_program_has_started(tmp_path: Path) -> None:
    # `Type=exec`: `systemctl start` fails when the program cannot be started (systemd.service).
    strata = _lines(services.strata_unit(_config(tmp_path), tmp_path / "strata.env"))
    jarvis = _lines(services.jarvis_unit())

    assert "Type=exec" in strata
    assert "Type=exec" in jarvis


def test_the_voice_service_starts_after_the_audio_session() -> None:
    after = next(line for line in _lines(services.jarvis_unit()) if line.startswith("After="))

    assert {"pipewire.service", "wireplumber.service"} <= set(after.removeprefix("After=").split())


def test_both_units_start_and_stop_with_the_desktop_session(tmp_path: Path) -> None:
    # #22: the session's start starts Jarvis and Strata; its end stops both, freeing the model.
    for text in (services.strata_unit(_config(tmp_path), tmp_path / "key"), services.jarvis_unit()):
        lines = _lines(text)
        assert "PartOf=graphical-session.target" in lines
        assert "WantedBy=graphical-session.target" in lines


def _section(text: str, name: str) -> list[str]:
    """Return the lines of one `[name]` section of a unit."""
    lines = _lines(text)
    start = lines.index(f"[{name}]") + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("[")), len(lines))
    return lines[start:end]


def _units(tmp_path: Path) -> dict[str, str]:
    return {
        "strata": services.strata_unit(_config(tmp_path), tmp_path / "key"),
        "jarvis": services.jarvis_unit(),
    }


_BOTH_HARDENED = (
    "NoNewPrivileges=yes",
    "LockPersonality=yes",
    "RestrictSUIDSGID=yes",
)
_VOICE_HARDENED = ("SystemCallArchitectures=native",)
# Left out on purpose (issue #33): each would break something a unit runs.
_NOT_SET = (
    "RestrictNamespaces",  # the Azure helper runs under `unshare --map-current-user --net`
    "MemoryDenyWriteExecute",  # onnxruntime and Strata's HIP path may JIT
    "ProtectHome",  # config, state and models live under home and on other drives
    "ProtectSystem",
    "PrivateNetwork",  # Spotify, Open-Meteo and web reads
    "IPAddressDeny",
    "RestrictRealtime",  # until pw-record and pw-play are shown not to need it
    # In a user unit these two make a private user namespace that Spotify, launched by the voice
    # service, would inherit.
    "ProtectKernelModules",
    "ProtectKernelLogs",
    "Nice",  # CPUWeight is the only priority change
    "CPUSchedulingPolicy",
    "IOSchedulingClass",
)


@pytest.mark.parametrize("option", _BOTH_HARDENED)
def test_both_units_are_hardened(tmp_path: Path, option: str) -> None:
    for text in _units(tmp_path).values():
        assert option in _section(text, "Service")


@pytest.mark.parametrize("option", _VOICE_HARDENED)
def test_only_the_voice_service_takes_the_kernel_and_architecture_options(
    tmp_path: Path, option: str
) -> None:
    units = _units(tmp_path)

    assert option in _section(units["jarvis"], "Service")
    assert option not in _lines(units["strata"])


@pytest.mark.parametrize("name", _NOT_SET)
def test_options_that_would_break_a_unit_are_not_set(tmp_path: Path, name: str) -> None:
    for text in _units(tmp_path).values():
        assert not any(line.startswith(f"{name}=") for line in _lines(text))


def test_only_strata_makes_what_it_creates_private(tmp_path: Path) -> None:
    # A file the file tools write for the owner keeps the mode it asks for (0644).
    units = _units(tmp_path)

    assert "UMask=0077" in _section(units["strata"], "Service")
    assert not any(line.startswith("UMask=") for line in _lines(units["jarvis"]))


def test_both_units_give_way_to_a_game_for_the_processor(tmp_path: Path) -> None:
    for text in _units(tmp_path).values():
        assert "CPUWeight=50" in _section(text, "Service")


def test_both_units_stop_restarting_after_a_persistent_failure(tmp_path: Path) -> None:
    # Five starts in 15 minutes: a unit that keeps failing stays `failed` (and shows in
    # `jarvisctl status`) instead of re-reading the model for ever. They belong to [Unit].
    for text in _units(tmp_path).values():
        unit = _section(text, "Unit")
        assert "StartLimitIntervalSec=15min" in unit
        assert "StartLimitBurst=5" in unit
        assert not any(line.startswith("StartLimit") for line in _section(text, "Service"))


@pytest.mark.parametrize(
    ("memory_max", "high", "limit"),
    [
        ("40G", "40G", "44G"),
        ("100K", "100K", "110K"),  # exact in the same unit
        ("10", "10", "11"),
        ("512M", "512M", "590558004"),  # not exact in any unit: rounded up, in bytes
    ],
)
def test_the_strata_memory_limit_sits_a_tenth_above_the_high_mark(
    tmp_path: Path, memory_max: str, high: str, limit: str
) -> None:
    text = services.strata_unit(_config(tmp_path, memory_max=memory_max), tmp_path / "key")

    lines = _lines(text)
    assert f"MemoryHigh={high}" in lines
    assert f"MemoryMax={limit}" in lines


def test_a_memory_size_that_is_no_size_never_reaches_the_unit(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg = cfg.model_copy(update={"strata": cfg.strata.model_copy(update={"memory_max": "40GB"})})

    with pytest.raises(ConfigError, match="memory_max"):
        services.strata_unit(cfg, tmp_path / "key")


def test_the_voice_services_own_memory_limit_is_unchanged() -> None:
    lines = _lines(services.jarvis_unit())

    assert "MemoryMax=4G" in lines
    assert not any(line.startswith("MemoryHigh=") for line in lines)


def _args(profile: dict[str, object]) -> list[str]:
    args = profile["args"]
    assert isinstance(args, list)
    return [str(a) for a in cast("list[object]", args)]


def test_no_vram_reserve_is_passed_unless_one_is_set(tmp_path: Path) -> None:
    # On an engine that takes a size for its experts; the other needs one (see above).
    cfg = _config(tmp_path, run_config=inkling_run_config(tmp_path), vram_reserve_mib=0)
    args = _args(services.strata_profile(cfg))

    assert "--vram-reserve-mib" not in args


def test_a_vram_reserve_of_4096_is_passed_by_default(tmp_path: Path) -> None:
    args = _args(
        services.strata_profile(_config(tmp_path, run_config=inkling_run_config(tmp_path)))
    )

    assert args[args.index("--vram-reserve-mib") + 1] == "4096"


def test_a_vram_reserve_is_passed_to_strata(tmp_path: Path) -> None:
    args = _args(services.strata_profile(_config(tmp_path, vram_reserve_mib=1536)))

    assert args[args.index("--vram-reserve-mib") + 1] == "1536"


def test_the_whole_context_stays_in_vram_unless_kv_resident_is_set(tmp_path: Path) -> None:
    assert "--kv-resident" not in _args(services.strata_profile(_config(tmp_path)))


def test_kv_resident_keeps_that_much_of_the_context_in_vram_and_the_rest_in_ram(
    tmp_path: Path,
) -> None:
    args = _args(services.strata_profile(_config(tmp_path, context=65536, kv_resident=24576)))

    assert args[args.index("--kv-resident") + 1] == "24576"
    assert args[args.index("--max-context") + 1] == "65536"


def test_strata_sizes_its_conversation_cache_unless_a_budget_is_set(tmp_path: Path) -> None:
    cfg = _config(tmp_path, conversation_cache_mib=0)

    assert "--conversation-cache-mib" not in _args(services.strata_profile(cfg))


def test_the_conversation_cache_defaults_to_16_gib_in_32_slots_of_2048_tokens(
    tmp_path: Path,
) -> None:
    args = _args(services.strata_profile(_config(tmp_path)))

    assert args[args.index("--conversation-cache-mib") + 1] == "16384"
    assert args[args.index("--conversation-cache-slots") + 1] == "32"
    assert args[args.index("--conversation-cache-min-tokens") + 1] == "2048"


def test_a_conversation_cache_budget_is_passed_to_strata(tmp_path: Path) -> None:
    args = _args(services.strata_profile(_config(tmp_path, conversation_cache_mib=3072)))

    assert args[args.index("--conversation-cache-mib") + 1] == "3072"


def test_coding_mode_keeps_the_conversation_cache_budget(tmp_path: Path) -> None:
    coding = modes.effective(_config(tmp_path, conversation_cache_mib=3072), "coding")

    args = _args(services.strata_profile(coding))
    assert args[args.index("--conversation-cache-mib") + 1] == "3072"


def test_strata_keeps_its_own_cache_slots_and_shortest_prompt_unless_set(tmp_path: Path) -> None:
    cfg = _config(tmp_path, conversation_cache_slots=0, conversation_cache_min_tokens=0)
    args = _args(services.strata_profile(cfg))

    assert "--conversation-cache-slots" not in args
    assert "--conversation-cache-min-tokens" not in args


def test_cache_slots_and_shortest_prompt_are_passed_to_strata(tmp_path: Path) -> None:
    cfg = _config(tmp_path, conversation_cache_slots=16, conversation_cache_min_tokens=2048)

    for profile in (cfg, modes.effective(cfg, "coding")):
        args = _args(services.strata_profile(profile))
        assert args[args.index("--conversation-cache-slots") + 1] == "16"
        assert args[args.index("--conversation-cache-min-tokens") + 1] == "2048"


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


def _with_routing_profile(tmp_path: Path, *, learn_experts: bool = True) -> tuple[Config, Path]:
    """Return a config whose engine starts from a routing profile, and that profile."""
    cfg = _config(tmp_path, learn_experts=learn_experts)
    generic = tmp_path / "control" / "expert-profile.bin"
    generic.parent.mkdir(exist_ok=True)
    generic.write_bytes(b"generic")
    run = tmp_path / "install" / "strata-q4.json"
    data = json.loads(run.read_text(encoding="utf-8"))
    data["args"] += ["--expert-profile", str(generic)]
    run.write_text(json.dumps(data), encoding="utf-8")
    return cfg, generic


def test_an_engine_with_a_routing_profile_learns_jarvis_own_and_starts_from_it(
    tmp_path: Path,
) -> None:
    cfg, _ = _with_routing_profile(tmp_path)
    learned = str(services.expert_profile_file(cfg))

    args = _args(services.strata_profile(cfg))

    assert args[args.index("--expert-profile") + 1] == learned
    assert args[args.index("--expert-profile-save") + 1] == learned


def test_setup_starts_the_learned_profile_from_stratas_once_and_keeps_what_was_learned(
    tmp_path: Path,
) -> None:
    cfg, _ = _with_routing_profile(tmp_path)
    learned = services.expert_profile_file(cfg)

    path = services.write_strata_profile(cfg)
    first = path.read_text(encoding="utf-8")
    learned.write_bytes(b"learned from requests")  # what the engine saved
    services.write_strata_profile(cfg)

    assert learned.read_bytes() == b"learned from requests"
    assert path.read_text(encoding="utf-8") == first  # the profile never changes for it


def test_the_first_setup_copies_stratas_routing_profile(tmp_path: Path) -> None:
    cfg, _ = _with_routing_profile(tmp_path)

    services.write_strata_profile(cfg)

    assert services.expert_profile_file(cfg).read_bytes() == b"generic"


def test_learning_experts_is_left_out_when_off_or_when_the_engine_has_no_profile(
    tmp_path: Path,
) -> None:
    off, generic = _with_routing_profile(tmp_path, learn_experts=False)
    off_args = _args(services.strata_profile(off))

    assert "--expert-profile-save" not in off_args
    assert off_args[off_args.index("--expert-profile") + 1] == str(generic)
    assert "--expert-profile-save" not in _args(services.strata_profile(_config(tmp_path / "b")))
    services.write_strata_profile(off)
    assert not services.expert_profile_file(off).exists()


def test_pictures_stay_on_while_the_models_drive_is_not_mounted(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    (tmp_path / "models" / "q4.gguf").unlink()
    (tmp_path / "models" / "mmproj.gguf").unlink()

    assert services.reads_pictures(cfg)
    assert services.model_name(cfg) == "flash-q4"


def test_resident_experts_are_off_unless_set(tmp_path: Path) -> None:
    args = _args(services.strata_profile(_config(tmp_path)))

    assert "--resident-experts" not in args
    assert "--ram-keep-gib" not in args


@pytest.mark.parametrize(("keep_mib", "gib"), [(4096, "4"), (6144, "6"), (5000, "4.88")])
def test_resident_experts_leave_jarvis_margin_free(tmp_path: Path, keep_mib: int, gib: str) -> None:
    cfg = _config(tmp_path, resident_experts=True, min_free_ram_mib=keep_mib)

    args = _args(services.strata_profile(cfg))

    assert "--resident-experts" in args
    assert args[args.index("--ram-keep-gib") + 1] == gib


def test_resident_experts_without_a_margin_leave_strata_its_own_headroom(tmp_path: Path) -> None:
    cfg = _config(tmp_path, resident_experts=True, min_free_ram_mib=0)

    args = _args(services.strata_profile(cfg))

    assert "--resident-experts" in args
    assert "--ram-keep-gib" not in args


def test_resident_experts_need_an_engine_with_an_expert_cache(tmp_path: Path) -> None:
    cfg = _config(tmp_path, run_config=inkling_run_config(tmp_path), resident_experts=True)

    with pytest.raises(services.StrataSetupError, match="resident_experts"):
        services.strata_profile(cfg)


def test_an_engine_whose_cache_fills_the_card_needs_a_vram_reserve(tmp_path: Path) -> None:
    with pytest.raises(services.StrataSetupError, match="vram_reserve_mib"):
        services.strata_profile(_config(tmp_path, vram_reserve_mib=0))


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
    assert services.model_name(cfg).startswith("no model (")


def _named(tmp_path: Path, name: object) -> Config:
    """Return a config on a run config that calls its model `name`."""
    run = engine_run_config(tmp_path)
    data = json.loads(run.read_text(encoding="utf-8")) | {"model_name": name}
    run.write_text(json.dumps(data), encoding="utf-8")
    return _config(tmp_path, run_config=run)


def test_a_models_name_is_one_line_with_no_control_characters(tmp_path: Path) -> None:
    cfg = _named(tmp_path, "flash\x1b]0;x\x07\r\nnext-iq2_xs")

    assert services.model_name(cfg) == "flash ]0;x next-iq2_xs"
    assert services.model_title(cfg) == "Flash ]0;x Next"


@pytest.mark.parametrize("name", [None, "", "   ", 7, "-iq2_xs"])
def test_a_run_config_that_names_no_model_is_titled_unnamed(tmp_path: Path, name: object) -> None:
    assert services.model_title(_named(tmp_path, name)) == "Unnamed model"


def test_an_overlong_title_is_cut_with_an_ellipsis(tmp_path: Path) -> None:
    title = services.model_title(_named(tmp_path, "-".join(["flash"] * 30)))

    assert title is not None
    assert len(title) == 26
    assert title.endswith("\N{HORIZONTAL ELLIPSIS}")


def test_a_learned_profile_that_cannot_be_written_is_a_setup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, _ = _with_routing_profile(tmp_path)

    def full(_path: Path, _data: bytes) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(services, "write_atomic_bytes", full)

    with pytest.raises(services.StrataSetupError, match="No space left"):
        services.seed_expert_profile(cfg)


def test_the_learned_expert_profile_is_kept_per_model(tmp_path: Path) -> None:
    cfg, _ = _with_routing_profile(tmp_path)
    run = tmp_path / "install" / "strata-q4.json"
    data = json.loads(run.read_text(encoding="utf-8"))
    data["model_name"] = "other-model"
    other = tmp_path / "install" / "strata-other.json"
    other.write_text(json.dumps(data), encoding="utf-8")
    other_cfg = _config(tmp_path, run_config=other)

    assert services.expert_profile_file(cfg) != services.expert_profile_file(other_cfg)


@pytest.mark.parametrize("flag", ["--host", "--port"])
def test_a_run_config_that_picks_its_own_address_is_refused(tmp_path: Path, flag: str) -> None:
    cfg = _config(tmp_path)
    run = tmp_path / "install" / "strata-q4.json"
    data = json.loads(run.read_text(encoding="utf-8"))
    data["args"] += [flag, "192.0.2.1" if flag == "--host" else "9000"]
    run.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(services.StrataSetupError, match=flag):
        services.strata_profile(cfg)


def test_a_relative_routing_profile_is_a_setup_error(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    run = tmp_path / "install" / "strata-q4.json"
    data = json.loads(run.read_text(encoding="utf-8"))
    data["args"] += ["--expert-profile", "data/expert-profile.bin"]
    run.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(services.StrataSetupError, match="expert-profile"):
        services.write_strata_profile(cfg)


def test_a_bare_vision_flag_without_a_reader_is_dropped(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    run = tmp_path / "install" / "strata-q4.json"
    data = json.loads(run.read_text(encoding="utf-8"))
    del data["vision"]
    run.write_text(json.dumps(data), encoding="utf-8")

    assert "--vision" not in _args(services.strata_profile(cfg))
    assert not services.reads_pictures(cfg)


def test_shape_engine_picture_reader_is_used_when_run_config_names_it(tmp_path: Path) -> None:
    _engine(tmp_path, "0.1.75-x")  # a newer general engine is not the shape's
    shapes = tmp_path / "components" / "strata" / "components" / "shapes" / "q4_lite" / "engine"
    for version in ("0.1.73-x", "0.1.74-x"):
        (shapes / version).mkdir(parents=True)
        (shapes / version / "strata-vision").write_bytes(b"")
    cfg = _config(tmp_path)
    run = tmp_path / "install" / "strata-q4.json"
    data = json.loads(run.read_text(encoding="utf-8"))
    data["vision"]["exe"] = str(shapes / "0.1.73-x" / "strata-vision")  # named before an update
    run.write_text(json.dumps(data), encoding="utf-8")

    profile = services.strata_profile(cfg)
    vision = profile["vision"]
    assert isinstance(vision, dict)
    assert vision["exe"] == str(shapes / "0.1.74-x" / "strata-vision")


def test_shape_engine_gpu_picture_reader_is_kept_when_run_config_names_hip(tmp_path: Path) -> None:
    _engine(tmp_path, "0.1.73-x")
    shapes = tmp_path / "components" / "strata" / "components" / "shapes" / "q4_lite" / "engine"
    (shapes / "0.1.79-x").mkdir(parents=True)
    (shapes / "0.1.79-x" / "strata-vision").write_bytes(b"")
    (shapes / "0.1.79-x" / "strata-vision-hip").write_bytes(b"")
    cfg = _config(tmp_path, picture_reader="gpu")
    run = tmp_path / "install" / "strata-q4.json"
    data = json.loads(run.read_text(encoding="utf-8"))
    data["vision"]["exe"] = str(shapes / "0.1.79-x" / "strata-vision-hip")
    run.write_text(json.dumps(data), encoding="utf-8")

    profile = services.strata_profile(cfg)
    vision = profile["vision"]
    assert isinstance(vision, dict)
    assert vision["exe"] == str(shapes / "0.1.79-x" / "strata-vision-hip")
    assert vision["cpu_exe"] == str(shapes / "0.1.79-x" / "strata-vision")


@pytest.mark.parametrize("arg", ["--host=192.0.2.1", "--port=9000"])
def test_an_address_given_with_an_equals_sign_is_refused_too(tmp_path: Path, arg: str) -> None:
    cfg = _config(tmp_path)
    run = tmp_path / "install" / "strata-q4.json"
    data = json.loads(run.read_text(encoding="utf-8"))
    data["args"].append(arg)
    run.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(services.StrataSetupError, match=arg.split("=", maxsplit=1)[0]):
        services.strata_profile(cfg)


def test_a_fixed_expert_cache_needs_no_reserve(tmp_path: Path) -> None:
    cfg = _config(tmp_path, vram_reserve_mib=0)
    run = tmp_path / "install" / "strata-q4.json"
    data = json.loads(run.read_text(encoding="utf-8"))
    at = data["args"].index("--expert-cache")
    data["args"][at + 1] = "2000"
    run.write_text(json.dumps(data), encoding="utf-8")

    args = _args(services.strata_profile(cfg))

    assert args[args.index("--expert-cache") + 1] == "2000"


_VECTOR = [
    "--control-vector", "/strata/data/vector.gguf", "--control-vector-layer-range", "4", "44",
    "--cvec-mode", "project", "--cvec-dir", "per-layer",
]  # fmt: skip


def _strings(value: object) -> list[str]:
    """Return a profile's argument list as strings, or fail the test."""
    assert isinstance(value, list)
    return [str(item) for item in cast("list[object]", value)]


def _with_projection(tmp_path: Path, *, user_args: bool = False, on: bool = True) -> Config:
    """A config whose run config loads Strata's speed-projection vector, by hand or as user_args."""
    cfg = _config(tmp_path, speed_projection=on)
    (tmp_path / "vector.gguf").write_bytes(b"GGUF")
    vector = [str(tmp_path / "vector.gguf") if a == _VECTOR[1] else a for a in _VECTOR]
    path = cfg.strata.run_config
    data = json.loads(path.read_text(encoding="utf-8"))
    if user_args:
        data["user_args"] = vector
    else:
        data["args"] = [*data["args"], *vector]
    path.write_text(json.dumps(data), encoding="utf-8")
    return cfg


def test_the_speed_projection_is_on_by_default() -> None:
    assert StrataConfig().speed_projection is True


@pytest.mark.parametrize("user_args", [False, True])
def test_a_projection_the_run_config_loads_is_kept(tmp_path: Path, *, user_args: bool) -> None:
    profile = services.strata_profile(_with_projection(tmp_path, user_args=user_args))

    kept = _strings(profile["user_args"] if user_args else profile["args"])
    wanted = [_VECTOR[0], str(tmp_path / "vector.gguf"), *_VECTOR[2:]]
    at = kept.index(_VECTOR[0])
    assert kept[at : at + len(wanted)] == wanted  # whole and in order


@pytest.mark.parametrize("user_args", [False, True])
def test_turned_off_the_projection_is_left_out_whole(tmp_path: Path, *, user_args: bool) -> None:
    profile = services.strata_profile(_with_projection(tmp_path, user_args=user_args, on=False))

    every = {*_strings(profile["args"]), *_strings(profile.get("user_args", []))}
    flags = {"--control-vector", "--control-vector-layer-range", "--cvec-mode", "--cvec-dir"}
    assert not flags & every
    assert not {str(tmp_path / "vector.gguf"), "4", "44", "project", "per-layer"} & every
    assert "--vision" in _strings(profile["args"])  # nothing else goes


def test_a_vector_strata_writes_with_its_scale_is_found(tmp_path: Path) -> None:
    # Strata's setup writes the projection as `--control-vector-scaled FILE:1.0`; the file check
    # read the scale as part of the name, so every such run config was refused as missing a file.
    cfg = _config(tmp_path)
    vector = tmp_path / "v.gguf"
    vector.write_bytes(b"GGUF")
    path = cfg.strata.run_config
    data = json.loads(path.read_text(encoding="utf-8"))
    data["args"] = [*data["args"], "--control-vector-scaled", f"{vector}:1.0,{vector}:-0.5"]
    path.write_text(json.dumps(data), encoding="utf-8")

    args = _strings(services.strata_profile(cfg)["args"])

    assert f"{vector}:1.0,{vector}:-0.5" in args
    vector.unlink()
    with pytest.raises(services.StrataSetupError, match=r"missing: \S*v\.gguf;"):
        services.strata_profile(cfg)


def test_a_scaled_vector_in_both_option_lists_is_left_out_whole_when_off(tmp_path: Path) -> None:
    cfg = _config(tmp_path, speed_projection=False)
    (tmp_path / "v.gguf").write_bytes(b"GGUF")
    path = cfg.strata.run_config
    data = json.loads(path.read_text(encoding="utf-8"))
    scaled = ["--control-vector-scaled", str(tmp_path / "v.gguf"), "-0.5"]
    data["args"] = [*data["args"], *scaled]
    data["user_args"] = ["--threads", "8", *scaled, "--cvec-mode", "project"]
    path.write_text(json.dumps(data), encoding="utf-8")

    profile = services.strata_profile(cfg)

    assert _strings(profile["user_args"]) == ["--threads", "8"]
    every = _strings(profile["args"])
    assert "--control-vector-scaled" not in every
    assert not {str(tmp_path / "v.gguf"), "-0.5"} & set(every)
    assert "--vision" in every


def _relative_model(tmp_path: Path) -> Config:
    cfg = _config(tmp_path)
    run = tmp_path / "install" / "strata-q4.json"
    data = json.loads(run.read_text(encoding="utf-8"))
    at = data["args"].index("--native") + 1
    data["args"][at] = "models/q4.gguf"
    run.write_text(json.dumps(data), encoding="utf-8")
    return cfg


def test_a_run_config_with_a_relative_model_path_is_refused_everywhere(tmp_path: Path) -> None:
    # Every reader of the model (profile, unit, RAM guard, doctor) goes through the run config,
    # so one refusal there is the same answer for all of them.
    cfg = _relative_model(tmp_path)

    with pytest.raises(services.StrataSetupError, match=r"models/q4\.gguf"):
        services.read_run_config(cfg)
    with pytest.raises(services.StrataSetupError, match="full path"):
        services.strata_profile(cfg)
    with pytest.raises(services.StrataSetupError, match="full path"):
        services.strata_unit(cfg, tmp_path / "strata.env")


def test_the_strata_profile_and_its_folder_are_private(tmp_path: Path) -> None:
    path = services.write_strata_profile(_config(tmp_path))

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_a_profile_an_older_version_left_open_is_narrowed_and_keeps_its_time(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)
    path = services.write_strata_profile(cfg)
    path.chmod(0o644)
    path.parent.chmod(0o755)
    before = path.stat()

    services.write_strata_profile(cfg)

    after = path.stat()
    assert stat.S_IMODE(after.st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_the_model_log_is_made_private_before_the_server_writes_it(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    log = paths.strata_log_file()

    services.write_strata_profile(cfg)

    assert log.read_bytes() == b""
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    log.write_text("what it was asked\n", encoding="utf-8")
    log.chmod(0o644)  # a log the server made under an older version

    services.write_strata_profile(cfg)

    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert log.read_text(encoding="utf-8") == "what it was asked\n"
    assert json.loads(services.strata_profile_file().read_text(encoding="utf-8"))["log"] == str(log)


def test_unit_files_keep_the_usual_mode(tmp_path: Path) -> None:
    for unit in services.write_units(_config(tmp_path), tmp_path / "strata.env"):
        assert stat.S_IMODE(unit.stat().st_mode) == 0o644


def test_a_model_log_that_is_a_link_does_not_stop_setup(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A log the owner linked elsewhere worked before the log was made private: it still does.
    cfg = _config(tmp_path)
    elsewhere = tmp_path / "elsewhere.log"
    elsewhere.write_text("kept\n", encoding="utf-8")
    elsewhere.chmod(0o644)
    paths.strata_log_file().parent.mkdir(parents=True)
    paths.strata_log_file().symlink_to(elsewhere)

    with caplog.at_level(logging.WARNING):
        path = services.write_strata_profile(cfg)

    assert path.is_file()
    assert "could not be made private" in caplog.text
    assert not any(str(tmp_path) in logline.message(record) for record in caplog.records)
    assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o644


def test_the_voice_unit_may_hold_the_pinned_speech_model_in_memory() -> None:
    gib = 1 << 30
    lines = _lines(services.jarvis_unit(pinned=2 * gib + 1))

    assert "LimitMEMLOCK=infinity" in lines  # mlock needs the limit; 8 MiB by default
    assert "MemoryMax=7G" in lines  # the usual 4G, and room for the model's 2.0 GiB, rounded up


def test_the_voice_unit_locks_nothing_when_no_model_is_pinned() -> None:
    lines = _lines(services.jarvis_unit())

    assert "MemoryMax=4G" in lines
    assert not [line for line in lines if line.startswith("LimitMEMLOCK")]


def test_the_pinned_size_is_the_speech_models_when_the_pin_is_on(tmp_path: Path) -> None:
    model = tmp_path / "speech.gguf"
    model.write_bytes(b"x" * 1000)
    audio = AudioConfig(transcribe_engine="gguf", transcribe_model=str(model))

    assert pinned_bytes(audio) == 0
    assert pinned_bytes(audio.model_copy(update={"transcribe_pin": True})) == 1000
    gone = audio.model_copy(update={"transcribe_pin": True, "transcribe_model": str(model) + "x"})
    assert pinned_bytes(gone) == 0
