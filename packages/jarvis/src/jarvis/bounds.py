"""Numbers the command line's help states and the code that enforces them shares.

Kept apart from the config and the log reader, so a command line prints its help without
loading either.
"""

from jarvis import contract

# How slow and how fast Jarvis may speak, as shares of the voice's own pace.
MIN_SPEECH_SPEED: float = contract.LIMITS["speech"]["speed_min"]
MAX_SPEECH_SPEED: float = contract.LIMITS["speech"]["speed_max"]
DEFAULT_LOG_RECORDS = 500  # the most records `logfiles.read` returns unless asked: the newest
