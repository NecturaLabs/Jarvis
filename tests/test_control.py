"""The control socket and commands: `jarvisctl status`, `pause`, `resume` and `hush` (#22)."""

import json
import os
import socket
import stat
import struct
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, override

import httpx
import numpy as np
import pytest
from waiting import wait_until

from jarvis import statusbell
from jarvis.audit import AuditLog
from jarvis.config import Config, ModelConfig
from jarvis.model import StrataModel
from jarvis.operations import Lyric, OperationError, OperationStoppedError, Sound
from jarvis_host import announce, cli, control, voice
from jarvis_host.audio import FRAME, AudioError, MicPausedError, PausableMic
from jarvis_host.cli import status as cli_status
from jarvis_host.mutes import Mutes, PcMute, Saved
from jarvis_host.sing import handover
from jarvis_host.sing.handover import SongQueue

if TYPE_CHECKING:
    from numpy.typing import NDArray

WAIT_S = 5.0
FRAME_DATA = np.zeros(FRAME, dtype=np.int16)


@pytest.mark.parametrize(
    ("loop", "paused", "model", "shown"),
    [
        ("idle", False, "loaded", "idle"),
        ("idle", False, "unloaded", "idle"),
        ("capture", False, "loaded", "listening"),
        ("follow-up", False, "loaded", "listening"),
        ("transcribe", False, "loaded", "thinking"),
        ("think", False, "loading", "thinking"),
        ("speak", False, "loaded", "speaking"),
        ("idle", True, "loaded", "paused"),
        ("speak", True, None, "paused"),
        ("idle", False, None, "unavailable"),
        ("idle", False, "failed", "unavailable"),
        ("idle", False, "loading", "model loading"),
        ("no-mic", False, "loaded", "unavailable"),
        ("no-mic", True, "loaded", "paused"),
    ],
)
def test_the_public_state_is_one_of_the_bars_states(
    loop: str, *, paused: bool, model: str | None, shown: str
) -> None:
    state = control.public_state(loop, paused=paused, model=model)

    assert state == shown
    assert state in control.STATES


def test_the_socket_lives_in_the_users_runtime_folder() -> None:
    assert (
        control.socket_path()
        == Path(os.environ["XDG_RUNTIME_DIR"]) / "jarvis-host" / "control.sock"
    )


@pytest.fixture
def served() -> Iterator[tuple[control.ControlServer, list[str]]]:
    seen: list[str] = []

    def handler(command: str) -> dict[str, object]:
        seen.append(command)
        return {"state": "idle"}

    server = control.ControlServer(handler)
    server.start()
    try:
        yield server, seen
    finally:
        server.close()


def _raw(path: Path, data: bytes) -> dict[str, object]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(WAIT_S)
        conn.connect(str(path))
        conn.sendall(data)
        reply = b""
        while not reply.endswith(b"\n"):
            chunk = conn.recv(4096)
            if not chunk:
                break
            reply += chunk
    return json.loads(reply)


def test_a_command_gets_the_handlers_answer(
    served: tuple[control.ControlServer, list[str]],
) -> None:
    server, seen = served

    reply = control.send("status", server.path)

    assert reply == {"ok": True, "state": "idle"}
    assert seen == ["status"]


def test_only_the_owner_can_reach_the_socket(
    served: tuple[control.ControlServer, list[str]],
) -> None:
    server, _ = served

    assert stat.S_IMODE(server.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(server.path.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b'{"command": "shutdown"}\n', "unknown command 'shutdown'"),
        (b'{"command": "apply", "setting": "x"}\n', "unknown command 'apply'"),
        (b"not json\n", "send one JSON line with a command"),
        (b'{"command": 3}\n', "send one JSON line with a command"),
        (b'{"command": "status", "pad": "' + b"x" * 2000 + b'"}\n', "send one JSON line"),
    ],
)
def test_anything_but_a_known_command_is_refused_without_running(
    served: tuple[control.ControlServer, list[str]], data: bytes, error: str
) -> None:
    server, seen = served

    reply = _raw(server.path, data)

    assert reply["ok"] is False
    assert str(reply["error"]).startswith(error)
    assert seen == []


def test_a_failing_command_answers_with_an_error_and_keeps_serving() -> None:
    def handler(command: str) -> dict[str, object]:
        if command == "pause":
            msg = "boom"
            raise RuntimeError(msg)
        return {}

    server = control.ControlServer(handler)
    server.start()
    try:
        assert control.send("pause", server.path) == {
            "ok": False,
            "error": "pause failed; see the log",
        }
        assert control.send("status", server.path) == {"ok": True}
    finally:
        server.close()


def test_a_second_jarvis_does_not_take_over_the_socket(
    served: tuple[control.ControlServer, list[str]],
) -> None:
    server, _ = served
    second = control.ControlServer(lambda _c: {})

    with pytest.raises(OSError, match="already serving"):
        second.start()
    assert control.send("status", server.path) == {"ok": True, "state": "idle"}


