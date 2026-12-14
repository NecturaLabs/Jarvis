"""Per-app capture: each stream the apps play, recorded on its own and mixed."""

import contextlib
import functools
import logging
import queue
import threading
import time
from typing import TYPE_CHECKING

import numpy as np

from jarvis_host.audio.base import AudioError
from jarvis_host.audio.graph import (
    GraphWatch,
    app_record_command,
    app_stream_serials,
    capture_source_serials,
    capture_sources,
    playing_app_streams,
    pw_dump,
)
from jarvis_host.audio.mic import Microphone

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from numpy.typing import NDArray

log = logging.getLogger(__name__)


GRAPH_IDLE_S = 60.0  # with the graph followed, how long a wait for a change may last at most


def _found_in(graph: GraphWatch, apps: list[str]) -> list[str]:
    """Return the apps' streams to record from the followed graph (a `pw-dump` while it is down)."""
    objects = graph.objects()
    return playing_app_streams(pw_dump() if objects is None else objects, apps)


def _fed_in(graph: GraphWatch, pid: int) -> list[str]:
    """Return what feeds `pid`'s capture stream, from the followed graph."""
    objects = graph.objects()
    return capture_sources(pw_dump() if objects is None else objects, pid)


_UNVERIFIED = "the recorder has no verified source"
# How long a new recorder's frames are held back while PipeWire does not yet list what feeds it.
VERIFY_S = 1.0


class AppAudio:
    """Streams frames of what some apps play (Discord by default), or of all PC output.

    The apps' streams come and go (a call starts, ends), so this waits for one to appear,
    records it until it goes away and then waits again. Every stream the apps play is recorded,
    each by its own recorder pinned to it, and heard mixed. With no apps named, it records the
    default output (everything the speakers play).
    """

    def __init__(  # ruff: ignore[too-many-parameters] - each a test seam, the graph keyword-only
        self,
        apps: list[str],
        find: Callable[[list[str]], list[str]] = app_stream_serials,
        poll_s: float = 2.0,
        command_for: Callable[[str], list[str]] = app_record_command,
        feeds: Callable[[int], list[str]] = capture_source_serials,
        *,
        graph: GraphWatch | None = None,
    ) -> None:
        """Follow `apps` (by process or app name), checking for their streams every `poll_s`.

        `find` returns the serials of the streams to record (`playing_app_streams`).
        `command_for(target)` builds the capture command, all PC output for "" (a test seam).
        With `graph`, the streams are read from the followed graph instead of a `pw-dump` each
        time, and with no stream to record it waits for the graph to change, not for `poll_s`.
        """
        super().__init__()
        self._apps = apps
        self._graph = graph
        self._find = find if graph is None else functools.partial(_found_in, graph)
        self._poll_s = poll_s
        self._command_for = command_for
        self._feeds = feeds if graph is None else functools.partial(_fed_in, graph)
        self._stopping = threading.Event()
        self._mics: list[Microphone] = []
        self._mic_lock = threading.Lock()

    def _targets(self) -> list[str] | None:
        """Return what to record now: the streams' serials, [""] for all PC output, or None."""
        if not self._apps:
            return [""]
        return list(dict.fromkeys(self._find(self._apps))) or None

    def _misplaced(self, targets: list[str], mics: list[Microphone]) -> str:
        """Return why the recorders no longer hear just `targets` (empty while they do).

        A stream may have gone or a new one started, or a recorder may have been linked to
        something else (the default microphone, on a session manager that ignores the pinning
        properties). Either way the frames are not the apps' as they play now.
        """
        found = set(self._find(self._apps))
        if not found.issuperset(targets):
            return "the stream is gone"
        if found.difference(targets):
            return "another stream started"
        for target, mic in zip(targets, mics, strict=True):
            pid = mic.pid
            sources = self._feeds(pid) if pid is not None else []
            if not sources:
                return _UNVERIFIED
            if any(source != target for source in sources):
                return "the recorder was linked to another source"
        return ""

    def _record(self, targets: list[str]) -> Iterator[NDArray[np.int16]]:
        """Yield frames from `targets` until one ends or the recorders stop hearing just them."""
        mics = [
            Microphone(
                command=self._command_for(target),
                stall_s=max(1.0, self._poll_s * 2) if target else None,
            )
            for target in targets
        ]
        try:
            for mic in mics:
                with self._mic_lock:
                    if self._stopping.is_set():
                        return
                    mic.start()
                    self._mics.append(mic)
            frames = mics[0].frames() if len(mics) == 1 else _mixed(mics)
            started = checked = time.monotonic()
            verified = False
            for frame in frames:
                now = time.monotonic()
                if targets != [""] and (not verified or now - checked >= self._poll_s):
                    checked = now
                    reason = self._misplaced(targets, mics)
                    if reason == _UNVERIFIED and now - started < max(VERIFY_S, self._poll_s):
                        continue  # held back until PipeWire lists the recorder's link
                    if reason:
                        log.info("PC audio recorder dropped: %s", reason)
                        return
                    verified = True
                yield frame
        finally:
            with self._mic_lock:
                for mic in self._mics:
                    mic.stop()
                self._mics.clear()

    def _session(self, targets: list[str]) -> Generator[NDArray[np.int16]]:
        try:
            yield from self._record(targets)
        except AudioError as exc:
            log.info("PC audio stream ended (%s); waiting for it to come back", exc)

    def sessions(self) -> Generator[Generator[NDArray[np.int16]]]:
        """Yield one frame stream per set of matching streams that play, each ending with them.

        A consumer that reads speech from one session cannot run on into the next stream. Runs
        until stopped.
        """
        while not self._stopping.is_set():
            seen = None if self._graph is None else self._graph.version
            targets = self._targets()
            if targets is not None:
                yield self._session(targets)
            if self._graph is not None and self._graph.objects() is not None and seen is not None:
                self._graph.wait_changed(seen, GRAPH_IDLE_S)
            else:
                self._stopping.wait(self._poll_s)

    def frames(self) -> Generator[NDArray[np.int16]]:
        """Yield frames from whichever matching streams are playing, until stopped."""
        for session in self.sessions():
            yield from session

    def drain(self) -> None:
        """Drop frames captured so far."""
        for mic in list(self._mics):
            mic.drain()

    def stop(self) -> None:
        """Stop following the apps."""
        self._stopping.set()
        if self._graph is not None:
            self._graph.stop()  # the follower is this listener's own
        with self._mic_lock:
            for mic in self._mics:
                mic.stop()


