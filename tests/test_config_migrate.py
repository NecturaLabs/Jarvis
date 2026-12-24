"""Config files from every past release load, and the next save writes them forward (C-03)."""

import tomllib
from pathlib import Path

import pytest

from jarvis import config, config_migrate

FIXTURES = Path(__file__).parent / "fixtures" / "config"


def test_every_past_schema_version_has_a_fixture_file() -> None:
    # A release that adds a migration step leaves a file of the version it replaces behind.
    kept = {path.name for path in FIXTURES.glob("v*.toml")}

    assert kept >= {f"v{version}.toml" for version in range(1, config.SCHEMA_VERSION)}


@pytest.mark.parametrize("fixture", sorted(FIXTURES.glob("v*.toml")), ids=lambda path: path.stem)
def test_a_config_written_by_a_past_release_loads(fixture: Path) -> None:
    raw = tomllib.loads(fixture.read_text(encoding="utf-8"))
    assert raw["schema_version"] < config.SCHEMA_VERSION

    cfg = config.load(fixture)

    assert cfg.schema_version == config.SCHEMA_VERSION


def test_the_schema_version_follows_the_steps() -> None:
    assert config.SCHEMA_VERSION == config_migrate.SCHEMA_VERSION == len(config_migrate.STEPS) + 1


def test_a_file_without_a_schema_version_is_read_as_the_current_one(tmp_path: Path) -> None:
    # Every release wrote the key; a file without it was written by hand, and gets today's
    # defaults.
    path = tmp_path / "config.toml"
    path.write_text("[audio]\nspeech_speed = 1.1\n", encoding="utf-8")

    assert config.load(path).audio.speech_speed == pytest.approx(1.1)
    assert config.pending_migration(path) is None


@pytest.mark.parametrize("version", ["99", '"2"', "0", "true", "1.5"])
def test_a_schema_version_this_release_cannot_read_is_refused(tmp_path: Path, version: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f"schema_version = {version}\n", encoding="utf-8")

    with pytest.raises(config.ConfigError, match="schema_version"):
        config.load(path)


def test_a_newer_file_says_how_to_recover(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f"schema_version = {config.SCHEMA_VERSION + 1}\n", encoding="utf-8")

    with pytest.raises(config.ConfigError, match="newer Jarvis"):
        config.load(path)