def test_a_stale_socket_left_by_a_crash_is_replaced() -> None:
    path = control.socket_path()
    path.parent.mkdir(mode=0o700, parents=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as dead:
        dead.bind(str(path))  # bound, never listening: what a killed run leaves behind
    server = control.ControlServer(lambda _c: {"state": "idle"})

    server.start()
    try:
        assert control.send("status") == {"ok": True, "state": "idle"}
    finally:
        server.close()
    assert not path.exists()


def test_nothing_running_answers_none() -> None:
    assert control.send("status") is None


@dataclass
class Loop:
    state: str = "idle"
    hushes: int = 0

    def hush(self) -> None:
        self.hushes += 1


@dataclass
class Mic:
    paused: bool = False

    def pause(self) -> bool:
        changed, self.paused = not self.paused, True
        return changed

    def resume(self) -> bool:
        changed, self.paused = self.paused, False
        return changed


@dataclass
class Model:
    state: str | None = "loaded"
    unloads: int = 0
    warms: int = 0
    missing: bool = False

    def status(self) -> str | None:
        return self.state

    def file_missing(self) -> bool:
        return self.missing

    def unload(self) -> bool:
        self.unloads += 1
        return True

    def warm(self, *, keep_going: Callable[[], bool] = lambda: True) -> bool:
        self.warms += 1
        self.wanted = keep_going
        return True

    wanted: Callable[[], bool] = lambda: True
    loads: int = 0

    def is_loaded(self) -> bool | None:
        return None if self.state is None else self.state == "loaded"

    def load(self) -> bool:
        self.loads += 1
        return True


@dataclass
class Later:
    """Holds background work until the test runs it."""

    work: list[Callable[[], object]] = field(default_factory=list[Callable[[], object]])

    def __call__(self, work: Callable[[], object]) -> None:
        self.work.append(work)

    def run(self) -> None:
        work, self.work = self.work, []
        for item in work:
            item()


def test_status_reports_the_loop_the_pause_and_the_model() -> None:
    controls = control.Controls(Loop("speak"), Mic(), Model("loaded"))

    assert controls("status") == {
        "state": "speaking",
        "paused": False,
        "model": "loaded",
        "profile": "live",
        "mode": "normal",
    }


def test_an_unreachable_model_server_shows_unavailable() -> None:
    controls = control.Controls(Loop(), Mic(), Model(None))

    assert controls("status") == {
        "state": "unavailable",
        "paused": False,
        "model": "unreachable",
        "profile": "live",
        "mode": "normal",
    }


def test_a_model_server_down_for_a_missing_model_file_says_so() -> None:
    # The model's drive not mounted: systemd skips Strata, whose model file is not there.
    controls = control.Controls(Loop(), Mic(), Model(None, missing=True))

    assert controls("status") == {
        "state": "unavailable",
        "paused": False,
        "model": "missing",
        "profile": "live",
        "mode": "normal",
    }


def test_a_missing_model_file_does_not_matter_while_the_server_answers() -> None:
    controls = control.Controls(Loop(), Mic(), Model("loaded", missing=True))

    assert controls("status")["model"] == "loaded"


@pytest.mark.parametrize(("state", "warms"), [("failed", 1), ("loaded", 0), ("unloaded", 0)])
def test_after_a_suspend_the_model_is_loaded_again_only_if_its_load_failed(
    state: str, warms: int
) -> None:
    # An unloaded model stays unloaded: `jarvisctl unload` before a game, or the idle unload.
    model, later = Model(state), Later()
    controls = control.Controls(Loop(), Mic(), model, background=later)

    controls.after_sleep()

    assert model.warms == 0  # in the background, not on the voice loop's thread
    later.run()
    assert model.warms == warms


def test_after_a_suspend_a_paused_jarvis_leaves_the_model_alone() -> None:
    model, later = Model("failed"), Later()
    controls = control.Controls(Loop(), Mic(paused=True), model, background=later)

    controls.after_sleep()
    later.run()

    assert model.warms == 0


def test_a_pause_while_waiting_for_the_microphone_frees_the_model_at_once() -> None:
    def sleep(_seconds: float) -> None:
        pytest.fail("no request is in flight while the microphone is gone")

    model, later = Model(), Later()
    controls = control.Controls(Loop("no-mic"), Mic(), model, background=later, sleep=sleep)
    controls("pause")
    later.run()

    assert model.unloads == 1


def test_pause_hushes_lets_go_of_the_mic_and_then_frees_the_model() -> None:
    loop, mic, model, later = Loop(), Mic(), Model(), Later()
    controls = control.Controls(loop, mic, model, background=later)

    assert controls("pause") == {"paused": True, "changed": True}
    assert loop.hushes == 1
    assert mic.paused
    assert model.unloads == 0  # in the background, not on the socket's thread
    later.run()
    assert model.unloads == 1
    assert controls("status")["state"] == "paused"


def test_a_second_pause_changes_nothing() -> None:
    model, later = Model(), Later()
    controls = control.Controls(Loop(), Mic(), model, background=later)
    controls("pause")
    later.run()

    assert controls("pause") == {"paused": True, "changed": False}
    later.run()
    assert model.unloads == 1


def test_the_model_is_freed_only_once_the_request_in_flight_ends() -> None:
    loop, model, later = Loop("think"), Model(), Later()
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds
        if now[0] >= 1.0:
            loop.state = "idle"

    controls = control.Controls(
        loop, Mic(), model, background=later, clock=lambda: now[0], sleep=sleep
    )
    controls("pause")
    later.run()

    assert model.unloads == 1
    assert now[0] >= 1.0


def test_resume_before_the_unload_keeps_the_model_and_warms_it() -> None:
    mic, model, later = Mic(), Model(), Later()
    controls = control.Controls(Loop(), mic, model, background=later)
    controls("pause")

    assert controls("resume") == {"paused": False, "changed": True}
    later.run()
    assert model.unloads == 0
    assert model.warms == 1
    assert not mic.paused


def test_resume_when_not_paused_changes_nothing() -> None:
    model, later = Model(), Later()
    controls = control.Controls(Loop(), Mic(), model, background=later)

    assert controls("resume") == {"paused": False, "changed": False}
    later.run()
    assert model.warms == 0


def test_hush_only_hushes() -> None:
    loop, mic = Loop("speak"), Mic()
    controls = control.Controls(loop, mic, Model())

    assert controls("hush") == {}
    assert loop.hushes == 1
    assert not mic.paused


class Capture:
    """A capture process stand-in: frames flow from start to stop, like `Microphone`."""

    def __init__(self) -> None:
        super().__init__()
        self.starts = 0
        self.stops = 0
        self._ended = threading.Event()
        self._started = threading.Event()

    @property
    def pid(self) -> int | None:
        return self.starts if not self._ended.is_set() else None

    def start(self) -> None:
        self.starts += 1
        self._ended = threading.Event()
        self._started.set()

    def stop(self) -> None:
        self.stops += 1
        self._ended.set()

    def end(self) -> None:
        """End on its own, the way `pw-record` does when PipeWire restarts."""
        self._ended.set()

    def drain(self) -> None:
        pass

    def frames(self) -> Iterator[NDArray[np.int16]]:
        # Like `Microphone`, a reader follows the capture running now, so one opened before a
        # quick pause and resume would read on from the new capture by itself.
        pause = threading.Event()
        while not self._ended.is_set():
            pause.wait(0.002)
            yield FRAME_DATA
        msg = "the microphone stream ended"
        raise AudioError(msg)


def test_a_reader_open_at_a_pause_ends_with_mic_paused() -> None:
    capture = Capture()
    mic = PausableMic(capture)
    mic.start()
    reader = mic.frames()
    next(reader)

    assert mic.pause()
    with pytest.raises(MicPausedError):
        next(reader)
    assert capture.stops == 1
    assert mic.paused


def test_a_reader_open_across_a_quick_pause_and_resume_still_ends() -> None:
    mic = PausableMic(Capture())
    mic.start()
    reader = mic.frames()
    next(reader)
    mic.pause()
    mic.resume()

    with pytest.raises(MicPausedError):
        next(reader)
    assert next(mic.frames()) is FRAME_DATA


def test_a_reader_opened_while_paused_ends_at_once() -> None:
    # A request that would start listening after the pause must not wait and then take
    # whatever is said after resume as a request.
    mic = PausableMic(Capture())
    mic.start()
    mic.pause()

    with pytest.raises(MicPausedError):
        next(mic.frames())


def test_the_loop_waits_for_resume_then_reads_the_reopened_microphone() -> None:
    capture = Capture()
    mic = PausableMic(capture)
    mic.start()
    mic.pause()
    got = threading.Event()

    def wait_then_read() -> None:
        mic.wait_resumed()
        next(mic.frames())
        got.set()

    threading.Thread(target=wait_then_read, daemon=True).start()

    assert not got.wait(0.1)
    assert mic.resume()
    assert got.wait(WAIT_S)
    assert capture.starts == 2
    assert not mic.paused


def test_stop_ends_a_wait_for_resume_and_then_every_reader() -> None:
    mic = PausableMic(Capture())
    mic.start()
    mic.pause()
    done = threading.Event()

    def wait() -> None:
        mic.wait_resumed()
        done.set()

    threading.Thread(target=wait, daemon=True).start()
    mic.stop()

    assert done.wait(WAIT_S)
    with pytest.raises(AudioError) as error:
        next(mic.frames())
    assert not isinstance(error.value, MicPausedError)
    assert not mic.resume()


class Broken(Capture):
    """A capture whose tool cannot be started (PipeWire's `pw-record` missing, say)."""

    @override
    def start(self) -> None:
        self.starts += 1
        self.end()  # like `Microphone`: a capture that never started has ended
        msg = "could not start pw-record"
        raise AudioError(msg)


@dataclass
class Waits:
    """Records each wait a recovery asks for, without waiting; `stop_at` answers 'stopped'."""

    seconds: list[float] = field(default_factory=list[float])
    stop_at: int | None = None

    def __call__(self, _event: threading.Event, seconds: float) -> bool:
        self.seconds.append(seconds)
        return self.stop_at is not None and len(self.seconds) >= self.stop_at


def test_a_capture_that_ended_on_its_own_is_started_again() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=Waits())
    mic.start()
    capture.end()
    with pytest.raises(AudioError) as error:
        next(mic.frames())
    assert not isinstance(error.value, MicPausedError)

    assert mic.recover()
    assert capture.starts == 2
    assert next(mic.frames()) is FRAME_DATA


