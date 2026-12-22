"""The control socket: `jarvisctl status`, `pause`, `resume`, `hush` and the mutes reach Jarvis.

`jarvisctl run` serves a Unix socket in `$XDG_RUNTIME_DIR/jarvis/` (folder 0700, socket 0600) and
answers only processes of the same user (`SO_PEERCRED`). Each connection carries one JSON line
(`{"command": "status"}`) and gets one JSON line back. The socket does nothing while nobody
connects: its thread sleeps in `accept`.

`subscribe` is the one request that keeps its connection: the service answers `{"ok": true,
"subscribed": true}` and then writes one JSON line for each announcement (`jarvis_host.announce`: a
reminder, a watch alert) as it is made, `{"announcement": {"id", "at", "kind", "text"}}`, until the
client closes. With `"after": N` in the request, the remembered announcements numbered above N
come first. With `"status": true`, the stream also carries the status, `{"status": {...}}` with
what a `status` request answers: once at the start, then each time it changes. The voice loop and
the model client ring `jarvis.statusbell` when it may have changed, so the stream asks the model
server only then, every `STATUS_REFRESH_S` to notice what nobody rang for (a server that went
down) and every `STATUS_LOADING_S` while a model loads. A status stream that has sent nothing for
`STATUS_ALIVE_S` sends `{"alive": true}`, from the loop that reads the status, so a follower can
tell a quiet Jarvis from one that stopped answering. A subscriber that cannot keep up loses
its oldest lines (a `{"dropped": n}` line says how many) and never slows the voice loop; at most
`MAX_SUBSCRIBERS` stream at once. The same same-user rule as every request applies.

`play_song` is the one request that names a file: the chat window renders a song into the songs
folder of Jarvis's state folder (`jarvis_host.sing.handover`) and asks the voice service to play it
(`{"command": "play_song", "path": "...", "stops": N}`), so one process plays all the audio and
the wake word, `jarvisctl hush` and a pause stop the song as they stop a reply. The service reads
only a file of that folder it can check (`handover.take`), removes it and queues the song for the
voice loop; the reply says how often the singing was stopped (`stops`), which the chat sends with
its next verse so a request the owner stopped is refused it. The same same-user rule applies.

`mute_mic`, `unmute_mic`, `mute_pc` and `unmute_pc` are the owner's mutes (`jarvis_host.mutes`):
each
stops or starts Jarvis hearing one input and touches nothing else, the model included. The status
says which are on (`mic_muted`, `pc_muted`) and whether PC audio is listened to at all
(`hears_pc`).

The public state, which the Omarchy bar reads (#14), is one of `STATES`.
"""

import contextlib
import fcntl
import json
import logging
import os
import select
import socket
import stat
import struct
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from jarvis import paths, statusbell
from jarvis.jsonutil import obj
from jarvis.operations import OperationError, OperationStoppedError
from jarvis.paths import runtime_dir
from jarvis_host import announce, modes
from jarvis_host.mutes import Input, MuteError, Mutes
from jarvis_host.sing import handover

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from jarvis.operations import Sound

log = logging.getLogger(__name__)

STATES = ("idle", "listening", "thinking", "speaking", "paused", "model loading", "unavailable")
PLAY_SONG = "play_song"
RELOAD_PC_AUDIO = "reload_pc_audio"
RELOAD_SPEECH = "reload_speech"
# Each mute command: the input it names, and whether it mutes it.
MUTES: dict[str, tuple[Input, bool]] = {
    "mute_mic": ("mic", True),
    "unmute_mic": ("mic", False),
    "mute_pc": ("pc", True),
    "unmute_pc": ("pc", False),
}
COMMANDS = ("status", "pause", "resume", "hush", PLAY_SONG, RELOAD_PC_AUDIO, RELOAD_SPEECH, *MUTES)
SUBSCRIBE = "subscribe"  # the one request that stays open and streams announcements
MAX_SUBSCRIBERS = 8
MAX_CONNECTIONS = 32  # live connection threads, streams included; one more is told to retry
STREAM_POLL_S = 1.0  # how often a stream looks whether its client has gone
STATUS_REFRESH_S = 10.0  # how often a status stream reads the status with nothing rung
STATUS_LOADING_S = 1.0  # ... and while the model loads
STATUS_ALIVE_S = 30.0  # how long a status stream stays quiet before it says it is alive
MAX_LINE = 1024  # bytes of one request
TIMEOUT_S = 2.0  # how long one connection may take to send its whole line
MAX_STREAM_LINE = 64 * 1024  # bytes of one line of a stream
_UCRED = struct.Struct("3i")  # pid, uid, gid

