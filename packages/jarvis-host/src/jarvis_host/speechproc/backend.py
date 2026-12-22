"""Where the web server's speech is made: by the speech process, or in place."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jarvis.config import Config
    from jarvis_host.speechproc.base import Engine


def web_engine(cfg: Config, *, keep: bool = True) -> Engine:
    """Return what `[audio] speech_process` says makes the web server's speech.

    Without `keep` it holds no connection to the speech process between two requests.
    """
    if cfg.audio.speech_process:
        from jarvis_host.speechproc.client import MAX_IDLE, RemoteEngine, SpeechClient  # ruff: ignore[import-outside-top-level] - only one of the two is used

        return RemoteEngine(SpeechClient(cfg, "web", idle=MAX_IDLE if keep else 0))
    from jarvis_host.speechproc.engine import SpeechEngine  # ruff: ignore[import-outside-top-level] - loads the speech stack, which is not wanted with the process

    return SpeechEngine(cfg)