def test_each_failed_reopen_waits_longer_up_to_a_cap_and_a_frame_starts_over() -> None:
    waits = Waits()
    capture = Capture()
    mic = PausableMic(capture, wait=waits)
    mic.start()
    for _ in range(8):
        capture.end()
        assert mic.recover()

    assert waits.seconds == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]
    next(mic.frames())  # the microphone works again
    capture.end()
    assert mic.recover()
    assert waits.seconds[-1:] == [1.0]


def _until_interrupted(event: threading.Event, _seconds: float) -> bool:
    """A reopen wait that only a pause or stop ends (twice as long as a test waits)."""
    return event.wait(2 * WAIT_S)


def test_stop_ends_a_reopen_wait_without_starting_a_capture() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=_until_interrupted)
    mic.start()
    capture.end()
    done = threading.Event()
    answer: list[bool] = []

    def recover() -> None:
        answer.append(mic.recover())
        done.set()

    threading.Thread(target=recover, daemon=True).start()
    assert not done.wait(0.1)  # waiting before the first reopen
    mic.stop()

    assert done.wait(WAIT_S)
    assert answer == [False]
    assert capture.starts == 1


def test_a_stopped_microphone_is_not_reopened() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=Waits())
    mic.start()
    mic.stop()

    assert not mic.recover()
    assert capture.starts == 1


def test_a_pause_during_a_reopen_wait_leaves_the_microphone_closed_until_resume() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=_until_interrupted)
    mic.start()
    capture.end()
    done = threading.Event()
    threading.Thread(target=lambda: (mic.recover(), done.set()), daemon=True).start()
    assert not done.wait(0.1)

    assert mic.pause()
    assert done.wait(WAIT_S)  # the pause ends the wait
    assert capture.starts == 1
    with pytest.raises(MicPausedError):
        next(mic.frames())
    assert mic.resume()
    assert capture.starts == 2


def test_a_pause_and_resume_during_a_reopen_wait_leave_one_capture() -> None:
    # The resume started a capture already; a second start would leave the first holding the
    # microphone after the next pause.
    capture = Capture()

    def pause_and_resume(_event: threading.Event, _seconds: float) -> bool:
        mic.pause()
        mic.resume()
        return True

    mic = PausableMic(capture, wait=pause_and_resume)
    mic.start()
    capture.end()

    assert mic.recover()
    assert capture.starts == 2  # the first start, then the resume's; none from the reopen
    assert next(mic.frames()) is FRAME_DATA


def test_a_pause_before_a_reopen_leaves_the_microphone_closed_until_resume() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=Waits())
    mic.start()
    capture.end()
    mic.pause()  # before the loop asked for a reopen

    assert mic.recover()
    assert capture.starts == 1
    assert mic.resume()
    assert capture.starts == 2


def test_a_capture_tool_that_cannot_start_is_tried_again_later() -> None:
    capture = Broken()
    mic = PausableMic(capture, wait=Waits())

    assert mic.recover()  # the failure is logged, not raised: the loop listens on and retries
    assert capture.starts == 1
    with pytest.raises(AudioError):
        next(mic.frames())


def _silent(frame: np.ndarray) -> bool:
    """Whether `frame` is the muted microphone's silence, not one the capture gave."""
    return frame is not FRAME_DATA and frame.shape == (FRAME,) and not frame.any()


def test_a_mute_ends_the_capture_and_an_open_reader_goes_on_with_silence() -> None:
    capture, waits = Capture(), Waits()
    mic = PausableMic(capture, wait=waits)
    mic.start()
    reader = mic.frames()
    assert next(reader) is FRAME_DATA

    assert mic.mute()
    assert _silent(next(reader))
    assert _silent(next(reader))
    assert capture.stops == 1
    assert mic.muted
    assert not mic.paused  # a mute is no pause: the loop reading this goes on
    assert waits.seconds[-1] == pytest.approx(FRAME / 16000)  # silence comes at the capture's pace


def test_an_unmute_reopens_the_capture_for_the_same_reader() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=Waits())
    mic.start()
    reader = mic.frames()
    mic.mute()
    assert _silent(next(reader))

    assert mic.unmute()
    assert next(reader) is FRAME_DATA
    assert capture.starts == 2
    assert not mic.muted


def test_a_second_mute_or_an_unmute_of_a_heard_microphone_changes_nothing() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=Waits())
    mic.start()

    assert not mic.unmute()
    assert mic.mute()
    assert not mic.mute()
    assert (capture.starts, capture.stops) == (1, 1)


def test_a_microphone_muted_before_it_starts_opens_no_capture() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=Waits())
    mic.mute()
    mic.start()

    assert capture.starts == 0
    assert _silent(next(mic.frames()))


def test_a_pause_while_muted_ends_the_reader_and_a_resume_keeps_the_capture_closed() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=Waits())
    mic.start()
    mic.mute()
    reader = mic.frames()
    next(reader)

    assert mic.pause()
    with pytest.raises(MicPausedError):
        next(reader)
    assert mic.resume()
    assert capture.starts == 1  # still muted: no capture
    assert _silent(next(mic.frames()))
    assert mic.unmute()
    assert capture.starts == 2


def test_an_unmute_while_paused_leaves_the_capture_to_the_resume() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=Waits())
    mic.start()
    mic.mute()
    mic.pause()

    assert mic.unmute()
    assert capture.starts == 1
    assert mic.resume()
    assert capture.starts == 2
    assert next(mic.frames()) is FRAME_DATA


def test_stop_ends_a_muted_reader_as_it_ends_any_other() -> None:
    mic = PausableMic(Capture(), wait=Waits())
    mic.start()
    mic.mute()
    reader = mic.frames()
    next(reader)
    mic.stop()

    with pytest.raises(AudioError) as error:
        next(reader)
    assert not isinstance(error.value, MicPausedError)
    assert not mic.unmute()


def test_a_mute_and_unmute_during_a_reopen_wait_leave_one_capture() -> None:
    capture = Capture()

    def mute_and_unmute(_event: threading.Event, _seconds: float) -> bool:
        mic.mute()
        mic.unmute()
        return True

    mic = PausableMic(capture, wait=mute_and_unmute)
    mic.start()
    capture.end()

    assert mic.recover()
    assert capture.starts == 2  # the start and the unmute's; the reopen made none


def test_a_muted_microphone_is_not_reopened() -> None:
    capture = Capture()
    mic = PausableMic(capture, wait=Waits())
    mic.start()
    mic.mute()

    assert mic.recover()
    assert capture.starts == 1


def test_an_unmute_whose_capture_cannot_start_leaves_the_microphone_muted() -> None:
    capture = Broken()
    mic = PausableMic(capture, wait=Waits())
    mic.mute()

    with pytest.raises(AudioError):
        mic.unmute()
    assert mic.muted
    assert _silent(next(mic.frames()))


@dataclass
class MutableMic(Mic):
    muted: bool = False

    def mute(self) -> bool:
        changed, self.muted = not self.muted, True
        return changed

    def unmute(self) -> bool:
        changed, self.muted = self.muted, False
        return changed


def _muting(mic: MutableMic, *, hears_pc: bool = True) -> tuple[Mutes, list[Saved]]:
    kept: list[Saved] = []
    return Mutes(mic, PcMute(enabled=hears_pc), keep=kept.append), kept