def test_pending_migration_says_what_the_next_save_writes(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("schema_version = 1\n", encoding="utf-8")

    done = config.pending_migration(path)

    assert done is not None
    assert done.found == 1
    assert any("bypass_consent" in note for note in done.notes)
    assert path.read_text(encoding="utf-8") == "schema_version = 1\n"  # nothing written


def test_saving_an_older_file_writes_it_forward_and_keeps_the_old_one(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    old = "# mine\nschema_version = 1\n[audio]\nspeech_speed = 1.1\n"
    path.write_text(old, encoding="utf-8")
    cfg = config.load(path)

    config.save(cfg, path, base=cfg)

    saved = tomllib.loads(path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == config.SCHEMA_VERSION
    assert "boundaries" not in saved  # the bypass step 1 wrote, step 2 took out again
    assert "# mine" in path.read_text(encoding="utf-8")
    backup = config.backup_file(path, 1)
    assert backup.read_text(encoding="utf-8") == old
    assert backup.stat().st_mode & 0o777 == 0o600
    assert config.pending_migration(path) is None
    assert config.load(path) == cfg


def test_a_file_from_schema_2_loses_every_asking_setting_with_a_note() -> None:
    raw: dict[str, object] = {
        "schema_version": 2,
        "audio": {"confirm_window_s": 8.0, "pc_audio_grant_s": 600.0, "speech_speed": 1.1},
        "boundaries": {
            "bypass_consent": True,
            "bypass_floor": "trifecta",
            "max_actions": 20,
            "classes": {"a": "confirm", "b": "strong", "c": "deny", "d": "safe"},
        },
    }

    done = config_migrate.migrate(raw)

    assert raw == {
        "schema_version": config.SCHEMA_VERSION,
        "audio": {"speech_speed": 1.1},
        "boundaries": {"max_actions": 20, "classes": {"c": "deny", "d": "safe"}},
    }
    assert done.found == 2
    assert done.notes == [
        "boundaries.bypass_consent removed: nothing asks before acting any more",
        "boundaries.bypass_floor removed: nothing asks before acting any more",
        "audio.confirm_window_s removed: nothing asks before acting any more",
        "audio.pc_audio_grant_s removed: nothing asks before acting any more",
        'boundaries.classes.a = "confirm" removed: it runs now',
        'boundaries.classes.b = "strong" removed: it runs now',
    ]


def test_a_file_from_schema_2_whose_sections_are_not_tables_is_left_for_the_loader() -> None:
    raw: dict[str, object] = {"schema_version": 2, "audio": 3, "boundaries": {"classes": "x"}}

    assert config_migrate.migrate(raw).notes == []
    assert raw["audio"] == 3


def test_a_class_that_is_not_a_string_is_left_for_the_loader() -> None:
    # Regression (security review): a hand-edited `x = ["confirm"]` raised TypeError in the
    # migration (a list cannot be looked up in a set) instead of the loader's own error.
    raw: dict[str, object] = {
        "schema_version": 2,
        "boundaries": {"classes": {"x": ["confirm"], "y": "strong"}},
    }

    done = config_migrate.migrate(raw)

    assert raw["boundaries"] == {"classes": {"x": ["confirm"]}}
    assert len(done.notes) == 1


def test_the_schema_2_fixture_loads_with_nothing_that_asks(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        (FIXTURES / "v2.toml").read_text(encoding="utf-8")
        + 'web_fetch = "confirm"\nreddit_search = "deny"\n',
        encoding="utf-8",
    )

    cfg = config.load(path)

    assert cfg.boundaries.classes == {"reddit_search": "deny"}
    pending = config.pending_migration(path)
    assert pending is not None
    assert 'boundaries.classes.web_fetch = "confirm" removed: it runs now' in pending.notes
    assert "audio.confirm_key_s removed: nothing asks before acting any more" in pending.notes


def test_a_second_save_keeps_the_first_backup(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("schema_version = 1\n", encoding="utf-8")
    config.save(config.load(path), path)
    path.write_text("schema_version = 1\n[audio]\nspeech_speed = 1.2\n", encoding="utf-8")

    config.save(config.load(path), path)

    assert config.backup_file(path, 1).read_text(encoding="utf-8") == "schema_version = 1\n"


@pytest.mark.parametrize(
    ("lines", "key"),
    [
        ("[model]\nmax_tokens = 200", "model.max_tokens"),
        ('[webchat]\nengine = "python"', "webchat.engine"),
        ('[webchat]\nengine_accounts = ["a@example.com"]', "webchat.engine_accounts"),
        ('[webchat]\nserver = "python"', "webchat.server"),
        ('[webchat]\nstart = "python"', "webchat.start"),
    ],
)
def test_a_retired_key_is_ignored_with_one_warning(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    lines: str,
    key: str,
) -> None:
    monkeypatch.setattr(config_migrate, "_WARNED", set[str]())
    path = tmp_path / "config.toml"
    path.write_text(f"schema_version = {config.SCHEMA_VERSION}\n{lines}\n", encoding="utf-8")

    config.load(path)
    config.load(path)

    assert caplog.text.count(f"{key} is no longer read; remove it") == 1


def test_a_file_with_every_setting_no_longer_read_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[chat]\nresume = false\nverbosity = "replies"\ntoolbar = false\nproject_line = false\n'
        'time_format = "24h"\nwhile_working = "queue"\nreply_text = "instant"\n'
        "ask_timeout_s = 60\nhistory_size = 5\nmax_steps = 7\n"
        "[audio]\npc_audio_cooldown_s = 1\n",
        encoding="utf-8",
    )

    assert config.load(path) == config.Config(chat=config.ChatConfig(max_steps=7))


@pytest.mark.parametrize(
    ("audio", "after", "note"),
    [
        (
            {"heard_cue": False, "cue_level": 3},
            {"acknowledge": "off", "cue_level": 3},
            'audio.heard_cue = false is now audio.acknowledge = "off"',
        ),
        (
            {"heard_cue": True},
            {},
            'audio.heard_cue removed: audio.acknowledge sets it ("spoken" by default)',
        ),
    ],
)
def test_a_file_from_schema_3_has_its_heard_cue_made_the_acknowledgement(
    audio: dict[str, object], after: dict[str, object], note: str
) -> None:
    raw: dict[str, object] = {"schema_version": 3, "audio": audio}

    done = config_migrate.migrate(raw)

    assert raw == {"schema_version": config.SCHEMA_VERSION, "audio": after}
    assert done.notes == [note]


def test_an_acknowledgement_already_set_is_kept_over_the_old_heard_cue() -> None:
    raw: dict[str, object] = {
        "schema_version": 3,
        "audio": {"heard_cue": False, "acknowledge": "sounds"},
    }

    config_migrate.migrate(raw)

    assert raw["audio"] == {"acknowledge": "sounds"}


def test_a_file_from_schema_3_without_the_heard_cue_is_left_as_it_was() -> None:
    raw: dict[str, object] = {"schema_version": 3, "audio": {"cue_level": 4}, "model": {}}

    assert config_migrate.migrate(raw).notes == []
    assert raw["audio"] == {"cue_level": 4}


def test_the_schema_3_fixture_loads_with_spoken_acknowledgements() -> None:
    cfg = config.load(FIXTURES / "v3.toml")

    assert cfg.audio.acknowledge == "spoken"
