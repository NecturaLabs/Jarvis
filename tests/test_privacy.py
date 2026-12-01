"""Who can read what Jarvis keeps: the places that must be private, and the doctor's check."""

import stat
from typing import TYPE_CHECKING

import pytest

from jarvis import config, paths, privacy

if TYPE_CHECKING:
    from pathlib import Path


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def kept() -> dict[str, Path]:
    """Jarvis's folders and files as an older version left them: open to everyone."""
    folder, state = paths.config_dir(), paths.state_dir()
    folder.mkdir(parents=True)
    state.mkdir(parents=True)
    places = {
        "config folder": folder,
        "state folder": state,
        "config": folder / "config.toml",
        "profile": folder / "strata-profile.json",
        "voxtype": folder / "voxtype.toml",
        "log": paths.strata_log_file(),
    }
    for name, place in places.items():
        if name.endswith("folder"):
            place.chmod(0o755)
        else:
            place.write_text("x\n", encoding="utf-8")
            place.chmod(0o644)
    return places


def test_everything_an_older_version_left_open_is_found(kept: dict[str, Path]) -> None:
    assert privacy.open_to_others() == [
        kept["config folder"],
        kept["state folder"],
        kept["config"],
        kept["profile"],
        kept["voxtype"],
        kept["log"],
    ]


def test_private_places_are_not_listed(kept: dict[str, Path]) -> None:
    for place in kept.values():
        place.chmod(0o700 if place.is_dir() else 0o600)

    assert privacy.open_to_others() == []


def test_group_access_alone_is_found(kept: dict[str, Path]) -> None:
    for place in kept.values():
        place.chmod(0o700 if place.is_dir() else 0o600)
    kept["config"].chmod(0o640)

    assert privacy.open_to_others() == [kept["config"]]


@pytest.mark.usefixtures("kept")
def test_the_owners_own_skills_and_other_folders_in_the_config_folder_are_left_out() -> None:
    skills = paths.config_dir() / "skills"
    skills.mkdir()
    skills.chmod(0o755)
    (skills / "mine.md").write_text("x\n", encoding="utf-8")
    (skills / "mine.md").chmod(0o644)

    assert skills not in privacy.open_to_others()
    assert skills / "mine.md" not in privacy.open_to_others()


@pytest.mark.usefixtures("kept")
def test_a_link_in_the_config_folder_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.write_text("x\n", encoding="utf-8")
    outside.chmod(0o644)
    (paths.config_dir() / "linked.toml").symlink_to(outside)

    privacy.narrow()

    assert _mode(outside) == 0o644


def test_narrowing_takes_group_and_others_off_and_keeps_the_owners_access(
    kept: dict[str, Path],
) -> None:
    kept["config"].chmod(0o664)
    kept["profile"].chmod(0o755)

    narrowed = privacy.narrow()

    assert set(narrowed) == set(kept.values())
    assert _mode(kept["config"]) == 0o600
    assert _mode(kept["profile"]) == 0o700
    assert _mode(kept["config folder"]) == 0o700
    assert _mode(kept["state folder"]) == 0o700
    assert _mode(kept["log"]) == 0o600
    assert privacy.narrow() == []


def test_nothing_is_made_when_nothing_is_there() -> None:
    assert privacy.open_to_others() == []
    assert privacy.narrow() == []
    assert not paths.config_dir().exists()
    assert privacy.doctor_check()[0]


def test_the_doctor_check_names_what_is_open_and_the_command_that_fixes_it(
    kept: dict[str, Path],
) -> None:
    ok, what, fix = privacy.doctor_check()

    assert not ok
    for place in kept.values():
        assert str(place) in what
        assert str(place) in fix
    assert "0644" in what
    assert "0755" in what
    assert fix.startswith("chmod go-rwx ")
    assert all(_mode(place) in {0o644, 0o755} for place in kept.values())  # it only reads


def test_the_doctor_check_quotes_a_path_with_spaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "my config"))
    paths.config_dir().mkdir(parents=True)
    paths.config_dir().chmod(0o755)

    _ok, _what, fix = privacy.doctor_check()

    assert f"'{paths.config_dir()}'" in fix


def test_the_doctor_check_passes_for_what_a_save_writes() -> None:
    config.save(config.Config())

    assert privacy.doctor_check() == (
        True,
        "config folder, state folder and model log are private",
        "",
    )