def test_a_mute_touches_only_its_input_and_leaves_the_model_loaded() -> None:
    loop, mic, model, later = Loop(), MutableMic(), Model(), Later()
    muting, kept = _muting(mic)
    controls = control.Controls(loop, mic, model, background=later, mutes=muting)

    assert controls("mute_mic") == {
        "changed": True,
        "mic_muted": True,
        "pc_muted": False,
        "hears_pc": True,
    }
    assert controls("mute_pc")["pc_muted"]
    later.run()
    assert (model.unloads, model.warms, loop.hushes) == (0, 0, 0)
    assert not mic.paused
    assert kept == [Saved(mic=True), Saved(mic=True, pc=True)]
    status = controls("status")
    assert (status["state"], status["mic_muted"], status["pc_muted"]) == ("idle", True, True)


def test_an_unmute_hears_the_input_again() -> None:
    mic = MutableMic(muted=True)
    muting, _kept = _muting(mic)
    controls = control.Controls(Loop(), mic, Model(), background=Later(), mutes=muting)

    assert controls("unmute_mic")["changed"]
    assert not controls("unmute_mic")["changed"]
    assert not controls("status")["mic_muted"]


def test_a_mute_of_pc_audio_jarvis_does_not_listen_to_is_refused() -> None:
    mic = MutableMic()
    muting, kept = _muting(mic, hears_pc=False)
    controls = control.Controls(Loop(), mic, Model(), background=Later(), mutes=muting)

    reply = controls("mute_pc")

    assert reply["ok"] is False
    assert "listen_to_pc" in str(reply["error"])
    assert kept == []
    assert controls("status")["hears_pc"] is False


def test_the_mutes_reach_jarvis_over_the_socket() -> None:
    mic = MutableMic()
    muting, kept = _muting(mic)
    controls = control.Controls(Loop(), mic, Model(), background=Later(), mutes=muting)
    server = control.ControlServer(controls)
    server.start()
    try:
        reply = control.send("mute_mic", server.path)
        status = control.send("status", server.path)
    finally:
        server.close()

    assert reply is not None
    assert (reply["ok"], reply["mic_muted"]) == (True, True)
    assert status is not None
    assert status["mic_muted"] is True
    assert kept == [Saved(mic=True)]


def test_a_kept_pc_audio_mute_can_be_lifted_while_pc_audio_is_off() -> None:
    mic = MutableMic()
    pc = PcMute(enabled=False, on=True)
    controls = control.Controls(
        Loop(),
        mic,
        Model(),
        background=Later(),
        mutes=Mutes(mic, pc, keep=[].append),
    )

    assert controls("unmute_pc")["changed"]
    assert not pc.on


def test_a_mute_refused_is_audited() -> None:
    audit = AuditLog(None)
    mic = MutableMic()
    muting, _kept = _muting(mic, hears_pc=False)
    control.Controls(Loop(), mic, Model(), audit, background=Later(), mutes=muting)("mute_pc")

    assert [(e["command"], e.get("refused")) for e in audit.events] == [
        ("mute_pc", "not listened to")
    ]


def test_a_mute_without_mutes_is_refused() -> None:
    controls = control.Controls(Loop(), Mic(), Model(), background=Later())

    assert controls("mute_mic") == {"ok": False, "error": "this Jarvis has no mutes"}
    assert "mic_muted" not in controls("status")


def test_the_mutes_are_commands_the_socket_takes_and_each_change_is_audited() -> None:
    audit = AuditLog(None)
    mic = MutableMic()
    muting, _kept = _muting(mic)
    controls = control.Controls(Loop(), mic, Model(), audit, background=Later(), mutes=muting)

    for command in ("mute_mic", "mute_mic", "unmute_mic", "mute_pc", "unmute_pc"):
        assert command in control.COMMANDS
        controls(command)

    assert [(e["command"], e.get("changed")) for e in audit.events] == [
        ("mute_mic", True),
        ("mute_mic", False),
        ("unmute_mic", True),
        ("mute_pc", True),
        ("unmute_pc", True),
    ]


def _serve_fake(reply: dict[str, object]) -> control.ControlServer:
    server = control.ControlServer(lambda _c: reply)
    server.start()
    return server


def _model_server(state: str | None) -> Callable[[object], Model]:
    return lambda _cfg: Model(state)


def test_status_json_when_jarvis_is_not_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_status, "strata_client", _model_server("loaded"))

    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "state": "unavailable",
        "paused": False,
        "model": "loaded",
        "running": False,
        "profile": "live",
    }


def test_status_without_jarvis_names_a_missing_model_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing(_cfg: object) -> Model:
        return Model(None, missing=True)

    monkeypatch.setattr(cli_status, "strata_client", missing)

    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["model"] == "missing"
    assert cli.main(["status"]) == 1
    assert capsys.readouterr().out == (
        "jarvis: not running, model: file missing (is its drive mounted?), profile: live\n"
    )


def test_status_without_jarvis_or_model_server_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_status, "strata_client", _model_server(None))

    assert cli.main(["status"]) == 1
    assert capsys.readouterr().out == (
        "jarvis: not running, model: server unreachable, profile: live\n"
    )


def test_status_json_from_the_running_jarvis(capsys: pytest.CaptureFixture[str]) -> None:
    server = _serve_fake({"state": "speaking", "paused": False, "model": "loaded"})
    try:
        assert cli.main(["status", "--json"]) == 0
    finally:
        server.close()

    assert json.loads(capsys.readouterr().out) == {
        "state": "speaking",
        "paused": False,
        "model": "loaded",
        "running": True,
        "profile": "live",
    }


def test_status_text_from_the_running_jarvis(capsys: pytest.CaptureFixture[str]) -> None:
    server = _serve_fake({"state": "idle", "paused": False, "model": "loaded"})
    try:
        assert cli.main(["status"]) == 0
    finally:
        server.close()

    assert capsys.readouterr().out == "jarvis: idle, model: loaded, profile: live\n"


@pytest.mark.parametrize(
    ("command", "reply", "said"),
    [
        ("pause", {"paused": True, "changed": True}, "jarvis: paused\n"),
        ("pause", {"paused": True, "changed": False}, "jarvis: already paused\n"),
        ("resume", {"paused": False, "changed": True}, "jarvis: listening again\n"),
        ("resume", {"paused": False, "changed": False}, "jarvis: was not paused\n"),
        ("hush", {}, "jarvis: hushed\n"),
    ],
)
def test_control_commands_say_what_happened(
    capsys: pytest.CaptureFixture[str], command: str, reply: dict[str, object], said: str
) -> None:
    server = _serve_fake(reply)
    try:
        assert cli.main([command]) == 0
    finally:
        server.close()

    assert capsys.readouterr().out == said


@pytest.mark.parametrize("command", ["pause", "resume", "hush"])
def test_control_commands_without_a_running_jarvis_fail(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert cli.main([command]) == 1
    assert "not running" in capsys.readouterr().out


def test_commands_that_change_something_are_audited() -> None:
    audit = AuditLog(None)
    controls = control.Controls(Loop(), Mic(), Model(), audit, background=Later())

    controls("status")
    controls("pause")
    controls("resume")
    controls("hush")

    assert [(e["command"], e.get("changed")) for e in audit.events] == [
        ("pause", True),
        ("resume", True),
        ("hush", None),
    ]


def test_a_slow_status_does_not_hold_up_a_hush() -> None:
    release = threading.Event()
    hushed = threading.Event()

    def handler(command: str) -> dict[str, object]:
        if command == "status":
            release.wait(WAIT_S)  # a model server slow to answer
        else:
            hushed.set()
        return {}

    server = control.ControlServer(handler)
    server.start()
    try:
        slow = threading.Thread(target=control.send, args=("status", server.path), daemon=True)
        slow.start()
        assert control.send("hush", server.path, timeout=WAIT_S) == {"ok": True}
        assert hushed.is_set()
    finally:
        release.set()
        server.close()


def test_a_jarvis_that_does_not_answer_in_time_is_not_reported_as_not_running() -> None:
    release = threading.Event()

    def handler(_command: str) -> dict[str, object]:
        release.wait(WAIT_S)
        return {}

    server = control.ControlServer(handler)
    server.start()
    try:
        reply = control.send("status", server.path, timeout=0.2)
    finally:
        release.set()
        server.close()

    assert reply == {"ok": False, "error": "Jarvis did not answer in time"}


def test_status_json_exits_zero_even_with_nothing_reachable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_status, "strata_client", _model_server(None))

    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "unavailable"