# The voice loop's states (voice.State values) as the bar shows them.
_LOOP_STATES = {
    "idle": "idle",
    "capture": "listening",
    "follow-up": "listening",
    "transcribe": "thinking",
    "think": "thinking",
    "speak": "speaking",
}

NO_MIC = "no-mic"  # voice.State.NO_MIC: the loop waits to reopen a lost microphone
IDLE_WAIT_S = 120.0  # how long a pause waits for the request in flight before unloading
IDLE_POLL_S = 0.25

type Handler = Callable[[str], Mapping[str, Any]]
type SongHandler = Callable[[str, int | None], Mapping[str, Any]]


class _Loop(Protocol):
    @property
    def state(self) -> str: ...
    def hush(self) -> None: ...


class _Mic(Protocol):
    @property
    def paused(self) -> bool: ...
    def pause(self) -> bool: ...
    def resume(self) -> bool: ...


class _Audit(Protocol):
    def record(self, event: str, **fields: object) -> None: ...


class _NoAudit:
    def record(self, event: str, **fields: object) -> None:
        pass


class _Model(Protocol):
    def status(self) -> str | None: ...
    def file_missing(self) -> bool: ...
    def unload(self) -> bool: ...
    def warm(self, *, keep_going: Callable[[], bool] = ...) -> bool: ...
    def is_loaded(self) -> bool | None: ...
    def load(self) -> bool: ...


def _in_background(work: Callable[[], object]) -> None:
    threading.Thread(target=work, name="jarvis-control-work", daemon=True).start()


def socket_path() -> Path:
    """Return the control socket's path."""
    return runtime_dir() / "control.sock"


def _lock_path(path: Path) -> Path:
    return path.with_suffix(".lock")


def public_state(loop_state: str, *, paused: bool, model: str | None) -> str:
    """Map the loop's state, the pause and the model server's state to one of `STATES`.

    A request in flight shows what the loop does whatever the model's state; at rest, a model
    server that cannot be reached is `unavailable`, and a model on its way into memory is
    `model loading`. A loop waiting to reopen a lost microphone is `unavailable` too.
    """
    if paused:
        return "paused"
    if loop_state == NO_MIC:
        return "unavailable"
    shown = _LOOP_STATES.get(loop_state, "idle")
    if shown != "idle":
        return shown
    if model is None or model == "failed":
        return "unavailable"
    if model == "loading":
        return "model loading"
    return "idle"


def unreachable_model(model: _Model) -> str:
    """Name an unreachable model server's state: `missing` when the model file is not there."""
    return "missing" if model.file_missing() else "unreachable"


