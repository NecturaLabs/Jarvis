"""Commands `run_command` keeps running in the background: a project's dev server, a watcher.

Each runs in its own sandbox and systemd user scope, as a command that ends does (`coding_shell`),
and is recorded here by its scope (the unit) and the process id that started it, so it is stopped
exactly: the scope is killed and checked gone, never a process found by name. A background
command gets a free port in `$PORT` and must listen on this PC only (127.0.0.1 or ::1): a watcher
checks its scope's listening sockets every `WATCH_S` and ends it at once if one listens beyond the
PC. It is ended too when it runs past its time, when the owner or the model stops it
(`stop_command`), when the conversation is forgotten or cleared, when Jarvis leaves coding mode,
and with the chat window (its sandbox dies with its parent).
"""

import logging
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Protocol

from jarvis import logfiles
from jarvis_host.pc.shell import scope_pids

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

WATCH_S = 2.0  # how often a background command's listening sockets are checked
START_WAIT_S = 8.0  # how long a start waits for the command to listen or end
OVER_WAIT_S = 30.0  # how long a start waits for the end of a command that was ended at once
MAX_OUTPUT_BYTES = 64_000  # what is kept of a background command's first output
_LOOPBACK = frozenset({"127.0.0.1", "::1"})
_LISTEN = "0A"  # the state of a listening socket in /proc/net/tcp


def free_port() -> int:
    """Return a TCP port on 127.0.0.1 that nothing listens on now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


_IPV4_BYTES = 4
_INODE_COLUMN = 9  # of a /proc/net/tcp row; the state is column 3, the local address column 1


def _address(hex_address: str) -> str:
    """Return a /proc/net/tcp address ("0100007F" or 32 hex digits) as text."""
    raw = bytes.fromhex(hex_address)
    if len(raw) == _IPV4_BYTES:
        return socket.inet_ntop(socket.AF_INET, raw[::-1])
    words = b"".join(raw[i : i + 4][::-1] for i in range(0, 16, 4))
    return socket.inet_ntop(socket.AF_INET6, words)


def _socket_inodes(pids: list[str]) -> set[str]:
    """Return the inodes of the sockets the processes `pids` hold open."""
    inodes: set[str] = set()
    for pid in pids:
        try:
            targets = [fd.readlink().name for fd in Path(f"/proc/{pid}/fd").iterdir()]
        except OSError:
            continue
        inodes.update(t[8:-1] for t in targets if t.startswith("socket:["))
    return inodes


def scope_listeners(unit: str) -> set[tuple[str, int]]:
    """Return the addresses and ports the processes of scope `unit` listen on (TCP)."""
    inodes = _socket_inodes(scope_pids(unit))
    found: set[tuple[str, int]] = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = Path(table).read_text(encoding="ascii").splitlines()[1:]
        except OSError:
            continue
        for parts in (row.split() for row in rows):
            if (
                len(parts) > _INODE_COLUMN
                and parts[3] == _LISTEN
                and parts[_INODE_COLUMN] in inodes
            ):
                address, port = parts[1].split(":")
                found.add((_address(address), int(port, 16)))
    return found


class Process(Protocol):
    """A started background command's launcher process, as `subprocess.Popen` gives it."""

    @property
    def pid(self) -> int: ...  # ruff: ignore[undocumented-public-method]
    @property
    def returncode(self) -> int | None: ...  # ruff: ignore[undocumented-public-method]
    @property
    def stdout(self) -> IO[bytes] | None: ...  # ruff: ignore[undocumented-public-method]
    def poll(self) -> int | None: ...  # ruff: ignore[undocumented-public-method]
    def kill(self) -> None: ...  # ruff: ignore[undocumented-public-method]
    def wait(self) -> int: ...  # ruff: ignore[undocumented-public-method]


@dataclass(slots=True)
class Job:
    """One background command: what it is, where, and how to stop it."""

    id: str
    unit: str
    pid: int
    command: str
    folder: Path
    port: int
    started: float
    process: Process | None = None
    output: bytearray = field(default_factory=bytearray)
    after: Callable[..., None] | None = None  # told once when it has ended, whether it is `gone`
    ended: str = ""  # why it ended; empty while it runs
    over: threading.Event = field(default_factory=threading.Event)  # set once all that is done


