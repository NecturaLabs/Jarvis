"""`jarvis-tools` at work for whatever a test builds, in place of the one the settings name.

It needs the test build: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed`.
Without it such a test is skipped. The fixture is `with_tools` in `conftest.py`.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis_host import toolprogram

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


@contextmanager
def at_work(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Have every tool go to one test build, which reaches no network."""
    if not RELAYED:
        pytest.skip("needs the program's test build")
    relay = Relay(Nowhere(), folder)
    monkeypatch.setattr(toolprogram, "shared", lambda _path, _use="": relay.program)
    try:
        yield
    finally:
        relay.close()
