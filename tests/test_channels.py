"""Cooperation between the voice service, pause/unload, and restart-when-idle notes."""

import argparse
import contextlib
import signal
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, override

import pytest
import test_cli
from test_control import Loop, Mic, Model

from jarvis import paths
from jarvis_host import cli, control, modes
from jarvis_host.cli import run as cli_run

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis.config import Config

_cmd_run = test_cli._cmd_run


def _restart_recorder(done: list[bool]) -> Callable[..., bool]:
    def restart(**_kwargs: bool) -> bool:
        done.append(True)
        return True

    return restart


def _restart_refused(**_kwargs: bool) -> bool:
    return False


@contextlib.contextmanager
def _busy_then_free(looks: list[bool]) -> Generator[bool]:
    yield looks.pop(0) if looks else True


def test_a_pause_frees_the_model_only_once_a_request_has_ended() -> None:
    looks = [False, False, False]
    sleeps = 0
    model = Model()
    work: list[Callable[[], object]] = []

    def sleep(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        assert model.unloads == 0

    controls = control.Controls(
        Loop(),
        Mic(),
        model,
        background=work.append,
        nobody_answering=lambda: _busy_then_free(looks),
        sleep=sleep,
    )
    controls("pause")
    work.pop()()

    assert sleeps == 3
    assert model.unloads == 1


def test_the_unload_is_made_while_no_request_can_begin() -> None:
    held: list[bool] = []

    @contextlib.contextmanager
    def nobody() -> Generator[bool]:
        held.append(True)
        try:
            yield True
        finally:
            held.append(False)

    class Unloading(Model):
        @override
        def unload(self) -> bool:
            held.append(held[-1])  # still inside the lock when the server is asked
            return super().unload()

    work: list[Callable[[], object]] = []
    controls = control.Controls(
        Loop(), Mic(), Unloading(), background=work.append, nobody_answering=nobody
    )
    controls("pause")
    work.pop()()

    assert held == [True, True, False]


def test_a_request_that_holds_the_modes_lock_holds_the_unload_back() -> None:
    model = Model()
    work: list[Callable[[], object]] = []
    seen: list[int] = []
    answering = modes.Answering()

    def sleep(_seconds: float) -> None:
        seen.append(model.unloads)
        if len(seen) == 2:
            answering.__exit__()

    controls = control.Controls(Loop(), Mic(), model, background=work.append, sleep=sleep)
    with answering:
        controls("pause")
        work.pop()()

    assert seen == [0, 0]
    assert model.unloads == 1


def test_a_resume_while_a_request_runs_drops_the_waiting_unload() -> None:
    model, mic = Model(), Mic()
    work: list[Callable[[], object]] = []

    def sleep(_seconds: float) -> None:
        controls("resume")

    controls = control.Controls(
        Loop(),
        mic,
        model,
        background=work.append,
        nobody_answering=lambda: _busy_then_free([False] * 5),
        sleep=sleep,
    )
    controls("pause")
    work.pop(0)()

    assert model.unloads == 0


def test_a_pause_during_a_warm_up_neither_deadlocks_nor_holds_requests_off() -> None:
    """The unload and the warm-up take the model's turn before the modes' lock, both ways."""
    inside = threading.Event()
    release = threading.Event()
    model = Model()

    def prime() -> None:
        inside.set()
        release.wait(5)
        with modes.Answering():
            pass

    controls = control.Controls(Loop(), Mic(), model, prime=prime)
    controls.warm_at_start()
    assert inside.wait(5)
    controls("pause")
    threading.Event().wait(0.3)
    entered = threading.Event()

    def request() -> None:
        with modes.Answering():
            entered.set()

    threading.Thread(target=request, daemon=True).start()
    assert entered.wait(2)

    release.set()
    for _ in range(500):
        if model.unloads:
            break
        threading.Event().wait(0.01)

    assert model.unloads == 1


def test_the_voice_service_restarts_for_the_note_once_it_is_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restarts: list[bool] = []
    monkeypatch.setattr(cli_run, "restart_if_running", _restart_recorder(restarts))
    monkeypatch.setattr(cli_run, "PENDING_CHECK_S", 0.01)
    paths.restart_pending_file().parent.mkdir(parents=True, exist_ok=True)
    paths.restart_pending_file().write_text("x", encoding="utf-8")
    stop = threading.Event()
    busy = SimpleNamespace(state="think")
    watcher = threading.Thread(
        target=cli_run.restart_when_pending,
        args=(busy, stop),
    )
    watcher.start()
    try:
        threading.Event().wait(0.1)
        assert restarts == []
        busy.state = "idle"
        for _ in range(300):
            if restarts:
                break
            threading.Event().wait(0.01)
    finally:
        stop.set()
        watcher.join(5)

    assert restarts == [True]
    assert not paths.restart_pending_file().exists()


def test_the_voice_service_starts_its_watcher_for_the_restart_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[object] = []
    ready = threading.Event()

    def watcher(loop: object, stop: threading.Event) -> None:
        started.append(loop)
        assert not stop.is_set()
        ready.set()

    monkeypatch.setattr(cli_run, "restart_when_pending", watcher)

    def body(run: test_cli._Run, _stop: object) -> None:
        assert ready.wait(5)
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)

    _run, code = _cmd_run(monkeypatch, body)

    assert code == 0
    assert len(started) == 1


