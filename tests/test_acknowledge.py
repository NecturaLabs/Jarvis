"""Spoken acknowledgements (#119): a line on the wake word and when a request is taken.

The lines are made ahead with a fake synthesizer and played by a fake player, so each test reads
which line played, and that nothing was synthesized while a request ran. The model's own lines
about its work (#120) go through the same voice, in the waiting lines' place.
"""

import itertools
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, override

import numpy as np
import pytest
from scripted_model import ScriptedModel, call, say
from test_voice import (
    CFG,
    REQUEST,
    SILENCE,
    SPEECH,
    SPOKEN_OVER,
    WAIT_S,
    WAKE,
    Agent,
    Clock,
    DueJobs,
    Idle,
    Mic,
    PcAudio,
    Playing,
    Speaker,
    Wake,
    until,
)

from jarvis.agent import Agent as RealAgent
from jarvis.audit import AuditLog
from jarvis.config import AudioConfig
from jarvis.operations import PROGRESS, Operation, Registry, Result
from jarvis.policy import Origin
from jarvis_host.app import no_action_operation
from jarvis_host.audio import FRAME
from jarvis_host.schedule import Due, Job
from jarvis_host.voice import GREETINGS, PcListener, VoiceLoop, greetings
from jarvis_host.voice import speech as voice_speech
from jarvis_host.voice.acklines import (
    LINE_TAIL_S,
    TAKEN_LINES,
    WAKE_LINES,
    Acknowledgements,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Sequence

    from numpy.typing import NDArray

    from jarvis.agent import Hooks

RATE = 16000
LINE_S = 0.4  # every line the fake synthesizer makes lasts this long
ECHO = np.full(FRAME, 4, dtype=np.int16)  # the wake line as the microphone hears it
SPOKEN = CFG.model_copy(update={"acknowledge": "spoken"})
SOUNDS = CFG.model_copy(update={"acknowledge": "sounds"})
OFF = CFG.model_copy(update={"acknowledge": "off"})
NAMED = {line.format(name="Alex") for line, _plain in WAKE_LINES}
PLAIN = {plain for _line, plain in WAKE_LINES}
FRIENDLY = {line.format(name="Friend") for line, _plain in WAKE_LINES}  # PC audio, no name set
SLOW_S = 0.3  # how long a slow request works before it answers


@dataclass
class Lines:
    """Makes each line as its own sound, and plays one by noting its words."""

    rendered: list[str] = field(default_factory=list[str])
    played: list[str] = field(default_factory=list[str])
    failing: bool = False
    _texts: dict[bytes, str] = field(default_factory=dict[bytes, str])

    def render(self, text: str) -> tuple[bytes, int]:
        self.rendered.append(text)
        if self.failing:
            msg = "the voice failed"
            raise RuntimeError(msg)
        pcm = np.full(int(RATE * LINE_S), len(self._texts) + 1, dtype=np.int16).tobytes()
        self._texts[pcm] = text
        return pcm, RATE

    def play(self, pcm: bytes, rate: int, started: Callable[[], None] | None = None) -> None:
        assert rate == RATE
        if started is not None:
            started()
        self.played.append(self._texts[pcm])


@dataclass
class EchoVad:
    """Hears the owner's speech and the wake line's echo as speech."""

    @staticmethod
    def speech_probability(frame: NDArray[np.int16]) -> float:
        return 1.0 if frame[0] in {SPEECH[0], ECHO[0]} else 0.0

    def reset(self) -> None:
        pass


def _acks(
    lines: Lines, name: Callable[[], str] = lambda: "Alex", voice: Callable[[], Hashable] = int
) -> Acknowledgements:
    acks = Acknowledgements(lines.render, lines.play, voice=voice, name=name)
    until(acks.refresh)()
    return acks


def _voice_loop(
    agent: Agent | RealAgent,
    mic: Mic,
    speaker: Speaker,
    acks: Acknowledgements | None,
    *,
    cfg: AudioConfig = SPOKEN,
    pc: PcAudio | None = None,
    transcribe: Callable[[NDArray[np.int16]], str] = lambda _samples: "pause the music",
    due: Callable[[], Sequence[Due]] = tuple,
    vad: EchoVad | None = None,
    clock: Clock | None = None,
) -> VoiceLoop:
    listener = None if pc is None else PcListener(pc, Wake(), EchoVad(), None)
    return VoiceLoop(
        agent,
        mic,
        Wake(),
        vad or EchoVad(),
        speaker,
        cfg,
        transcribe,
        pc=listener,
        clock=clock or Clock(),
        pc_retry_s=0,
        due=due,
        acknowledgements=acks,
    )


def _run(loop: VoiceLoop) -> None:
    stop = threading.Event()
    try:
        loop.run(stop.is_set)
    finally:
        stop.set()


def _line_over() -> None:
    """A script step: wait until the line's player has ended, so the cut is told it at once."""
    until(
        lambda: not any(t.name == "jarvis-chime" and t.is_alive() for t in threading.enumerate())
    )()


# A request said once the wake line is over: words said over the line are cut with it.
SAID_AFTER = [WAKE, _line_over, *[SILENCE] * 10, SPEECH, SPEECH, SPEECH, *[SILENCE] * 5]


def _slow(text: str = "Done.") -> Callable[[str, Hooks, Origin], str]:
    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        threading.Event().wait(SLOW_S)
        return text

    return reply


@pytest.fixture
def quick_taken_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_speech, "TAKEN_LINE_S", 0.02)


