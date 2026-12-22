"""Numbers the command line's help states and the code that enforces them shares.

Kept apart from the config and the log reader, so a command line prints its help without
loading either.
"""

MIN_SPEECH_SPEED = 0.5  # how slow Jarvis may speak: half the voice's own pace
MAX_SPEECH_SPEED = 3.0  # how fast: three times it
DEFAULT_LOG_RECORDS = 500  # the most records `logfiles.read` returns unless asked: the newest