class Background:
    """The background commands of one Jarvis, each stopped by its own scope."""

    def __init__(
        self,
        end_scope: Callable[[str], bool],
        listeners: Callable[[str], set[tuple[str, int]]] = scope_listeners,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Stop scopes with `end_scope`; see a scope's sockets with `listeners`."""
        super().__init__()
        self._end_scope = end_scope
        self._listeners = listeners
        self._clock = clock
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def running(self) -> list[Job]:
        """Return the background commands still running, oldest first."""
        with self._lock:
            return [job for job in self._jobs.values() if not job.ended]

    def start(  # ruff: ignore[too-many-parameters, too-many-positional-parameters] - one command's own parts
        self,
        process: Process,
        unit: str,
        command: str,
        folder: Path,
        port: int,
        after: Callable[..., None] | None = None,
    ) -> Job:
        """Record a started command, keep its output, and watch it until it ends.

        `after` is called then, once its processes are dead, with whether they were seen `gone`.

        Raises:
            RuntimeError: there are too many threads to watch it, so it was ended.
        """
        job = Job(
            id=secrets.token_hex(3),
            unit=unit,
            pid=process.pid,
            command=command,
            folder=folder,
            port=port,
            started=self._clock(),
            process=process,
            after=after,
        )
        with self._lock:
            self._jobs[job.id] = job
        try:
            for name, work in (("output", self._drain), ("watch", self._watch)):
                threading.Thread(
                    target=logfiles.carrying(work),
                    args=(job,),
                    name=f"jarvis-background-{name}",
                    daemon=True,
                ).start()
        except RuntimeError:  # no more threads: nobody would see it end
            self._ended(job, "it could not be watched")
            raise
        return job

    def settle(self, job: Job, wait_s: float = START_WAIT_S) -> None:
        """Wait until `job` listens on a port, ends, or `wait_s` passes."""
        deadline = self._clock() + wait_s
        while self._clock() < deadline:
            if job.ended:
                job.over.wait(OVER_WAIT_S)
                return
            if job.process is not None and job.process.poll() is not None:
                self._ended(job, f"it ended with exit status {job.process.returncode}")
                return
            if self._safe_listeners(job):
                self._end_if_wide(job)
                return
            time.sleep(0.2)

    def ports(self, job: Job) -> list[int]:
        """Return the ports `job` listens on now, on this PC only."""
        return sorted({port for address, port in self._safe_listeners(job) if address in _LOOPBACK})

    @staticmethod
    def output(job: Job) -> str:
        """Return what `job` has printed so far (its first `MAX_OUTPUT_BYTES`)."""
        return bytes(job.output).decode(errors="replace")

    def stop(self, job_id: str, why: str = "stopped") -> Job | None:
        """End one background command by its id; None when there is none running by that id."""
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None or job.ended:
            return None
        self._ended(job, why)
        return job

    def stop_all(self, why: str = "stopped") -> None:
        """End every background command (the conversation or coding mode ended)."""
        for job in self.running():
            self._ended(job, why)
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:  # one that another thread saw end may still be looked at
            job.over.wait(OVER_WAIT_S)

    def _ended(self, job: Job, why: str) -> None:
        with self._lock:
            if job.ended:
                return
            job.ended = why
        try:
            gone = self._end_scope(job.unit)
            if job.process is not None:
                if job.process.poll() is None:
                    job.process.kill()
                job.process.wait()
            if not gone:
                log.warning("the background scope %s could not be seen ended", job.unit)
            if job.after is not None:
                job.after(gone=gone)
        finally:
            job.over.set()

    def _safe_listeners(self, job: Job) -> set[tuple[str, int]]:
        try:
            return self._listeners(job.unit)
        except (OSError, ValueError) as exc:
            log.warning("the sockets of %s could not be read: %s", job.unit, exc)
            return set()

    def _watch(self, job: Job) -> None:
        """End the job the moment it listens beyond this PC; note when it ends itself."""
        while not job.ended:
            if self._end_if_wide(job):
                return
            if job.process is not None and job.process.poll() is not None:
                self._ended(job, f"it ended with exit status {job.process.returncode}")
                return
            time.sleep(WATCH_S)

    def _end_if_wide(self, job: Job) -> bool:
        """End `job` if its scope listens on any address beyond this PC; True when it did."""
        wide = sorted(a for a, _port in self._safe_listeners(job) if a not in _LOOPBACK)
        if wide:
            self._ended(job, f"it listened beyond this PC ({', '.join(wide)}), so it was ended")
        return bool(wide)

    @staticmethod
    def _drain(job: Job) -> None:
        stream = job.process.stdout if job.process is not None else None
        if stream is None:
            return
        for chunk in iter(lambda: stream.read(65536), b""):
            room = MAX_OUTPUT_BYTES - len(job.output)
            if room > 0:
                job.output.extend(chunk[:room])
