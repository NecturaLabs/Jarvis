"""What Jarvis Web logs of a request and a run: when, how long and how it ended, never what of.

A page asks for the status all the time, so a request that only read, quickly and well, is logged
as a measurement (DEBUG). An idle page writes nothing.
"""

import logging
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING

from jarvis import logfiles
from jarvis.logline import event, ms_since

if TYPE_CHECKING:
    from collections.abc import Generator
    from contextlib import AbstractContextManager

    from jarvis_host.webchat.runs import Run

log = logging.getLogger(__name__)


def run_labels(run: Run, session: str) -> AbstractContextManager[dict[str, str]]:
    """Label what is logged inside with the message `run` answers, whichever thread it is on."""
    return logfiles.request_labels(
        channel="web", source="typed", request=run.request, account=run.profile, session=session
    )


def title_labels(request: str, profile: str) -> AbstractContextManager[dict[str, str]]:
    """Label what is logged while the chat of the message `request` gets its name."""
    return logfiles.request_labels(channel="web", source="job", request=request, account=profile)


@contextmanager
def speech_timed(what: str, chars: int | None = None) -> Generator[None]:
    """Log how long the speech inside took: `hear`, `dictate` or `speak`."""
    began = time.perf_counter()
    failed: list[Exception] = []
    try:
        yield
    except Exception as exc:
        failed.append(exc)
        raise
    finally:
        event(
            log,
            "web.speech.ended",
            "A recording was transcribed, or words were spoken",
            what=what,
            chars=chars,
            outcome="failed" if failed else "ok",
            error=next(iter(failed), None),
            duration_ms=ms_since(began),
        )


def run_failed(run: Run | None, exc: Exception) -> None:
    """Log why a message has no answer, and keep it for the run's own line (`run_ended`)."""
    log.warning("A message could not be answered: %s", exc, exc_info=exc)
    if run is not None:
        run.failure = type(exc).__name__
