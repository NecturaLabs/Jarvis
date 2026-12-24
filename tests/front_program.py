"""The built `jarvis-web`, for the tests that run the web server behind it."""

import os
from pathlib import Path

import pytest

from jarvis_host.webchat import program as web


def _find() -> Path | None:
    if named := os.environ.get("JARVIS_WEB_PROGRAM"):  # the CI job that builds it, never skipped
        return Path(named)
    return None if web.problem(web.BUILT) else web.BUILT


PROGRAM = _find()
needs_program = pytest.mark.skipif(
    PROGRAM is None, reason="jarvis-web is not built from these sources (host-rs/)"
)


def program() -> Path:
    """Return the program's path, in a test marked `needs_program`."""
    if PROGRAM is None:
        pytest.fail("jarvis-web is not built: cargo build --release in host-rs/")
    return PROGRAM
