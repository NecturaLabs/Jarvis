"""The voice loop's timings, the lines it says on its own and the states it moves through."""

import time
from enum import StrEnum

from jarvis_host.audio import FRAME, RATE

SLEPT_S = 2.0  # the boot clock running this far ahead of the monotonic one is a suspend


def time_asleep() -> float:
    """Return how long the PC has been suspended since it booted, in seconds.

    The boot clock counts the time asleep and the monotonic clock does not (Linux).
    """
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()


FRAME_S = FRAME / RATE
# The least speech in a request after the wake word, two 80 ms frames: saying the wake word already
# shows the intent, so only what Whisper turns into words from a click or a knock (one frame) is
# dropped, and a short command such as "stop" is not.
MIN_REQUEST_SPEECH_S = 0.15
# A request heard without the wake word must hold more speech than a cough, a click or a word
# from the room: four 80 ms frames.
MIN_FOLLOW_UP_SPEECH_S = 0.3
# The frames kept from before speech is detected, the detected one included: 320 ms of lead, so
# a soft first sound the detector was not yet sure of is not cut off.
PRE_ROLL_FRAMES = 5
# The wake word's tail is kept only when speech follows it within this many frames (160 ms):
# then the request was said straight after the wake word and may start inside the tail.
TAIL_GAP_FRAMES = 2
WAKE_DEDUPE_S = 2.0
# How long the owner has to start a request after the wake word said over Jarvis's speech, which
# is held meanwhile: with no request by then, the reply goes on from the sentence it cut. LiveKit
# Agents resumes after the same 2 s (`false_interruption_timeout`).
RESUME_AFTER_S = 2.0
# How often the agent, waiting for its reply to be heard (`Hooks.until_heard`), looks whether it
# has played.
STEER_POLL_S = 0.05
# With `audio.barge_in_mode = "speech"`, this much unbroken speech in the microphone while Jarvis
# speaks holds the speech as the wake word does; the frames heard stay the start of the request.
BARGE_SPEECH_S = 0.5
# Trailing silence after which a request is transcribed early, while the end of speech is still
# waited for (`audio.end_silence_s`); the result is used only when nothing more was said.
EARLY_AFTER_S = 0.3
PC_ECHO_WAIT_S = 2 * FRAME_S  # give the PC wake detector two frames to catch up to the mic
SCREEN_GRACE_S = 10.0  # no screen check starts this soon after a request, speech or a line
SCREEN_LOCK_CACHE_S = 5.0  # how long the answer to "is the screen locked" is kept
PAUSED_POLL_S = 1.0  # how often a paused PC-audio watcher looks whether Jarvis was resumed
SCREEN_LOCK_MAX_S = 60.0  # the longest it is kept while the screen stays locked (it doubles)
SORRY_INTERNAL = "Something went wrong on my side, so that request stopped."
UNHEARD = "I can't reach what turns speech into text."
NO_SPEECH = "no speech"  # why a capture that timed out before any speech ended
END_OF_SPEECH = "end of speech"  # why a capture that ended on trailing silence ended
WAKING = "One moment, waking up."
STILL_WAITING = "Still loading the model."
# After the first working line (`audio.working_line_s`), the seconds from one line to the next
# while still nothing was said: lines at 3, 23 and 63 s by default, three at most in a request
# (the owner, 2026-12-02: closer lines said nothing new).
PROGRESS_AGAIN_S = (20.0, 40.0)
# The quiet thinking sound (`audio.thinking_sound`): the first after this many seconds of a request
# with nothing said, then one each `THINKING_EVERY_S` while still nothing is.
THINKING_FIRST_S = 1.0
THINKING_EVERY_S = 2.5
# With spoken acknowledgements, the line for a request taken is due this far into the agent's work,
# unless words are on their way or anything plays by then (#119).
TAKEN_LINE_S = 0.5
# Said instead when the work has not changed since the last line.
STILL_LINES = ("Still working on it.", "This one is taking a while.")


class State(StrEnum):
    """Where the loop is."""

    IDLE = "idle"
    CAPTURE = "capture"
    TRANSCRIBE = "transcribe"
    THINK = "think"
    SPEAK = "speak"
    FOLLOW_UP = "follow-up"  # listening for a request without the wake word after a reply
    NO_MIC = "no-mic"  # the microphone's capture ended on its own; waiting to reopen it


# A wake word alone is greeted aloud, never the same way twice running, and the request after it
# is taken without another wake word. Heard in PC audio (the owner's choice, 2026-11-28), a bare
# wake word is greeted at once; at the microphone the chime plays at once and the greeting follows
# when nothing is said for `audio.wake_greeting_s` (the owner, 2026-12-01: too little was said aloud
# when Jarvis heard its name, so an owner who waited after it thought it had not heard).
GREETINGS = (
    "Yes?",
    "Hi.",
    "I'm listening.",
    "Go ahead.",
    "Listening.",
    "Yes, go ahead.",
    "Here. What do you need?",
    "Hi, I'm listening.",
)
# Greetings that name the owner, mixed in with those above when a name is set, at the microphone
# or in PC audio (the owner, 2026-12-03): some greetings say it, not every one.
NAMED_GREETINGS = (
    "Yes, {name}?",
    "Hi {name}, I'm listening.",
    "I'm listening, {name}.",
    "Go ahead, {name}.",
)


def greetings(name: str) -> list[str]:
    """Return the greetings to choose from: the plain ones, and with a name those naming it."""
    name = name.strip()
    return [*GREETINGS, *(line.format(name=name) for line in NAMED_GREETINGS if name)]


PC_PROMPT_WAIT_S = 10.0
# How long a microphone request taken as PC audio waits for a PC capture still going, to see
# whether it holds the same words (#115): about a request's trailing silence and a little more.
PC_LINK_WAIT_S = 3.0
MAX_PC_REQUESTS = 16  # bound the RAM held by requests from outside the microphone
