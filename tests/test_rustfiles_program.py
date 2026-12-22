# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The Rust program that hangs with a file of the user's (ADR 0080).

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`.
"""

from __future__ import annotations

import contextlib
import os
import signal
import time
from typing import TYPE_CHECKING

import httpx
import pytest
from rust_relay import RELAYED, Handled, Relay

from jarvis.config import FilesConfig
from jarvis.operations import UncertainOutcomeError
from jarvis_host.pc import rustfiles
from jarvis_host.pc.boundary import Boundary
from jarvis_host.pc.rustfiles import RustFiles

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")
ROUNDS = 8  # which of the two comes first, the late write or the program's end, is chance


@pytest.fixture
def relays(tmp_path: Path) -> Iterator[Callable[[], Relay[tuple[str, str]]]]:
    """Starts a program for each round: one that ends too often is given up."""
    made: list[Relay[tuple[str, str]]] = []
    with httpx.Client() as client:

        def new() -> Relay[tuple[str, str]]:
            folder = tmp_path / f"program{len(made)}"
            folder.mkdir()
            made.append(Relay(Handled(client), folder))
            return made[-1]

        yield new
        for relay in made:
            relay.close()


@pytest.mark.parametrize("mode", ["append", "replace", "create"])
def test_a_write_that_the_program_hangs_with_is_not_made_later(
    tmp_path: Path,
    relays: Callable[[], Relay[tuple[str, str]]],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.setattr(rustfiles, "WITHIN_S", 0.4)
    home = tmp_path / "me"
    home.mkdir()
    config = FilesConfig(read_roots=["~"], write_roots=["~"])
    boundary = Boundary.of(config, home, workspace=False)
    for number in range(ROUNDS):
        program = relays().program
        ops = RustFiles(boundary, program, max_chars=4000, part_chars=1000)
        file = home / f"{number}.md"
        if mode != "create":
            file.write_text("start\n", encoding="utf-8")
        bound = ops.bind_write({"path": str(file), "content": "line\n", "mode": mode})
        pid = program.pid

        os.kill(pid, signal.SIGSTOP)
        try:
            with pytest.raises(UncertainOutcomeError):
                ops.write_file(bound)
        finally:
            os.kill(pid, signal.SIGCONT)
        _wait_for_the_end(pid)

        assert sorted(path.name for path in home.iterdir() if "tmp" in path.name) == []
        found = file.read_text(encoding="utf-8") if file.exists() else None
        assert found == (None if mode == "create" else "start\n"), number


def _wait_for_the_end(pid: int) -> None:
    until = time.monotonic() + 20
    with contextlib.suppress(ProcessLookupError):
        while time.monotonic() < until:
            os.kill(pid, 0)
            time.sleep(0.01)
        pytest.fail("the program that hung did not end")
