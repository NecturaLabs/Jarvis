"""Words said over Jarvis while it works or speaks steer the request in flight (owner, 2026-12-03).

The owner's words steer any request; words heard in PC audio steer only a request PC audio
began, never the owner's. A wake word with nothing after it lets the reply go on, and words the
request ended before taking are answered as a request of their own.
"""

import threading
from typing import TYPE_CHECKING, override

from scripted_model import ScriptedModel, say
from test_voice import (
    CFG,
    REQUEST,
    SILENCE,
    WAKE,
    Agent,
    Clock,
    Mic,
    Playing,
    Vad,
    Wake,
    until,
)

from jarvis.agent import Agent as RealAgent
from jarvis.audit import AuditLog
from jarvis.operations import Registry
from jarvis.policy import Origin
from jarvis_host.app import no_action_operation
from jarvis_host.audioerror import SpeechServerError
from jarvis_host.voice import UNHEARD, VoiceLoop

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import numpy as np
    from numpy.typing import NDArray
    from test_voice import Speaker

    from jarvis.agent import Hooks
    from jarvis.config import AudioConfig


def _voice(
    agent: Agent | RealAgent,
    mic: Mic,
    speaker: Speaker,
    words: Iterator[str],
    *,
    cfg: AudioConfig = CFG,
    clock: Clock | None = None,
    audit: AuditLog | None = None,
    locked: Callable[[], bool] = lambda: False,
) -> VoiceLoop:
    def transcribe(_samples: NDArray[np.int16]) -> str:
        return next(words)

    return VoiceLoop(
        agent,
        mic,
        Wake(),
        Vad(),
        speaker,
        cfg,
        transcribe,
        clock=clock or Clock(),
        audit=audit,
        locked=locked,
    )


def _run(loop: VoiceLoop) -> None:
    stop = threading.Event()
    try:
        loop.run(stop.is_set)
    finally:
        stop.set()


def test_the_owner_steers_the_reply_being_played_in_the_same_request() -> None:
    # The acceptance case end to end: the real agent, a reply that plays, the owner's words.
    audit = AuditLog(None)
    whole = "First point. Second point. Third point."
    model = ScriptedModel([say(whole), say("The first point stands.")])
    agent = RealAgent(model, Registry([no_action_operation()]), "system", audit, {})
    speaker = Playing()

    def first_heard() -> None:
        speaker.heard.append("First point.")

    mic = Mic(*REQUEST, until(lambda: speaker.busy), first_heard, WAKE, *REQUEST[1:])
    words = iter(("tell me three points", "only the first one"))

    _run(_voice(agent, mic, speaker, words, audit=audit))

    assert speaker.said == [
        "First point.",
        "Second point.",
        "Third point.",
        "The first point stands.",
    ]
    assert (speaker.held, speaker.resumed, speaker.hushed) == (1, 0, 1)
    assert [e["text"] for e in audit.events if e["event"] == "request"] == ["tell me three points"]
    steered = [(e["text"], e["origin"]) for e in audit.events if e["event"] == "steered"]
    assert steered == [("only the first one", "owner_speech")]
    assert [e["text"] for e in audit.events if e["event"] == "reply"] == ["The first point stands."]
    sent = [str(m.get("content")) for m in model.seen[1]]
    assert sent[-1] == "(The owner adds, while you work on this request:) only the first one"
    assert any("Jarvis's note" in text and "First point." in text for text in sent)
    assert not any("Second point." in text for text in sent)  # never heard, never shown as said
    assert [turn.reply for turn in agent.memory.turns] == ["The first point stands."]


