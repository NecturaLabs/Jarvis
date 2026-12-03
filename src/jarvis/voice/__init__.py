"""The voice loop: IDLE -> CAPTURE -> TRANSCRIBE -> THINK -> SPEAK -> IDLE.

One thread owns the microphone and listens for the wake word while IDLE. While Jarvis works or
speaks, a watcher listens for it too (`audio.barge_in`): the owner saying it holds the speech and
the work while what follows is heard; words said then steer the request in flight (`VoiceSteer`),
and without any, Jarvis goes on. PC audio steers only a request PC audio began. A wake word that
came alone is greeted aloud. A sentence that would trigger the wake word by itself cannot be
spoken over, and Jarvis's own voice is drained from the capture once it is done. Every state has a
timeout, and a request that fails is apologised for without ending the loop.

`VoiceLoop` stands on a chain of layer classes, one module each, from `base` up to `loop`.
"""

from jarvis.voice.acklines import Acknowledgements as Acknowledgements
from jarvis.voice.acknowledge import VoiceAcknowledge as VoiceAcknowledge
from jarvis.voice.base import VoiceBase as VoiceBase
from jarvis.voice.capture import EarlyTranscript as EarlyTranscript
from jarvis.voice.capture import capture_utterance as capture_utterance
from jarvis.voice.capture import keep_for_debugging as keep_for_debugging
from jarvis.voice.capture import same_wake as same_wake
from jarvis.voice.capture import why_no_request as why_no_request
from jarvis.voice.capture import with_lead as with_lead
from jarvis.voice.constants import BARGE_SPEECH_S as BARGE_SPEECH_S
from jarvis.voice.constants import EARLY_AFTER_S as EARLY_AFTER_S
from jarvis.voice.constants import END_OF_SPEECH as END_OF_SPEECH
from jarvis.voice.constants import FRAME_S as FRAME_S
from jarvis.voice.constants import GREETINGS as GREETINGS
from jarvis.voice.constants import MAX_PC_REQUESTS as MAX_PC_REQUESTS
from jarvis.voice.constants import MIN_FOLLOW_UP_SPEECH_S as MIN_FOLLOW_UP_SPEECH_S
from jarvis.voice.constants import MIN_REQUEST_SPEECH_S as MIN_REQUEST_SPEECH_S
from jarvis.voice.constants import NO_SPEECH as NO_SPEECH
from jarvis.voice.constants import PAUSED_POLL_S as PAUSED_POLL_S
from jarvis.voice.constants import PC_ECHO_WAIT_S as PC_ECHO_WAIT_S
from jarvis.voice.constants import PC_PROMPT_WAIT_S as PC_PROMPT_WAIT_S
from jarvis.voice.constants import PRE_ROLL_FRAMES as PRE_ROLL_FRAMES
from jarvis.voice.constants import PROGRESS_AGAIN_S as PROGRESS_AGAIN_S
from jarvis.voice.constants import RESUME_AFTER_S as RESUME_AFTER_S
from jarvis.voice.constants import SCREEN_GRACE_S as SCREEN_GRACE_S
from jarvis.voice.constants import SCREEN_LOCK_CACHE_S as SCREEN_LOCK_CACHE_S
from jarvis.voice.constants import SCREEN_LOCK_MAX_S as SCREEN_LOCK_MAX_S
from jarvis.voice.constants import SLEPT_S as SLEPT_S
from jarvis.voice.constants import SORRY_INTERNAL as SORRY_INTERNAL
from jarvis.voice.constants import STILL_LINES as STILL_LINES
from jarvis.voice.constants import STILL_WAITING as STILL_WAITING
from jarvis.voice.constants import TAIL_GAP_FRAMES as TAIL_GAP_FRAMES
from jarvis.voice.constants import WAKE_DEDUPE_S as WAKE_DEDUPE_S
from jarvis.voice.constants import WAKING as WAKING
from jarvis.voice.constants import State as State
from jarvis.voice.constants import greetings as greetings
from jarvis.voice.constants import time_asleep as time_asleep
from jarvis.voice.due import VoiceDue as VoiceDue
from jarvis.voice.hearing import VoiceHearing as VoiceHearing
from jarvis.voice.loop import VoiceLoop as VoiceLoop
from jarvis.voice.parts import HearingSource as HearingSource
from jarvis.voice.parts import MicWake as MicWake
from jarvis.voice.parts import PcListener as PcListener
from jarvis.voice.parts import PcRequest as PcRequest
from jarvis.voice.parts import ScreenChecks as ScreenChecks
from jarvis.voice.parts import Utterance as Utterance
from jarvis.voice.parts import VadModel as VadModel
from jarvis.voice.parts import WakeDetector as WakeDetector
from jarvis.voice.parts import Watching as Watching
from jarvis.voice.pc import VoicePc as VoicePc
from jarvis.voice.request import VoiceRequest as VoiceRequest
from jarvis.voice.screens import VoiceScreens as VoiceScreens
from jarvis.voice.serve import VoiceServe as VoiceServe
from jarvis.voice.speakable import CENT_DIGITS as CENT_DIGITS
from jarvis.voice.speakable import speakable as speakable
from jarvis.voice.speech import VoiceSpeech as VoiceSpeech
from jarvis.voice.steer import VoiceSteer as VoiceSteer
from jarvis.voice.watch import VoiceWatch as VoiceWatch