class Controls:
    """Carries out the control commands on the running voice loop (the server's handler).

    `pause` stops the speech, lets go of the microphone and, once the request in flight has
    ended, unloads the model; `resume` opens the microphone again and loads the model. Unloading
    and loading take turns, so a quick resume cannot end with the model unloaded. Each command
    that changes something is audited.
    """

    def __init__(  # ruff: ignore[too-many-parameters] - collaborators, each a test seam
        self,
        loop: _Loop,
        mic: _Mic,
        model: _Model,
        audit: _Audit | None = None,
        *,
        prime: Callable[[], object] = lambda: None,
        prime_if_changed: Callable[[], object] = lambda: None,
        prime_conversation: Callable[[], bool | None] = lambda: None,
        remote_status: Callable[[], dict[str, object]] | None = None,
        songs: handover.SongQueue | None = None,
        mutes: Mutes | None = None,
        reload_pc_audio: Callable[[], bool] | None = None,
        reload_speech: Callable[[], None] | None = None,
        background: Callable[[Callable[[], object]], None] = _in_background,
        nobody_answering: Callable[[], AbstractContextManager[bool]] = modes.nobody_answering,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Act on `loop`, `mic` and `model`; slow work (unloading, loading) goes to `background`.

        `prime` has the model read its prompt once it is loaded at start or on resume
        (`Agent.prime`), so the first request does not wait for that; `prime_if_changed` and
        `prime_conversation` read ahead at a wake word what the request will start with
        (`Agent.prime_if_changed`, `Agent.prime_conversation`). `songs` is where the songs
        the chat hands over wait for the voice loop (`play_song`); without it none is taken.
        `mutes` are the owner's mutes of the microphone and PC audio; without them, a mute
        command is refused.
        """
        super().__init__()
        self._prime, self._prime_if_changed = prime, prime_if_changed
        self._prime_conversation = prime_conversation
        self._remote_status = remote_status
        self._songs = songs
        self._mutes = mutes
        self._reload_pc_audio = reload_pc_audio
        self._reload_speech = reload_speech
        self._loop = loop
        self._mic = mic
        self._model = model
        self._audit = audit or _NoAudit()
        self._model_turn = threading.Lock()  # an unload and a load never overlap
        self._commands = threading.Lock()
        self._background = background
        self._nobody_answering = nobody_answering
        self._clock = clock
        self._sleep = sleep
        self._pauses = 0

    def __call__(self, command: str) -> dict[str, Any]:
        """Run one of `COMMANDS` and return what to answer."""
        match command:
            case "pause":
                return self._pause()
            case "resume":
                return self._resume()
            case "hush":
                self._loop.hush()
                self._audit.record("control", command="hush")
                return {}
            case _ if command in {RELOAD_PC_AUDIO, RELOAD_SPEECH}:
                return (
                    self._apply_pc_audio() if command == RELOAD_PC_AUDIO else self._apply_speech()
                )
            case _ if command in MUTES:
                return self._mute(command)
            case _:
                return self._status()

    def play_song(self, path: str, stops: int | None = None) -> dict[str, Any]:
        """Take the song file `path` names and queue it for the voice loop to play.

        The file is read and removed whatever the outcome (`handover.take`). A refusal answers
        `ok: false` with its reason, and `stopped: true` when the owner ended the singing (a
        pause, a hush, speech over it) after the `stops` the request last saw. Success answers
        the count of stops now, which the request sends with its next song.
        """
        songs = self._songs
        if songs is None:
            return {"ok": False, "error": "this Jarvis plays no songs from the chat"}
        try:
            sound = handover.take(path)
        except handover.SongRefusedError as exc:
            return self._refused_song(exc)
        if self._mic.paused:
            return self._refused_song(
                handover.SongRefusedError(
                    "Jarvis is paused: it sings nothing until the owner resumes it", stopped=True
                )
            )
        try:
            now = songs.put(sound, stops)
        except handover.SongRefusedError as exc:
            return self._refused_song(exc)
        self._audit.record("song_taken", seconds=round(len(sound.pcm) / 2 / sound.rate, 1))
        return {"stops": now}

    def _refused_song(self, why: handover.SongRefusedError) -> dict[str, Any]:
        log.info("a song from the chat was refused: %s", why)
        self._audit.record("song_refused", reason=str(why), stopped=why.stopped)
        return {"ok": False, "error": str(why), "stopped": why.stopped}

    def _apply_speech(self) -> dict[str, Any]:
        if self._reload_speech is None:
            return {"ok": False, "error": "this Jarvis cannot reload its speaking voice"}
        self._reload_speech()
        self._audit.record("control", command=RELOAD_SPEECH)
        return {}

    def _apply_pc_audio(self) -> dict[str, Any]:
        """Apply the saved PC-audio switch and notify the status subscribers."""
        if self._reload_pc_audio is None or self._mutes is None:
            return {"ok": False, "error": "this Jarvis cannot reload PC audio"}
        changed = self._reload_pc_audio()
        statusbell.ring()
        self._audit.record("control", command=RELOAD_PC_AUDIO, changed=changed)
        return {"changed": changed, **self._mutes.status()}

    def _mute(self, command: str) -> dict[str, Any]:
        """Mute or unmute the input `command` names; the model and the rest go on as they were."""
        if self._mutes is None:
            self._audit.record("control", command=command, refused="no mutes")
            return {"ok": False, "error": "this Jarvis has no mutes"}
        what, on = MUTES[command]
        try:
            changed = self._mutes.set(what, on=on)
        except MuteError as exc:
            self._audit.record("control", command=command, refused="not listened to")
            return {"ok": False, "error": str(exc)}
        statusbell.ring()
        self._audit.record("control", command=command, changed=changed)
        return {"changed": changed, **self._mutes.status()}

    def _status(self) -> dict[str, Any]:
        report = self._report()
        songs = self._songs
        report |= {"profile": paths.profile(), "mode": modes.current()}
        if self._mutes is not None:
            report |= self._mutes.status()
        return report if songs is None else report | {"song_stops": songs.stops}

    def _report(self) -> dict[str, Any]:
        if self._remote_status is not None:
            report = self._remote_status()
            state = str(report["model"]) if report["model_reachable"] else None
            paused = self._mic.paused
            return report | {
                "state": public_state(str(self._loop.state), paused=paused, model=state),
                "paused": paused,
            }
        model = self._model.status()
        paused = self._mic.paused
        return {
            "state": public_state(str(self._loop.state), paused=paused, model=model),
            "paused": paused,
            "model": model or unreachable_model(self._model),
        }

    def _pause(self) -> dict[str, Any]:
        self._loop.hush()
        with self._commands:  # a pause and a resume arriving together are taken in turn
            changed = self._mic.pause()
            self._pauses += changed
            pause = self._pauses
        statusbell.ring()
        self._audit.record("control", command="pause", changed=changed)
        if changed and self._remote_status is None:
            self._background(lambda: self._unload_when_idle(pause))
        return {"paused": True, "changed": changed}

    def _unload_when_idle(self, pause: int) -> None:
        deadline = self._clock() + IDLE_WAIT_S
        while self._in_flight() and self._clock() < deadline:
            self._sleep(IDLE_POLL_S)
        # A request in a chat window may run for minutes: the
        # unload waits for it for as long as this pause stands, and is made while holding off
        # any request that would begin, so no model call is ever cut. The model's turn is taken
        # first, as `_warm` does before its prompt read takes the Answering mark: the other
        # order would deadlock, and would hold requests off for the length of a model load.
        while pause == self._pauses and self._mic.paused:
            with self._model_turn, self._nobody_answering() as free:
                if free and pause == self._pauses and self._mic.paused:  # ty: ignore[redundant-condition-strict] - the mic can resume while acquiring the locks
                    log.info("paused: unloading the model")
                    self._model.unload()
                    return
            self._sleep(IDLE_POLL_S)

    def _in_flight(self) -> bool:
        return str(self._loop.state) not in {"idle", NO_MIC}

    def warm_at_start(self) -> None:
        """Load the model in the background as the service starts, taking turns with a pause."""
        if self._remote_status is not None:
            return
        with self._commands:
            resume = self._pauses
        self._background(lambda: self._warm(resume))

    def prewarm(self) -> None:
        """Load the model ahead of a request a wake word starts, unless paused or already in.

        A model already in reads the instructions again when they changed since it last did.

        Called on its own thread; it takes turns with a pause's unload, so a pause that comes
        meanwhile still frees the model once the load is over.
        """
        if self._remote_status is not None:
            return
        with self._commands:
            resume = self._pauses
        with self._model_turn:
            if resume != self._pauses or self._mic.paused:
                return
            if not self._model.is_loaded():
                self._model.load()
            else:
                # Instructions changed since the model read them (a style, a note): read them
                # now, while the request is being said, not at its start.
                self._prime_if_changed()

    def prime_conversation(self) -> bool | None:
        """Have a loaded model read what the owner's request will start with, conversation and all.

        Called after `prewarm` at the microphone's wake word, on the same thread, so a model it
        loaded is in by then. Nothing is read while paused, for a remote server or with no model
        in; the result is `Agent.prime_conversation`'s, None for nothing done.
        """
        if self._remote_status is not None:
            return None
        with self._commands:
            resume = self._pauses
        with self._model_turn:
            if resume != self._pauses or self._mic.paused or not self._model.is_loaded():
                return None
            return self._prime_conversation()

    def after_sleep(self) -> None:
        """After a suspend: check the model server, and load the model again if its load failed.

        A model that is unloaded stays so (`jarvisctl unload` before a game, or the idle unload),
        and so does a paused one. Called on the voice loop's thread; the check runs in the
        background.
        """
        if self._remote_status is not None:
            return
        with self._commands:
            resume = self._pauses
        self._background(lambda: self._recheck(resume))

    def _recheck(self, resume: int) -> None:
        state = self._model.status()
        log.info("back from sleep: the model is %s", state or unreachable_model(self._model))
        if state == "failed":
            self._warm(resume)  # skipped while paused

    def _warm(self, resume: int) -> None:
        def wanted() -> bool:  # not paused again meanwhile
            return resume == self._pauses and not self._mic.paused

        with self._model_turn:
            if not (wanted() and self._model.warm(keep_going=wanted)):
                return
            # A load still under way on the server is left alone: the first request reads then.
            if wanted() and self._model.is_loaded():
                self._prime()

    def _resume(self) -> dict[str, Any]:
        with self._commands:
            changed = self._mic.resume()
            self._pauses += changed  # a pause's unload still waiting is now stale
            resume = self._pauses
        statusbell.ring()
        self._audit.record("control", command="resume", changed=changed)
        if changed and self._remote_status is None:
            self._background(lambda: self._warm(resume))
        return {"paused": False, "changed": changed}


def peer_credentials(conn: socket.socket) -> tuple[int, int] | None:
    """Return the connecting process's PID and user ID."""
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _UCRED.size)
    except OSError:
        return None
    pid, uid, _gid = _UCRED.unpack(raw)
    return pid, uid


