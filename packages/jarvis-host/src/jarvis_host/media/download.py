"""Download one video, or its sound, from an address the owner gave (`media_download`).

`yt-dlp` (the system's, Unlicense) does the download, as a job of its own that the request does
not wait for: the call says it started, and the line saying how it ended is said by the voice
service (`tell`, its notices) or, in the chat window, shown there. One job runs at a time in each
process; `jarvisctl -p` and `jarvisctl acp` do not offer it (`NO_NOTICE`): one exits before a
download ends, the other has no way to show how it ended.

What it may reach is held by the system, not left to the program. The job runs in a user scope of
its own (`systemd-run --scope`: memory, tasks and time capped, the whole tree killed at the end)
inside `bwrap` with no network of its own, an empty home and only its private folder writable.
In there a small bridge (`BRIDGE`) listens on the sandbox's loopback and carries each connection
over a Unix socket in that folder to an `EgressProxy` of the job's own (public addresses on ports
80 and 443 only, a byte cap for the whole job, a credential no command line holds), so yt-dlp,
FFmpeg and Node alike reach the web only through it. The address must be one the owner wrote or
said in their own words of the request (never one from a page, a file or PC audio) and reaches
yt-dlp in a file, not on its command line. A playlist, a live stream and anything longer than
`MAX_MEDIA_S` are refused by yt-dlp's own filters. The file is moved from the private folder into
the downloads folder under a name that takes no other file's place.
"""

import contextlib
import json
import logging
import math
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import urlsplit

from jarvis import contract, paths
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis.web.page import is_one_word
from jarvis_host import announce
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.shell import SETPRIV, SYSTEMD_RUN, run_in_scope
from jarvis_host.pc.workspace import SANDBOX_WORKSPACE
from jarvis_host.web.ops import written_addresses
from jarvis_host.web.proxy import EgressProxy

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from jarvis_host.pc.shell import Ran, Runner

log = logging.getLogger(__name__)

NAME = "media_download"
NO_NOTICE = frozenset({"ask", "speech-test", "acp"})  # front ends that cannot say how one ended
FOLDER = Path("~/Downloads")
SANDBOX_FOLDER = Path(SANDBOX_WORKSPACE) / "Downloads"  # the sandbox profile's own (ADR 0043)
YT_DLP = "/usr/bin/yt-dlp"
NODE = "node"  # the JavaScript runtime yt-dlp needs to read YouTube's pages
BWRAP = "/usr/bin/bwrap"
PYTHON = "/usr/bin/python3"
SANDBOX_HOME = "/tmp/home"  # ruff: ignore[hardcoded-temp-file] - a path inside bwrap's own tmpfs
BRIDGE_PORT = 3128  # the proxy's port on the sandbox's own loopback
BRIDGE_DIR = "/run/bridge"  # where the sandbox sees the folder of the Unix socket
LIMITS: Final[dict[str, Any]] = contract.MEDIA["limits"]
MAX_MEDIA_S: Final[int] = LIMITS["longest_s"]  # the longest video or recording taken
# every byte of one download, both ways, through its proxy
MAX_BYTES: Final[int] = LIMITS["download_bytes"]
MEMORY_MAX: Final[str] = LIMITS["memory"]
TASKS_MAX: Final[int] = LIMITS["download_tasks"]
DEADLINE_S: Final[float] = LIMITS["download_s"]  # a download still running after this is stopped
BOT_CHECK: Final[str] = contract.MEDIA[
    "bot_check"
]  # YouTube's check, which it asks of some requests and not the next
# bytes of yt-dlp's messages kept, to say why it failed
KEEP_OUTPUT: Final[int] = LIMITS["kept_output"]
MAX_BRIDGED = 64  # connections carried at once
PARTIAL_PREFIX = ".jarvis-download-"
STALE_S = DEADLINE_S + 600  # a private folder older than this was left by a job that died
JOB_FILE, SOCKET_FILE, DONE_FILE, URL_FILE = "job.json", "proxy.sock", "done.txt", "url.txt"
MAX_LIST_BYTES = 65_536
# How a file that sandboxed code made is opened: no link is followed and no pipe waited for.
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
Kind = Literal["video", "audio", "watch"]
NOT_GIVEN = (
    "I only download from an address you said or typed yourself in this request. Say or paste "
    "the address, and ask again."
)
FORMATS: dict[str, tuple[str, ...]] = {
    "video": (
        *("-f", "bv*[height<=1080]+ba/b[height<=1080]/b", "--merge-output-format", "mp4"),
        *("-S", "res:1080,vcodec:h264,acodec:aac"),  # what every player and site takes
    ),
    "audio": ("-f", "ba[ext=m4a]/ba/b"),
    # To watch (`watch_video`): 720p, the size of the frames the model sees.
    "watch": (
        *("-f", "bv*[height<=720]+ba/b[height<=720]/b", "--merge-output-format", "mp4"),
        *("-S", "res:720"),
    ),
}
# Run inside the sandbox by the system's python3 (no site, no Jarvis): read the job (and remove
# the file, so its credential leaves the disk), listen on the sandbox's loopback and carry each
# connection to the Unix socket the job's proxy is reached by, then run yt-dlp and end with it.
BRIDGE = """\
import json, os, socket, sys, threading
folder, port, bridged = sys.argv[1], int(sys.argv[2]), sys.argv[3]
path = os.path.join(folder, "job.json")
with open(path, encoding="utf-8") as file:
    job = json.load(file)
os.unlink(path)
server = socket.socket()
server.bind(("127.0.0.1", port))
server.listen(64)
def pump(source, sink):
    try:
        while data := source.recv(65536):
            sink.sendall(data)
        sink.shutdown(socket.SHUT_WR)
    except OSError:
        source.close()
        sink.close()
def serve():
    while True:
        client, _ = server.accept()
        upstream = socket.socket(socket.AF_UNIX)
        try:
            upstream.connect(bridged)
        except OSError:
            client.close()
            continue
        for ends in ((client, upstream), (upstream, client)):
            threading.Thread(target=pump, args=ends, daemon=True).start()
threading.Thread(target=serve, daemon=True).start()
child = os.fork()
if child == 0:
    os.chdir(folder)
    os.execve(job["argv"][0], job["argv"], job["env"])
_, status = os.waitpid(child, 0)
code = os.waitstatus_to_exitcode(status)
sys.exit(code if code >= 0 else 128 - code)
"""


