"""What Jarvis Web logs of a request and a run: when, how long and how it ended, never what of.

A page asks for the status all the time, so a request that only read, quickly and well, is logged
as a measurement (DEBUG). An idle page writes nothing.
"""

import logging
import math
import re
import threading
import time
from contextlib import contextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from jarvis import logfiles
from jarvis.config_tools import ToolsConfig
from jarvis.logline import HEADER, event, ms_since

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from contextlib import AbstractContextManager
    from email.message import Message

    from jarvis_host.webchat.runs import Run
    from jarvis_host.webchat.usage import Spent

log = logging.getLogger(__name__)

FLOOD_S = 10.0  # connections turned away get one line in so many seconds
SLOW_MS = 2000  # a request that only read and took this long is worth a line
_ROUTE: Final = re.compile(
    r"/(?:api|auth|artifact-auth|device|gateway(?:/v1)?|spotify)(?:/[a-z][a-z-]{0,30}){1,4}"
)
_SHARED: Final = re.compile(r"/(a|s|sites)/.*", re.DOTALL)


def route(target: str) -> str:
    """Return a request's address as the logs name it: no query, no ID and nothing unknown."""
    path = target.partition("?")[0]
    if _ROUTE.fullmatch(path):
        return path
    shared = _SHARED.fullmatch(path)
    return f"/{shared[1]}/*" if shared else "/*"


class Exchange:
    """One HTTP request, from its head to its one line in the log."""

    def __init__(self, method: str, target: str, headers: Message) -> None:
        """Begin now, under the client's own request ID when it sent one."""
        self.method = method if method.isalpha() and method.isupper() else "OTHER"
        self.route = route(target)
        self.status = 0  # none: a WebSocket, or the connection ended before an answer
        self.timed_out = False  # the client went quiet, which the standard handler keeps to itself
        self._began = time.perf_counter()
        self._came_as = logfiles.current().get("request", "")
        if known := logfiles.known_request(headers.get(HEADER, "")):
            logfiles.label(request=known)

    def ended(self, error: BaseException | None = None) -> None:
        """Log the request."""
        took, came_as = ms_since(self._began), self._came_as  # the ID its first lines have
        level, outcome = logging.INFO, "ok"
        if isinstance(error, ConnectionError | TimeoutError):
            outcome = "stopped"  # the client went away
        elif self.timed_out:
            outcome = "timeout"
        elif error is not None or self.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            level, outcome = logging.WARNING, "failed"
        elif self.status >= HTTPStatus.BAD_REQUEST:
            outcome = "refused"
        elif self.method in {"GET", "HEAD", "OPTIONS"} and self.status and took < SLOW_MS:
            level = logging.DEBUG
        event(
            log,
            "web.request.ended",
            "A web request ended",
            level=level,
            method=self.method,
            route=self.route,
            status=self.status or None,
            came_as=came_as if came_as != logfiles.current().get("request") else None,
            outcome=outcome,
            error=error,
            duration_ms=took,
        )


def refused(what: str, why: str) -> None:
    """Log that a limit or a rule said no: `what` was asked for, and the code of the reason.

    `upstream` is no refusal: the model server did not answer.
    """
    event(
        log,
        "web.refused",
        "A limit or a rule refused something",
        outcome="failed" if why == "upstream" else "refused",
        what=what,
        reason=why,
    )


class TurnedAway:
    """The connections there was no room for: under a flood, one line stands for many."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Begin with none."""
        self._clock = clock
        self._lock = threading.Lock()
        self._last = -math.inf
        self._times = 0

    def one_more(self) -> None:
        """Count one, and log how many there were when it is time for a line."""
        with self._lock:
            self._times += 1
        self.rest()

    def rest(self, *, at_the_end: bool = False) -> None:
        """Log those no line stands for yet, once it is time or `at_the_end` of the server."""
        if not self._times:  # as for nearly every connection
            return
        with self._lock:
            now = self._clock()
            if not self._times or (now - self._last < FLOOD_S and not at_the_end):
                return
            self._last, times, self._times = now, self._times, 0
        event(
            log,
            "web.refused",
            "A limit or a rule refused something",
            level=logging.WARNING,
            outcome="refused",
            what="connection",
            reason="too-many",
            times=times,
        )


