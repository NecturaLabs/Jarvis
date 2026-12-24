"""`jarvisctl update` does with the checkout what the shared cases recorded.

`own-updates.json` has what an update does by itself, and `stopped-updates.json` what it does when
Ctrl+C or a stop of its service ends it.
"""

import json
import signal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import own_update_cases
import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

CASES = Path(__file__).resolve().parent.parent / "contracts" / "cases"
# Only the Rust program asks whether the environment is the one of a checkout that is up to date.
# Python's update goes next, so it stays as it was and is not put the cases where the answer is no.
ASKS = "{home}/bin/uv sync --locked --check"
RECORDED: dict[str, Any] = {
    name: json.loads((CASES / f"{name}.json").read_text(encoding="utf-8"))
    for name in ("own-updates", "stopped-updates")
}


@pytest.fixture
def ctrl_c_is_heard() -> Iterator[None]:
    """A shell has a job it puts behind it ignore Ctrl+C, and the suite may be such a job."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


@pytest.mark.usefixtures("ctrl_c_is_heard")
# Stopped with Ctrl+C, `subprocess.run` kills its program and goes on without collecting it.
@pytest.mark.filterwarnings(
    "ignore:.*Popen.__del__:pytest.PytestUnraisableExceptionWarning",
)
@pytest.mark.parametrize(
    ("name", "at"),
    [
        (name, at)
        for name, recorded in RECORDED.items()
        for at, case in enumerate(recorded["cases"])
        if "environment" not in case["about"] and "a uv that is gone" not in case["about"]
    ],
)
def test_an_update_does_as_recorded(
    name: str,
    at: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    case = RECORDED[name]["cases"][at]

    does = own_update_cases.answer(tmp_path, monkeypatch, capsys, case, RECORDED[name]["runs"])

    # What settings are refused for is not recorded: each language has a library's words there.
    recorded = dict(case["does"])
    if "calls" in recorded:
        recorded |= {"calls": [call for call in recorded["calls"] if call != ASKS]}
    assert {name: does[name] for name in recorded} == recorded
