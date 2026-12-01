"""tools/release.py: the version bump, the dated changelog section and the release notes."""

import re
from typing import TYPE_CHECKING

import pytest
import release

if TYPE_CHECKING:
    from pathlib import Path

CHANGELOG = """\
# Changelog

Notable changes.

## [Unreleased]

### Added

- First thing
  that runs on.
- Second thing.

### Fixed

- A bug.

### Added

- Third thing, from another batch.

### Changed

- A change.

### Fixed

- Another bug.

## [0.1.0] - 2026-01-01

### Added

- Old thing.

[Unreleased]: https://github.com/Example/Repo/compare/v0.1.0...dev
[0.1.0]: https://github.com/Example/Repo/releases/tag/v0.1.0
"""
FIRST = (
    CHANGELOG.split("## [0.1.0]", maxsplit=1)[0]
    + "[Unreleased]: https://github.com/Example/Repo/commits/dev\n"
)
PYPROJECT = '[project]\nname = "jarvis"\nversion = "0.1.0"\ndescription = "x"\n'
LOCK = (
    'version = 1\n\n[[package]]\nname = "other"\nversion = "0.1.0"\n\n'
    '[[package]]\nname = "jarvis"\nversion = "0.1.0"\nsource = { editable = "." }\n'
)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG, encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    (tmp_path / "uv.lock").write_text(LOCK, encoding="utf-8")
    return tmp_path


def headings(text: str) -> list[str]:
    return re.findall(r"(?m)^#{2,3} .*$", text)


def test_duplicate_type_headings_become_one_each_in_keep_a_changelog_order() -> None:
    lines = CHANGELOG.split("\n")
    body = release.merge_types(
        lines[lines.index("### Added") : lines.index("## [0.1.0] - 2026-01-01")]
    )

    assert headings(body) == ["### Added", "### Changed", "### Fixed"]
    assert body.index("- First thing") < body.index("- Second thing.") < body.index("- Third thing")
    assert body.index("- A bug.") < body.index("- Another bug.")
    assert "- First thing\n  that runs on." in body


def test_an_unknown_heading_follows_the_known_types() -> None:
    body = release.merge_types(["### Notes", "", "- n", "### Fixed", "", "- f"])
    assert headings(body) == ["### Fixed", "### Notes"]


def test_text_before_the_first_heading_stays_first() -> None:
    body = release.merge_types(["", "Intro.", "", "### Added", "", "- a"])
    assert body.startswith("Intro.\n\n### Added")


def test_the_release_moves_unreleased_into_a_dated_section(tree: Path) -> None:
    notes = release.release(tree, "0.2.0", "2026-12-02", write=True)
    changelog = (tree / "CHANGELOG.md").read_text(encoding="utf-8")

    assert headings(changelog) == [
        "## [Unreleased]",
        "## [0.2.0] - 2026-12-02",
        "### Added",
        "### Changed",
        "### Fixed",
        "## [0.1.0] - 2026-01-01",
        "### Added",
    ]
    assert notes.startswith("### Added\n\n- First thing")
    assert "- Another bug.\n" in changelog
    assert "- Old thing." in changelog


def test_the_link_references_name_the_new_version(tree: Path) -> None:
    release.release(tree, "0.2.0", "2026-12-02", write=True)
    links = (tree / "CHANGELOG.md").read_text(encoding="utf-8").split("\n\n")[-1].splitlines()

    assert links == [
        "[Unreleased]: https://github.com/Example/Repo/compare/v0.2.0...dev",
        "[0.2.0]: https://github.com/Example/Repo/compare/v0.1.0...v0.2.0",
        "[0.1.0]: https://github.com/Example/Repo/releases/tag/v0.1.0",
    ]


def test_the_first_release_links_to_its_tag(tree: Path) -> None:
    (tree / "CHANGELOG.md").write_text(FIRST, encoding="utf-8")
    release.release(tree, "0.2.0", "2026-12-02", write=True)
    changelog = (tree / "CHANGELOG.md").read_text(encoding="utf-8")

    assert "[0.2.0]: https://github.com/Example/Repo/releases/tag/v0.2.0\n" in changelog
    assert "[Unreleased]: https://github.com/Example/Repo/compare/v0.2.0...dev\n" in changelog


