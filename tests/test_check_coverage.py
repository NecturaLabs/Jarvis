"""tools/check_coverage.py: the security-sensitive files, the floor and the verdict."""

import subprocess
import sys
from pathlib import Path

import check_coverage as cc
import pytest

ROOT = Path(__file__).resolve().parent.parent
CODEOWNERS_SOURCE = [
    line.split()[0]
    for line in (ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8").splitlines()
    if line.startswith(cc.SOURCES)
]
PROGRAM = """\
def pick(flag):
    if flag:
        return 1
    return 2


pick(True)
"""


def _tree(root: Path, owners: str) -> None:
    (root / ".github").mkdir()
    (root / ".github" / "CODEOWNERS").write_text(owners, encoding="utf-8")
    package = root / "packages" / "jarvis" / "src" / "jarvis"
    (package / "web").mkdir(parents=True)
    for name in ("policy.py", "other.py", "web/page.py", "web/notes.md"):
        (package / name).write_text("", encoding="utf-8")


def test_the_listed_source_files_are_found_with_a_folder_meaning_every_python_file_in_it(
    tmp_path: Path,
) -> None:
    _tree(
        tmp_path,
        "# a comment\n"
        "*                                        @owner\n"
        "/.github/                                @owner\n"
        "/packages/jarvis/src/jarvis/policy.py    @owner  # why\n"
        "/packages/jarvis/src/jarvis/web/         @owner\n"
        "/packages/jarvis/src/jarvis/gone.py      @owner\n",
    )

    found = [file.relative_to(tmp_path).as_posix() for file in cc.security_files(tmp_path)]

    assert found == [
        "packages/jarvis/src/jarvis/policy.py",
        "packages/jarvis/src/jarvis/web/page.py",
    ]


def test_every_source_entry_of_the_real_codeowners_names_something_that_exists() -> None:
    assert CODEOWNERS_SOURCE
    assert all((ROOT / entry.lstrip("/")).exists() for entry in CODEOWNERS_SOURCE)
    assert len(cc.security_files()) >= len(CODEOWNERS_SOURCE)


def test_the_recorded_floor_is_a_percentage_above_zero() -> None:
    assert 0 < cc.floor() <= 100


def _measure(tmp_path: Path) -> tuple[Path, Path]:
    """Run PROGRAM under coverage in a process of its own; return its file and its data file."""
    program, data = tmp_path / "program.py", tmp_path / "measured"
    program.write_text(PROGRAM, encoding="utf-8")
    subprocess.run(
        [sys.executable, "-m", "coverage", "run", "--branch", f"--data-file={data}", str(program)],
        check=True,
        capture_output=True,
        cwd=tmp_path,
    )
    return program, data


@pytest.mark.parametrize(("floor", "status"), [(70.0, 0), (80.0, 1)])
def test_the_verdict_compares_branch_coverage_with_the_floor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    floor: float,
    status: int,
) -> None:
    program, data = _measure(tmp_path)
    monkeypatch.setattr(cc, "security_files", lambda: [program])
    monkeypatch.setattr(cc, "floor", lambda: floor)

    assert cc.main([f"--data-file={data}"]) == status

    captured = capsys.readouterr()
    assert "71.43 %" in captured.out + captured.err  # 5 of the 7 statements and branches ran
    assert ("meets" if status == 0 else "is below") in captured.out + captured.err


def test_a_listed_file_the_tests_never_loaded_counts_as_uncovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    program, data = _measure(tmp_path)
    unloaded = tmp_path / "unloaded.py"
    unloaded.write_text("x = 1\ny = 2\n", encoding="utf-8")
    monkeypatch.setattr(cc, "security_files", lambda: [program, unloaded])
    monkeypatch.setattr(cc, "floor", lambda: 80.0)

    assert cc.main([f"--data-file={data}"]) == 1

    assert "unloaded.py" in capsys.readouterr().out


def test_a_missing_data_file_is_a_usage_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as stop:
        cc.main([f"--data-file={tmp_path / 'absent'}"])

    assert stop.value.code == 2


def test_a_missing_floor_is_a_usage_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_floor() -> float:
        raise KeyError

    monkeypatch.setattr(cc, "floor", no_floor)

    with pytest.raises(SystemExit) as stop:
        cc.main([f"--data-file={tmp_path / 'absent'}"])

    assert stop.value.code == 2