def test_spoken_acknowledgements_are_the_default() -> None:
    assert AudioConfig().acknowledge == "spoken"


def test_the_wake_word_is_answered_with_a_line_that_names_the_owner() -> None:
    lines = Lines()
    speaker = Speaker()

    _run(_voice_loop(Agent(), Mic(*SAID_AFTER), speaker, _acks(lines)))

    assert len(lines.played) == 1
    assert lines.played[0] in NAMED | PLAIN  # some lines name the owner, not every one
    assert "listening" not in speaker.cues  # the line takes the chime's place
    assert speaker.said == ["Done."]


def test_without_an_owner_name_the_wake_line_names_nobody() -> None:
    lines = Lines()

    _run(_voice_loop(Agent(), Mic(*SAID_AFTER), Speaker(), _acks(lines, name=str)))

    assert len(lines.played) == 1
    assert lines.played[0] in PLAIN


def test_nothing_is_synthesized_between_the_wake_word_and_the_answer() -> None:
    lines = Lines()
    acks = _acks(lines)
    made = list(lines.rendered)
    heard: list[int] = []

    def transcribe(_samples: NDArray[np.int16]) -> str:
        heard.append(len(lines.rendered))  # listening started and ended with nothing made
        return "pause the music"

    _run(_voice_loop(Agent(), Mic(*SAID_AFTER), Speaker(), acks, transcribe=transcribe))

    assert lines.played  # a line was spoken
    assert heard == [len(made)]
    assert lines.rendered == made


def test_the_wake_line_is_cut_out_of_what_is_transcribed() -> None:
    heard: list[NDArray[np.int16]] = []

    def transcribe(samples: NDArray[np.int16]) -> str:
        heard.append(samples)
        return "pause the music"

    def capture(cfg: AudioConfig) -> list[NDArray[np.int16]]:
        heard.clear()
        lines = Lines()
        # The line's echo, then more silence than ends a request, then the request. The line and
        # the silence after it are longer than the no-speech wait (1 s), which waits that much
        # longer for the request.
        mic = Mic(
            WAKE,
            _line_over,
            *[ECHO] * 5,
            *[SILENCE] * 8,
            SPEECH,
            SPEECH,
            SPEECH,
            *[SILENCE] * 5,
        )
        _run(_voice_loop(Agent(), mic, Speaker(), _acks(lines), cfg=cfg, transcribe=transcribe))
        return list(heard)

    spoken = capture(SPOKEN)
    assert len(spoken) == 1
    assert ECHO[0] not in spoken[0]
    assert SPEECH[0] in spoken[0]
    # Without the line, the chime is all that plays, and what the microphone heard is the request.
    sounds = capture(SOUNDS)
    assert ECHO[0] in sounds[0]


