#!/usr/bin/env python3
"""Run the tests of the Python agent with the Rust engine in its place (`tests/on_engine.py`).

Every test file that makes an agent takes part; those of Jarvis Web, whose requests take another
road, and of the engine itself do not. The tests run in parts side by side. A test that
`tests/on_engine_differs.json` names has to fail, all others have to pass.

    cargo build --release --manifest-path host-rs/engine/Cargo.toml
    uv run python tools/engine_tests.py

Exit status: 0 all as expected, 1 not, 2 there is no engine to test, 3 the computer was too slow
to tell: the tests gave up waiting for the engine more than `MOST_GIVEN_UP` times.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAKES_AN_AGENT = re.compile(
    r"\bAgent\b|\bfrom test_agent import\b|\bapp\.build\b"
    r"|\bfrom jarvis_host\.app import\b.*\bbuild\b"
)
ELSEWHERE = re.compile(r"test_(webchat|engine)|test_product_rules|test_guards")
PARTS = 4
MOST_GIVEN_UP = 5  # a few tests have the engine work on something of its own
SILENT = {"PIPEWIRE_REMOTE": "/nonexistent", "PULSE_SERVER": "unix:/nonexistent"}


def files() -> list[str]:
    """Return the test files that make an agent."""
    return [
        f"tests/{path.name}"
        for path in sorted((ROOT / "tests").glob("test_*.py"))
        if not ELSEWHERE.match(path.name) and MAKES_AN_AGENT.search(path.read_text("utf-8"))
    ]


def _part(number: int, chosen: list[str], folder: Path) -> subprocess.CompletedProcess[str]:
    paths = os.pathsep.join(str(ROOT / name) for name in ("tests", "tools"))
    more = {"PYTHONPATH": paths, "JARVIS_ENGINE_PART": f"{number}/{PARTS}"}
    return subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "-q", "-m", "not local"),
            *("-p", "on_engine", "-p", "no:cacheprovider", f"--basetemp={folder / str(number)}"),
            *chosen,
        ],
        cwd=ROOT,
        env={**os.environ, **SILENT, **more},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )


def main() -> int:
    """Run the parts, print what is not as expected, and return the exit status."""
    sys.path.insert(0, str(ROOT / "tests"))
    from webchat_engine import PROGRAM, problem  # ruff: ignore[import-outside-top-level] - a test helper, found on the path added here

    if why := problem(PROGRAM):
        print(f"engine_tests: {PROGRAM}: {why}", file=sys.stderr)
        return 2
    chosen = files()
    with tempfile.TemporaryDirectory(prefix="jet-") as folder, ThreadPoolExecutor(PARTS) as pool:
        done = list(pool.map(lambda number: _part(number, chosen, Path(folder)), range(PARTS)))
    given_up = 0
    for part in done:
        lines = part.stdout.splitlines()
        waited = [line for line in lines if line.startswith("on_engine: ")]
        given_up += len(waited)
        print(part.stdout if part.returncode else "\n".join([*waited, lines[-1]]))
    if given_up > MOST_GIVEN_UP:
        print(f"engine_tests: gave up waiting {given_up} times, so nothing above is sure")
        return 3
    return int(any(part.returncode for part in done))


if __name__ == "__main__":
    sys.exit(main())