def test_the_version_is_set_in_pyproject_and_for_the_jarvis_package_only(tree: Path) -> None:
    release.release(tree, "0.2.0", "2026-12-02", write=True)

    assert 'version = "0.2.0"\ndescription' in (tree / "pyproject.toml").read_text(encoding="utf-8")
    lock = (tree / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "other"\nversion = "0.1.0"' in lock
    assert 'name = "jarvis"\nversion = "0.2.0"' in lock


def test_a_dry_run_writes_nothing(tree: Path) -> None:
    before = {n: (tree / n).read_bytes() for n in ("CHANGELOG.md", "pyproject.toml", "uv.lock")}

    notes = release.release(tree, "0.2.0", "2026-12-02", write=False)

    assert "- First thing" in notes
    assert {n: (tree / n).read_bytes() for n in before} == before


def test_the_first_release_may_be_the_version_already_in_pyproject(tree: Path) -> None:
    (tree / "CHANGELOG.md").write_text(FIRST, encoding="utf-8")

    release.release(tree, "0.1.0", "2026-12-02", write=True)

    changelog = (tree / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [0.1.0] - 2026-12-02" in changelog
    assert 'version = "0.1.0"' in (tree / "pyproject.toml").read_text(encoding="utf-8")
    with pytest.raises(release.ReleaseError, match="not above"):
        release.release(tree, "0.1.0", "2026-12-03", write=True)


@pytest.mark.parametrize("version", ["0.1.0", "0.0.9", "1.0", "v1.0.0", "1.0.0-rc1", ""])
def test_a_version_that_is_not_above_the_current_one_is_refused(tree: Path, version: str) -> None:
    with pytest.raises(release.ReleaseError):
        release.release(tree, version, "2026-12-02", write=True)
    assert (tree / "pyproject.toml").read_text(encoding="utf-8") == PYPROJECT


def test_an_empty_unreleased_section_is_refused(tree: Path) -> None:
    release.release(tree, "0.2.0", "2026-12-02", write=True)
    with pytest.raises(release.ReleaseError, match="no entries"):
        release.release(tree, "0.3.0", "2026-12-09", write=True)


def test_a_missing_lock_entry_stops_the_release_before_anything_is_written(tree: Path) -> None:
    (tree / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    with pytest.raises(release.ReleaseError, match=r"uv\.lock"):
        release.release(tree, "0.2.0", "2026-12-02", write=True)
    assert (tree / "CHANGELOG.md").read_text(encoding="utf-8") == CHANGELOG
    assert (tree / "pyproject.toml").read_text(encoding="utf-8") == PYPROJECT


def test_the_command_prints_the_notes_and_the_tag_command_and_never_tags(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert release.main(["0.2.0", "--root", str(tree), "--date", "2026-12-02"]) == 0
    done = capsys.readouterr()

    assert done.out.startswith("### Added")
    assert 'git tag -s v0.2.0 -m "Jarvis 0.2.0"' in done.err
    assert "nothing is committed, tagged or pushed" in done.err


def test_a_dry_run_says_what_it_would_do_not_that_it_prepared_a_release(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert release.main(["0.2.0", "--root", str(tree), "--date", "2026-12-02", "--dry-run"]) == 0
    done = capsys.readouterr()

    assert done.out.startswith("### Added")
    assert "Dry run: nothing was written." in done.err
    assert "would set the version to 0.2.0" in done.err
    assert "## [0.2.0] - 2026-12-02" in done.err
    assert "is prepared" not in done.err
    assert "git tag" not in done.err


def test_the_command_refuses_with_a_reason_and_exit_1(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert release.main(["0.1.0", "--root", str(tree)]) == 1
    done = capsys.readouterr()
    assert not done.out
    assert "release: 0.1.0 is not above the current version 0.1.0" in done.err


def test_a_date_that_is_not_a_date_is_a_usage_error(tree: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        release.main(["0.2.0", "--root", str(tree), "--date", "tomorrow"])
    assert stopped.value.code == 2
