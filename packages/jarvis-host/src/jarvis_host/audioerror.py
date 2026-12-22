"""The errors of sound, apart from `jarvis_host.audio`, whose import loads the audio stack."""


class AudioError(Exception):
    """The microphone, transcriber or speaker failed."""


class AudioProgramStoppedError(AudioError):
    """An audio program was ended because its request was cancelled."""


class SpeechServerError(AudioError):
    """The speech server gave no transcript."""


class ControlTimeoutError(AudioError):
    """A sound or media command was sent and did not answer in time: it may have taken effect."""

    wordless = True


class HearingError(AudioError):
    """A recording could not be turned into words, or nothing here can listen."""