def test_the_wake_line_is_cut_while_it_still_plays() -> None:
    # A player that starts late: the line is cut for as long as it plays, and a moment after.
    heard: list[NDArray[np.int16]] = []
    playing = threading.Event()
    ended = threading.Event()
    lines = Lines()

    def play(pcm: bytes, rate: int, started: Callable[[], None] | None = None) -> None:
        lines.play(pcm, rate, started)
        playing.set()
        ended.wait(5)

    def transcribe(samples: NDArray[np.int16]) -> str:
        heard.append(samples)
        return "pause the music"

    acks = Acknowledgements(lines.render, play, voice=int, name=lambda: "Alex")
    until(acks.refresh)()
    tail = int(np.ceil(LINE_TAIL_S / (FRAME / RATE)))
    mic = Mic(
        WAKE,
        until(playing.is_set),
        *[ECHO] * 12,  # longer than the line itself
        ended.set,
        _line_over,
        *[ECHO] * tail,  # the moment after it ended
        *[SILENCE] * 2,
        SPEECH,
        SPEECH,
        *[SILENCE] * 5,
    )
    loop = _voice_loop(Agent(), mic, Speaker(), acks, cfg=SPOKEN, transcribe=transcribe)

    _run(loop)

    assert len(heard) == 1
    assert ECHO[0] not in heard[0]
    assert SPEECH[0] in heard[0]


def test_a_wake_line_takes_the_greeting_s_place() -> None:
    greeting = CFG.model_copy(update={"wake_greeting_s": 0.2, "no_speech_timeout_s": 1.0})
    alone = [WAKE, *[SILENCE] * 60]

    sounds = Speaker()
    _run(
        _voice_loop(
            Agent(),
            Mic(*alone),
            sounds,
            _acks(Lines()),
            cfg=greeting.model_copy(update={"acknowledge": "sounds"}),
        )
    )
    spoken = Speaker()
    lines = Lines()
    _run(_voice_loop(Agent(), Mic(*alone), spoken, _acks(lines), cfg=greeting))

    assert set(sounds.said) <= set(greetings("Alex"))  # some greetings name the owner
    assert sounds.said  # today's greeting, after the chime
    assert len(lines.played) == 1
    assert spoken.said == []  # the line said it already
    assert spoken.cues == ["dropped"]  # nothing was taken


@pytest.mark.usefixtures("quick_taken_line")
def test_a_request_that_takes_a_moment_is_acknowledged_before_its_answer() -> None:
    lines = Lines()
    speaker = Speaker()
    agent = Agent()

    def reply(_text: str, _hooks: Hooks, _origin: Origin) -> str:
        until(lambda: len(lines.played) == 2)()
        return "Done."

    agent.reply = reply

    _run(_voice_loop(agent, Mic(*SAID_AFTER), speaker, _acks(lines)))

    assert lines.played[1] in TAKEN_LINES
    assert speaker.said == ["Done."]
    assert "heard" not in speaker.cues  # the spoken line takes the heard cue's place


@pytest.mark.usefixtures("quick_taken_line")
def test_the_taken_line_is_skipped_when_the_answer_is_ready_first() -> None:
    lines = Lines()
    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Here it is.")
        threading.Event().wait(SLOW_S)
        return ""

    _run(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, _acks(lines)))

    assert len(lines.played) == 1  # the wake line only
    assert speaker.said == ["Here it is."]


@pytest.mark.usefixtures("quick_taken_line")
def test_the_taken_line_is_skipped_once_the_model_writes_the_answer() -> None:
    lines = Lines()
    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        hooks.answering()  # the answer's words are on their way, not yet a whole piece
        threading.Event().wait(SLOW_S)  # well past the taken line's moment
        return "Here it is."

    _run(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, _acks(lines)))

    assert len(lines.played) == 1  # the wake line only
    assert speaker.said == ["Here it is."]


