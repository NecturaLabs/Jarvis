#!/usr/bin/env python3
# SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Run pytest across parallel worker processes with balanced sharding and optional coverage.

Without extra dependencies, this splits test files, and the tests of the slowest files (`PIECES`),
into size-balanced buckets across CPU cores,
runs each shard in its own process with audio cut, and combines per-shard coverage files into
the repository's `.coverage` database so `coverage report` and `tools/check_coverage.py` work
unchanged.

Runs of several shards take turns on a computer, whichever checkout they are started in: side by
side they are slower than one after the other, and they fill the disk's queue and the memory.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import operator
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

TESTS_DIR = Path("tests")
DEFAULT_MAX_WORKERS = 8
PYTEST_EMPTY_EXIT = 5
OK_EXITS = frozenset({0, PYTEST_EMPTY_EXIT})
MAX_SAFE_TMP_LEN = 32
FOLDER = "jrt-"
IN_USE = "in-use"  # in a run's folder: the file its run and their shards hold locked
# A shard takes some five minutes on GitHub's machines, whose job ends after fifteen.
HANGS_AFTER_S = 600.0
ENDS_WITHIN_S = 10.0
# Heavy suites whose runtime per byte exceeds average; weighting keeps shards balanced.
HEAVY_WEIGHTS = {
    "tests/test_product_rules.py": 8,
    "tests/test_guards.py": 3,
    "tests/test_control.py": 4,
    "tests/test_cli.py": 3,
    "tests/test_webchat_service.py": 3,
    "tests/test_voice_first_audio_tool.py": 3,
    "tests/test_install_programs.py": 125,
}
# Files that take longer than a shard should: their tests are shared among so many pieces.
PIECES = {"tests/test_install_programs.py": 8, "tests/test_webchat_auto_coding.py": 4}


@dataclass(frozen=True, slots=True, order=True)
class Piece:
    """A test file, or one of the equal parts of its tests (`number` starts at 1)."""

    path: Path
    number: int = 1
    of: int = 1


@dataclass(frozen=True, slots=True)
class _RunConfig:
    root: Path
    base_tmp: Path
    coverage: bool
    durations: int
    extra: tuple[str, ...]
    in_use: int


def _discover_files(root: Path, requested: Sequence[str]) -> list[Path]:
    """The files asked for, or all of them.

    Raises:
        ValueError: a file asked for is not there. Its tests would be left out unseen.
    """
    if missing := [name for name in requested if not (root / name).is_file()]:
        raise ValueError(f"no such test file: {', '.join(missing)}")
    if requested:
        return [Path(name) for name in requested]
    return sorted(p.relative_to(root) for p in (root / TESTS_DIR).glob("test_*.py"))


def _pieces(files: Sequence[Path]) -> list[Piece]:
    cut = ((path, PIECES.get(path.as_posix(), 1)) for path in files)
    return [Piece(path, number, of) for path, of in cut for number in range(1, of + 1)]


def _shard_pieces(root: Path, pieces: Sequence[Piece], workers: int) -> list[list[Piece]]:
    """Distribute pieces across `workers` buckets by weighted descending size (LPT scheduling)."""
    count = max(1, min(workers, len(pieces)))
    buckets: list[list[Piece]] = [[] for _ in range(count)]
    loads = [0] * count
    sized = sorted(
        (
            (
                p,
                max(1, (root / p.path).stat().st_size)
                * HEAVY_WEIGHTS.get(p.path.as_posix(), 1)
                // p.of,
            )
            for p in pieces
        ),
        key=lambda item: (-item[1], item[0]),
    )
    for piece, weight in sized:
        idx = min(range(count), key=lambda i: loads[i])
        buckets[idx].append(piece)
        loads[idx] += weight
    return [b for b in buckets if b]


def partition_files(root: Path, files: Sequence[Path], index: int, total: int) -> list[Piece]:
    """Select a one-based CI partition independently of the runner's CPU count.

    Raises:
        ValueError: a partition would be missing or empty.
    """
    pieces = _pieces(files)
    if not 1 <= index <= total <= len(pieces):
        raise ValueError(f"Invalid partition {index}/{total} for {len(files)} test files")
    return _shard_pieces(root, pieces, total)[index - 1]


