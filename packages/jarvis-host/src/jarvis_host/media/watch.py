"""Watch a video for the model: its transcript, frames it sees as pictures, and its facts.

`watch_video` takes a web address of a video, or a video file on the PC, and gives the model what
the video says (a transcript, marked every few minutes), several frames spread across it (or
across the part asked about), each a picture of its own the model sees next (`Result.looks`),
and its facts: length, and for a link the title, channel, upload date and counts. Nothing plays,
no window opens, and every file it makes is in a private folder removed when the call ends.

A link is admitted as `web_read` admits one (any public address, ADR 0053) and downloaded by yt-dlp
at 720p at most, in the same sandbox as `media_download` (`download.run_job`: no network but the
job's own egress proxy, which reaches public addresses only, a byte cap, a user scope). A file must
be readable under `[files]` (`Boundary.readable`) and is opened once, following no link, and handed
to the sandbox open, so a file swapped in after the check is never the one read. Only the owner's
own request starts one (not PC audio without their grant). FFmpeg and FFprobe, which parse whatever
the file holds, run in a sandbox of their own: no network at all, the video read-only, only the
private folder writable, memory, tasks and time capped. The speech is transcribed by the owner's
speech server, or by Voxtype here with Jarvis's own config file, a minute at a time, cut at the
quietest moment near each mark. A link YouTube's bot check refused is asked once more as players
that need no proof-of-origin token (`OTHER_PLAYERS`).

Everything that comes back was made by anyone: the transcript and facts are outside text (web or
file), the frames outside pictures. In the web chat, whose sandbox has no speech engine and no
graphics card, the call is relayed to the server, which watches it here (`RELAY`).
"""

import contextlib
import contextvars
import fcntl
import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
from array import array
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

from jarvis import paths
from jarvis.files import write_atomic
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    current_request,
)
from jarvis.pictures import Picture, PictureError, prepare
from jarvis.policy import Origin
from jarvis.web.page import is_one_word
from jarvis_host.audioerror import AudioError
from jarvis_host.media import download
from jarvis_host.pc.files import FileRefusalError, open_regular
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.shell import SETPRIV, SYSTEMD_RUN, run_in_scope
from jarvis_host.web.proxy import EgressProxy

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from jarvis.config import AudioConfig
    from jarvis_host.pc.shell import Ran

log = logging.getLogger(__name__)


class Runner(Protocol):
    """Runs an argument list under a named scope (`pc.shell.run_in_scope`), given open files."""

    def __call__(
        self,
        argv: list[str],
        unit: str,
        timeout_s: float,
        keep: int,
        *,
        pass_fds: tuple[int, ...] = (),
    ) -> Ran:
        """Run `argv` with the files `pass_fds` open in it; then end the scope `unit`."""
        ...