def signed_in(cookie: str, outcome: str, *, linking: bool = False) -> None:
    """Log how a sign-in ended, or how another account was linked to the one signed in."""
    event(
        log,
        "web.signin.ended",
        "A sign-in ended",
        provider=cookie.removeprefix("jarvis-"),
        outcome=outcome,
        linking=linking,
    )


def linked(cookie: str, result: str) -> None:
    """Log how linking another account to the one signed in ended: `connected`, or not."""
    signed_in(cookie, "ok" if result == "connected" else "refused", linking=True)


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


class GatewayCall:
    """One model call of a computer that uses the gateway, from its head to its one line."""

    def __init__(self) -> None:
        """Begin now, waiting for the model's turn."""
        self._came = time.perf_counter()
        self._waited: int | None = None  # none: its turn never came
        self.busy = False  # turned away: there was no turn to wait for
        self.spent: Spent | None = None  # what it cost, once that is known

    def begins(self) -> None:
        """Its turn came."""
        self._waited = ms_since(self._came)

    def ended(self, gone: Callable[[], bool]) -> None:
        """Log the call. One that cost nothing failed, or its computer is `gone`."""
        spent = self.spent
        if self.busy:
            outcome = "refused"
        else:
            outcome = "ok" if spent is not None else "stopped" if gone() else "failed"
        event(
            log,
            "gateway.call.ended",
            "A computer's model call ended",
            outcome=outcome,
            waited_ms=self._waited,
            duration_ms=ms_since(self._came),
            prompt_tokens=None if spent is None else spent.prompt,
            cached_tokens=None if spent is None else spent.cached,
            completion_tokens=None if spent is None else spent.completion,
        )


def run_started(waited: float, pictures: int, queued: bool, resumed: bool) -> None:  # ruff: ignore[boolean-annotated-positional-parameter] - said in the line's own order
    """Log that a message left the line after `waited` seconds and its answer begins."""
    event(
        log,
        "web.run.started",
        "The answer to a message begins",
        waited_ms=round(waited * 1000),
        pictures=pictures,
        queued=queued,
        resumed=resumed,
    )


def run_failed(run: Run | None, exc: Exception) -> None:
    """Log why a message has no answer, and keep it for the run's own line (`run_ended`)."""
    log.warning("A message could not be answered: %s", exc, exc_info=exc)
    if run is not None:
        run.failure = type(exc).__name__


def run_ended(run: Run, began: float, timings: Mapping[str, float] | None, *, cut: bool) -> None:
    """Log how the answer to a message ended, with what it waited for."""
    done = "failed" if run.failure else "ok"
    outcome = "cut" if cut else {"done": done, "error": "failed"}.get(run.outcome, "stopped")
    event(
        log,
        "web.run.ended",
        "The answer to a message ended",
        level=logging.WARNING if outcome == "failed" else logging.INFO,
        outcome=outcome,
        error=run.failure or None,
        duration_ms=ms_since(began),
        waited_ms=round(timings.get("waited_s", 0.0) * 1000) if timings else None,
        model_wait_ms=round(timings.get("model_wait_s", 0.0) * 1000) if timings else None,
        events=run.seq,
    )


def no_tool_program() -> ToolsConfig:
    """Return the settings of a sandbox without the Rust tool program, and log that it has none."""
    event(
        log,
        "program.refused",
        "The tool program is not in this sandbox, so Python does its work",
        what="jarvis-tools",
        reason="not-in-the-sandbox",
    )
    return ToolsConfig.without_program()