def _short_temp_parent() -> Path:
    """Prefer a short temp root so Unix domain sockets in tests stay under the 107-byte limit."""
    current = Path(tempfile.gettempdir())
    fallback = Path(os.sep, "tmp")
    return fallback if len(str(current)) > MAX_SAFE_TMP_LEN and fallback.is_dir() else current


def _remove_left_folders(parent: Path) -> None:
    """Remove the folders of runs that were killed: a whole run's files can fill a small `/tmp`."""
    for lock in parent.glob(f"{FOLDER}*/{IN_USE}"):
        with contextlib.suppress(OSError), lock.open("rb") as held:  # locked, or another user's
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            shutil.rmtree(lock.parent, ignore_errors=True)


@contextlib.contextmanager
def run_folder(parent: Path) -> Generator[tuple[Path, int]]:
    """Make a run's folder and yield it with the lock that says it is in use; remove it after.

    The shards hold the lock too, so a folder is only free once the last of them is gone.
    """
    _remove_left_folders(parent)
    with tempfile.TemporaryDirectory(prefix=FOLDER, dir=parent) as name:
        folder = Path(name)
        with (folder / "new").open("wb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            (folder / "new").rename(folder / IN_USE)  # never there without its lock
            yield folder, held.fileno()


def _run_shard(idx: int, shard: Sequence[Piece], cfg: _RunConfig) -> tuple[int, int, float, str]:
    env = os.environ.copy()
    env["PIPEWIRE_REMOTE"] = "/nonexistent"
    env["PULSE_SERVER"] = "unix:/nonexistent"
    env["PYTHONFAULTHANDLER"] = "1"
    if any(piece.of > 1 for piece in shard):
        # Every process must give a test the same name, also one that is made from a set.
        env["PYTHONHASHSEED"] = "0"
    shard_tmp = cfg.base_tmp / f"s{idx}"
    shard_tmp.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(shard_tmp)
    cmd = [sys.executable, "-m"]
    if cfg.coverage:
        env["COVERAGE_FILE"] = str(cfg.base_tmp / f".coverage.{idx}")
        cmd.extend(["coverage", "run", "-m", "pytest"])
    else:
        cmd.append("pytest")
    cmd.extend(["-q", "-m", "not local", f"--basetemp={shard_tmp / 'p'}"])
    if cfg.durations > 0:
        cmd.append(f"--durations={cfg.durations}")
    cmd.extend(cfg.extra)
    cmd.extend(f"--piece={p.path.as_posix()}:{p.number}/{p.of}" for p in shard if p.of > 1)
    cmd.extend(dict.fromkeys(p.path.as_posix() for p in shard))

    started = time.monotonic()
    with subprocess.Popen(
        cmd,
        cwd=cfg.root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        pass_fds=(cfg.in_use,),
    ) as proc:
        said = _heard(proc)
    return idx, proc.returncode, time.monotonic() - started, said


def _heard(proc: subprocess.Popen[str]) -> str:
    """Return what a shard printed. One that never ends is ended, and shows where each thread was.

    A test has a time limit of its own (`pytest-timeout`), but not the end of the process.
    """
    try:
        return proc.communicate(timeout=HANGS_AFTER_S)[0]
    except subprocess.TimeoutExpired:
        proc.send_signal(signal.SIGABRT)  # `faulthandler` then prints the stacks
    try:
        said = proc.communicate(timeout=ENDS_WITHIN_S)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        said = proc.communicate()[0]
    return f"{said}\nrun_tests: ended after {HANGS_AFTER_S} s without an end of its own\n"


def _execute_shards(
    shards: Sequence[Sequence[Piece]], cfg: _RunConfig
) -> list[tuple[int, int, float, str]]:
    results: list[tuple[int, int, float, str]] = []
    with ThreadPoolExecutor(max_workers=len(shards)) as pool:
        futures = [
            pool.submit(_run_shard, idx, shard, cfg) for idx, shard in enumerate(shards, start=1)
        ]
        for fut in as_completed(futures):
            res = fut.result()
            results.append(res)
            idx, code, secs, _out = res
            status = "PASS" if code in OK_EXITS else f"FAIL({code})"
            count = len({piece.path for piece in shards[idx - 1]})
            print(
                f"[shard {idx}/{len(shards)}] {status} ({count} files, {secs:.1f}s)",
                file=sys.stderr,
                flush=True,
            )
    results.sort(key=operator.itemgetter(0))
    return results


def combine_coverage(root: Path, base_tmp: Path, workers: int) -> int:
    """Require one coverage file from every worker before combining the results."""
    cov_files = [base_tmp / f".coverage.{idx}" for idx in range(1, workers + 1)]
    for path in cov_files:
        if not path.is_file() or not path.stat().st_size:
            print(f"run_tests: missing coverage data in {path}", file=sys.stderr)
            return 1
    combine = subprocess.run(
        [sys.executable, "-W", "error", "-m", "coverage", "combine", "--keep", *cov_files],
        cwd=root,
        check=False,
    )
    if combine.returncode != 0:
        print("run_tests: coverage combine failed.", file=sys.stderr)
    return combine.returncode


@contextlib.contextmanager
def turn(lock: Path) -> Generator[None]:
    """Hold `lock`, once every run that has it is over. It ends with this process, too."""
    with lock.open("ab") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("run_tests: waiting for another test run to end.", file=sys.stderr, flush=True)
            fcntl.flock(held, fcntl.LOCK_EX)
        yield


def _turn_file() -> Path:
    """Return a file of this user that is the same whatever `TMPDIR` says."""
    folder = os.environ.get("XDG_RUNTIME_DIR")
    return Path(folder or os.sep + "tmp") / f"jarvis-tests-{os.getuid()}.lock"


def _default_workers() -> int:
    cpus = os.cpu_count() or 1
    if os.environ.get("CI"):
        return cpus
    return min(cpus, DEFAULT_MAX_WORKERS)


def main(argv: Sequence[str] | None = None) -> int:
    """Shard and run pytest, combining coverage when `--coverage` is passed."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--coverage", action="store_true", help="measure coverage and combine into .coverage"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=_default_workers(),
        help="number of parallel pytest worker processes",
    )
    parser.add_argument(
        "--durations",
        type=int,
        default=0,
        help="pass --durations=N to each shard (0 disables)",
    )
    parser.add_argument(
        "--partition",
        type=int,
        nargs=2,
        metavar=("INDEX", "TOTAL"),
        help="run one of TOTAL disjoint groups of tests (INDEX starts at 1)",
    )
    parser.add_argument("files", nargs="*", help="test files to run (default: all tests/test_*.py)")
    args, extra = parser.parse_known_args(argv)
    if extra and extra[0] == "--":
        extra = extra[1:]

    root = Path.cwd()
    try:
        files = _discover_files(root, args.files)
    except ValueError as exc:
        parser.error(str(exc))
    if not files:
        print("run_tests: no test files matched.", file=sys.stderr)
        return PYTEST_EMPTY_EXIT

    if args.partition:
        try:
            pieces = partition_files(root, files, *args.partition)
        except ValueError as exc:
            parser.error(str(exc))
    else:
        pieces = _pieces(files)
    shards = _shard_pieces(root, pieces, args.workers)
    if args.coverage and (root / ".coverage").exists():
        (root / ".coverage").unlink()

    with turn(_turn_file()) if len(shards) > 1 else contextlib.nullcontext():
        return _run(shards, root, args, extra)


def _run(
    shards: Sequence[Sequence[Piece]], root: Path, args: argparse.Namespace, extra: Sequence[str]
) -> int:
    started = time.monotonic()
    with run_folder(_short_temp_parent()) as (base_tmp, in_use):
        cfg = _RunConfig(
            root=root,
            base_tmp=base_tmp,
            coverage=args.coverage,
            durations=args.durations,
            extra=tuple(extra),
            in_use=in_use,
        )
        results = _execute_shards(shards, cfg)
        for idx, code, _secs, out in results:
            if code not in OK_EXITS or args.durations > 0:
                print(f"\n--- shard {idx} (exit {code}) ---")
                sys.stdout.write(out)
        if args.coverage and (cov_exit := combine_coverage(root, base_tmp, len(shards))) != 0:
            return cov_exit

    wall = time.monotonic() - started
    files = {piece.path for shard in shards for piece in shard}
    print(
        f"run_tests: {len(files)} files across {len(shards)} shards in {wall:.1f}s",
        file=sys.stderr,
    )
    failed = [r for r in results if r[1] not in OK_EXITS]
    if failed:
        return failed[0][1]
    return PYTEST_EMPTY_EXIT if all(r[1] == PYTEST_EMPTY_EXIT for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
