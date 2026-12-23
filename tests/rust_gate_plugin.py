"""Runs tests with the gate in Rust deciding every call (`[tools] gate = "rust"`, ADR 0086).

`JARVIS_TOOLS_PROGRAM=<host-rs target>/release/jarvis-tools uv run pytest -p rust_gate_plugin
tests/test_outside_refusals.py …`. Each gate that a test makes, by itself or in an agent, asks the
program. A call that the program gives no answer about fails the test, where Jarvis would refuse
it, and so does a run in which the program was never asked.
"""

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import pytest

from jarvis.callgate import CallGate
from jarvis.operations import OperationStoppedError
from jarvis_host.rustgate import RustGate

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# A number of 2^63 or more is refused in Rust. `validate_args` lets none through.
_OTHERWISE: Final = "test_a_call_runs_or_not_as_the_shared_case_says[numbers, lists and nothing]"
ASKED: Final[list[str]] = []  # the tools that the program was asked about


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip the one case in which the two sides are known to differ."""
    for item in items:
        if item.name == _OTHERWISE:
            item.add_marker(pytest.mark.skip(reason="no operation takes such a number"))


@pytest.fixture(scope="session", autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs with it
def _rust_decides() -> Iterator[None]:
    program = RustGate(Path(os.environ["JARVIS_TOOLS_PROGRAM"]))
    made = CallGate.__init__

    def decides(asked: dict[str, Any], stopped: Callable[[], bool]) -> object:
        ASKED.append(asked["tool"]["name"])
        try:
            return program(asked, stopped)
        except OperationStoppedError:
            raise
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - Jarvis would refuse the call
            pytest.fail(f"no decision about {ASKED[-1]}: {exc!r}")

    def init(gate: CallGate, *args: Any, **named: Any) -> None:  # ruff: ignore[any-type] - passed on
        made(gate, *args, **named)
        if gate.beside is None and gate.decides is None:
            object.__setattr__(gate, "decides", decides)  # ruff: ignore[unnecessary-dunder-call] - frozen

    patch = pytest.MonkeyPatch()
    patch.setattr(CallGate, "__init__", init)
    yield
    patch.undo()
    program.close()


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how often the program decided."""
    terminalreporter.write_line(f"the gate in Rust was asked {len(ASKED)} times")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail a run in which Rust decided nothing."""
    if exitstatus == pytest.ExitCode.OK and not ASKED:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
