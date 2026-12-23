"""Runs the web tools' own tests with whole answers from the Rust program (`[tools] web_answers`).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_web_plugin
-p rust_web_answers_plugin tests/test_web_ops.py`. `rust_web_plugin` gives the program its network.
A call the program has no answer for fails the test, where Jarvis would go on in Python. How many it
answered is said at the end.
"""

import threading
from collections import Counter
from typing import TYPE_CHECKING, Any, override

import pytest

from jarvis_host.web.ops import WebOps
from jarvis_host.web.rustanswers import SEARCHES, RustWebOps

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.pictures import Picture
    from jarvis_host.web.found import Found

ANSWERED: Counter[str] = Counter()
# Tests that change or watch Python's own insides, and where the program is held to the same.
_IN_PYTHON = {
    "test_a_page_read_ahead_for_a_forgotten_conversation_is_not_kept": "test_web_answers_program",
    "test_a_result_number_opens_nothing_an_address_could_not": "test_web_answers_program",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        name = item.originalname if isinstance(item, pytest.Function) else item.name
        if (elsewhere := _IN_PYTHON.get(name)) is not None:
            item.add_marker(pytest.mark.skip(reason=f"Python's insides; for Rust: {elsewhere}"))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {dict(ANSWERED)}")


class SureOps(RustWebOps):
    """The program's answers, and never Python's."""

    @override
    def _said(
        self, name: str, args: dict[str, Any], seen: dict[int, Picture] | None = None
    ) -> dict[str, Any]:
        ANSWERED[name] += 1
        said = super()._said(name, args, seen)
        if said is None:
            pytest.fail(f"the program has no answer to {name}")
        return said


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_answers(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _rust_web: None
) -> None:
    def ops(config: Any, clients: Any, **more: Any) -> WebOps:  # ruff: ignore[any-type] - passed on
        made: Callable[..., WebOps] = SureOps if clients.tools is not None else WebOps
        return made(config, clients, **more)

    def read_ahead(_found: Found, _url: str = "") -> None:
        for thread in threading.enumerate():  # it ends once every page is read
            if thread.name == SEARCHES:
                thread.join(5)

    if hasattr(request.module, "_read_ahead"):
        monkeypatch.setattr(request.module, "_read_ahead", read_ahead)
    if hasattr(request.module, "WebOps"):
        monkeypatch.setattr(request.module, "WebOps", ops)