def test_an_unload_and_the_load_a_quick_resume_starts_take_turns() -> None:
    order: list[str] = []
    unloading = threading.Event()
    finish_unload = threading.Event()

    def unload() -> bool:
        unloading.set()
        finish_unload.wait(WAIT_S)
        order.append("unloaded")
        return True

    def warm(*, keep_going: Callable[[], bool] = lambda: True) -> bool:
        assert keep_going()
        order.append("warmed")
        return True

    model = Model()
    model.unload = unload  # this test's slow server
    model.warm = warm
    mic = Mic()
    workers: list[threading.Thread] = []

    def background(work: Callable[[], object]) -> None:
        worker = threading.Thread(target=work, daemon=True)
        workers.append(worker)
        worker.start()

    controls = control.Controls(Loop(), mic, model, background=background)
    controls("pause")
    assert unloading.wait(WAIT_S)
    controls("resume")
    finish_unload.set()
    for worker in workers:
        worker.join(WAIT_S)

    assert order == ["unloaded", "warmed"]


def test_the_lost_microphone_state_is_the_voice_loops() -> None:
    assert control.NO_MIC == voice.State.NO_MIC


def test_a_load_jarvis_asked_for_shows_as_model_loading() -> None:
    """Regression: for the 2 minutes of a load after a restart, the status said `unloaded`."""
    release, started = threading.Event(), threading.Event()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"status": {"value": "unloaded"}}]})
        started.set()
        release.wait(5)
        return httpx.Response(200, json={"status": "loaded"})

    model = StrataModel(
        ModelConfig(base_url=Config().model_base_url()),
        "key",
        transport=httpx.MockTransport(handle),
    )
    controls = control.Controls(Loop(), Mic(), model)
    warming = threading.Thread(target=model.warm)
    warming.start()
    assert started.wait(5)
    try:
        assert controls("status") == {
            "state": "model loading",
            "paused": False,
            "model": "loading",
            "profile": "live",
            "mode": "normal",
        }
    finally:
        release.set()
        warming.join(5)