_PROC = Path("/proc")
LOCK_FIELDS = 6  # in a line of /proc/locks that names a lock: through the device and inode


def serving_pid(path: Path | None = None, *, proc: Path = _PROC) -> int | None:
    """Return the PID of the process serving the control socket, or None when none does.

    The serving process holds an `flock` on the socket's lock file (`ControlServer.start`); the
    kernel lists the holder in `/proc/locks`, so a program that process started cannot pass for it.
    """
    try:
        info = _lock_path(path or socket_path()).stat()
        listed = (proc / "locks").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in listed:
        parts = line.split()  # "3: FLOCK  ADVISORY  WRITE 4242 fd:01:7890 0 EOF"
        if (
            len(parts) < LOCK_FIELDS or parts[1] != "FLOCK"
        ):  # a waiter's line has "->" in that place
            continue
        try:
            major, minor, inode = parts[5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == (
                os.major(info.st_dev),
                os.minor(info.st_dev),
                info.st_ino,
            ):
                return int(parts[4])
        except ValueError:
            continue
    return None


def _read_line(conn: socket.socket) -> bytes | None:
    """Read one request line within `TIMEOUT_S` in all, not per read.

    Raises:
        TimeoutError: the line did not end in time (a client that sends a byte now and then).
    """
    deadline = time.monotonic() + TIMEOUT_S
    data = b""
    while b"\n" not in data:
        left = deadline - time.monotonic()
        if left <= 0:
            msg = "the request line took too long"
            raise TimeoutError(msg)
        conn.settimeout(left)
        chunk = conn.recv(MAX_LINE + 1 - len(data))
        if not chunk:
            break
        data += chunk
        if len(data) > MAX_LINE:
            return None
    return data.split(b"\n", 1)[0]


def _turn_away(conn: socket.socket) -> None:
    """Tell a client past `MAX_CONNECTIONS` to try again, without a thread of its own."""
    with conn, contextlib.suppress(OSError):
        conn.settimeout(0.2)  # the line is tiny, but a stalled client must not hold the accept
        refusal = {"ok": False, "error": f"too many connections (at most {MAX_CONNECTIONS})"}
        conn.sendall(json.dumps(refusal).encode() + b"\n")


def _command(line: bytes | None) -> str | None:
    if line is None:
        return None
    try:
        command = obj(json.loads(line)).get("command")
    except ValueError:
        return None
    return command if isinstance(command, str) else None


def _after(line: bytes | None) -> int | None:
    """Return the announcement number a `subscribe` asks to continue after, or None."""
    if line is None:
        return None
    try:
        after = obj(json.loads(line)).get("after")
    except ValueError:
        return None
    return after if isinstance(after, int) and not isinstance(after, bool) and after >= 0 else None


def _wants_status(line: bytes | None) -> bool:
    """Return whether a `subscribe` request asked for the status as well."""
    try:
        return line is not None and obj(json.loads(line)).get("status") is True
    except ValueError:
        return False


def _subscriber_profile(line: bytes | None) -> str | None:
    """Return the profile a `subscribe` says its client runs in, or None when it says none."""
    if line is None:
        return None
    try:
        asked = obj(json.loads(line)).get("profile")
    except ValueError:
        return None
    return asked if isinstance(asked, str) else None


def _song_request(line: bytes | None) -> tuple[str, int | None] | None:
    """Return the file a `play_song` request names and the stops its request last saw, or None."""
    if line is None:
        return None
    try:
        request = obj(json.loads(line))
    except ValueError:
        return None
    path, stops = request.get("path"), request.get("stops")
    if not isinstance(path, str) or not path:
        return None
    if stops is not None and (isinstance(stops, bool) or not isinstance(stops, int) or stops < 0):
        return None
    return path, stops


def _client_gone(conn: socket.socket) -> bool:
    """Whether the client of a streaming connection closed it (what it sends is ignored)."""
    if not select.select([conn], [], [], 0)[0]:
        return False
    try:
        return not conn.recv(4096)
    except OSError:
        return True


class _StatusWatch:
    """What one status stream last sent, and when to read the status again.

    `rung` is the bell's listener: it marks the status for reading and wakes the stream. With
    nothing rung, the status is read every `STATUS_REFRESH_S`, or every `STATUS_LOADING_S` while
    the model loads, so a change nobody rang for still shows. A model server that is down is
    probed at the slower pace: it may stay down for hours.
    """

    def __init__(
        self,
        read: Callable[[], Mapping[str, Any]],
        wake: Callable[[], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self._read = read
        self._wake = wake
        self._clock = clock
        self._due = threading.Event()
        self._due.set()  # the status goes first
        self._sent: Mapping[str, Any] | None = None
        self._read_at = 0.0

    def rung(self) -> None:
        self._due.set()
        self._wake()

    def changed(self) -> Mapping[str, Any] | None:
        """Return the status when it is due and differs from the one sent last, else None."""
        if not self._due.is_set() and self._clock() - self._read_at < self._interval():
            return None
        self._due.clear()  # a ring while reading reads again
        self._read_at = self._clock()
        status = self._read()
        if status == self._sent:
            return None
        self._sent = status
        return status

    def _interval(self) -> float:
        loading = self._sent is None or self._sent.get("model") == "loading"
        return STATUS_LOADING_S if loading else STATUS_REFRESH_S


class ControlServer:
    """Serves the control socket on a thread of its own until `close`."""

    def __init__(  # ruff: ignore[too-many-parameters] - collaborators, each a test seam
        self,
        handler: Handler,
        path: Path | None = None,
        audit: _Audit | None = None,
        *,
        hub: announce.Hub | None = None,
        bell: statusbell.Bell | None = None,
        songs: SongHandler | None = None,
    ) -> None:
        """Answer each known command with `handler(command)`; `path` defaults to `socket_path`.

        `subscribe` streams the announcements of `hub` (this process's `announce.HUB` by default),
        and the status when asked, read again each time `bell` rings (`statusbell.BELL`).
        `play_song` is answered by `songs(file, stops)`; without it that command is refused.

        A connection refused for coming from another user is recorded in `audit`.
        """
        super().__init__()
        self._handler = handler
        self._songs = songs
        self.path = path or socket_path()
        self._audit = audit or _NoAudit()
        self._hub = hub or announce.HUB
        self._bell = bell or statusbell.BELL
        self._streams = threading.BoundedSemaphore(MAX_SUBSCRIBERS)
        self._live = 0  # connection threads running now (`MAX_CONNECTIONS`)
        self._live_lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._lock_fd: int | None = None
        self._thread: threading.Thread | None = None
        self._closed = threading.Event()

    def start(self) -> None:
        """Bind the socket (replacing a stale one) and start answering.

        Raises:
            OSError: the folder or socket could not be made, or another Jarvis is serving it.
        """
        folder = self.path.parent
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            msg = f"{folder} is not a folder of this user"
            raise OSError(msg)
        folder.chmod(0o700)
        # Held while serving: a second Jarvis stops here rather than replacing the socket.
        lock = os.open(_lock_path(self.path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock)
            msg = f"another Jarvis is already serving {self.path}"
            raise OSError(msg) from None
        try:
            sock = self._bind()
        except OSError:
            os.close(lock)
            raise
        self._lock_fd = lock
        self._sock = sock
        self._thread = threading.Thread(target=self._serve, name="jarvis-control", daemon=True)
        self._thread.start()

    def _bind(self) -> socket.socket:
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()  # left by a run that was killed
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(self.path))  # in a 0700 folder, so nobody else can reach it meanwhile
            self.path.chmod(0o600)
            sock.listen(8)
        except OSError:
            sock.close()
            raise
        return sock

    def _serve(self) -> None:
        sock = self._sock
        assert sock is not None  # ruff: ignore[assert] - only started after binding
        while not self._closed.is_set():
            try:
                conn, _ = sock.accept()
            except OSError:
                return  # closed
            # Each connection on its own thread: a slow `status` never holds up a `hush`.
            if not self._admit():
                _turn_away(conn)
                continue
            threading.Thread(
                target=self._connection, args=(conn,), name="jarvis-control-conn", daemon=True
            ).start()

    def _admit(self) -> bool:
        with self._live_lock:
            if self._live >= MAX_CONNECTIONS:
                return False
            self._live += 1
            return True

    def _connection(self, conn: socket.socket) -> None:
        with conn:
            try:
                self._answer(conn)
            except OSError as exc:
                log.info("control connection failed: %s", exc)
            except Exception:
                log.exception("control connection failed")
            finally:
                with self._live_lock:
                    self._live -= 1

    def _answer(self, conn: socket.socket) -> None:
        peer = peer_credentials(conn)
        if peer is None or peer[1] != os.getuid():
            log.warning("refused a control connection from another user")
            self._audit.record("control_refused", peer_uid=None if peer is None else peer[1])
            return
        line = _read_line(conn)
        conn.settimeout(TIMEOUT_S)  # the reply, or a stream's writes, to a client that stalls
        command = _command(line)
        if command == SUBSCRIBE:
            if (asked := _subscriber_profile(line)) not in {None, paths.profile()}:
                # A window or an ACP session of the other profile (ADR 0043): its reminders
                # are not this one's, and this one's are not for it.
                refusal = {"ok": False, "error": f"this Jarvis runs in the {paths.profile()}"}
                conn.sendall(json.dumps(refusal).encode() + b"\n")
                log.info("refused a subscriber of the %s profile", asked)
                return
            self._stream(conn, _after(line), status=_wants_status(line))
            return
        if command is None:
            reply: Mapping[str, Any] = {"ok": False, "error": "send one JSON line with a command"}
        elif command not in COMMANDS:
            reply = {"ok": False, "error": f"unknown command {command!r}"}
        elif command == PLAY_SONG:
            reply = self._play_song(_song_request(line))
        else:
            reply = self._handled(command)
        conn.sendall(json.dumps(reply).encode() + b"\n")

    def _handled(self, command: str) -> Mapping[str, Any]:
        try:
            return {"ok": True, **self._handler(command)}
        except Exception:
            log.exception("control command %s failed", command)
            return {"ok": False, "error": f"{command} failed; see the log"}

    def _play_song(self, asked: tuple[str, int | None] | None) -> Mapping[str, Any]:
        """Answer a `play_song` request: the handler's reply, whose `ok` it may set to false."""
        if self._songs is None:
            return {"ok": False, "error": "this Jarvis plays no songs from the chat"}
        if asked is None:
            return {"ok": False, "error": "send the song's file as path, and stops if you know it"}
        try:
            return {"ok": True, **self._songs(*asked)}
        except Exception:
            log.exception("control command %s failed", PLAY_SONG)
            return {"ok": False, "error": f"{PLAY_SONG} failed; see the log"}

    def _stream(self, conn: socket.socket, after: int | None, *, status: bool = False) -> None:
        """Write each announcement as one JSON line until the client goes, or this closes.

        With `status`, the status goes first and again each time it changes (`_StatusWatch`).
        """
        if not self._streams.acquire(blocking=False):
            refusal = {"ok": False, "error": f"at most {MAX_SUBSCRIBERS} subscribers at once"}
            conn.sendall(json.dumps(refusal).encode() + b"\n")
            return
        try:
            with self._hub.subscribe(after) as feed:
                watch = _StatusWatch(lambda: self._handled("status"), feed.wake) if status else None
                with self._bell.listen(watch.rung) if watch else contextlib.nullcontext():
                    self._feed(conn, feed, watch)
        finally:
            self._streams.release()

    def _feed(
        self, conn: socket.socket, feed: announce.Subscription, watch: _StatusWatch | None
    ) -> None:
        conn.sendall(json.dumps({"ok": True, "subscribed": True}).encode() + b"\n")
        sent_at = time.monotonic()
        while not self._closed.is_set() and not _client_gone(conn):
            lines: list[dict[str, Any]] = []
            if watch is not None and (changed := watch.changed()) is not None:
                lines.append({"status": changed})
            if lost := feed.take_dropped():
                lines.append({"dropped": lost})
            if watch is not None and not lines and time.monotonic() - sent_at >= STATUS_ALIVE_S:
                lines.append({"alive": True})
            for line in lines:
                conn.sendall(json.dumps(line).encode() + b"\n")  # a client that stalls times out
            if lines:
                sent_at = time.monotonic()
            item = feed.get(STREAM_POLL_S)
            if item is not None:
                conn.sendall(json.dumps({"announcement": item.to_json()}).encode() + b"\n")
                sent_at = time.monotonic()

    def close(self) -> None:
        """Stop answering and remove the socket."""
        self._closed.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()
            with contextlib.suppress(FileNotFoundError):
                self.path.unlink()  # this run's own: the lock says no other run serves it
        lock, self._lock_fd = self._lock_fd, None
        if lock is not None:
            os.close(lock)
        if self._thread is not None:
            self._thread.join(TIMEOUT_S)


def send(command: str, path: Path | None = None, timeout: float = 10.0) -> dict[str, Any] | None:
    """Send `command` to the running Jarvis; return its reply, or None when none is running.

    A Jarvis that is running but does not answer in time gets an `ok: false` reply.
    """
    return _exchange({"command": command}, path, timeout)


def song_stops(path: Path | None = None, timeout: float = 1.0) -> int | None:
    """Return how often the running Jarvis stopped the singing, or None when it says nothing.

    A chat reads it when a request begins, so a hush while its first verse is made is seen.
    """
    reply = _exchange({"command": "status"}, path, timeout)
    count = None if reply is None else reply.get("song_stops")
    return count if isinstance(count, int) and not isinstance(count, bool) else None


def play_song(
    sound: Sound, stops: int | None = None, *, path: Path | None = None, timeout: float = 10.0
) -> dict[str, Any] | None:
    """Hand `sound` to the running Jarvis to play; return its reply, or None when none is running.

    The song is written as a private file in the songs folder (`handover.write`, which refuses a
    sound the service would, and may raise `OSError`) and the service is asked to play it. It
    removes the file itself once it reads it; a reply that is not a yes has it removed here too.
    `stops` is the count the last reply gave this request.
    """
    file = handover.write(sound)
    request: dict[str, object] = {"command": PLAY_SONG, "path": str(file)}
    if stops is not None:
        request["stops"] = stops
    reply = _exchange(request, path, timeout)
    if reply is None or reply.get("ok") is not True:
        file.unlink(missing_ok=True)  # not taken: the service never read it, or already removed it
    return reply


def hand_over_song(sound: Sound, stops: int | None = None) -> int:
    """Have the running Jarvis play `sound`; return the count to send with this request's next song.

    The chat's way of singing: the voice service plays the song, so one process plays all the
    audio. `stops` is the count its last answer gave, so a request the owner stopped (hush, a
    pause, speech over the song) is refused its next verse.

    Raises:
        OperationStoppedError: the owner stopped the singing.
        OperationError: no voice service runs, or it did not take the song.
    """
    try:
        reply = play_song(sound, stops)
    except (handover.SongRefusedError, OSError) as exc:
        msg = f"the song could not be handed to the voice service: {exc}"
        raise OperationError(msg) from exc
    if reply is None:
        msg = "the voice service is not running, and only it can sing: singing needs the voice"
        raise OperationError(msg)
    if reply.get("ok") is not True:
        why = str(reply.get("error") or "the voice service did not take the song")
        if reply.get("stopped") is True:
            raise OperationStoppedError(why)
        raise OperationError(why)
    now = reply.get("stops")
    return now if isinstance(now, int) and not isinstance(now, bool) else 0


def _exchange(
    request: dict[str, object], path: Path | None, timeout: float
) -> dict[str, Any] | None:
    target = path or socket_path()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        try:
            conn.connect(str(target))
        except OSError:
            return None
        try:
            # A Jarvis with no room hangs up after its refusal, maybe before this line is written.
            with contextlib.suppress(BrokenPipeError):
                conn.sendall(json.dumps(request).encode() + b"\n")
            line = _read_reply(conn)
        except OSError:
            return {"ok": False, "error": "Jarvis did not answer in time"}
    try:
        return obj(json.loads(line))
    except ValueError:
        return {"ok": False, "error": "Jarvis's answer could not be read"}


class Feed:
    """A subscription to the running Jarvis's announcements: iterate it, and `close` it."""

    def __init__(self, conn: socket.socket, pending: bytes) -> None:
        """Read announcements from `conn`, which already read `pending` past its first line."""
        super().__init__()
        self._conn = conn
        self._buffer = pending
        self.dropped = 0  # announcements the service dropped for being read too slowly

    def __iter__(self) -> Feed:
        """Iterate over the announcements as they come."""
        return self

    def __next__(self) -> announce.Announcement:
        """Return the next announcement, waiting for it.

        Raises:
            StopIteration: the service ended the stream, or this was closed.
        """
        while True:
            line = self._line()
            if line is None:
                raise StopIteration
            found = _json_object(line)
            if isinstance(found.get("dropped"), int):
                self.dropped += found["dropped"]
                continue
            item = announce.Announcement.from_json(found.get("announcement"))
            if item is not None:
                return item

    def _line(self) -> bytes | None:
        while b"\n" not in self._buffer:
            if len(self._buffer) > MAX_STREAM_LINE:
                return None  # not what the service writes
            try:
                chunk = self._conn.recv(4096)
            except OSError:
                return None
            if not chunk:
                return None
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line

    def close(self) -> None:
        """Close the connection; a read waiting on it ends."""
        with contextlib.suppress(OSError):
            self._conn.shutdown(socket.SHUT_RDWR)
        self._conn.close()


def _json_object(line: bytes) -> dict[str, Any]:
    try:
        return obj(json.loads(line))
    except ValueError:
        return {}


def _subscribed(conn: socket.socket, request: dict[str, object]) -> bytes | None:
    """Ask for the stream; return what followed the answer's line, or None if it was refused."""
    conn.sendall(json.dumps(request).encode() + b"\n")
    data = b""
    while b"\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    first, _, rest = data.partition(b"\n")
    return rest if _json_object(first).get("subscribed") is True else None


def subscribe(
    path: Path | None = None, *, after: int | None = None, timeout: float = 10.0
) -> Feed | None:
    """Follow the running Jarvis's announcements; None when none runs or it refuses.

    With `after`, the announcements it remembers above that number come first.
    """
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(timeout)
    request: dict[str, object] = {"command": SUBSCRIBE, "profile": paths.profile()}
    if after is not None:
        request["after"] = after
    try:
        conn.connect(str(path or socket_path()))
        rest = _subscribed(conn, request)
    except OSError:
        rest = None
    if rest is None:
        conn.close()
        return None
    conn.settimeout(None)  # waits for the next announcement for as long as it takes
    return Feed(conn, rest)


def _read_reply(conn: socket.socket) -> bytes:
    data = b""
    while b"\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    return data.split(b"\n", 1)[0]
