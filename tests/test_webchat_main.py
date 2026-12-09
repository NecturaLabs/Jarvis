"""The web chat's command line: the command time, the stop that drains, the start that resumes."""

import signal
import sys
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from jarvis.webchat import __main__ as entry

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("seconds", ["0", "3601", "-5"])
def test_a_command_time_outside_one_second_to_an_hour_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seconds: str
) -> None:
    argv = ["jarvis-webchat", "--local", "--state-dir", str(tmp_path), "--command-seconds", seconds]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit):
        entry.main()


def test_a_stop_signal_drains_the_runs_and_then_stops_the_server() -> None:
    drained: list[float] = []
    stopped = threading.Event()
    chat = SimpleNamespace(drain=drained.append)
    site = SimpleNamespace(chat=chat)
    server = SimpleNamespace(shutdown=stopped.set)
    before = signal.getsignal(signal.SIGTERM)
    try:
        entry.drain_on_term(cast("Any", site), cast("Any", server))
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        assert stopped.wait(5)
        assert drained == [entry.DRAIN_S]
    finally:
        signal.signal(signal.SIGTERM, before)


def test_a_start_takes_up_the_runs_the_last_stop_set_aside(tmp_path: Path) -> None:
    asked: list[Path] = []

    def resume_runs(root: Path, _history: object, _alive: object) -> int:
        asked.append(root)
        return 2

    site = SimpleNamespace(chat=SimpleNamespace(resume_runs=resume_runs), auth_store=None)
    entry.resume_cut_runs(cast("Any", site), cast("Any", object()), tmp_path)
    assert asked == [tmp_path]