def say(about: str, name: str, /, **fill: object) -> str:
    """Return the words for `name`, with each `{key}` filled in."""
    words: str = contract.MEDIA["said"][about][name]
    return words.format(**fill)


def command(
    kind: Kind, folder: Path, *, longest_s: int = MAX_MEDIA_S, extra: Sequence[str] = ()
) -> list[str]:
    """Return the `yt-dlp` command that downloads the address in `folder/url.txt` as `kind`.

    Anything longer than `longest_s` is refused by yt-dlp's own filter; `extra` are further
    options of the caller's own (never from a page or the model).
    """
    return [
        YT_DLP,
        "--ignore-config",  # nothing the owner's own yt-dlp config sets
        "--no-plugin-dirs",
        "--no-cache-dir",
        "--no-playlist",
        "--quiet",
        "--no-progress",
        "--no-colors",
        "--downloader",
        "native",
        "--js-runtimes",
        NODE,
        "--match-filter",
        f"!is_live & !playlist_id & duration <= {longest_s}",
        "--windows-filenames",
        "--no-mtime",
        "--paths",
        str(folder),
        "--output",
        "%(title).80B [%(id)s].%(ext)s",
        "--print-to-file",
        "after_move:filepath",
        str(folder / DONE_FILE),
        *FORMATS[kind],
        *extra,
        "--batch-file",
        str(folder / URL_FILE),
    ]


def sandboxed(folder: Path, sockets: Path, unit: str, deadline_s: float) -> list[str]:
    """Return the command that runs the job in `folder` in its own scope `unit` and sandbox.

    `sockets` holds the Unix socket to the job's proxy, seen in there as `BRIDGE_DIR`.
    """
    limits = {
        "MemoryMax": MEMORY_MAX,
        "MemorySwapMax": "0",
        "TasksMax": str(TASKS_MAX),
        "CPUWeight": "20",  # a game or a request beside it comes first
        "RuntimeMaxSec": str(math.ceil(deadline_s) + 60),  # even if Jarvis is gone
    }
    mounts = [
        *("--ro-bind", "/usr", "/usr"),
        *("--symlink", "usr/bin", "/bin"),
        *("--symlink", "usr/lib", "/lib"),
        *("--symlink", "usr/lib", "/lib64"),
        *("--proc", "/proc"),
        *("--dev", "/dev"),
        *("--tmpfs", "/tmp"),  # ruff: ignore[hardcoded-temp-file] - bwrap mounts a new empty one
        *("--symlink", "usr/bin", "/sbin"),
        *("--ro-bind", "/etc", "/etc"),  # the certificate store; `--ignore-config` skips its config
        *("--tmpfs", "/run"),
        *("--dir", SANDBOX_HOME),
        *("--bind", str(folder), str(folder)),
        *("--bind", str(sockets), BRIDGE_DIR),
    ]
    return [
        SYSTEMD_RUN,
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--expand-environment=no",
        f"--unit={unit}",
        "--description=Jarvis download",
        *[part for key, value in limits.items() for part in ("-p", f"{key}={value}")],
        "--",
        SETPRIV,
        "--no-new-privs",
        BWRAP,
        "--unshare-all",  # the network too: only the sandbox's own loopback
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        *("--setenv", "PATH", "/usr/bin"),
        *mounts,
        "--",
        PYTHON,
        "-I",
        "-S",
        "-c",
        BRIDGE,
        str(folder),
        str(BRIDGE_PORT),
        f"{BRIDGE_DIR}/{SOCKET_FILE}",
    ]


