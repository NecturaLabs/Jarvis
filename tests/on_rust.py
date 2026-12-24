"""A pytest plugin that has the Rust agent work out the requests of every `Agent` a test makes.

`tools/rust_agent.py` drives it. `on_rust_differs.json` names the tests that do not hold there,
each with why.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import rust_agent

import jarvis.agent

# The engine that the agent has inside is meant to do some things differently, too.
DIFFERS = [Path(__file__).with_name(f"on_{what}_differs.json") for what in ("engine", "rust")]

jarvis.agent.Agent = rust_agent.Agent  # type: ignore[misc]  # ty: ignore[invalid-assignment] - before any test imports it


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - a plugin has no other way in
def _ends_programs():  # ruff: ignore[missing-return-annotation-for-private-function]
    yield
    rust_agent.ends_programs()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Keep this part's tests (`JARVIS_ENGINE_PART`, "1/4"), and expect the known differences."""
    part, _, parts = os.environ.get("JARVIS_ENGINE_PART", "0/1").partition("/")
    items[:] = items[int(part) :: int(parts)]
    if os.environ.get("JARVIS_ON_RUST_ALL"):
        return
    groups = [group for file in DIFFERS for group in json.loads(file.read_text(encoding="utf-8"))]
    known = {test: group["why"] for group in groups for test in group["tests"]}
    for item in items:
        if why := known.get(item.nodeid.removeprefix("tests/")):
            item.add_marker(pytest.mark.xfail(reason=why, strict=True))
