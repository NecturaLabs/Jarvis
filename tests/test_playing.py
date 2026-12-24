"""The echo check while `jarvis --pc-audio` runs: a caller's voice is not the owner's (ADR 0078)."""

import fcntl
import queue
import threading
from typing import TYPE_CHECKING

import numpy as np
import pytest
from test_voice import (
    CFG,
    FOLLOW_UP,
    REQUEST,
    SILENCE,
    SPEECH,
    WAKE,
    Agent,
    Clock,
    Mic,
    Speaker,
    Vad,
    Wake,
    until,
)
from test_voice import Playing as Speaking
from test_wake_clips import Ticking

from jarvis import contract, paths
from jarvis.audit import AuditLog
from jarvis_host.audio import FRAME, AudioError
from jarvis_host.audio import Speaker as AudioSpeaker
from jarvis_host.playing import OWN_TAIL_S, Playing, callers_on
from jarvis_host.voice import VoiceLoop
from jarvis_host.voicelibrary import VoiceLibrary

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis.config import AudioConfig

ENDS = [SILENCE] * 5


def _voice(frames: int, seed: int) -> list[NDArray[np.int16]]:
    """Return a sound of its own that the tests' `Vad` takes for speech."""
    sound = np.random.default_rng(seed).normal(scale=4000, size=(frames, FRAME)).astype(np.int16)
    sound[:, 0] = SPEECH[0]
    return list(sound)


class Output:
    """The default output's recorder: gives the frames put in it until it is stopped."""

    def __init__(
        self, frames: list[NDArray[np.int16]] | None = None, *, broken: bool = False
    ) -> None:
        self._frames: queue.Queue[NDArray[np.int16] | None] = queue.Queue()
        self._broken = broken
        self.started = self.stopped = 0
        for frame in frames or []:
            self._frames.put(frame)

    def start(self) -> None:
        if self._broken:
            msg = "could not start pw-record"
            raise AudioError(msg)
        self.started += 1

    def put(self, frame: NDArray[np.int16]) -> None:
        self._frames.put(frame)

    def frames(self) -> Iterator[NDArray[np.int16]]:
        while (frame := self._frames.get()) is not None:
            yield frame
            self._frames.task_done()  # kept: the reader is back for the next one
        msg = "the microphone stream ended"
        raise AudioError(msg)

    def read(self) -> bool:
        """Whether every frame was kept."""
        return not self._frames.unfinished_tasks

    def stop(self) -> None:
        self.stopped += 1
        self._frames.put(None)


def _never() -> bool:
    return False


def _always() -> bool:
    return True


# --- whether the mode runs --------------------------------------------------------------------


@pytest.fixture
def lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert paths.runtime_dir().parent == tmp_path
    return tmp_path / contract.CALLERS["running"]


def test_no_caller_can_be_talking_while_the_client_never_ran(lock: Path) -> None:
    assert not callers_on()
    assert not lock.exists()  # only the client makes it


def test_callers_can_be_talking_only_while_the_client_holds_its_lock(lock: Path) -> None:
    with lock.open("wb") as held:
        assert not callers_on()
        fcntl.flock(held, fcntl.LOCK_SH)  # as the client does
        assert callers_on()
        assert callers_on()  # asking takes nothing
    assert not callers_on()


def test_a_client_can_start_right_after_the_voice_service_asked(lock: Path) -> None:
    with lock.open("wb") as held:
        assert not callers_on()
        fcntl.flock(held, fcntl.LOCK_SH | fcntl.LOCK_NB)  # free again