def test_a_note_left_before_the_start_is_dropped_before_the_config_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = paths.restart_pending_file()
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("x", encoding="utf-8")
    seen: list[bool] = []

    def load() -> Config:
        seen.append(note.exists())
        raise SystemExit(0)

    monkeypatch.setattr(cli_run, "_load_client", load)

    with pytest.raises(SystemExit):
        cli.cmd_run(argparse.Namespace())

    assert seen == [False]


def test_a_restart_for_the_note_is_not_blocking_and_the_note_goes_once_it_was_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, bool]] = []
    notes: list[bool] = []

    def restart(**kwargs: bool) -> bool:
        calls.append(kwargs)
        notes.append(paths.restart_pending_file().exists())
        return True

    monkeypatch.setattr(cli_run, "restart_if_running", restart)
    monkeypatch.setattr(cli_run, "PENDING_CHECK_S", 0.01)
    paths.restart_pending_file().parent.mkdir(parents=True, exist_ok=True)
    paths.restart_pending_file().write_text("x", encoding="utf-8")
    stop = threading.Event()
    watcher = threading.Thread(
        target=cli_run.restart_when_pending,
        args=(SimpleNamespace(state="idle"), stop),
    )
    watcher.start()
    for _ in range(300):
        if calls:
            break
        threading.Event().wait(0.01)
    stop.set()
    watcher.join(5)

    assert calls == [{"no_block": True}]
    assert notes == [True]
    assert not paths.restart_pending_file().exists()


def test_a_restart_that_was_refused_keeps_the_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_run, "restart_if_running", _restart_refused)
    monkeypatch.setattr(cli_run, "PENDING_CHECK_S", 0.01)
    paths.restart_pending_file().parent.mkdir(parents=True, exist_ok=True)
    paths.restart_pending_file().write_text("x", encoding="utf-8")
    stop = threading.Event()
    watcher = threading.Thread(
        target=cli_run.restart_when_pending,
        args=(SimpleNamespace(state="idle"), stop),
    )
    watcher.start()
    threading.Event().wait(0.1)
    stop.set()
    watcher.join(5)

    assert paths.restart_pending_file().exists()


def test_a_failure_in_the_watcher_is_logged_and_it_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    attempts: list[bool] = []

    def restart(**_k: bool) -> bool:
        attempts.append(True)
        raise OSError("systemctl is gone")

    monkeypatch.setattr(cli_run, "restart_if_running", restart)
    monkeypatch.setattr(cli_run, "PENDING_CHECK_S", 0.01)
    paths.restart_pending_file().parent.mkdir(parents=True, exist_ok=True)
    paths.restart_pending_file().write_text("x", encoding="utf-8")
    stop = threading.Event()
    watcher = threading.Thread(
        target=cli_run.restart_when_pending,
        args=(SimpleNamespace(state="idle"), stop),
    )
    watcher.start()
    for _ in range(300):
        if len(attempts) >= 2:
            break
        threading.Event().wait(0.01)
    stop.set()
    watcher.join(5)

    assert len(attempts) >= 2
    assert "systemctl is gone" in caplog.text
