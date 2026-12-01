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


def test_a_file_from_before_asking_became_the_default_keeps_acting_without_asking(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.toml"
    path.write_text("schema_version = 1\n[audio]\nspeech_speed = 1.1\n", encoding="utf-8")

    assert config.load(path).boundaries.bypass_consent is True


def test_a_file_without_a_schema_version_is_read_as_the_current_one(tmp_path: Path) -> None:
    # Every release wrote the key; a file without it was written by hand, and gets today's
    # defaults rather than the old one that acted without asking.
    path = tmp_path / "config.toml"
    path.write_text("[audio]\nspeech_speed = 1.1\n", encoding="utf-8")

    assert config.load(path).boundaries.bypass_consent is False
    assert config.pending_migration(path) is None


@pytest.mark.parametrize("written", [False, True])
def test_a_consent_the_owner_wrote_is_kept_by_the_migration(tmp_path: Path, written: bool) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        f"schema_version = 1\n[boundaries]\nbypass_consent = {str(written).lower()}\n",
        encoding="utf-8",
    )

    assert config.load(path).boundaries.bypass_consent is written


def test_a_current_file_without_the_key_asks_first(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f"schema_version = {config.SCHEMA_VERSION}\n", encoding="utf-8")

    assert config.load(path).boundaries.bypass_consent is False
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
    assert saved["boundaries"] == {"bypass_consent": True}
    assert "# mine" in path.read_text(encoding="utf-8")
    backup = config.backup_file(path, 1)
    assert backup.read_text(encoding="utf-8") == old
    assert backup.stat().st_mode & 0o777 == 0o600
    assert config.pending_migration(path) is None
    assert config.load(path) == cfg


def test_a_second_save_keeps_the_first_backup(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("schema_version = 1\n", encoding="utf-8")
    config.save(config.load(path), path)
    path.write_text("schema_version = 1\n[audio]\nspeech_speed = 1.2\n", encoding="utf-8")

    config.save(config.load(path), path)

    assert config.backup_file(path, 1).read_text(encoding="utf-8") == "schema_version = 1\n"


def test_a_retired_key_is_ignored_with_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_migrate, "_WARNED", set[str]())
    path = tmp_path / "config.toml"
    path.write_text(
        f"schema_version = {config.SCHEMA_VERSION}\n[model]\nmax_tokens = 200\n", encoding="utf-8"
    )

    config.load(path)
    config.load(path)

    assert caplog.text.count("model.max_tokens") == 1
