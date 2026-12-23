"""Runs the calculator's own tests with the Rust program at work.

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_calc_plugin
tests/test_calc.py`. A sum the program has no answer for fails the test, where Jarvis would go on in
Python. Whether anyone gave the numbers is Python's to say, so those tests meet no program. How many
sums the program answered is said at the end.
"""

from typing import TYPE_CHECKING, Never

import pytest
import test_calc
from rust_relay import Nowhere, Relay

from jarvis import calc
from jarvis_host import rustcalc

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jarvis.config import FormatConfig
    from jarvis.operations import Operation

ANSWERED: list[str] = []


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {len(ANSWERED)} sums")


@pytest.fixture(scope="session", name="sure")
def _sure(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Relay[Never]]:
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("rust"))
    yield relay
    relay.close()


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_calc(sure: Relay[Never], monkeypatch: pytest.MonkeyPatch) -> None:
    def never(expression: str) -> Never:
        pytest.fail(f"the program has no answer to {expression}")

    def work_out(expression: str) -> str:
        with monkeypatch.context() as without:
            without.setattr(calc, "evaluate", never)
            ANSWERED.append(expression)
            return rustcalc.worked_out(sure.program)(expression)

    def operations(config: FormatConfig | None = None) -> list[Operation]:
        return calc.operations(config, work_out=work_out)

    def within(seconds: float, expression: str) -> str:
        said = sure.program.call(
            rustcalc.NAME, {"expression": expression}, session="calculate", within=seconds
        )
        if not said:
            never(expression)
        return said["answer"]

    monkeypatch.setattr(test_calc, "evaluate", work_out)
    monkeypatch.setattr(test_calc, "operations", operations)
    monkeypatch.setattr(test_calc, "_within", within)