@pytest.mark.parametrize(
    ("reply", "out"),
    [
        (
            {"state": "model loading", "paused": False, "model": "loading"},
            "jarvis: model loading, profile: live\n",
        ),
        (
            {"state": "unavailable", "paused": False, "model": "unreachable"},
            "jarvis: unavailable, model: server unreachable, profile: live\n",
        ),
        (
            {"state": "unavailable", "paused": False, "model": "missing"},
            "jarvis: unavailable, model: file missing (is its drive mounted?), profile: live\n",
        ),
        (
            {"state": "paused", "paused": True, "model": "unloaded"},
            "jarvis: paused, model: unloaded, profile: live\n",
        ),
    ],
)
def test_status_text_from_the_running_jarvis_in_each_state(
    reply: dict[str, object], out: str, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _serve_fake(reply)
    try:
        cli.main(["status"])
    finally:
        server.close()

    assert capsys.readouterr().out == out


def test_a_resume_s_load_is_no_longer_wanted_once_paused_again() -> None:
    """Regression: a resume's load kept retrying after a pause, and the pause could not unload."""
    model, later = Model("unloaded"), Later()
    controls = control.Controls(Loop(), Mic(), model, background=later)
    controls("pause")
    later.run()
    controls("resume")
    later.run()
    assert model.wanted()

    controls("pause")

    assert not model.wanted()


def test_the_start_up_load_and_a_pause_s_unload_take_turns() -> None:
    """Regression: the start-up load bypassed the model lock, so a pause's unload met a busy
    server and Jarvis stayed paused with the model loaded."""
    order: list[str] = []
    loading, finish = threading.Event(), threading.Event()

    def warm(*, keep_going: Callable[[], bool] = lambda: True) -> bool:
        loading.set()
        finish.wait(WAIT_S)
        order.append("loaded")
        return keep_going()

    def unload() -> bool:
        order.append("unloaded")
        return True

    model = Model("unloaded")
    model.warm = warm
    model.unload = unload
    workers: list[threading.Thread] = []

    def background(work: Callable[[], object]) -> None:
        worker = threading.Thread(target=work, daemon=True)
        workers.append(worker)
        worker.start()

    controls = control.Controls(Loop(), Mic(), model, background=background)
    controls.warm_at_start()
    assert loading.wait(WAIT_S)
    controls("pause")
    finish.set()
    for worker in workers:
        worker.join(WAIT_S)

    assert order == ["loaded", "unloaded"]


@pytest.mark.parametrize(("state", "loads"), [("unloaded", 1), ("loaded", 0)])
def test_a_wake_word_loads_the_model_only_when_it_is_not_in(state: str, loads: int) -> None:
    model = Model(state)
    controls = control.Controls(Loop(), Mic(), model)

    controls.prewarm()

    assert model.loads == loads


@pytest.mark.parametrize(("state", "reads"), [("loaded", 1), ("unloaded", 0)])
def test_a_wake_word_has_a_loaded_model_read_instructions_that_changed(
    state: str, reads: int
) -> None:
    # Practices audit V-04: read while the request is being said, not at its start.
    read: list[None] = []
    controls = control.Controls(
        Loop(), Mic(), Model(state), prime_if_changed=lambda: read.append(None)
    )

    controls.prewarm()

    assert len(read) == reads


@pytest.mark.parametrize(("state", "reads"), [("loaded", 1), ("unloaded", 0)])
def test_a_wake_word_has_a_loaded_model_read_the_conversation_ahead(state: str, reads: int) -> None:
    # #91: read while the request is being said, so the request reads only its own words.
    read: list[None] = []

    def prime() -> bool:
        read.append(None)
        return True

    controls = control.Controls(Loop(), Mic(), Model(state), prime_conversation=prime)

    assert controls.prime_conversation() is (True if reads else None)
    assert len(read) == reads


def test_a_paused_or_remote_model_reads_no_conversation_ahead() -> None:
    read: list[None] = []

    def prime() -> bool:
        read.append(None)
        return True

    paused = control.Controls(Loop(), Mic(), Model("loaded"), prime_conversation=prime)
    paused("pause")
    remote = control.Controls(
        Loop(), Mic(), Model("loaded"), prime_conversation=prime, remote_status=dict
    )

    assert paused.prime_conversation() is None
    assert remote.prime_conversation() is None
    assert read == []


def test_a_wake_word_heard_as_a_pause_came_loads_nothing() -> None:
    model, later = Model("unloaded"), Later()
    controls = control.Controls(Loop(), Mic(), model, background=later)
    controls("pause")

    controls.prewarm()

    assert model.loads == 0


def test_the_model_reads_its_prompt_once_loaded_at_start_and_on_resume() -> None:
    primed: list[None] = []
    later = Later()
    controls = control.Controls(
        Loop(), Mic(), Model("loaded"), prime=lambda: primed.append(None), background=later
    )

    controls.warm_at_start()
    later.run()
    assert len(primed) == 1
    controls("pause")
    controls("resume")
    later.run()

    assert len(primed) == 2


@pytest.mark.parametrize("state", ["unloaded", None])
def test_a_model_not_in_after_the_load_was_asked_for_reads_no_prompt_yet(state: str | None) -> None:
    """A load still under way on the server, or a server that stopped answering."""
    primed: list[None] = []
    later = Later()
    controls = control.Controls(
        Loop(), Mic(), Model(state), prime=lambda: primed.append(None), background=later
    )

    controls.warm_at_start()
    later.run()

    assert not primed


def test_a_load_that_failed_or_a_pause_meanwhile_reads_no_prompt() -> None:
    primed: list[None] = []
    later = Later()
    failed = Model("loaded")

    def no_load(*, keep_going: Callable[[], bool] = lambda: True) -> bool:
        assert keep_going()  # still wanted: it is the load that fails
        return False

    failed.warm = no_load
    controls = control.Controls(
        Loop(), Mic(), failed, prime=lambda: primed.append(None), background=later
    )
    controls.warm_at_start()
    later.run()
    assert not primed

    paused = Model("loaded")
    controls = control.Controls(
        Loop(), Mic(), paused, prime=lambda: primed.append(None), background=later
    )

    def warm(*, keep_going: Callable[[], bool] = lambda: True) -> bool:
        controls("pause")  # the owner pauses while the model loads
        return not keep_going()  # the server finished a load nobody wants any more

    paused.warm = warm
    controls.warm_at_start()
    later.run()

    assert not primed


def test_a_wake_word_s_load_reads_no_prompt_ahead_of_the_request_it_starts() -> None:
    primed: list[None] = []
    model = Model("unloaded")
    controls = control.Controls(Loop(), Mic(), model, prime=lambda: primed.append(None))

    controls.prewarm()

    assert model.loads == 1
    assert not primed


# Announcements: `subscribe` keeps the connection and streams each line as it is made.


def _serving_announcements(hub: announce.Hub) -> control.ControlServer:
    server = control.ControlServer(lambda _command: {}, hub=hub)
    server.start()
    return server


def test_subscribe_streams_each_announcement_until_the_client_closes() -> None:
    hub = announce.Hub()
    server = _serving_announcements(hub)
    try:
        feed = control.subscribe(server.path, timeout=WAIT_S)
        assert feed is not None
        hub.publish("Reminder: tea", announce.REMINDER)
        hub.publish("Mail is waiting", announce.WATCH)

        first, second = next(feed), next(feed)
        assert (first.id, first.kind, first.text) == (1, "reminder", "Reminder: tea")
        assert second.text == "Mail is waiting"

        feed.close()
        assert wait_until(lambda: not hub.subscribers(), WAIT_S)  # the service let go of it
    finally:
        server.close()


def test_subscribe_with_after_replays_what_the_service_remembers() -> None:
    hub = announce.Hub()
    for text in ("a", "b", "c"):
        hub.publish(text, announce.REMINDER)
    server = _serving_announcements(hub)
    try:
        feed = control.subscribe(server.path, after=1, timeout=WAIT_S)
        assert feed is not None
        hub.publish("d", announce.REMINDER)

        assert [next(feed).text for _ in range(3)] == ["b", "c", "d"]
        feed.close()
    finally:
        server.close()


def test_a_subscriber_that_cannot_keep_up_loses_its_oldest_lines_and_is_told() -> None:
    hub = announce.Hub(queue=2)
    for number in range(1, 6):
        hub.publish(f"line {number}", announce.WATCH)
    server = _serving_announcements(hub)
    try:
        feed = control.subscribe(server.path, after=0, timeout=WAIT_S)  # all five, room for two
        assert feed is not None

        assert [next(feed).text for _ in range(2)] == ["line 4", "line 5"]
        assert feed.dropped == 3
        feed.close()
    finally:
        server.close()


def test_publishing_never_waits_for_a_subscriber_that_reads_nothing() -> None:
    hub = announce.Hub()
    server = _serving_announcements(hub)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(WAIT_S)
            conn.connect(str(server.path))
            conn.sendall(b'{"command": "subscribe"}\n')
            _read_line(conn)
            started = time.monotonic()
            for number in range(2000):
                hub.publish(f"line {number} " + "x" * 1500, announce.WATCH)

            assert time.monotonic() - started < 2.0
    finally:
        server.close()


def test_only_so_many_subscribers_stream_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control, "MAX_SUBSCRIBERS", 1)
    hub = announce.Hub()
    server = _serving_announcements(hub)
    try:
        first = control.subscribe(server.path, timeout=WAIT_S)
        assert first is not None
        assert control.subscribe(server.path, timeout=WAIT_S) is None
        first.close()
    finally:
        server.close()


def test_subscribe_is_none_when_no_jarvis_runs(tmp_path: Path) -> None:
    assert control.subscribe(tmp_path / "none.sock", timeout=0.2) is None


def test_closing_the_server_ends_a_stream() -> None:
    hub = announce.Hub()
    server = _serving_announcements(hub)
    feed = control.subscribe(server.path, timeout=WAIT_S)
    assert feed is not None

    server.close()

    assert list(feed) == []  # the stream ended instead of waiting for more
    feed.close()


def test_a_subscribe_from_another_user_is_refused_like_every_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    def another_user(_conn: socket.socket) -> tuple[int, int]:
        return 1, os.getuid() + 1

    monkeypatch.setattr(control, "peer_credentials", another_user)
    hub = announce.Hub()
    server = _serving_announcements(hub)
    try:
        assert control.subscribe(server.path, timeout=WAIT_S) is None
        assert hub.subscribers() == 0
    finally:
        server.close()


# The status on the stream: `subscribe` with `"status": true` sends it first and on each change.


@dataclass
class Status:
    """The status a fake service reports, and how often it was asked."""

    state: str = "idle"
    model: str = "loaded"
    reads: int = 0

    def __call__(self, _command: str) -> dict[str, object]:
        self.reads += 1
        return {"state": self.state, "model": self.model}


def _status_stream(
    status: Status, hub: announce.Hub, bell: statusbell.Bell
) -> tuple[control.ControlServer, socket.socket]:
    server = control.ControlServer(status, hub=hub, bell=bell)
    server.start()
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(WAIT_S)
    conn.connect(str(server.path))
    conn.sendall(b'{"command": "subscribe", "status": true}\n')
    assert json.loads(_read_line(conn)) == {"ok": True, "subscribed": True}
    return server, conn


def test_a_status_stream_sends_the_status_first_and_again_as_soon_as_it_changes() -> None:
    status, hub, bell = Status(), announce.Hub(), statusbell.Bell()
    server, conn = _status_stream(status, hub, bell)
    try:
        assert json.loads(_read_line(conn)) == {
            "status": {"ok": True, "state": "idle", "model": "loaded"}
        }
        status.state = "listening"
        started = time.monotonic()
        bell.ring()

        line = json.loads(_read_line(conn))
        assert line["status"]["state"] == "listening"
        assert time.monotonic() - started < control.STREAM_POLL_S  # the ring woke it
    finally:
        conn.close()
        server.close()


def test_a_ring_that_changed_nothing_sends_nothing_and_announcements_still_come() -> None:
    status, hub, bell = Status(), announce.Hub(), statusbell.Bell()
    server, conn = _status_stream(status, hub, bell)
    try:
        _read_line(conn)  # the first status
        bell.ring()
        assert wait_until(lambda: status.reads >= 2, WAIT_S)
        hub.publish("Reminder: tea", announce.REMINDER)

        assert json.loads(_read_line(conn))["announcement"]["text"] == "Reminder: tea"
    finally:
        conn.close()
        server.close()


