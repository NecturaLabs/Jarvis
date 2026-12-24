#!/usr/bin/env python3
"""Run the tests of the Python agent with Rust in its place.

That is the engine (`tests/on_engine.py`), or with `--agent` the whole agent of the voice
(`tests/on_rust.py`). Every test file that makes an agent takes part; those of Jarvis Web, whose
requests take another road, and of the engine itself do not. The tests run in parts side by side. A
test that `tests/on_engine_differs.json` or `tests/on_rust_differs.json` names has to fail, all
others have to pass.

    cargo build --release --manifest-path host-rs/engine/Cargo.toml
    uv run python tools/engine_tests.py
    cargo build --release --manifest-path host-rs/agent/Cargo.toml --example stand
    uv run python tools/engine_tests.py --agent

Exit status: 0 all as expected, 1 not, 2 there is nothing to test, 3 the computer was too slow
to tell: the tests gave up waiting for it more than `MOST_GIVEN_UP` times.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = Path(__file__).resolve().parent.parent
MAKES_AN_AGENT = re.compile(
    r"\bAgent\b|\bfrom test_agent import\b|\bapp\.build\b"
    r"|\bfrom jarvis_host\.app import\b.*\bbuild\b"
)
ELSEWHERE = re.compile(r"test_(webchat|engine)|test_product_rules|test_guards")
AGENT = Path(os.environ.get("JARVIS_AGENT_STAND", ROOT / "host-rs/target/release/examples/stand"))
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


def _part(
    plugin: str, number: int, chosen: list[str], folder: Path
) -> subprocess.CompletedProcess[str]:
    paths = os.pathsep.join(str(ROOT / name) for name in ("tests", "tools"))
    more = {"PYTHONPATH": paths, "JARVIS_ENGINE_PART": f"{number}/{PARTS}"}
    more["JARVIS_AGENT_STAND"] = str(AGENT)
    return subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "-q", "-m", "not local"),
            *("-p", plugin, "-p", "no:cacheprovider", f"--basetemp={folder / str(number)}"),
            *chosen,
        ],
        cwd=ROOT,
        env={**os.environ, **SILENT, **more},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )


def _missing(plugin: str) -> str:
    """Return why there is nothing to test, or "" when there is."""
    if plugin == "on_rust":
        return "" if AGENT.is_file() else f"{AGENT} is not built"
    sys.path.insert(0, str(ROOT / "tests"))
    from webchat_engine import PROGRAM, problem  # ruff: ignore[import-outside-top-level] - a test helper, found on the path added here

    why = problem(PROGRAM)
    return f"{PROGRAM}: {why}" if why else ""


def main(argv: Sequence[str] | None = None) -> int:
    """Run the parts, print what is not as expected, and return the exit status."""
    parser = argparse.ArgumentParser(description="Run the tests of the Python agent on Rust.")
    parser.add_argument("--agent", action="store_true", help="on the agent of the voice")
    plugin = "on_rust" if parser.parse_args(argv).agent else "on_engine"
    if why := _missing(plugin):
        print(f"engine_tests: {why}", file=sys.stderr)
        return 2
    chosen = files()
    with tempfile.TemporaryDirectory(prefix="jet-") as folder, ThreadPoolExecutor(PARTS) as pool:
        done = list(
            pool.map(lambda number: _part(plugin, number, chosen, Path(folder)), range(PARTS))
        )
    given_up = 0
    for part in done:
        lines = part.stdout.splitlines()
        waited = [line for line in lines if line.startswith(f"{plugin}: ")]
        given_up += len(waited)
        print(part.stdout if part.returncode else "\n".join([*waited, lines[-1]]))
    if given_up > MOST_GIVEN_UP:
        print(f"engine_tests: gave up waiting {given_up} times, so nothing above is sure")
        return 3
    return int(any(part.returncode for part in done))


if __name__ == "__main__":
    sys.exit(main())