def test_the_corrected_reply_is_queued_after_the_old_speech_is_hushed() -> None:
    corrected = threading.Event()
    correction_overtook_hush: list[bool] = []

    class SlowHush(Playing):
        @override
        def queue(
            self, text: str, *, track_reply: bool = False, after: Callable[[], object] | None = None
        ) -> None:
            super().queue(text, track_reply=track_reply, after=after)
            if text == "A shorter answer.":
                corrected.set()

        @override
        def hush(self) -> None:
            correction_overtook_hush.append(corrected.wait(0.2))
            super().hush()

    model = ScriptedModel([say("The original answer."), say("A shorter answer.")])
    agent = RealAgent(model, Registry([no_action_operation()]), "system", AuditLog(None), {})
    speaker = SlowHush()
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:])
    words = iter(("tell me about owls", "make it shorter"))

    _run(_voice(agent, mic, speaker, words))

    assert corrected.is_set()
    assert correction_overtook_hush == [False]


def test_a_wake_word_alone_over_the_reply_lets_it_go_on_unsteered() -> None:
    speaker = Playing()
    seen: list[bool] = []

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Here is a long answer.")
        until(lambda: speaker.resumed == 1)()
        seen.append(hooks.steering())
        speaker.release.set()
        return ""

    quiet = [SILENCE] * 120  # past `RESUME_AFTER_S` without a word
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *quiet)

    _run(_voice(Agent(reply), mic, speaker, iter(("tell me a story",))))

    assert seen == [False]
    assert (speaker.held, speaker.resumed, speaker.hushed) == (1, 1, 0)


def test_words_over_a_reply_that_the_speech_server_missed_are_said_to_be_lost() -> None:
    speaker = Playing()
    speaker.on_hush = speaker.release.set
    asked: list[None] = []

    def hear() -> str:
        asked.append(None)
        if len(asked) == 1:
            return "tell me a story"
        msg = "the speech server gave no transcript: ReadTimeout"
        raise SpeechServerError(msg)

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        hooks.speak("Once upon a time.")
        until(hooks.cancelled)()
        return ""

    agent = Agent(reply)
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:])

    _run(_voice(agent, mic, speaker, iter(hear, "")))

    assert len(agent.calls) == 1
    assert speaker.said == ["Once upon a time.", UNHEARD]
    assert len(asked) == 2  # the words over the reply once, not again as a request of their own


def test_words_the_request_ended_before_taking_are_answered_as_a_request_of_their_own() -> None:
    speaker = Playing()
    speaker.on_hush = speaker.release.set

    def reply(text: str, hooks: Hooks, _origin: Origin) -> str:
        if text != "tell me a story":
            return "Okay."
        assert hooks.speak is not None
        hooks.speak("Once upon a time.")
        until(hooks.steering)()
        return ""  # ends without taking them

    agent = Agent(reply)
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:])
    words = iter(("tell me a story", "never mind", "never mind"))

    _run(_voice(agent, mic, speaker, words))

    assert [text for text, _origin in agent.calls] == ["tell me a story", "never mind"]
    assert speaker.said == ["Once upon a time.", "Okay."]
    assert next(words) == "never mind"  # made out once: the request after it reused the words


def test_words_said_over_jarvis_at_the_lock_screen_steer_nothing() -> None:
    # `audio.listen_when_locked` off: at the lock screen the wake word still stops the speech, and
    # nothing said after it is taken, as a steer or as a request.
    locked = [False]
    speaker = Playing()
    speaker.on_hush = speaker.release.set

    def reply(_text: str, hooks: Hooks, _origin: Origin) -> str:
        assert hooks.speak is not None
        locked[0] = True
        hooks.speak("Here is a long answer.")
        until(hooks.cancelled)()
        assert not hooks.steer()
        return ""

    agent = Agent(reply)
    mic = Mic(*REQUEST, until(lambda: speaker.busy), WAKE, *REQUEST[1:])
    words = iter(("tell me a story", "read my messages"))

    _run(_voice(agent, mic, speaker, words, locked=lambda: locked[0]))

    assert agent.calls == [("tell me a story", Origin.OWNER_SPEECH)]
    assert speaker.hushed == 1