@pytest.mark.usefixtures("quick_taken_line")
def test_the_answer_is_made_while_the_taken_line_plays_and_heard_after_it() -> None:
    lines = Lines()
    playing, release = threading.Event(), threading.Event()
    handed: list[bool] = []  # whether the answer reached the speaker while the line played
    gate_held: list[bool] = []  # whether the speaker's gate waited for the line

    def play(pcm: bytes, rate: int, started: Callable[[], None] | None = None) -> None:
        lines.play(pcm, rate, started)
        if lines.played[-1] in TAKEN_LINES:
            playing.set()
            release.wait(WAIT_S)

    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        assert playing.wait(WAIT_S)
        hooks.speak("Here it is.")  # returns at once: the speaker may make it meanwhile
        handed.append(speaker.said == ["Here it is."] and not release.is_set())
        gate = threading.Thread(target=speaker.gates[0], daemon=True)
        gate.start()
        gate.join(0.05)
        gate_held.append(gate.is_alive())
        release.set()
        gate.join(WAIT_S)
        gate_held.append(gate.is_alive())
        return ""  # the fake agent would say a returned reply again

    acks = Acknowledgements(lines.render, play, voice=int, name=lambda: "Alex")
    until(acks.refresh)()
    _run(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, acks))

    assert lines.played[1] in TAKEN_LINES
    assert handed == [True]
    assert gate_held == [True, False]  # played only once the line had ended
    assert speaker.said == ["Here it is."]


@dataclass
class HeldTakenLine(Lines):
    """Keep the spoken acknowledgement playing until the test releases it."""

    playing: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)

    @override
    def play(self, pcm: bytes, rate: int, started: Callable[[], None] | None = None) -> None:
        super().play(pcm, rate, started)
        if self.played[-1] in TAKEN_LINES:
            self.playing.set()
            self.release.wait(WAIT_S)


@pytest.mark.usefixtures("quick_taken_line")
@pytest.mark.parametrize("chunks", [("First. Second.",), ("First.", "Second.")])
def test_a_later_reply_piece_waits_for_the_taken_line_even_if_the_first_makes_no_sound(
    chunks: tuple[str, ...],
) -> None:
    lines = HeldTakenLine()
    speaker = Speaker()
    waiting: list[Callable[[], object]] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        try:
            assert lines.playing.wait(WAIT_S)
            for chunk in chunks:
                hooks.speak(chunk)
            waiting.extend(speaker.gates)
        finally:
            lines.release.set()
        return ""

    _run(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, _acks(lines)))

    assert speaker.said == ["First.", "Second."]
    # Either piece can be the first to reach the player if synthesis yields no sound.
    assert len(waiting) == len(speaker.said)


@pytest.mark.usefixtures("quick_taken_line")
def test_the_taken_line_does_not_trigger_speech_barge_in_while_the_reply_is_queued() -> None:
    lines = HeldTakenLine()
    speaker = Playing()
    heard_echo = threading.Event()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        try:
            assert lines.playing.wait(WAIT_S)
            hooks.speak("Here it is.")
            assert heard_echo.wait(WAIT_S)
        finally:
            lines.release.set()
            speaker.release.set()
        return ""

    cfg = SPOKEN.model_copy(update={"barge_in_mode": "speech"})
    mic = Mic(
        *SAID_AFTER,
        until(lambda: speaker.busy),
        *[ECHO] * len(SPOKEN_OVER),
        *[SILENCE] * 16,
        heard_echo.set,
    )

    _run(_voice_loop(Agent(reply), mic, speaker, _acks(lines), cfg=cfg))

    assert speaker.said == ["Here it is."]
    assert speaker.held == 0


@pytest.mark.usefixtures("quick_taken_line")
def test_the_failed_cue_waits_for_the_taken_line_after_speech_has_been_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines = HeldTakenLine()
    speaker = Speaker()
    failed = threading.Event()
    failed_early: list[bool] = []

    def chime(kind: str, started: Callable[[], None] | None = None) -> None:
        original_chime(kind, started)
        if kind == "failed":
            failed.set()

    original_chime = speaker.chime
    monkeypatch.setattr(speaker, "chime", chime)

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        assert hooks.recorded is not None
        try:
            assert lines.playing.wait(WAIT_S)
            hooks.speak("Here it is.")
            hooks.recorded({"event": "model_error"})
            failed_early.append(failed.wait(0.1))
        finally:
            lines.release.set()
        assert failed.wait(WAIT_S)
        return ""

    _run(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, _acks(lines)))

    assert failed_early == [False]