def test_a_link_in_the_place_of_the_lock_is_not_followed(lock: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    with other.open("wb") as held:
        fcntl.flock(held, fcntl.LOCK_SH)
        lock.symlink_to(other)
        assert not callers_on()


# --- what is recorded -------------------------------------------------------------------------


def test_nothing_is_recorded_while_no_caller_can_be_talking() -> None:
    def recorder() -> Output:
        pytest.fail("a recorder was made")

    assert Playing(_never, callers=_never, recorder=recorder).record() is None


def test_a_recorder_that_does_not_start_leaves_requests_as_they_are(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken = Output(broken=True)

    assert Playing(_never, callers=_always, recorder=lambda: broken).record() is None
    assert "what the PC plays is not known" in caplog.text


def test_what_the_pc_plays_is_kept_and_jarvis_itself_is_silence_in_it() -> None:
    clock = Clock()
    speaker = [False]
    output = Output()
    before, reply, tail, after = _voice(4, seed=1)
    now_playing = Playing(lambda: speaker[0], callers=_always, recorder=lambda: output, clock=clock)
    recording = now_playing.record()
    assert recording is not None

    def plays(frame: NDArray[np.int16]) -> None:
        output.put(frame)
        until(output.read)()

    plays(before)
    speaker[0] = True
    plays(reply)
    speaker[0] = False
    clock.now += OWN_TAIL_S / 2
    plays(tail)
    clock.now += OWN_TAIL_S
    plays(after)

    kept = recording.stop().reshape(-1, FRAME)
    assert output.stopped == 1
    assert [frame.any() for frame in kept] == [True, False, False, True]
    assert (kept[0] == before).all()
    assert (kept[3] == after).all()


# --- what the voice service does with it ------------------------------------------------------


def _plays(
    *outputs: Output, own: Callable[[], bool] = _never, callers: Callable[[], bool] = _always
) -> Playing:
    """Give each request heard the next of `outputs` for what the PC plays meanwhile."""
    made = iter(outputs)
    return Playing(own, callers=callers, recorder=lambda: next(made))


def _run(
    agent: Agent,
    mic: Mic,
    speaker: Speaker,
    playing: Playing,
    *,
    cfg: AudioConfig = CFG,
    transcribe: Callable[[NDArray[np.int16]], str] = lambda _samples: "a request",
    audit: AuditLog | None = None,
    library: VoiceLibrary | None = None,
) -> None:
    """Run the voice loop until the mic script ends."""
    stop = threading.Event()
    loop = VoiceLoop(
        agent,
        mic,
        Wake(),
        Vad(),
        speaker,
        cfg,
        transcribe,
        clock=Ticking(),  # two wakes differ in time
        audit=audit,
        library=library,
        playing=playing,
    )
    try:
        loop.run(stop.is_set)
    finally:
        stop.set()


def test_a_request_the_pc_played_is_not_answered() -> None:
    voice, audit = _voice(12, seed=1), AuditLog(None)
    agent, speaker, output = Agent(), Speaker(), Output([*voice, *ENDS])
    mic = Mic(WAKE, until(output.read), *voice, *ENDS)

    _run(agent, mic, speaker, audit=audit, playing=_plays(output))

    assert agent.calls == []
    assert speaker.said == []
    assert speaker.cues == ["listening", "dropped"]  # the low note: nothing was taken
    (dropped,) = [e for e in audit.events if e["event"] == "echo_dropped"]
    assert isinstance(share := dropped["share"], float)
    assert share > 0.9
    assert not {"text", "request"} & set(dropped)  # numbers only
    assert output.stopped == 1


def test_a_short_request_the_pc_played_under_a_cue_is_not_answered(tmp_path: Path) -> None:
    # A cue sounds as the wake word is taken. Silence in its place hid the start of what a caller
    # said without a pause, and a short request was then taken for the owner's.
    done, begun = tmp_path / "done", threading.Event()
    plays = ["sh", "-c", f"cat > /dev/null; until [ -e {done} ]; do sleep 0.01; done"]
    real = AudioSpeaker(lambda _text: (b"", 24000), player=lambda _rate: plays)
    cue = threading.Thread(target=real.chime, args=("listening", begun.set), daemon=True)
    cue.start()
    voice, agent = _voice(10, seed=1), Agent()
    output = Output([*voice, *ENDS])
    try:
        assert begun.wait(5)
        mic = Mic(WAKE, until(output.read), *voice, *ENDS)
        _run(agent, mic, Speaker(), playing=_plays(output, own=lambda: real.sounding))
    finally:
        done.touch()
        real.stop()

    assert agent.calls == []


def test_the_owners_request_is_answered_while_the_pc_plays_another_voice() -> None:
    agent, output = Agent(), Output([*_voice(12, seed=2), *ENDS])
    mic = Mic(WAKE, until(output.read), *_voice(12, seed=1), *ENDS)

    _run(agent, mic, Speaker(), playing=_plays(output))

    assert len(agent.calls) == 1


def test_the_same_request_is_answered_while_the_mode_does_not_run() -> None:
    voice = _voice(12, seed=1)
    agent = Agent()

    _run(agent, Mic(WAKE, *voice, *ENDS), Speaker(), playing=_plays(callers=_never))

    assert len(agent.calls) == 1


def test_a_request_is_answered_when_what_plays_cannot_be_recorded() -> None:
    agent = Agent()

    _run(agent, Mic(*REQUEST), Speaker(), playing=_plays(Output(broken=True)))

    assert len(agent.calls) == 1


def test_words_the_owner_says_over_a_reply_are_taken_though_the_pc_plays_the_reply() -> None:
    # Speakers carry the reply to the microphone too, under the owner's words. It is Jarvis's own
    # voice, which is silence in what is compared, so the owner's words are not taken for it.
    reply, words = _voice(14, seed=3), _voice(14, seed=4)
    heard = [(r // 2 + w // 4).astype(np.int16) for r, w in zip(reply, words, strict=True)]
    for frame in heard:
        frame[0] = SPEECH[0]
    speaker = Speaking()
    first, over = Output(), Output([*reply, *ENDS])
    agent = Agent(lambda _t, _h, _o: "A long answer.")
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, until(over.read), *heard, *ENDS)

    _run(agent, mic, speaker, playing=_plays(first, over, own=_always))

    assert over.stopped == 1
    assert len(agent.calls) == 2
    # The same sound counts as an echo when it is not known to be Jarvis's own.
    assert _dropped_over_a_reply(reply, heard)


def _dropped_over_a_reply(played: list[NDArray[np.int16]], heard: list[NDArray[np.int16]]) -> bool:
    speaker = Speaking(play_s=0.5)
    first, over = Output(), Output([*played, *ENDS])
    agent = Agent(lambda _t, _h, _o: "A long answer.")
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, until(over.read), *heard, *ENDS)
    _run(agent, mic, speaker, playing=_plays(first, over))
    return len(agent.calls) == 1 and speaker.resumed == 1  # the reply goes on


def test_a_callers_words_leave_the_follow_up_window_open_for_the_owners() -> None:
    theirs, owners = _voice(5, seed=1), _voice(5, seed=2)
    outputs = [Output(), Output([*theirs, *ENDS]), Output()]
    speaker, agent = Speaker(), Agent()
    cfg: AudioConfig = FOLLOW_UP.model_copy(update={"follow_up_s": 3.0})
    mic = Mic(
        *REQUEST, SILENCE, until(outputs[1].read), *theirs, *ENDS, *owners, *ENDS, *[SILENCE] * 40
    )
    heard: list[bool] = []

    def transcribe(samples: NDArray[np.int16]) -> str:
        heard.append(bool(np.isin(owners[2][1:50], samples).all()))
        return "a request"

    playing = _plays(*outputs, Output(), Output())
    _run(agent, mic, speaker, cfg=cfg, transcribe=transcribe, playing=playing)

    assert len(agent.calls) == 2
    assert heard == [False, True]  # the first request, then the owner's own follow-up


def test_a_request_the_pc_played_is_not_kept_in_the_voice_library() -> None:
    for seed, kept in ((1, 0), (2, 1)):  # the caller's own voice, then the owner's
        library = VoiceLibrary(paths.voice_library_dir(), 1 << 30)
        voice, output = _voice(12, seed=1), Output([*_voice(12, seed=seed), *ENDS])
        mic = Mic(WAKE, until(output.read), *voice, *ENDS)
        _run(Agent(), mic, Speaker(), _plays(output), library=library)
        library.close()
        folder = paths.voice_library_dir()
        assert len(list(folder.rglob("*.request.wav"))) == kept


def test_what_the_pc_played_over_a_reply_is_not_kept_in_the_voice_library() -> None:
    library = VoiceLibrary(paths.voice_library_dir(), 1 << 30)
    speaker = Speaking(play_s=0.5)
    voice = _voice(12, seed=1)
    first, over = Output(), Output([*voice, *ENDS])
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, until(over.read), *voice, *ENDS)

    _run(Agent(), mic, speaker, _plays(first, over), library=library)
    library.close()

    assert speaker.resumed == 1
    assert len(list(paths.voice_library_dir().rglob("*.request.wav"))) == 1  # the owner's own
