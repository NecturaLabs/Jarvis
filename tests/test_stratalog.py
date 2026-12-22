"""The model server's log is moved aside once it is large, while the model server writes to it."""

import logging
import os
import stat
from typing import TYPE_CHECKING

import pytest

from jarvis import paths
from jarvis.posixutil import flock_exclusive
from jarvis_host import stratalog

if TYPE_CHECKING:
    from pathlib import Path


def test_a_full_log_goes_to_todays_folder_and_its_writer_goes_on(tmp_path: Path) -> None:
    file, logs = tmp_path / "strata.log", tmp_path / "logs"
    writer = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)  # as Strata opens it
    os.write(writer, b"".join(b"line %04d\n" % n for n in range(100)))

    assert stratalog.move(file, logs, full=500) == 1000
    os.write(writer, b"after\n")
    os.close(writer)

    assert file.read_bytes() == b"after\n"
    (kept,) = logs.rglob("*-strata.log")
    assert kept.read_bytes() == b"".join(b"line %04d\n" % n for n in range(50, 100))
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600


def test_a_small_log_or_one_another_process_moves_is_left(tmp_path: Path) -> None:
    file, logs = tmp_path / "strata.log", tmp_path / "logs"
    file.write_bytes(b"x" * 1000)

    assert stratalog.move(file, logs, full=1000) == 0
    with file.open("rb") as other:
        flock_exclusive(other.fileno())
        assert stratalog.move(file, logs, full=10) == 0

    assert file.stat().st_size == 1000
    assert not logs.exists()


def test_a_link_in_its_place_is_never_emptied(tmp_path: Path) -> None:
    real = tmp_path / "mine.txt"
    real.write_bytes(b"x" * 1000)
    (tmp_path / "strata.log").symlink_to(real)

    with pytest.raises(OSError, match="symbolic links"):
        stratalog.move(tmp_path / "strata.log", tmp_path / "logs", full=10)

    assert real.stat().st_size == 1000


def test_the_log_is_moved_in_the_background_and_that_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    assert stratalog.move_when_full(full=10) is None  # there is none
    paths.strata_log_file().parent.mkdir(parents=True, exist_ok=True)
    paths.strata_log_file().write_bytes(b"x" * 100)

    mover = stratalog.move_when_full(full=10)
    assert mover is not None
    mover.join(10)

    assert stratalog.move_when_full(full=10) is None
    assert [getattr(r, "event", "") for r in caplog.records] == ["logs.model_log_moved"]


pytestmark = pytest.mark.usefixtures("host_namespace")