@pytest.mark.usefixtures("quick_taken_line")
def test_the_taken_line_is_skipped_while_something_else_plays() -> None:
    lines = Lines()
    speaker = Speaker(busy=True)

    _run(_voice_loop(Agent(_slow()), Mic(*SAID_AFTER), speaker, _acks(lines)))

    assert len(lines.played) == 1


def test_a_slow_operation_is_named_as_it_starts() -> None:
    speaker = Speaker()
    lines = Lines()
    patient = SPOKEN.model_copy(update={"working_line_s": 30.0})

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.recorded is not None
        hooks.recorded({"event": "tool_call", "op": "weather"})
        hooks.started_slow("weather")
        return "Done."

    _run(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, _acks(lines), cfg=patient))

    assert speaker.said == ["Checking the weather.", "Done."]


@pytest.mark.usefixtures("quick_taken_line")
def test_sounds_mode_keeps_the_cues() -> None:
    lines = Lines()
    speaker = Speaker()

    _run(_voice_loop(Agent(_slow()), Mic(*SAID_AFTER), speaker, _acks(lines), cfg=SOUNDS))

    assert lines.played == []
    assert speaker.cues == ["listening", "heard"]


@pytest.mark.usefixtures("quick_taken_line")
def test_off_keeps_only_the_wake_chime() -> None:
    lines = Lines()
    speaker = Speaker()

    _run(_voice_loop(Agent(_slow()), Mic(*SAID_AFTER), speaker, _acks(lines), cfg=OFF))

    assert lines.played == []
    assert speaker.cues == ["listening"]


@pytest.mark.usefixtures("quick_taken_line")
def test_before_the_lines_are_made_the_cues_stand_in() -> None:
    held = threading.Event()
    lines = Lines()

    def render(text: str) -> tuple[bytes, int]:
        held.wait(5)
        return lines.render(text)

    acks = Acknowledgements(render, lines.play, voice=int, name=lambda: "Alex")
    speaker = Speaker()
    try:
        _run(_voice_loop(Agent(_slow()), Mic(*SAID_AFTER), speaker, acks))
    finally:
        held.set()

    assert lines.played == []
    assert speaker.cues == ["listening", "heard"]


@pytest.mark.usefixtures("quick_taken_line")
def test_pc_audio_gets_a_wake_line_naming_no_owner_and_no_taken_line() -> None:
    lines = Lines()
    speaker = Speaker()
    agent = Agent(_slow())

    _run(
        _voice_loop(
            agent, Mic(Idle(lambda: bool(agent.calls))), speaker, _acks(lines), pc=PcAudio(*REQUEST)
        )
    )

    assert [origin for _, origin in agent.calls] == [Origin.PC_AUDIO]
    assert len(lines.played) == 1
    assert lines.played[0] in FRIENDLY | PLAIN  # "Friend" with no caller name set
    assert speaker.cues == []  # neither the wake chime nor the heard cue


def test_a_wake_word_pc_audio_said_too_is_answered_without_the_owners_name() -> None:
    # Whoever said it may be anyone in a call.
    clock = Clock()
    lines = Lines()
    holder: list[VoiceLoop] = []

    def pc_heard() -> None:  # the PC-audio watcher heard the same wake word
        holder[0].note_pc_wake(clock.now)

    mic = Mic(pc_heard, *SAID_AFTER)
    holder.append(_voice_loop(Agent(), mic, Speaker(), _acks(lines), clock=clock))

    _run(holder[0])

    assert len(lines.played) == 1
    assert lines.played[0] in FRIENDLY | PLAIN  # the caller may be anyone: "Friend", never "Alex"


@pytest.mark.usefixtures("quick_taken_line")
def test_a_scheduled_request_is_not_acknowledged() -> None:
    lines = Lines()
    speaker = Speaker()
    agent = Agent(_slow())
    job = Job(2, "do", "pause the music", "none", "", (), 0, 1000.0)

    _run(_voice_loop(agent, Mic(SILENCE), speaker, _acks(lines), due=DueJobs([Due(job, 1.0)])))

    assert agent.scheduled == [True]  # it ran
    assert lines.played == []
    assert speaker.cues == []


