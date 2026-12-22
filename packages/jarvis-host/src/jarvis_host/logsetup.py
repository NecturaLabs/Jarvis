"""Logging set up for a host process: standard error, and the log files of a named one.

Apart from the `jarvisctl` commands, so a short-lived process such as a web message's worker
loads nothing they need.
"""

import logging
import os
from typing import Literal

from jarvis import __version__, config, logfiles, paths
from jarvis.logline import PlainFormatter, event, ms_since
from jarvis_host.childlog import log_crashes

log = logging.getLogger(__name__)


MIB = 1 << 20
# Libraries that log routine work: a line for every HTTP request (each model call and readiness
# check) or wake-word model load, and at DEBUG every header (`hpack`, cookies included) or page.
# Their warnings and errors still show.
QUIET_LIBRARIES = (
    "PIL",
    "asyncio",
    "courlan",
    "h2",
    "hpack",
    "htmldate",
    "http3",
    "httpcore",
    "httpx",
    "livekit",
    "quic",
    "trafilatura",
    "urllib3",
)


def _log_settings() -> logfiles.LoggingConfig:
    """Return the config's `[logging]`; the defaults when the config cannot be read."""
    try:
        return config.load().logging
    except config.ConfigError:
        return logfiles.LoggingConfig()


def quiet_libraries() -> None:
    """Log only the warnings and errors of libraries that log routine work."""
    for library in QUIET_LIBRARIES:
        logging.getLogger(library).setLevel(logging.WARNING)
    logging.getLogger("quic").setLevel(logging.ERROR)  # it warns of each bad packet anybody sends


def setup_logging(
    process: str = "", *, stderr: Literal["level", "warnings", "none"] = "level"
) -> None:
    """Log to standard error (the journal for the services) and, for `process`, to the log files.

    The level is the config's `logging.level`, or `JARVIS_LOG_LEVEL`; INFO by default. Measurements
    and timings are DEBUG. With a `process` name (`run`, `chat`, `acp`, `ask`), every record at that
    level also goes to a JSON line in `<state>/logs/<local date>/` (`jarvis.logfiles`), labelled
    with the request it was made in. `stderr` says what reaches standard error: the records at the
    level, only the warnings (`jarvisctl -p` keeps its terminal quiet) or none (the chat window
    draws on the terminal).
    """
    settings = _log_settings()
    name = os.environ.get("JARVIS_LOG_LEVEL", "").strip().upper()
    named = logging.getLevelNamesMapping()
    level = named.get(name) or named[settings.level.upper()]
    if stderr != "none":
        logging.basicConfig()
        for handler in logging.getLogger().handlers:
            if type(handler) is logging.StreamHandler:
                handler.setFormatter(PlainFormatter())
        if stderr == "warnings":
            for handler in logging.getLogger().handlers:
                if type(handler) is logging.StreamHandler:
                    handler.setLevel(max(level, logging.WARNING))
    logging.getLogger().setLevel(level)
    if name and name not in named:
        log.warning("JARVIS_LOG_LEVEL=%s is not a log level; logging at the configured level", name)
    quiet_libraries()
    if process:
        logfiles.install(
            paths.logs_dir(),
            process,
            level=level,
            max_bytes=settings.max_file_mb * MIB,
            keep_days=settings.keep_days,
            max_total=settings.max_total_mb * MIB,
        )
        log_crashes()


def log_start(began: float | None = None, *, level: int = logging.INFO) -> None:
    """Log which version of this long-running program starts, and how long that took so far."""
    root = logging.getLogger()
    event(
        log,
        "program.started",
        "The program started",
        level=level,
        version=__version__,
        log_level=logging.getLevelName(root.level),
        duration_ms=None if began is None else ms_since(began),
    )