NAME = "watch_video"
FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"
BWRAP = download.BWRAP
MAX_WATCH_S = 3600  # the longest stretch of video watched in one call
MAX_FILE_BYTES = 8 * 1024**3  # a video file on the PC larger than this is not read
MAX_DOWNLOAD_BYTES = 1_500_000_000  # every byte of one download, both ways, through its proxy
DOWNLOAD_DEADLINE_S = 600.0
DOWNLOAD_TRIES = 2  # a site's bot check that refused the first is asked once more
BOT_CHECK_WAIT_S = 3.0
# YouTube's bot check is asked per kind of player: these need no proof-of-origin token and were
# served while the default ones were checked (2026-12-09), so the second try asks as them.
OTHER_PLAYERS = ("--extractor-args", "youtube:player_client=web_embedded,android_vr")
PROBE_DEADLINE_S = 30.0
PASS_DEADLINE_S = 600.0  # one FFmpeg pass over the part watched
MEMORY_MAX = "2G"
TASKS_MAX = 256  # FFmpeg starts threads for each input, decoder and filter
FRAMES = 8  # frames shown when the call does not say
MAX_FRAMES = 16
FRAME_SIDE = 1280  # pixels on a frame's longest side, as the model sees it: 720p's own
MAX_FRAME_BYTES = 8 * 1024 * 1024
SAMPLE_RATE = 16_000
# The transcript is made, and marked, this many seconds at a time: in pieces of five minutes,
# Whisper dropped most of the speech after a loud stretch (measured 2026-12-09 on a launch video).
PIECE_S = 60
SEARCH_S = 5  # a piece ends at the quietest moment within this many seconds of its mark
QUIET_RMS = 30.0  # a piece this quiet throughout holds no speech: not transcribed
TRANSCRIBE_FLOOR_S = 60.0  # Voxtype's time for one piece: at least this, and
TRANSCRIBE_PER_S = 0.5  # this much per second of sound in it
MAX_TRANSCRIPT_CHARS = 60_000
NOT_HEARD = "(this part could not be transcribed)"
# After two pieces in a row the rest is not tried: each may be waited for as long as a request.
NOTHING_MORE_HEARD = "(nothing from here on could be transcribed)"
CUT_SCENE = 0.30  # FFmpeg's scene score above which a frame starts a new shot
KEEP_PROBE = 262_144  # bytes of FFprobe's answer kept
KEEP_PASS = 16_384
SOURCE_IN = "/in/video"  # where the sandbox sees a file on the PC
VOXTYPE_SETTINGS = "voxtype-video.toml"
FACTS_FILE, CUTS_FILE, SOUND_FILE = "facts.json", "cuts.txt", "sound.raw"
MILLION = 1_000_000
WATCHING = threading.Lock()  # one video at a time in this process, whichever channel asks
LOCK_FILE = ".watching"  # and in the work folder, across Jarvis and the web chat's server
RELAY: Callable[[dict[str, Any]], Result] | None = None  # set by the web chat worker only
NOT_WATCHED = "only a web address (http or https) or a video file on this PC can be watched."
BUSY = "another video is being watched; one is watched at a time. Ask again after it."
TOO_LONG = (
    "That video is {length} long; I watch at most an hour of one at a time. Say which part "
    "(start and end) to watch."
)


@dataclass(frozen=True, slots=True)
class Probe:
    """What FFprobe found in a video: its length, and whether it has pictures and sound."""

    duration: float
    video: bool
    audio: bool
    width: int = 0
    height: int = 0


@dataclass(frozen=True, slots=True)
class Facts:
    """What the video's site says about it (a link only); every value is the site's words."""

    title: str = ""
    channel: str = ""
    uploaded: str = ""
    views: int | None = None
    likes: int | None = None
    comments: int | None = None


def clock(seconds: float) -> str:
    """Return `seconds` as a clock reading: `4:07`, or `1:02:30` from an hour."""
    whole = max(0, int(seconds))
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _frame_name(seconds: float) -> str:
    """Return a frame's name, in characters a picture note keeps (`look_content` drops `:`)."""
    whole = max(0, int(seconds))
    minutes, secs = divmod(whole, 60)
    return f"frame at {minutes}m{secs:02d}s"


def window(duration: float, start: int | None, end: int | None) -> tuple[float, float]:
    """Return the part of a `duration`-second video to watch, as (start, end) in seconds.

    Raises:
        OperationError: the part is empty or past the end, or longer than `MAX_WATCH_S`.
    """
    begin = float(start or 0)
    stop = duration if end is None else min(float(end), duration)
    if begin >= duration:
        msg = f"the video is only {clock(duration)} long; give a start before its end."
        raise OperationError(msg)
    if stop <= begin:
        msg = "the end must come after the start."
        raise OperationError(msg)
    if stop - begin > MAX_WATCH_S:
        raise OperationError(TOO_LONG.format(length=clock(stop - begin)))
    return begin, stop


def frame_times(begin: float, stop: float, count: int) -> list[float]:
    """Return `count` moments spread evenly over [begin, stop), each in the middle of its share."""
    share = (stop - begin) / count
    return [begin + share * (index + 0.5) for index in range(count)]


def _loudness(sound: array[int]) -> float:
    """Return the root mean square of some samples."""
    return math.sqrt(math.sumprod(sound, sound) / len(sound))