_ACTIVE_S = 0.5  # a recorder that sent nothing for this long is not waited for in the mix


def _mixed(mics: list[Microphone]) -> Iterator[NDArray[np.int16]]:
    """Yield the sum of one frame from each recorder that is sending, until all have ended.

    Each recorder is read on its own thread. A frame is let out once every recorder heard
    lately has given one, or one gives a second before the rest: a paused stream that sends
    nothing holds up the others for no longer than `_ACTIVE_S`.

    Raises:
        AudioError: every recorder's capture ended.
    """
    shared: queue.Queue[tuple[int, NDArray[np.int16]]] = queue.Queue(maxsize=400 * len(mics))
    readers = [
        threading.Thread(
            target=_forward, args=(n, mic, shared), name="jarvis-pc-audio-mix", daemon=True
        )
        for n, mic in enumerate(mics)
    ]
    for reader in readers:
        reader.start()
    pending: dict[int, NDArray[np.int16]] = {}
    heard: dict[int, float] = {}
    while True:
        try:
            index, frame = shared.get(timeout=0.2)
        except queue.Empty:
            if not any(reader.is_alive() for reader in readers):
                msg = "the PC audio streams ended"
                raise AudioError(msg) from None
            continue
        if index in pending:
            yield _mix(list(pending.values()))
            pending.clear()
        now = time.monotonic()
        pending[index], heard[index] = frame, now
        lately = {n for n, at in heard.items() if now - at < _ACTIVE_S and readers[n].is_alive()}
        if lately.issubset(pending):
            yield _mix(list(pending.values()))
            pending.clear()


def _forward(
    index: int, mic: Microphone, shared: queue.Queue[tuple[int, NDArray[np.int16]]]
) -> None:
    """Pass the recorder's frames on, tagged with `index`, the oldest dropped when full."""
    with contextlib.suppress(AudioError):
        for frame in mic.frames():
            while True:
                try:
                    shared.put_nowait((index, frame))
                    break
                except queue.Full:
                    with contextlib.suppress(queue.Empty):
                        shared.get_nowait()


def _mix(frames: list[NDArray[np.int16]]) -> NDArray[np.int16]:
    """Return the frames added together, clipped to 16 bits."""
    total = np.sum(np.stack(frames).astype(np.int32), axis=0)
    return np.clip(total, -32768, 32767).astype(np.int16)
