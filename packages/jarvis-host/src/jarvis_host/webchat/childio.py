"""How a program that Jarvis Web starts for a request logs to the server."""

import logging
import time

from jarvis.logline import LEVELS
from jarvis_host import childlog
from jarvis_host.logsetup import log_start, quiet_libraries


def log_to_server(name: str) -> None:
    """Log to the standard error, as lines of `name` that the server checks and keeps.

    It labels them with the request and writes them to its own log files (`childlog`).
    """
    began = time.perf_counter()
    logging.getLogger().setLevel(logging.INFO)
    childlog.speak(name)
    childlog.log_crashes()
    log_start(began, level=logging.DEBUG)  # one a message


def log_at(level: object) -> None:
    """Log from the server's own level on, which a request names."""
    if level in LEVELS:
        logging.getLogger().setLevel(str(level))
    quiet_libraries()
