"""The CI partitions cover the files of an unpartitioned test run, and whole runs take turns."""

import fcntl
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import run_tests


def test_partitions_never_lose_or_repeat_files(tmp_path: Path) -> None:
    files = [Path(f"test_{i}.py") for i in range(17)]
    for i, file in enumerate(files):
        (tmp_path / file).write_bytes(b"#" * i)
    assigned = []
    for index in (1, 2, 3):
        part = run_tests.partition_files(tmp_path, files, index, 3)
        assert part
        assert part == run_tests.partition_files(tmp_path, files[::-1], index, 3)
        assigned.extend(part)
    assert sorted(assigned) == [run_tests.Piece(file) for file in sorted(files)]


def test_a_file_that_is_not_there_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_here.py").write_text("def test_it():\n    pass\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as refused:
        run_tests.main(["tests/test_here.py", "tests/test_renamed.py"])
    assert refused.value.code == 2
    assert "no such test file: tests/test_renamed.py" in capsys.readouterr().err


def test_the_pieces_of_a_file_hold_each_of_its_tests_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    name = "tests/test_long.py"
    monkeypatch.setattr(run_tests, "PIECES", {name: 3})
    (tmp_path / "tests").mkdir()
    shutil.copy(Path(__file__).with_name("conftest.py"), tmp_path / "tests")
    (tmp_path / name).write_text(
        "import pathlib, pytest\n\n"
        # A set's order, and so which name a value gets, goes by the hash seed.
        "@pytest.mark.parametrize('n', {(str(n),) for n in range(10)})\n"
        "def test_n(n):\n    with open('ran', 'a') as ran:\n        ran.write(f'{n[0]} ')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parent))
    monkeypatch.chdir(tmp_path)

    pieces = [run_tests.partition_files(tmp_path, [Path(name)], i, 3) for i in (1, 2, 3)]
    assert all(pieces)
    assert run_tests.main(["--workers", "3"]) == 0, capfd.readouterr()
    assert sorted((tmp_path / "ran").read_text().split()) == [str(n) for n in range(10)]

    (tmp_path / "ran").unlink()
    assert run_tests.main(["--workers", "1"]) == 0  # one process has every piece
    assert sorted((tmp_path / "ran").read_text().split()) == [str(n) for n in range(10)]


def test_the_files_in_pieces_are_there() -> None:
    root = Path(__file__).parents[1]
    assert run_tests.PIECES
    assert all((root / name).is_file() for name in {*run_tests.PIECES, *run_tests.HEAVY_WEIGHTS})


@pytest.mark.parametrize(("index", "total"), [(0, 2), (3, 2), (1, 0), (1, 4)])
def test_invalid_or_empty_partitions_are_refused(index: int, total: int) -> None:
    with pytest.raises(ValueError, match="partition"):
        run_tests.partition_files(Path.cwd(), [Path(__file__)], index, total)


def test_coverage_requires_data_from_every_worker(tmp_path: Path) -> None:
    assert run_tests.combine_coverage(tmp_path, tmp_path, 2) != 0


def test_a_run_waits_for_the_one_before_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lock, began = tmp_path / "lock", threading.Event()

    def second() -> None:
        with run_tests.turn(lock):
            began.set()

    with run_tests.turn(lock):
        waiting = threading.Thread(target=second)
        waiting.start()
        assert not began.wait(0.3)
    waiting.join(10)
    assert began.is_set()
    assert capsys.readouterr().err == "run_tests: waiting for another test run to end.\n"


def test_checkouts_share_one_turn_whatever_their_temporary_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    taken: list[Path] = []
    real = run_tests.turn
    monkeypatch.setattr(run_tests, "turn", lambda lock: taken.append(lock) or real(lock))
    monkeypatch.setattr(run_tests, "_run_shard", lambda idx, _shard, _cfg: (idx, 0, 0.0, ""))
    (tmp_path / "tests").mkdir()
    for name in ("test_a.py", "test_b.py"):
        (tmp_path / "tests" / name).write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    for folder in ("one", "two"):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv("TMPDIR", str(tmp_path / folder))
        assert run_tests.main(["--workers", "2"]) == 0
    assert run_tests.main(["--workers", "2", "tests/test_a.py"]) == 0  # one process waits for none
    assert len(taken) == 2
    assert taken[0] == taken[1]


def test_the_folder_of_a_killed_run_goes_with_the_next_one(tmp_path: Path) -> None:
    left, foreign = tmp_path / "jrt-left", tmp_path / "jrt-foreign"
    (left / "s1" / "p").mkdir(parents=True)
    (left / run_tests.IN_USE).touch()
    foreign.mkdir()  # nothing says that a run made it

    with run_tests.run_folder(tmp_path) as (folder, _lock):
        assert folder.is_dir()
        assert not left.exists()

    assert not folder.exists()
    assert foreign.is_dir()


def test_a_folder_stays_while_its_run_lives(tmp_path: Path) -> None:
    with run_tests.run_folder(tmp_path) as (first, _lock), run_tests.run_folder(tmp_path):
        assert first.is_dir()


def test_a_folder_stays_while_a_shard_of_its_killed_run_lives(tmp_path: Path) -> None:
    left = tmp_path / "jrt-left"
    left.mkdir()
    with (left / run_tests.IN_USE).open("wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        shard = subprocess.Popen(
            [sys.executable, "-c", "input()"], stdin=subprocess.PIPE, pass_fds=(lock.fileno(),)
        )
    with run_tests.run_folder(tmp_path):
        assert left.is_dir()

    shard.communicate(b"\n", timeout=10)

    with run_tests.run_folder(tmp_path):
        assert not left.exists()


def test_a_shard_that_never_ends_is_ended_and_says_where_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(run_tests, "HANGS_AFTER_S", 3.0)
    (tmp_path / "tests").mkdir()
    test = tmp_path / "tests" / "test_a.py"
    test.write_text(
        "import atexit, time\n\n"
        "def lasts():\n    time.sleep(60)\n\n"
        "def test_a():\n    atexit.register(lasts)\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    assert run_tests.main(["--workers", "1", "tests/test_a.py"]) != 0
    said = capfd.readouterr()
    assert "1 passed" in said.out
    assert "in lasts" in said.out
    assert "ended after 3.0 s without an end of its own" in said.out