def test_the_wake_word_spoken_over_jarvis_keeps_the_chime() -> None:
    lines = Lines()
    speaker = Playing()
    replies = iter(["Here is a long answer.", "Done."])
    mic = Mic(*SAID_AFTER, until(lambda: speaker.busy), WAKE, *REQUEST[1:])

    _run(_voice_loop(Agent(lambda _t, _h, _o: next(replies)), mic, speaker, _acks(lines)))

    assert len(lines.played) == 1  # the first wake word's line
    assert speaker.cues.count("listening") == 1  # the wake word said over the answer


def test_a_progress_line_can_be_said_while_the_request_is_quiet() -> None:
    # The seam for the model's own narration (#120): said only while no answer is on its way.
    speaker = Speaker()
    loops: list[VoiceLoop] = []
    said: list[bool] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        said.append(loops[0].say_progress("Checking your playlists."))
        assert hooks.speak is not None
        hooks.speak("Found them.")
        said.append(loops[0].say_progress("Still checking."))
        return ""

    loops.append(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, _acks(Lines())))
    _run(loops[0])

    assert said == [True, False]
    assert speaker.said == ["Checking your playlists.", "Found them."]


def test_no_progress_line_outside_a_request() -> None:
    loop = _voice_loop(Agent(), Mic(), Speaker(), None)

    assert loop.say_progress("Checking.") is False


# The model's own lines about its work (#120), handed over by the agent (`Hooks.narrate`).


@dataclass
class _Ordered(Speaker):
    """A speaker that notes each line queued in `order`, beside what the test notes there."""

    order: list[str] = field(default_factory=list[str])

    @override
    def queue(
        self, text: str, *, track_reply: bool = False, after: Callable[[], object] | None = None
    ) -> None:
        super().queue(text, track_reply=track_reply, after=after)
        self.order.append(f"said: {text}")


def test_the_models_line_is_said_and_takes_the_waiting_lines_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Said in the fixed line's place: the next one waits the gap after it, not the first gap.
    monkeypatch.setattr(voice_speech, "PROGRESS_AGAIN_S", (30.0, 30.0))
    speaker = Speaker()
    soon = SPOKEN.model_copy(update={"working_line_s": 0.05})
    said: list[bool] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        said.append(hooks.narrate("Let me look into that."))
        threading.Event().wait(0.3)  # well past when the first fixed line was due
        return "Here it is."

    _run(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, _acks(Lines()), cfg=soon))

    assert said == [True]
    assert speaker.said == ["Let me look into that.", "Here it is."]


def test_a_step_without_the_models_line_still_gets_the_fixed_one() -> None:
    speaker = Speaker()
    soon = SPOKEN.model_copy(update={"working_line_s": 0.05})

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.recorded is not None
        hooks.recorded({"event": "model_call"})
        until(lambda: len(speaker.said) == 1)()
        return "Here it is."

    _run(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, _acks(Lines()), cfg=soon))

    assert speaker.said == ["Still thinking.", "Here it is."]


def test_no_taken_line_follows_the_models_own_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_speech, "TAKEN_LINE_S", 0.1)
    lines = Lines()
    speaker = Speaker()

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        hooks.narrate("Checking the web for that.")
        threading.Event().wait(0.3)  # past when the taken line was due
        return "Done."

    _run(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, _acks(lines)))

    assert len(lines.played) == 1  # the wake line only
    assert speaker.said == ["Checking the web for that.", "Done."]


@pytest.mark.usefixtures("quick_taken_line")
def test_the_models_line_is_queued_during_the_taken_line_and_plays_after_it() -> None:
    lines = HeldTakenLine()
    speaker = Speaker()
    gate_held: list[bool] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert lines.playing.wait(WAIT_S)
        try:
            assert hooks.narrate("Checking the web for that.")
            assert not lines.release.is_set()
            assert len(speaker.gates) == 1
            gate = threading.Thread(target=speaker.gates[0], daemon=True)
            gate.start()
            gate.join(0.05)
            gate_held.append(gate.is_alive())
        finally:
            lines.release.set()
        gate.join(WAIT_S)
        gate_held.append(gate.is_alive())
        return "Done."

    _run(_voice_loop(Agent(reply), Mic(*SAID_AFTER), speaker, _acks(lines)))

    assert lines.played[1] in TAKEN_LINES
    assert gate_held == [True, False]
    assert speaker.said == ["Checking the web for that.", "Done."]


