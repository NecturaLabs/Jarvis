"""How a program that Jarvis Web starts for a request speaks with the server: lines and logs."""

import json
import logging
import sys
import threading
import time

from jarvis.logline import LEVELS
from jarvis_host import childlog
from jarvis_host.logsetup import log_start, quiet_libraries

HEARTBEAT_S = 10.0  # the server ends a worker it has not heard from for 60 s
_OUT = threading.Lock()  # one line at a time on stdout: threads write to it


def emit(payload: dict[str, object]) -> None:
    """Write one event line for the server; lines from different threads never mix."""
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with _OUT:
        sys.stdout.write(line)
        sys.stdout.flush()


def start_heartbeat(interval: float = HEARTBEAT_S) -> threading.Event:
    """Say `{"alive": 1}` every `interval` seconds until the returned event is set."""
    ended = threading.Event()

    def beat() -> None:
        while not ended.wait(interval):
            emit({"alive": 1})

    threading.Thread(target=beat, name="jarvis-web-heartbeat", daemon=True).start()
    return ended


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