def job_environment(proxy_url: str) -> dict[str, str]:
    """Return yt-dlp's whole profile: the proxy under every name its helpers read, no sound."""
    proxies = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    return {
        "PATH": "/usr/bin",
        "HOME": SANDBOX_HOME,
        "LANG": "C.UTF-8",
        **dict.fromkeys(proxies, proxy_url),
        **{name.lower(): proxy_url for name in proxies},  # FFmpeg reads only these
        "NO_PROXY": "",
        "no_proxy": "",
        "PIPEWIRE_REMOTE": "/nonexistent",
        "PULSE_SERVER": "unix:/nonexistent",
    }


def downloads_folder() -> Path:
    """Return where downloads go: `~/Downloads`, or the sandbox profile's own folder."""
    sandbox = paths.profile() == paths.SANDBOX
    return (SANDBOX_FOLDER if sandbox else FOLDER).expanduser()


def move_in(made: Path, folder: Path) -> Path:
    """Move `made` into `folder` under its name, or `name (2)`, `(3)`... when one is taken.

    A hard link is made first, which fails rather than replace a file (or a link) that took the
    name meanwhile.
    """
    stem, suffix = Path(made.name).stem, Path(made.name).suffix
    number = 1
    while True:
        target = folder / (made.name if number == 1 else f"{stem} ({number}){suffix}")
        try:
            target.hardlink_to(made)
        except FileExistsError:
            number += 1
            continue
        made.unlink()
        return target


def read_regular(path: Path, limit: int) -> bytes | None:
    """Return a file that sandboxed code wrote, or None when it is a link, a pipe or too large."""
    try:
        fd = os.open(path, _READ)
    except OSError:
        return None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as handle:
        return handle.read(limit)


def only_file(folder: Path) -> Path | None:
    """Return the one file yt-dlp says it made in `folder`, or None when there is not just one."""
    listed = (read_regular(folder / DONE_FILE, MAX_LIST_BYTES) or b"").decode(errors="replace")
    made = [Path(line) for line in listed.splitlines() if line.strip()]
    if len(made) != 1 or made[0].parent != folder or not regular_file(made[0]):
        return None
    return made[0]


def regular_file(path: Path) -> bool:
    """Return whether `path` is a regular file, not a link; one is made readable to other apps."""
    try:
        fd = os.open(path, _READ)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        os.fchmod(fd, 0o644)
        return True
    finally:
        os.close(fd)


def sweep(folder: Path, now: float) -> None:
    """Remove the private folders of jobs that ended with the program that ran them."""
    for left in folder.glob(f"{PARTIAL_PREFIX}*"):
        with contextlib.suppress(OSError):
            if left.is_dir() and not left.is_symlink() and now - left.stat().st_mtime > STALE_S:
                shutil.rmtree(left, ignore_errors=True)


def owner_address(args: dict[str, Any]) -> str:
    """Return the address to download, if the owner gave it in their own words of this request.

    Raises:
        OperationRefusedError: the request is not surely the owner's own, or the address is not
            in their words.
    """
    request = refuse_unless_owner(
        current_request(), "download that", allowed_outside=frozenset(), allow_overlap=False
    )
    url = str(args["url"]).strip()
    given = is_one_word(url) and url in written_addresses(request)
    if urlsplit(url).scheme not in {"http", "https"} or not given:
        raise OperationRefusedError(NOT_GIVEN)
    return url


