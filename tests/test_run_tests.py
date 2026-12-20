"""The CI partitions cover the same files as an unpartitioned test run."""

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
    assert sorted(assigned) == sorted(files)


@pytest.mark.parametrize(("index", "total"), [(0, 2), (3, 2), (1, 0), (1, 4)])
def test_invalid_or_empty_partitions_are_refused(index: int, total: int) -> None:
    with pytest.raises(ValueError, match="partition"):
        run_tests.partition_files(Path.cwd(), [Path(__file__)], index, total)


def test_coverage_requires_data_from_every_worker(tmp_path: Path) -> None:
    assert run_tests.combine_coverage(tmp_path, tmp_path, 2) != 0