def test_a_scheduled_request_says_no_line_of_the_models() -> None:
    speaker = Speaker()
    said: list[bool] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        said.append(hooks.narrate("Checking the web for that."))
        return "Done."

    agent = Agent(reply)
    job = Job(2, "do", "look it up", "none", "", (), 0, 1000.0)

    _run(_voice_loop(agent, Mic(SILENCE), speaker, _acks(Lines()), due=DueJobs([Due(job, 1.0)])))

    assert agent.scheduled == [True]
    assert said == [False]
    assert "Checking the web for that." not in speaker.said


def test_a_research_request_says_the_models_lines_while_its_look_ups_run() -> None:
    # The real agent, a scripted model: each line is said before its look-up runs, the answer
    # after the last, and no line over the answer.
    speaker = _Ordered()

    def run(args: dict[str, Any]) -> Result:
        speaker.order.append(f"ran: {args['query']}")
        return Result("Some pages about it.", Origin.WEB)

    search = Operation(
        "web_search",
        "Search the web.",
        {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        run,
        side_effect=False,
        concurrent=True,
        slow=True,
        narrated=True,
    )
    first = "Let me see what people say about standing desks."
    second = "Most like them, so I'm checking what they say about back pain."
    answer = "Most people say they help, if you switch between sitting and standing."
    model = ScriptedModel(
        [
            call("web_search", {"query": "standing desks", PROGRESS: first}),
            call("web_search", {"query": "standing desk back pain", PROGRESS: second}, "c2"),
            say(answer),
        ]
    )
    agent = RealAgent(
        model, Registry([search, no_action_operation()]), "system", AuditLog(None), {}
    )
    patient = SPOKEN.model_copy(update={"working_line_s": 30.0})

    _run(_voice_loop(agent, Mic(*SAID_AFTER), speaker, _acks(Lines()), cfg=patient))

    assert speaker.order == [
        f"said: {first}",
        "ran: standing desks",
        f"said: {second}",
        "ran: standing desk back pain",
        f"said: {answer}",
    ]


# The lines themselves: made ahead on a thread of their own, again when the voice or the name
# changes, and never the same one twice running.


def test_the_lines_are_made_on_a_thread_and_ready_once_made() -> None:
    lines = Lines()
    acks = Acknowledgements(lines.render, lines.play, voice=int, name=lambda: "Alex")

    until(acks.refresh)()

    named = acks.wake_line(named=True)
    plain = acks.wake_line(named=False)
    taken = acks.taken_line()
    assert named is not None
    assert named.text in NAMED | PLAIN
    assert plain is not None
    assert plain.text in FRIENDLY | PLAIN
    assert taken is not None
    assert taken.text in TAKEN_LINES
    assert named.seconds == pytest.approx(LINE_S)
    assert set(lines.rendered) == NAMED | FRIENDLY | PLAIN | set(TAKEN_LINES)


def test_the_plain_wake_lines_answer_while_the_other_lines_are_still_made() -> None:
    held = threading.Event()
    lines = Lines()

    def render(text: str) -> tuple[bytes, int]:
        if text not in PLAIN:
            held.wait(5)
        return lines.render(text)

    acks = Acknowledgements(render, lines.play, voice=int, name=lambda: "Alex")
    try:
        acks.refresh()
        until(lambda: acks.wake_line(named=True) is not None)()
        line = acks.wake_line(named=True)
        assert line is not None
        assert line.text in PLAIN
        assert acks.taken_line() is None
        assert acks.refresh() is False
    finally:
        held.set()

    until(acks.refresh)()
    assert acks.taken_line() is not None


def test_the_lines_are_made_again_when_the_name_changes() -> None:
    lines = Lines()
    name = ["Alex"]
    acks = _acks(lines, name=lambda: name[0])

    name[0] = "Sam"

    early = acks.wake_line(named=True)
    assert early is None or early.text in PLAIN  # never the old name
    until(acks.refresh)()
    line = acks.wake_line(named=True)
    assert line is not None
    assert line.text in {template.format(name="Sam") for template, _plain in WAKE_LINES} | PLAIN


def test_the_lines_are_made_again_when_the_voice_changes() -> None:
    lines = Lines()
    voice = [1]
    acks = _acks(lines, voice=lambda: voice[0])
    made = len(lines.rendered)

    voice[0] = 2

    assert acks.taken_line() is None  # not in the old voice
    until(acks.refresh)()
    assert len(lines.rendered) == 2 * made


def test_nothing_is_made_again_while_nothing_changed() -> None:
    lines = Lines()
    acks = _acks(lines)
    made = len(lines.rendered)

    for _ in range(5):
        assert acks.refresh()
        assert acks.wake_line(named=True) is not None

    assert len(lines.rendered) == made


def test_lines_that_cannot_be_made_are_not_tried_again_for_the_same_voice() -> None:
    lines = Lines(failing=True)
    acks = Acknowledgements(lines.render, lines.play, voice=int, name=lambda: "Alex")

    assert acks.refresh() is False
    until(lambda: len(lines.rendered) == 1)()
    for _ in range(5):
        assert acks.refresh() is False
        threading.Event().wait(0.01)

    assert len(lines.rendered) == 1
    assert acks.wake_line(named=True) is None


def test_a_line_never_comes_twice_running() -> None:
    acks = _acks(Lines())

    for draw in (
        lambda: acks.wake_line(named=True),
        lambda: acks.wake_line(named=False),
        acks.taken_line,
    ):
        texts = [line.text for _ in range(40) if (line := draw()) is not None]
        assert len(texts) == 40
        assert all(a != b for a, b in itertools.pairwise(texts))


def test_a_named_and_a_plain_line_of_one_kind_count_as_the_same_line() -> None:
    acks = _acks(Lines())
    plain = {
        template.format(name=who): bare
        for template, bare in WAKE_LINES
        for who in ("Alex", "Friend")
    }

    texts: list[str] = []
    for named in [True, False] * 20:
        line = acks.wake_line(named=named)
        assert line is not None
        texts.append(plain.get(line.text, line.text))

    assert all(a != b for a, b in itertools.pairwise(texts))


def test_no_line_holds_the_wake_word() -> None:
    every = [*NAMED, *PLAIN, *TAKEN_LINES]

    assert not [line for line in every if "jarvis" in line.lower()]


def test_a_name_that_cannot_be_read_leaves_the_cues_in_place() -> None:
    def name() -> str:
        msg = "the config file is gone"
        raise OSError(msg)

    lines = Lines()
    acks = Acknowledgements(lines.render, lines.play, voice=int, name=name)
    speaker = Speaker()

    assert acks.refresh() is False
    _run(_voice_loop(Agent(), Mic(*SAID_AFTER), speaker, acks))

    assert lines.rendered == []
    assert speaker.cues == ["listening", "heard"]


def test_a_bare_wake_word_is_greeted_with_the_owners_name_in_some_lines() -> None:
    """Some greetings name the owner when a name is set (the owner, 2026-12-03); none without."""
    named = greetings("Alex")

    assert set(GREETINGS) < set(named)
    assert {line for line in named if "Alex" in line} == set(named) - set(GREETINGS)
    assert len(set(named) - set(GREETINGS)) >= 3
    assert greetings("") == list(GREETINGS)
    assert greetings("   ") == list(GREETINGS)


def test_some_wake_lines_name_the_owner_or_pc_audios_caller_and_some_do_not() -> None:
    """The owner, 2026-12-03: a name in some lines; PC audio's caller by its name, or Friend."""
    acks = Acknowledgements(
        Lines().render, Lines().play, voice=int, name=lambda: "Alex", caller=lambda: "Robin"
    )
    until(acks.refresh)()

    owners = {line.text for line in (acks.wake_line(named=True) for _ in range(60)) if line}
    callers = {line.text for line in (acks.wake_line(named=False) for _ in range(60)) if line}

    assert owners & NAMED
    assert owners & PLAIN
    assert owners <= NAMED | PLAIN
    robin = {template.format(name="Robin") for template, _plain in WAKE_LINES}
    assert callers & robin
    assert callers & PLAIN
    assert not any("Alex" in text for text in callers)
    assert acks.name(owner=False) == "Robin"
    assert _acks(Lines()).name(owner=False) == "Friend"  # PC audio's caller with no name set
