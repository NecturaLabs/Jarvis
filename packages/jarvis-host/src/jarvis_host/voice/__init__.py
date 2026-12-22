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

from jarvis_host.speakable import CENT_DIGITS as CENT_DIGITS
from jarvis_host.speakable import speakable as speakable
from jarvis_host.voice.acklines import Acknowledgements as Acknowledgements
from jarvis_host.voice.acknowledge import VoiceAcknowledge as VoiceAcknowledge
from jarvis_host.voice.base import VoiceBase as VoiceBase
from jarvis_host.voice.capture import EarlyTranscript as EarlyTranscript
from jarvis_host.voice.capture import capture_utterance as capture_utterance
from jarvis_host.voice.capture import keep_for_debugging as keep_for_debugging
from jarvis_host.voice.capture import same_wake as same_wake
from jarvis_host.voice.capture import why_no_request as why_no_request
from jarvis_host.voice.capture import with_lead as with_lead
from jarvis_host.voice.constants import BARGE_SPEECH_S as BARGE_SPEECH_S
from jarvis_host.voice.constants import EARLY_AFTER_S as EARLY_AFTER_S
from jarvis_host.voice.constants import END_OF_SPEECH as END_OF_SPEECH
from jarvis_host.voice.constants import FRAME_S as FRAME_S
from jarvis_host.voice.constants import GREETINGS as GREETINGS
from jarvis_host.voice.constants import MAX_PC_REQUESTS as MAX_PC_REQUESTS
from jarvis_host.voice.constants import MIN_FOLLOW_UP_SPEECH_S as MIN_FOLLOW_UP_SPEECH_S
from jarvis_host.voice.constants import MIN_REQUEST_SPEECH_S as MIN_REQUEST_SPEECH_S
from jarvis_host.voice.constants import NO_SPEECH as NO_SPEECH
from jarvis_host.voice.constants import PAUSED_POLL_S as PAUSED_POLL_S
from jarvis_host.voice.constants import PC_ECHO_WAIT_S as PC_ECHO_WAIT_S
from jarvis_host.voice.constants import PC_PROMPT_WAIT_S as PC_PROMPT_WAIT_S
from jarvis_host.voice.constants import PRE_ROLL_FRAMES as PRE_ROLL_FRAMES
from jarvis_host.voice.constants import PROGRESS_AGAIN_S as PROGRESS_AGAIN_S
from jarvis_host.voice.constants import RESUME_AFTER_S as RESUME_AFTER_S
from jarvis_host.voice.constants import SCREEN_GRACE_S as SCREEN_GRACE_S
from jarvis_host.voice.constants import SCREEN_LOCK_CACHE_S as SCREEN_LOCK_CACHE_S
from jarvis_host.voice.constants import SCREEN_LOCK_MAX_S as SCREEN_LOCK_MAX_S
from jarvis_host.voice.constants import SLEPT_S as SLEPT_S
from jarvis_host.voice.constants import SORRY_INTERNAL as SORRY_INTERNAL
from jarvis_host.voice.constants import STILL_LINES as STILL_LINES
from jarvis_host.voice.constants import STILL_WAITING as STILL_WAITING
from jarvis_host.voice.constants import TAIL_GAP_FRAMES as TAIL_GAP_FRAMES
from jarvis_host.voice.constants import UNHEARD as UNHEARD
from jarvis_host.voice.constants import WAKE_DEDUPE_S as WAKE_DEDUPE_S
from jarvis_host.voice.constants import WAKING as WAKING
from jarvis_host.voice.constants import State as State
from jarvis_host.voice.constants import greetings as greetings
from jarvis_host.voice.constants import time_asleep as time_asleep
from jarvis_host.voice.due import VoiceDue as VoiceDue
from jarvis_host.voice.hearing import VoiceHearing as VoiceHearing
from jarvis_host.voice.loop import VoiceLoop as VoiceLoop
from jarvis_host.voice.parts import HearingSource as HearingSource
from jarvis_host.voice.parts import MicWake as MicWake
from jarvis_host.voice.parts import PcListener as PcListener
from jarvis_host.voice.parts import PcRequest as PcRequest
from jarvis_host.voice.parts import ScreenChecks as ScreenChecks
from jarvis_host.voice.parts import Utterance as Utterance
from jarvis_host.voice.parts import VadModel as VadModel
from jarvis_host.voice.parts import WakeDetector as WakeDetector
from jarvis_host.voice.parts import Watching as Watching
from jarvis_host.voice.pc import VoicePc as VoicePc
from jarvis_host.voice.request import VoiceRequest as VoiceRequest
from jarvis_host.voice.screens import VoiceScreens as VoiceScreens
from jarvis_host.voice.serve import VoiceServe as VoiceServe
from jarvis_host.voice.speech import VoiceSpeech as VoiceSpeech
from jarvis_host.voice.steer import VoiceSteer as VoiceSteer
from jarvis_host.voice.watch import VoiceWatch as VoiceWatch