class Bridge:
    """Carries each connection on a Unix socket to the job's proxy on 127.0.0.1."""

    def __init__(self, path: Path, port: int) -> None:
        """Listen on `path` (in the job's private folder) for the proxy on `port`."""
        super().__init__()
        self._path, self._port = path, port
        self._server = socket.socket(socket.AF_UNIX)
        self._slots = threading.BoundedSemaphore(MAX_BRIDGED)
        self._open: set[socket.socket] = set()
        self._lock = threading.Lock()

    def start(self) -> None:
        """Start listening, on a thread of its own."""
        self._server.bind(str(self._path))
        self._server.listen(MAX_BRIDGED)
        threading.Thread(target=self._serve, name="jarvis-download-bridge", daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return  # stopped
            if not self._slots.acquire(blocking=False):
                client.close()
                continue
            try:
                upstream = socket.create_connection(("127.0.0.1", self._port), timeout=10)
                upstream.settimeout(None)
            except OSError:
                client.close()
                self._slots.release()
                continue
            with self._lock:
                self._open |= {client, upstream}
            threading.Thread(
                target=self._carry,
                args=(client, upstream),
                name="jarvis-download-pipe",
                daemon=True,
            ).start()

    def _carry(self, client: socket.socket, upstream: socket.socket) -> None:
        back = threading.Thread(
            target=_pump, args=(upstream, client), name="jarvis-download-pipe", daemon=True
        )
        back.start()
        _pump(client, upstream)
        back.join()
        for end in (client, upstream):
            end.close()
        with self._lock:
            self._open -= {client, upstream}
        self._slots.release()

    def stop(self) -> None:
        """Stop listening and end every connection still carried."""
        with contextlib.suppress(OSError):
            self._server.shutdown(socket.SHUT_RDWR)
        self._server.close()
        with self._lock:
            still = list(self._open)
        for end in still:
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)


def _pump(source: socket.socket, sink: socket.socket) -> None:
    """Copy `source` to `sink` until it ends, then end that direction."""
    try:
        while data := source.recv(65536):
            sink.sendall(data)
        sink.shutdown(socket.SHUT_WR)
    except OSError:
        for end in (source, sink):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)