def samples_of(pcm: bytes) -> array[int]:
    """Return 16-bit PCM as whole samples, without NumPy: the web server watches videos too."""
    sound = array("h")
    sound.frombytes(pcm[: len(pcm) // 2 * 2])
    return sound


def pieces(sound: array[int], rate: int = SAMPLE_RATE) -> list[tuple[int, int]]:
    """Return where to cut the sound into pieces of about `PIECE_S`, as (first, end) samples.

    Each piece ends at the quietest tenth of a second within `SEARCH_S` of its mark, so a word
    is rarely cut in two.
    """
    total = len(sound)
    step, search, tenth = PIECE_S * rate, SEARCH_S * rate, rate // 10
    cuts, first = [], 0
    while total - first > step + search:
        mark = first + step
        low, high = mark - search, min(total, mark + search)
        tenths = range(low, high - tenth + 1, tenth)
        end = min(tenths, key=lambda at: _loudness(sound[at : at + tenth])) + tenth // 2
        cuts.append((first, end))
        first = end
    cuts.append((first, total))
    return cuts


def quiet(sound: array[int]) -> bool:
    """Return whether a piece of sound is too quiet throughout to hold speech."""
    return not sound or _loudness(sound) < QUIET_RMS


def parse_probe(text: str) -> Probe:
    """Return what FFprobe's JSON answer says of a video.

    Raises:
        OperationError: it is not a video FFprobe could read, or has no length.
    """
    start = text.find("{")
    try:
        found = json.loads(text[start:]) if start >= 0 else {}
    except ValueError:
        found = {}
    streams = [s for s in found.get("streams", []) if isinstance(s, dict)]
    video = [
        s
        for s in streams
        if s.get("codec_type") == "video"
        and not (s.get("disposition") or {}).get("attached_pic")  # a cover picture, not video
    ]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    try:
        duration = float((found.get("format") or {}).get("duration") or 0.0)
    except TypeError, ValueError:
        duration = 0.0
    if not math.isfinite(duration) or duration <= 0 or not (video or audio):
        msg = "that is not a video or recording I can read."
        raise OperationError(msg)
    width = int(video[0].get("width") or 0) if video else 0
    height = int(video[0].get("height") or 0) if video else 0
    return Probe(duration, bool(video), bool(audio), width, height)


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def parse_facts(text: str) -> Facts:
    """Return the facts yt-dlp printed (one JSON object); anything missing is left out."""
    try:
        found = json.loads(text)
    except ValueError:
        return Facts()
    if not isinstance(found, dict):
        return Facts()
    uploaded = str(found.get("upload_date") or "")
    if re.fullmatch(r"\d{8}", uploaded):
        uploaded = f"{uploaded[:4]}-{uploaded[4:6]}-{uploaded[6:]}"
    else:
        uploaded = ""
    return Facts(
        title=str(found.get("title") or "")[:300],
        channel=str(found.get("channel") or found.get("uploader") or "")[:120],
        uploaded=uploaded,
        views=_count(found.get("view_count")),
        likes=_count(found.get("like_count")),
        comments=_count(found.get("comment_count")),
    )


def _amount(number: int) -> str:
    if number >= MILLION:
        return f"{number / MILLION:.1f} million".replace(".0 ", " ")
    return f"{number:,}"


def facts_line(facts: Facts, probe: Probe, cuts: int | None, host: str) -> str:
    """Return the facts as one line: what the site says, then what Jarvis measured."""
    parts = []
    if facts.title:
        parts.append(f'"{facts.title}"')
    if facts.channel:
        parts.append(f"by {facts.channel}")
    if host:
        parts.append(f"on {host}")
    said = [f"{clock(probe.duration)} long"]
    if facts.uploaded:
        said.append(f"uploaded {facts.uploaded}")
    for amount, word in (
        (facts.views, "views"),
        (facts.likes, "likes"),
        (facts.comments, "comments"),
    ):
        if amount is not None:
            said.append(f"{_amount(amount)} {word}")
    if cuts is not None:
        said.append(f"{cuts} cuts between shots in the part watched")
    head = " ".join(parts)
    return f"Video {head}: {', '.join(said)}." if head else f"Video: {', '.join(said)}."


def sandboxed(
    argv: Sequence[str], folder: Path, source: int | None, unit: str, deadline_s: float
) -> list[str]:
    """Return the command that runs FFmpeg or FFprobe `argv` with no network, in scope `unit`.

    Only `folder` (the call's private folder) can be written; `source`, the open descriptor of a
    video file on the PC (passed to the command), is seen read-only at `SOURCE_IN` and nothing
    else of the owner's is there.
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
        *("--bind", str(folder), str(folder)),
        *(("--ro-bind-fd", str(source), SOURCE_IN) if source is not None else ()),
    ]
    return [
        SYSTEMD_RUN,
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--expand-environment=no",
        f"--unit={unit}",
        "--description=Jarvis video",
        *[part for key, value in limits.items() for part in ("-p", f"{key}={value}")],
        "--",
        SETPRIV,
        "--no-new-privs",
        BWRAP,
        "--unshare-all",  # no network at all
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        *("--setenv", "PATH", "/usr/bin"),
        *("--setenv", "HOME", "/tmp"),  # ruff: ignore[hardcoded-temp-file] - bwrap's own tmpfs
        *mounts,
        "--chdir",
        str(folder),
        "--",
        *argv,
    ]


def probe_command(source: str) -> list[str]:
    """Return the FFprobe command that describes `source` as JSON."""
    return [
        FFPROBE,
        *("-v", "quiet", "-print_format", "json", "-show_format", "-show_streams"),
        source,
    ]


def sound_command(source: str, probe: Probe, begin: float, stop: float, folder: Path) -> list[str]:
    """Return the FFmpeg pass that writes the sound as 16 kHz mono and counts cuts between shots.

    The sound goes to `sound.raw` (16-bit samples, no header to parse), and each frame that
    starts a new shot to `cuts.txt`; one pass reads the video once.
    """
    argv = [FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-filter_threads", "2"]
    argv += ["-threads", "4", "-ss", f"{begin:.3f}", "-t", f"{stop - begin:.3f}", "-i", source]
    if probe.audio:
        argv += ["-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE)]
        argv += ["-f", "s16le", str(folder / SOUND_FILE)]
    if probe.video:
        shots = f"scale=320:-2,select='gt(scene,{CUT_SCENE})',metadata=print:file={CUTS_FILE}"
        argv += ["-map", "0:v:0", "-an", "-vf", shots, "-f", "null", "-"]
    return argv


def frames_command(source: str, moments: Sequence[float], folder: Path) -> list[str]:
    """Return the FFmpeg pass that writes one frame at each of `moments`, as `frame-N.png`."""
    argv = [FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-filter_threads", "1"]
    for moment in moments:
        argv += ["-threads", "1", "-ss", f"{moment:.3f}", "-i", source]
    side = (
        f"scale='min({FRAME_SIDE},iw)':'min({FRAME_SIDE},ih)':force_original_aspect_ratio=decrease"
    )
    for index in range(len(moments)):
        argv += ["-map", f"{index}:v:0", "-frames:v", "1", "-vf", side, "-threads", "1"]
        argv += [str(folder / f"frame-{index}.png")]
    return argv


def _sound(path: Path) -> array[int]:
    """Return the samples FFmpeg wrote, or none when it wrote nothing."""
    return samples_of(download.read_regular(path, (MAX_WATCH_S + 60) * SAMPLE_RATE * 2) or b"")


def _reason(status: int | None, output: str) -> str:
    """Return why yt-dlp failed, in `media_download`'s words, with this tool's own length."""
    reason = download.reason(status, output)
    return "it is live, a playlist, or longer than an hour" if "longer than" in reason else reason


def _cuts(path: Path) -> int:
    """Return how many frames started a new shot, from FFmpeg's `metadata=print` file."""
    data = download.read_regular(path, 16 * 1024 * 1024) or b""
    return data.count(b"pts_time:")


@dataclass(frozen=True, slots=True)
class Job:
    """One call's private folder, and the video in it or the file on the PC it reads."""

    folder: Path
    mounted: int | None  # a file on the PC, open: seen read-only in the sandbox at `SOURCE_IN`
    path: Path

    @property
    def seen(self) -> str:
        """The video's path as the sandbox sees it."""
        return SOURCE_IN if self.mounted is not None else str(self.path)


@dataclass(frozen=True, slots=True)
class Watched:
    """What one call found: the facts, the part watched, the transcript and the frames."""

    facts: Facts
    probe: Probe
    part: tuple[float, float]
    cuts: int | None
    transcript: str
    shown: tuple[Picture, ...]

    def result(self, host: str, name: str) -> Result:
        """Return it for the model: from the web when `host` is set, else from the file `name`."""
        begin, stop = self.part
        head = facts_line(self.facts, self.probe, self.cuts, host)
        if not host:
            head = f"Video file {name}: {head.removeprefix('Video: ')}"
        whole = begin <= 0 and stop >= self.probe.duration
        watched = "" if whole else f" Watched {clock(begin)} to {clock(stop)}."
        if not self.probe.audio:
            spoken = "It has no sound."
        elif self.transcript:
            spoken = f"What it says:\n{self.transcript}"
        else:
            spoken = "No speech was heard in it."
        if not self.probe.video:
            seen = "It has no pictures (sound only)."
        elif self.shown:
            names = ", ".join(p.name for p in self.shown)
            seen = f"{len(self.shown)} frames follow, in order: {names}."
        else:
            seen = "No frame could be taken from it."
        return Result(
            f"{head}{watched}\n{spoken}\n{seen}",
            Origin.WEB if host else Origin.FILE,
            looks=self.shown,
            note="Answer from the transcript and the frames; do not watch it again for the same "
            "question.",
        )


class Watcher:
    """The `watch_video` operation: one video watched at a time in this process."""

    def __init__(  # ruff: ignore[too-many-parameters] - its two checks, the speech settings and test seams
        self,
        admit: Callable[[str], str],
        readable: Callable[[str], Path],
        transcribe: Callable[[bytes, float], str],
        *,
        run: Runner = run_in_scope,
        proxy: Callable[[], EgressProxy] = lambda: EgressProxy(max_bytes=MAX_DOWNLOAD_BYTES),
        work: Callable[[], Path] = lambda: paths.state_dir() / "video",
        lock: Callable[[], Path] = lambda: paths.live_state_dir() / "video" / LOCK_FILE,
        single: Callable[[Path], bool] = lambda path: path.is_relative_to(Path.home()),
        sockets: Callable[[], Path] = paths.runtime_dir,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Watch what `admit` (an address) or `readable` (a path) allows; `transcribe` hears it.

        `transcribe(pcm, timeout_s)` returns what a piece of 16 kHz sound says. `lock` is the
        file one watch at a time holds: the live profile's, whatever profile this process runs
        in, so Jarvis in either profile and the web chat's server share it. `single(path)` says
        whether a file with a second name on disk (a hard link) is refused, as `read_file` does
        under home.
        """
        super().__init__()
        self._admit = admit
        self._readable = readable
        self._transcribe = transcribe
        self._run = run
        self._proxy = proxy
        self._work = work
        self._lock = lock
        self._single = single
        self._sockets = sockets
        self._sleep = sleep

    def watch(self, args: dict[str, Any]) -> Result:
        """Watch the video `args["source"]` names and return what it says and shows.

        Raises:
            OperationRefusedError: not the owner's own request, or not a web address or a path.
        """
        source = str(args["source"]).strip()
        link = urlsplit(source).scheme in {"http", "https"}
        if ("://" in source and not link) or (link and not is_one_word(source)):
            raise OperationRefusedError(NOT_WATCHED)
        # A download and minutes of the PC's time: only for the owner, never PC audio alone.
        refuse_unless_owner(
            current_request(), "watch a video", allow_delegated=True, allow_scheduled=True
        )
        url = self._admit(source) if link else ""
        if not is_one_word(url):  # it may be written as it was met before
            raise OperationRefusedError(NOT_WATCHED)
        path = None if link else self._readable(source)
        began = time.monotonic()
        try:
            if RELAY is not None:  # the web chat's worker: its server watches it
                return RELAY({**args, "source": url or str(path)})
            return self.watch_admitted(url, path, args)
        finally:
            request = current_request()
            if request is not None:
                # Watching takes as long as the video needs, not the request's own time.
                request.waited(time.monotonic() - began)

    def watch_admitted(self, url: str, path: Path | None, args: dict[str, Any]) -> Result:
        """Watch the link `url` or the file at `path`, both already allowed.

        It raises `OperationError` when another video is being watched, or this one could not be.
        """
        opened = _opened(path, single=self._single(path)) if path is not None else None
        try:
            with self._only_one():
                return self._watched(url, opened, args)
        finally:
            if opened is not None:
                os.close(opened[0])

    @contextlib.contextmanager
    def _only_one(self) -> Generator[None]:
        """Hold the one watch this PC runs at a time, in this process and any other of Jarvis's.

        Raises:
            OperationError: another video is being watched.
        """
        if not WATCHING.acquire(blocking=False):
            raise OperationError(BUSY)
        try:
            self._work().mkdir(mode=0o700, parents=True, exist_ok=True)
            held = self._lock()
            held.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
            lock = os.open(held, flags, 0o600)
            try:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise OperationError(BUSY) from exc
                yield
            finally:
                os.close(lock)  # which lets the lock go
        finally:
            WATCHING.release()

    def _watched(self, url: str, opened: tuple[int, Path] | None, args: dict[str, Any]) -> Result:
        work = self._work()
        _sweep(work)
        if opened is None:
            job, facts = self._download(url, work)
        else:
            job, facts = Job(_private(work), *opened), Facts()
        folder = job.folder
        try:
            probe = self._probe(job)
            part = window(probe.duration, args.get("start"), args.get("end"))
            count = min(MAX_FRAMES, max(1, int(args.get("frames") or FRAMES)))
            moments = frame_times(*part, count) if probe.video else []
            shown: list[Picture] = []
            take = contextvars.copy_context()  # the request, so stopping it stops the pass too
            framing = threading.Thread(
                target=lambda: shown.extend(take.run(self._frames, job, moments)),
                name="jarvis-video-frames",
                daemon=True,
            )
            if moments:
                framing.start()
            try:
                cuts = self._pass(job, probe, part)
                transcript = self._transcript(folder / SOUND_FILE, part[0]) if probe.audio else ""
            finally:
                if framing.is_alive():  # its FFmpeg ends by its own deadline, or the request's
                    framing.join()
            watched = Watched(facts, probe, part, cuts, transcript, tuple(shown))
            return watched.result(urlsplit(url).hostname or "" if url else "", job.path.name)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def _download(self, url: str, work: Path) -> tuple[Job, Facts]:
        """Download the video at `url` into a private folder in `work`; return it with its facts.

        Each try gets a folder of its own: what one left is never written to, read or run again.
        It raises `OperationError` when yt-dlp failed, or did not end with one video.
        """
        tried = 1
        while True:
            folder = _private(work)
            try:
                ran = self._fetch(url, folder, again=tried > 1)
                checked = ran.status != 0 and download.BOT_CHECK in ran.output.lower()
                if not checked or tried == DOWNLOAD_TRIES:
                    path, facts = _fetched(ran, folder)
                    return Job(folder, None, path), facts
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            shutil.rmtree(folder, ignore_errors=True)
            tried += 1
            self._sleep(BOT_CHECK_WAIT_S)  # it asks some requests and not the next

    def _fetch(self, url: str, folder: Path, *, again: bool) -> Ran:
        fields = "%(.{title,channel,uploader,upload_date,view_count,like_count,comment_count})j"
        argv = download.command(
            "watch",
            folder,
            longest_s=MAX_WATCH_S,
            extra=(
                "--print-to-file",
                f"after_move:{fields}",
                str(folder / FACTS_FILE),
                *(OTHER_PLAYERS if again else ()),  # the bot check refused the first
            ),
        )
        return download.run_job(
            url,
            argv,
            folder,
            run=self._run,
            proxy=self._proxy(),
            deadline_s=DOWNLOAD_DEADLINE_S,
            sockets=self._sockets(),
        )

    def _sandboxed(self, what: str, argv: list[str], job: Job, deadline_s: float, keep: int) -> Ran:
        unit = f"jarvis-video-{what}-{os.getpid()}-{int(time.monotonic() * 1000)}"
        return self._run(
            sandboxed(argv, job.folder, job.mounted, unit, deadline_s),
            unit,
            deadline_s,
            keep,
            pass_fds=() if job.mounted is None else (job.mounted,),
        )

    def _probe(self, job: Job) -> Probe:
        """Return what FFprobe finds in the video.

        Raises:
            OperationError: FFprobe could not read it as a video or recording.
        """
        ran = self._sandboxed("probe", probe_command(job.seen), job, PROBE_DEADLINE_S, KEEP_PROBE)
        if ran.status != 0:
            msg = "that is not a video or recording I can read."
            raise OperationError(msg)
        return parse_probe(ran.output)

    def _pass(self, job: Job, probe: Probe, part: tuple[float, float]) -> int | None:
        """Run the sound pass; return the cuts between shots it counted (None: no video).

        Raises:
            OperationError: FFmpeg failed, or ran out of time.
        """
        argv = sound_command(job.seen, probe, *part, job.folder)
        ran = self._sandboxed("sound", argv, job, PASS_DEADLINE_S, KEEP_PASS)
        if ran.status != 0:
            log.warning("FFmpeg's sound pass ended %s: %s", ran.status, ran.output[-300:])
            msg = (
                "the video could not be read through"
                if ran.status is not None
                else "reading the video took too long"
            )
            raise OperationError(msg)
        return _cuts(job.folder / CUTS_FILE) if probe.video else None

    def _frames(self, job: Job, moments: Sequence[float]) -> list[Picture]:
        """Return the frames at `moments` as pictures; one FFmpeg could not take is left out."""
        argv = frames_command(job.seen, moments, job.folder)
        ran = self._sandboxed("frames", argv, job, PASS_DEADLINE_S, KEEP_PASS)
        if ran.status != 0:
            log.warning("FFmpeg's frame pass ended %s: %s", ran.status, ran.output[-300:])
        shown = []
        for index, moment in enumerate(moments):
            data = download.read_regular(job.folder / f"frame-{index}.png", MAX_FRAME_BYTES)
            if not data:
                continue
            try:
                shown.append(
                    prepare(data, _frame_name(moment), max_side=FRAME_SIDE, drop_metadata=True)
                )
            except PictureError:
                log.warning("a frame FFmpeg wrote could not be read as a picture")
        return shown

    def _transcript(self, raw: Path, begin: float) -> str:
        """Return what the sound says, each piece marked with when it starts in the video.

        Raises:
            OperationStoppedError: the request was stopped.
        """
        samples = _sound(raw)
        lines = []
        request = current_request()
        for first, end in pieces(samples):
            if request is not None and request.cancelled():
                msg = "watching the video was stopped."
                raise OperationStoppedError(msg)
            piece = samples[first:end]
            if quiet(piece):
                continue
            seconds = len(piece) / SAMPLE_RATE
            try:
                text = self._transcribe(
                    piece.tobytes(), max(TRANSCRIBE_FLOOR_S, seconds * TRANSCRIBE_PER_S)
                ).strip()
            except AudioError as exc:  # no transcript: say so, go on unless it is one after another
                log.warning("a piece of a video's sound was not transcribed: %s", exc)
                if lines and lines[-1].endswith(NOT_HEARD):
                    lines[-1] = lines[-1].replace(NOT_HEARD, NOTHING_MORE_HEARD)
                    break
                text = NOT_HEARD
            if text:
                lines.append(f"[{clock(begin + first / SAMPLE_RATE)}] {text}")
        return "\n".join(lines)[:MAX_TRANSCRIPT_CHARS]

    def operations(self) -> list[Operation]:
        """Return `watch_video`."""
        return [
            Operation(
                "watch_video",
                "Watch a video (a web address or a video file): its transcript, frames you see, "
                "and facts. Slow. Up to an hour; start and end (seconds) pick a part.",
                {
                    "type": "object",
                    "properties": {
                        "source": {"type": "string", "minLength": 1, "maxLength": 4000},
                        "start": {"type": "integer", "minimum": 0, "maximum": 86_400},
                        "end": {"type": "integer", "minimum": 1, "maximum": 86_400},
                        "frames": {"type": "integer", "minimum": 1, "maximum": MAX_FRAMES},
                    },
                    "required": ["source"],
                    "additionalProperties": False,
                },
                self.watch,
                side_effect=False,
                clamped=frozenset({"frames"}),
                slow=True,
                targets=("source",),
                spoken_summary=lambda args: (
                    "watch " + (urlsplit(str(args.get("source", ""))).hostname or "that video")
                ),
            )
        ]


def _opened(path: Path, *, single: bool) -> tuple[int, Path]:
    """Open the allowed video file at `path` once, following no link; return it and its path.

    With `single`, a file with a second name on disk (a hard link) is refused.

    The descriptor is what the sandbox reads, so a file swapped in after `readable` checked
    the path is never the one read.

    Raises:
        OperationError: not a regular file, reached through a link, hard-linked, or too large.
    """
    try:
        fd, info = open_regular(path, path.name, single=single)
    except FileRefusalError as exc:
        raise OperationError(str(exc)) from exc
    if info.st_size > MAX_FILE_BYTES:
        os.close(fd)
        msg = f"{path.name} is too large to watch (over {MAX_FILE_BYTES // 1024**3} GB)."
        raise OperationError(msg)
    return fd, path


def _private(work: Path) -> Path:
    return Path(tempfile.mkdtemp(prefix="watch-", dir=work))


def _fetched(ran: Ran, folder: Path) -> tuple[Path, Facts]:
    """Return the video yt-dlp left in `folder`, and its facts.

    Raises:
        OperationError: yt-dlp failed, or did not end with one video.
    """
    if ran.status != 0:
        log.warning("yt-dlp ended %s while fetching a video to watch", ran.status)
        msg = f"I couldn't get that video: {_reason(ran.status, ran.output)}."
        raise OperationError(msg)
    made = download.only_file(folder)
    if made is None:
        msg = "I couldn't get that video: it was not one video."
        raise OperationError(msg)
    said = (download.read_regular(folder / FACTS_FILE, 65_536) or b"").decode(errors="replace")
    return made, parse_facts(said)


def _sweep(work: Path) -> None:
    """Remove private folders left by a call that ended with the program that made it."""
    now = time.time()
    for left in work.glob("watch-*"):
        with contextlib.suppress(OSError):
            stale = now - left.stat().st_mtime > DOWNLOAD_DEADLINE_S + 2 * PASS_DEADLINE_S
            if left.is_dir() and not left.is_symlink() and stale:
                shutil.rmtree(left, ignore_errors=True)


def transcriber(audio: AudioConfig) -> Callable[[bytes, float], str]:
    """Return what transcribes a video's sound; the audio stack loads with the first sound."""
    made = cache(lambda: _transcriber(audio))

    def heard(pcm: bytes, timeout_s: float) -> str:
        return made()(pcm, timeout_s)

    return heard


def _transcriber(audio: AudioConfig) -> Callable[[bytes, float], str]:
    """Return what transcribes a video's sound: the owner's speech server when set, else Voxtype.

    A video may be in any language, so Whisper detects it. Voxtype runs on Jarvis's own config for
    videos: the voice's, without the short window (a piece is a minute long) and with no language
    list. It keeps off the graphics card when the model does not fit beside the local one
    (`cardroom`).
    """
    import numpy as np  # ruff: ignore[import-outside-top-level] - only a watched video needs it

    from jarvis_host.audio import cardroom, model_file, transcribe, voxtype_settings  # ruff: ignore[import-outside-top-level] - loads the audio stack only when a video is watched
    from jarvis_host.audio.speechserver import speech_server  # ruff: ignore[import-outside-top-level] - as above

    server = speech_server(audio.speech_server)
    if server is not None:
        return lambda pcm, _timeout_s: server.transcribe(
            np.frombuffer(pcm, dtype="<i2").astype(np.int16)
        )
    settings = paths.config_dir() / VOXTYPE_SETTINGS
    engine, model = audio.transcribe_engine, audio.transcribe_model
    file = model_file(engine, model)

    def heard(pcm: bytes, timeout_s: float) -> str:
        text = voxtype_settings(
            audio.transcribe_threads,
            short_window=False,
            engine=engine,
            model=model,
            backend=audio.transcribe_backend,
        )
        settings.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_atomic(settings, text, 0o600)
        return transcribe(
            np.frombuffer(pcm, dtype="<i2").astype(np.int16),
            engine,
            model,
            timeout_s=timeout_s,
            settings=settings,
            hide_card=engine in cardroom.WHISPER and not cardroom.on_card(engine, file),
        )

    return heard


def operations(
    audio: AudioConfig, admit: Callable[[str], str], readable: Callable[[str], Path]
) -> list[Operation]:
    """Return `watch_video`, over what `admit` and `readable` allow."""
    return Watcher(admit, readable, transcriber(audio)).operations()