def test_a_status_stream_reads_again_unrung_while_the_model_loads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(control, "STATUS_LOADING_S", 0.05)
    status, hub, bell = Status(model="loading"), announce.Hub(), statusbell.Bell()
    server, conn = _status_stream(status, hub, bell)
    try:
        _read_line(conn)
        status.model = "loaded"  # nothing rings: a server's own change

        assert json.loads(_read_line(conn))["status"]["model"] == "loaded"
    finally:
        conn.close()
        server.close()


def test_a_settled_status_is_read_again_only_after_the_refresh_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(control, "STATUS_LOADING_S", 0.05)
    status, hub, bell = Status(), announce.Hub(), statusbell.Bell()
    server, conn = _status_stream(status, hub, bell)
    try:
        _read_line(conn)
        time.sleep(3 * control.STREAM_POLL_S)  # three ticks of the stream, nothing rung

        assert status.reads == 1
    finally:
        conn.close()
        server.close()


@pytest.mark.parametrize("model", ["unreachable", "failed", "missing"])
def test_a_model_server_that_is_down_is_probed_only_at_the_refresh_interval(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    monkeypatch.setattr(control, "STATUS_LOADING_S", 0.05)
    status, hub, bell = Status(model=model), announce.Hub(), statusbell.Bell()
    server, conn = _status_stream(status, hub, bell)
    try:
        _read_line(conn)
        time.sleep(3 * control.STREAM_POLL_S)  # three ticks of the stream, nothing rung

        assert status.reads == 1
    finally:
        conn.close()
        server.close()


def test_a_quiet_status_stream_says_it_is_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    # Nothing changes for a while: the stream still says so, so a follower can tell a quiet
    # Jarvis from one that stopped answering with its socket open.
    monkeypatch.setattr(control, "STATUS_ALIVE_S", 0.05)
    status, hub, bell = Status(), announce.Hub(), statusbell.Bell()
    server, conn = _status_stream(status, hub, bell)
    try:
        _read_line(conn)

        assert json.loads(_read_line(conn)) == {"alive": True}
    finally:
        conn.close()
        server.close()


def test_a_stream_without_status_says_nothing_to_keep_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(control, "STATUS_ALIVE_S", 0.05)
    hub, bell = announce.Hub(), statusbell.Bell()
    server = control.ControlServer(lambda _command: {"state": "idle"}, hub=hub, bell=bell)
    server.start()
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(3 * control.STREAM_POLL_S)
    try:
        conn.connect(str(server.path))
        conn.sendall(b'{"command": "subscribe"}\n')
        assert json.loads(_read_line(conn)) == {"ok": True, "subscribed": True}
        with pytest.raises(TimeoutError):
            _read_line(conn)
    finally:
        conn.close()
        server.close()


def test_a_stream_without_status_neither_listens_for_the_bell_nor_sends_one() -> None:
    hub, bell = announce.Hub(), statusbell.Bell()
    server = control.ControlServer(lambda _command: {"state": "idle"}, hub=hub, bell=bell)
    server.start()
    try:
        feed = control.subscribe(server.path, timeout=WAIT_S)
        assert feed is not None
        assert wait_until(lambda: hub.subscribers() == 1, WAIT_S)
        assert bell.listeners() == 0
        feed.close()
    finally:
        server.close()


def test_the_stream_lets_go_of_the_bell_when_the_client_goes() -> None:
    status, hub, bell = Status(), announce.Hub(), statusbell.Bell()
    server, conn = _status_stream(status, hub, bell)
    try:
        _read_line(conn)
        assert bell.listeners() == 1
        conn.close()

        assert wait_until(lambda: bell.listeners() == 0, WAIT_S)
    finally:
        server.close()


def test_pause_and_resume_ring_the_status_bell() -> None:
    rings: list[int] = []
    controls = control.Controls(Loop(), Mic(), Model(), background=Later())

    with statusbell.BELL.listen(lambda: rings.append(1)):
        controls("pause")
        controls("resume")

    assert len(rings) == 2


def _read_line(conn: socket.socket) -> bytes:
    data = b""
    while b"\n" not in data:
        chunk = conn.recv(1)
        if not chunk:
            break
        data += chunk
    return data


def test_a_client_that_drips_one_byte_at_a_time_still_gets_one_deadline_for_its_line(
    served: tuple[control.ControlServer, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    server, seen = served
    monkeypatch.setattr(control, "TIMEOUT_S", 0.4)  # each byte lands well inside it
    closed_after = None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(server.path))
        conn.settimeout(0.25)
        started = time.monotonic()
        for _ in range(12):
            conn.sendall(b" ")
            try:
                if conn.recv(16) == b"":
                    closed_after = time.monotonic() - started
                    break
            except TimeoutError:
                continue
    assert closed_after is not None, "the connection was still open after 3 s of one byte a time"
    assert closed_after < 1.5
    assert seen == []


def test_only_so_many_connections_are_served_at_once(
    served: tuple[control.ControlServer, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    server, seen = served
    monkeypatch.setattr(control, "MAX_CONNECTIONS", 3)
    idle: list[socket.socket] = []
    try:
        for _ in range(3):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(str(server.path))
            idle.append(sock)

        refused = control.send("status", server.path)

        assert refused is not None
        assert refused["ok"] is False
        assert "too many" in str(refused["error"])
        assert seen == []
    finally:
        for sock in idle:
            sock.close()
    # The room comes back once they are gone.
    assert wait_until(
        lambda: control.send("status", server.path) == {"ok": True, "state": "idle"}, WAIT_S
    )


# --- `play_song`: a song the chat rendered, played by the voice service (#109) ----------------

SONG = Sound(b"\x01\x00" * 4800, 24000, (Lyric(0.0, 0.1, "la"), Lyric(0.1, 0.2, "la")), 2)


class Audit:
    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, dict[str, object]]] = []

    def record(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))


@pytest.fixture
def singing(host_namespace: None) -> Iterator[tuple[control.Controls, SongQueue, Audit, Mic]]:
    del host_namespace
    songs, audit, mic = SongQueue(), Audit(), Mic()
    controls = control.Controls(Loop(), mic, Model(), audit, songs=songs)
    server = control.ControlServer(controls, audit=audit, songs=controls.play_song)
    server.start()
    try:
        yield controls, songs, audit, mic
    finally:
        server.close()


def test_a_song_the_chat_hands_over_is_queued_for_the_voice_loop_and_its_file_is_gone(
    singing: tuple[control.Controls, SongQueue, Audit, Mic],
) -> None:
    _, songs, audit, _ = singing

    stops = control.hand_over_song(SONG)

    assert stops == 0
    assert songs.take() == SONG
    assert not list(handover.songs_dir().glob("*"))
    assert [event for event, _ in audit.events] == ["song_taken"]


def test_the_count_of_stops_comes_back_and_a_stopped_request_is_refused_its_next_verse(
    singing: tuple[control.Controls, SongQueue, Audit, Mic],
) -> None:
    _, songs, audit, _ = singing
    seen = control.hand_over_song(SONG)

    songs.stop()  # the owner hushed it

    with pytest.raises(OperationStoppedError, match="stopped the song"):
        control.hand_over_song(SONG, seen)
    assert control.hand_over_song(SONG) == 1  # a new request starts afresh
    assert [event for event, _ in audit.events] == ["song_taken", "song_refused", "song_taken"]
    assert not list(handover.songs_dir().glob("*"))


def test_a_song_is_refused_while_jarvis_is_paused_and_says_so(
    singing: tuple[control.Controls, SongQueue, Audit, Mic],
) -> None:
    _, songs, _, mic = singing
    mic.paused = True

    with pytest.raises(OperationStoppedError, match="Jarvis is paused") as paused:
        control.hand_over_song(SONG)
    assert "owner stopped" not in str(paused.value)
    assert "sings nothing until" in str(paused.value)

    assert not songs.waiting
    assert not list(handover.songs_dir().glob("*"))


@pytest.mark.usefixtures("singing")
def test_a_song_is_refused_when_too_many_wait() -> None:
    for _ in range(handover.MAX_WAITING):
        control.hand_over_song(SONG)

    with pytest.raises(OperationError, match="waiting already"):
        control.hand_over_song(SONG)
    assert not list(handover.songs_dir().glob("*"))


def test_handing_over_a_song_with_no_voice_service_says_singing_needs_the_voice() -> None:
    with pytest.raises(OperationError, match="singing needs the voice"):
        control.hand_over_song(SONG)

    assert not list(handover.songs_dir().glob("*"))  # nothing is left behind


def _ask(request: dict[str, object], path: Path | None = None) -> dict[str, object]:
    return _raw(path or control.socket_path(), json.dumps(request).encode() + b"\n")


def test_a_song_from_another_user_is_not_read_or_removed(
    singing: tuple[control.Controls, SongQueue, Audit, Mic], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, songs, audit, _ = singing
    file = handover.write(SONG)

    def another_user(_conn: socket.socket) -> tuple[int, int]:
        return 1, os.getuid() + 1

    monkeypatch.setattr(control, "peer_credentials", another_user)
    hung_up = False
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(WAIT_S)
        conn.connect(str(control.socket_path()))
        try:
            conn.sendall(json.dumps({"command": "play_song", "path": str(file)}).encode() + b"\n")
            hung_up = conn.recv(4096) == b""  # no reply at all
        except BrokenPipeError, ConnectionResetError:
            hung_up = True  # the service hung up before or after the request: either way, no reply
    assert hung_up

    assert not songs.waiting
    assert file.exists()  # the service never looked at what was named
    assert wait_until(lambda: [event for event, _ in audit.events] == ["control_refused"], WAIT_S)


@pytest.mark.parametrize(
    "request_",
    [
        {"command": "play_song"},
        {"command": "play_song", "path": ""},
        {"command": "play_song", "path": 5},
        {"command": "play_song", "path": ["a"]},
        {"command": "play_song", "path": "/x/song-0123456789abcdef.wav", "stops": -1},
        {"command": "play_song", "path": "/x/song-0123456789abcdef.wav", "stops": True},
        {"command": "play_song", "path": "/x/song-0123456789abcdef.wav", "stops": "1"},
    ],
)
def test_a_play_song_request_that_names_no_file_is_refused_before_any_read(
    singing: tuple[control.Controls, SongQueue, Audit, Mic], request_: dict[str, object]
) -> None:
    _, songs, audit, _ = singing

    reply = _ask(request_)

    assert reply["ok"] is False
    assert "path" in str(reply["error"])
    assert not songs.waiting
    assert audit.events == []


def test_a_song_is_refused_by_a_service_that_was_given_no_place_to_keep_one() -> None:
    server = control.ControlServer(lambda _c: {})  # no `songs` handler
    server.start()
    try:
        file = handover.write(SONG)

        reply = _ask({"command": "play_song", "path": str(file)}, server.path)

        assert reply == {"ok": False, "error": "this Jarvis plays no songs from the chat"}
        assert file.exists()  # not read, so not removed: the client removes it (`play_song`)
    finally:
        server.close()


def test_a_song_naming_a_file_outside_the_songs_folder_is_refused_and_leaves_it(
    singing: tuple[control.Controls, SongQueue, Audit, Mic], tmp_path: Path
) -> None:
    _, songs, audit, _ = singing
    elsewhere = tmp_path / "song-0123456789abcdef.wav"
    elsewhere.write_bytes(b"not for Jarvis")

    reply = _ask({"command": "play_song", "path": str(elsewhere)})

    assert reply["ok"] is False
    assert reply["stopped"] is False
    assert elsewhere.read_bytes() == b"not for Jarvis"
    assert not songs.waiting
    assert [event for event, _ in audit.events] == ["song_refused"]


def test_the_audit_of_a_song_keeps_its_length_and_never_its_words(
    singing: tuple[control.Controls, SongQueue, Audit, Mic],
) -> None:
    _, _, audit, _ = singing

    control.hand_over_song(SONG)

    ((event, fields),) = audit.events
    assert event == "song_taken"
    assert fields == {"seconds": 0.2}
    assert "la" not in json.dumps(fields)


def test_controls_without_a_queue_refuse_a_song() -> None:
    controls = control.Controls(Loop(), Mic(), Model())

    assert controls.play_song("/x") == {
        "ok": False,
        "error": "this Jarvis plays no songs from the chat",
    }


_CLAIMS_MORE = b"RIFF" + struct.pack("<I", 20) + b"WAVE" + b"junk" + struct.pack("<I", 100)
_HUGE_WORD = b'{"times": 1, "lyrics": [[' + b"9" * 400 + b", " + b"9" * 400 + b', "la"]]}'


def _hostile_wav(meta: bytes) -> bytes:
    fmt = struct.pack("<HHIIHH", 1, 1, 24000, 48000, 2, 16)
    chunks = [(b"fmt ", fmt), (b"data", b"\x01\x00" * 4800), (handover.LYRICS_CHUNK, meta)]
    body = b"WAVE" + b"".join(
        ident + struct.pack("<I", len(part)) + part + b"\0" * (len(part) % 2)
        for ident, part in chunks
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


@pytest.mark.parametrize("data", [_CLAIMS_MORE, _hostile_wav(_HUGE_WORD)], ids=["chunk", "word"])
def test_a_hostile_wav_is_a_refusal_the_audit_records_and_never_a_crash(
    singing: tuple[control.Controls, SongQueue, Audit, Mic], data: bytes
) -> None:
    controls, songs, audit, _ = singing
    file = handover.songs_dir() / "song-0123456789abcdef.wav"
    handover.songs_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    file.write_bytes(data)
    file.chmod(0o600)

    reply = controls.play_song(str(file))

    assert reply["ok"] is False
    assert reply["stopped"] is False
    assert not songs.waiting
    assert [event for event, _ in audit.events] == ["song_refused"]
    assert not file.exists()


def test_a_directory_named_like_a_song_is_refused_and_audited(
    singing: tuple[control.Controls, SongQueue, Audit, Mic],
) -> None:
    controls, _, audit, _ = singing
    folder = handover.songs_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    (folder / "song-0123456789abcdef.wav").mkdir()

    reply = controls.play_song(str(folder / "song-0123456789abcdef.wav"))

    assert reply["ok"] is False
    assert [event for event, _ in audit.events] == ["song_refused"]


def test_the_status_of_a_service_that_plays_songs_gives_the_count_of_stops(
    singing: tuple[control.Controls, SongQueue, Audit, Mic],
) -> None:
    _, songs, _, _ = singing
    assert control.song_stops() == 0

    songs.stop()

    assert control.song_stops() == 1


def test_the_count_of_stops_is_none_without_a_service_or_a_queue() -> None:
    assert control.song_stops() is None
    assert "song_stops" not in control.Controls(Loop(), Mic(), Model())("status")


def test_play_song_is_one_of_the_commands() -> None:
    assert control.PLAY_SONG in control.COMMANDS


pytestmark = pytest.mark.usefixtures("host_namespace")