def _write_new(path: Path, text: str) -> None:
    """Write a file where nothing is yet: never through a link that sandboxed code left there."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as file:
        file.write(text)


def run_job(  # ruff: ignore[too-many-parameters] - the job, and where and how it runs
    url: str,
    argv: list[str],
    partial: Path,
    *,
    run: Runner,
    proxy: EgressProxy,
    deadline_s: float,
    sockets: Path,
) -> Ran:
    """Run the yt-dlp `argv` on `url` in its sandbox, writing only into `partial`, and wait.

    The job's proxy and bridge run for as long as the job does and are stopped after it, and the
    folder of its Unix socket (made in `sockets`) is removed. `partial` stays the caller's.
    """
    with contextlib.ExitStack() as undo:  # each part is undone, last made first
        sockets.mkdir(mode=0o700, parents=True, exist_ok=True)
        bridged = Path(tempfile.mkdtemp(prefix="download-", dir=sockets))
        undo.callback(shutil.rmtree, bridged, ignore_errors=True)
        port = proxy.start()
        undo.callback(proxy.stop)
        bridge = Bridge(bridged / SOCKET_FILE, port)
        bridge.start()
        undo.callback(bridge.stop)
        _write_new(partial / URL_FILE, url + "\n")
        plan = {"argv": argv, "env": job_environment(proxy.url(BRIDGE_PORT))}
        # The bridge removes the job as it reads it; one it never read (an earlier try that did
        # not start) holds a credential that is no longer valid, and goes either way.
        (partial / JOB_FILE).unlink(missing_ok=True)
        undo.callback((partial / JOB_FILE).unlink, missing_ok=True)
        _write_new(partial / JOB_FILE, json.dumps(plan))
        unit = f"jarvis-download-{os.getpid()}-{int(time.monotonic() * 1000)}"
        return run(sandboxed(partial, bridged, unit, deadline_s), unit, deadline_s, KEEP_OUTPUT)


@dataclass(frozen=True, slots=True)
class Job:
    """One download: where from and what."""

    url: str
    kind: Kind
    folder: Path


class Downloads:
    """The `media_download` operation and the one job it may run."""

    def __init__(  # ruff: ignore[too-many-parameters] - where it goes, who hears the end, and test seams
        self,
        folder: Callable[[], Path] = downloads_folder,
        *,
        tell: Callable[[str], None] | None = None,
        run: Runner = run_in_scope,
        proxy: Callable[[], EgressProxy] = lambda: EgressProxy(max_bytes=MAX_BYTES),
        deadline_s: float = DEADLINE_S,
        sockets: Callable[[], Path] = paths.runtime_dir,
    ) -> None:
        """Download into `folder()`; `tell` hears how each job ended, else it is announced."""
        super().__init__()
        self._folder = folder
        self._tell = tell
        self._run = run
        self._proxy = proxy
        self._deadline_s = deadline_s
        self._sockets = sockets  # a short path: a Unix socket's may be at most 107 bytes
        self._lock = threading.Lock()
        self._busy = False

    def speak_with(self, tell: Callable[[str], None]) -> None:
        """Pass the line saying how a job ended to `tell` from now on (a front end's own way)."""
        self._tell = tell

    def _start(self, args: dict[str, Any]) -> Result:
        url, kind = owner_address(args), args["kind"]
        folder = self._folder()
        with self._lock:
            if self._busy:
                raise OperationError(say("download", "busy"))
            self._busy = True
        try:
            folder.mkdir(parents=True, exist_ok=True)
            threading.Thread(
                target=self._work,
                args=(Job(url, kind, folder),),
                name="jarvis-download",
                daemon=True,
            ).start()
        except (OSError, RuntimeError) as exc:
            with self._lock:
                self._busy = False
            raise OperationError(say("download", "not_started", why=exc)) from exc
        host = urlsplit(url).hostname or say("download", "some_site")
        return Result(
            say("download", "started", kind=kind, site=host, folder=_shown(folder)),
            acted=True,
            note=say("download", "started_note"),
        )

    def _work(self, job: Job) -> None:
        """Run the job to its end and say how it went; the job slot is freed in every case."""
        try:
            line = self._download(job)
        except Exception:
            log.exception("a download failed")
            line = say("download", "failed")
        finally:
            with self._lock:
                self._busy = False
        self._ended(line)

    def _ended(self, line: str) -> None:
        """Say how a download ended."""
        if self._tell is None:
            announce.publish(line, announce.PROCESS)
        else:
            self._tell(line)  # the voice service says it, and announces it as it does

    def _download(self, job: Job) -> str:
        sweep(job.folder, time.time())
        with contextlib.ExitStack() as undo:  # each part is undone, last made first
            partial = Path(tempfile.mkdtemp(prefix=PARTIAL_PREFIX, dir=job.folder))
            undo.callback(shutil.rmtree, partial, ignore_errors=True)
            ran = run_job(
                job.url,
                command(job.kind, partial),
                partial,
                run=self._run,
                proxy=self._proxy(),
                deadline_s=self._deadline_s,
                sockets=self._sockets(),
            )
            return self._finished(job, ran, partial)

    @staticmethod
    def _finished(job: Job, ran: Ran, partial: Path) -> str:
        what = "video" if job.kind == "video" else "sound"
        if not ran.ended:
            log.warning("a download's scope could not be seen ended")
        if ran.status != 0:
            why = reason(ran.status, ran.output)
            log.warning("yt-dlp ended %s: %s", ran.status, why)
            return say("download", "refused", what=what, why=why)
        made = only_file(partial)
        if made is None:
            log.warning("yt-dlp did not end with one file")
            why = say("download", "not_one", what=what)
            return say("download", "refused", what=what, why=why)
        target = move_in(made, job.folder)
        folder = _shown(job.folder)
        return say("download", "done", what=what, name=target.stem, folder=folder)

    def operations(self) -> Sequence[Operation]:
        """Return `media_download`."""
        return (
            Operation(
                "media_download",
                "Download a video, or only its sound, from a web address the owner gave, into "
                "Downloads. Runs in the background and says when done. No playlists or live.",
                {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "maxLength": 2000},
                        "kind": {"type": "string", "enum": ["video", "audio"]},
                    },
                    "required": ["url", "kind"],
                    "additionalProperties": False,
                },
                self._start,
                side_effect=True,
                targets=("url",),
                spoken_summary=lambda args: (
                    f"download the {args.get('kind', 'video')} from "
                    f"{urlsplit(str(args.get('url', ''))).hostname or 'that address'}"
                ),
            ),
        )


def _shown(folder: Path) -> str:
    with contextlib.suppress(ValueError):
        return str(folder.relative_to(Path.home()))
    return str(folder)


def reason(status: int | None, output: str) -> str:
    """Return why yt-dlp failed, in a few plain words, from its exit and its messages."""
    if status is None:
        return say("why", "too_slow")
    text = output.lower()
    if "does not pass filter" in text or "live" in text:
        return say("why", "filter")
    if "unsupported url" in text:
        return say("why", "site")
    if BOT_CHECK in text:
        return say("why", "bot")
    if "private" in text or "sign in" in text or "members" in text:
        return say("why", "account")
    return say("why", "other")


SHARED = Downloads()  # this process's own: one download at a time, whichever agent asks


def operations() -> Sequence[Operation]:
    """Return `media_download`, over this process's downloads."""
    return SHARED.operations()
