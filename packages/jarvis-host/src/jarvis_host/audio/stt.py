"""Speech to text through `voxtype transcribe`, Voxtype's status, and the lock screen's state."""

import contextvars
import json
import logging
import os
import re
import signal
import stat
import struct
import subprocess
import tempfile
import threading
import time
import wave
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self, cast

from jarvis import contract
from jarvis.jsonutil import obj, objs
from jarvis_host.audio.base import RATE
from jarvis_host.audio.cardroom import NO_CARD
from jarvis_host.audio.textlang import other_language
from jarvis_host.audioerror import AudioError, AudioProgramStoppedError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from typing import IO

    import numpy as np
    from numpy.typing import NDArray

log = logging.getLogger(__name__)


def write_wav(target: Path | IO[bytes], samples: NDArray[np.int16]) -> None:
    """Write 16 kHz mono 16-bit PCM to a file path or an open binary file."""
    with wave.open(str(target) if isinstance(target, Path) else target, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(samples.astype("<i2").tobytes())


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_DIAGNOSTIC = re.compile(
    r"^(Loading audio file:|Audio format:|Processing \d+ samples|\d{4}-\d\d-\d\dT|whisper_)"
)


def parse_transcript(stdout: str) -> str:
    """Return the transcript from `voxtype transcribe` output without its progress and log lines.

    `-q` already leaves out the log lines; they are filtered too in case a Voxtype release prints
    them anyway.
    """
    lines = [_ANSI.sub("", line).strip() for line in stdout.splitlines()]
    kept = [line for line in lines if line and not _DIAGNOSTIC.match(line)]
    return " ".join(kept).strip()


_PHANTOMS = frozenset({
    "thank you for watching", "thanks for watching", "thank you", "thank you so much for watching",
    "please subscribe", "you", "bye", "subtitles by the amaraorg community",
})  # fmt: skip


def is_phantom(text: str) -> bool:
    """Return True for Whisper's well-known phrases on silence or noise (not a real request)."""
    words = "".join(ch for ch in text.lower() if ch.isalnum() or ch.isspace()).split()
    return " ".join(words) in _PHANTOMS


# Engines that read their model file from a section of Voxtype's config named after them, not
# from `--model`.
FILE_ENGINES: Final = frozenset[str](contract.doctor()["file_engines"])
_GGUF_SCALARS = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
_GGUF_STRING, _GGUF_ARRAY = 8, 9
# llama.cpp writes general.architecture first; the files seen have it at byte 56. Only this much
# of a file is read, so a huge or hostile one costs one bounded read and parse.
_GGUF_HEAD = 1 << 20
_GGUF_MAX_KEYS = 64


def gguf_architecture(path: Path) -> str:
    """Return a GGUF checkpoint's `general.architecture`, or "" when it cannot be read.

    Only a regular file is read (a named pipe would block), and only its first `_GGUF_HEAD`
    bytes.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError, ValueError:  # ValueError: a NUL in the path
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        head = os.read(fd, _GGUF_HEAD)
    except OSError:
        return ""
    finally:
        os.close(fd)
    try:
        return _architecture(_Head(head))
    except ValueError, struct.error:  # UnicodeDecodeError is a ValueError
        return ""


class _Head:
    """The bytes read from the start of a GGUF file, taken in order."""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._data = data
        self._at = 0

    def left(self) -> int:
        return len(self._data) - self._at

    def take(self, size: int) -> bytes:
        if size > self.left():
            msg = "the metadata runs past what was read"
            raise ValueError(msg)
        part = self._data[self._at : self._at + size]
        self._at += size
        return part

    def numbers(self, layout: str) -> tuple[int, ...]:
        return struct.unpack(layout, self.take(struct.calcsize(layout)))

    def text(self) -> str:
        (length,) = self.numbers("<Q")
        return self.take(length).decode()


def _skip(head: _Head, kind: int) -> None:
    """Read past one value; arrays nest without recursion, and every step reads some bytes.

    Raises:
        ValueError: the value is of no kind GGUF defines, or longer than the bytes read.
    """
    pending = [[kind, 1]]  # [kind, how many still to skip], innermost last
    while pending:
        top = pending[-1]
        item, count = top
        if not count:
            pending.pop()
        elif item in _GGUF_SCALARS:
            head.take(_GGUF_SCALARS[item] * count)
            pending.pop()
        elif item == _GGUF_STRING:
            top[1] -= 1
            head.text()
        elif item == _GGUF_ARRAY:
            top[1] -= 1
            inner, items = head.numbers("<IQ")
            if items > head.left():  # every item takes at least a byte
                msg = "an array longer than the metadata"
                raise ValueError(msg)
            pending.append([inner, items])
        else:
            msg = f"a value of unknown kind {item}"
            raise ValueError(msg)


def _architecture(head: _Head) -> str:
    if head.take(4) != b"GGUF":
        return ""
    _version, _tensors, keys = head.numbers("<IQQ")
    for _ in range(min(keys, _GGUF_MAX_KEYS)):
        key = head.text()
        (kind,) = head.numbers("<I")
        if key == "general.architecture" and kind == _GGUF_STRING:
            return head.text()
        _skip(head, kind)
    return ""


_TOML_ESCAPES = {'"': '\\"', "\\": "\\\\"}


def _toml_string(text: str) -> str:
    """Return `text` as a TOML basic string.

    Raises:
        ValueError: `text` holds a lone surrogate (a path whose bytes are not UTF-8), which a
            TOML file cannot hold.
    """
    try:
        text.encode()
    except UnicodeEncodeError as exc:
        msg = f"{text!r} is not UTF-8 text, which Voxtype's config must be"
        raise ValueError(msg) from exc
    escaped = "".join(
        _TOML_ESCAPES.get(ch) or (f"\\u{ord(ch):04X}" if ch < " " or ch == "\x7f" else ch)
        for ch in text
    )
    return f'"{escaped}"'


def model_in_settings(engine: str, model: str) -> bool:
    """Whether `model` goes in Jarvis's Voxtype config rather than on the command line."""
    return engine in FILE_ENGINES and model.startswith("/")


def voxtype_settings(  # ruff: ignore[too-many-parameters] - Voxtype's own settings, by name
    threads: int,
    *,
    short_window: bool,
    engine: str = "",
    model: str = "",
    backend: str = "",
    languages: Sequence[str] = (),
) -> str:
    """Return Jarvis's own Voxtype config (TOML), read in place of the owner's for its runs.

    Whisper pads every clip to 30 s, so a two-second request costs as much as a long one;
    `short_window` (Voxtype's `context_window_optimization`) sizes the window to the clip, about
    five times faster for a spoken command. Whisper.cpp also uses only 4 threads unless told; the
    GGUF engine is told the same count (measured 2026-11-25 on its CPU build: 2 threads took 10 to
    13 s for a request its default took 6.7 s for).
    `keep_failed_recordings` off means Voxtype never leaves the owner's voice in its
    `failed-audio` folder after one of Jarvis's runs. A model file for an engine in
    `FILE_ENGINES` goes in that engine's own section, which is where Voxtype reads it; the
    GGUF engine is also told the file's architecture, which it refuses to guess. A model path
    that is not UTF-8 text cannot go in the file, and raises ValueError. `backend` is where
    the GGUF engine runs (its `gguf_backend`): on Voxtype's GPU build, "cpu" keeps it off the
    graphics card (measured 2026-11-25: no VRAM instead of about 3 GB per request, 7 to 8
    CPU-seconds instead of 0.35, the same transcript).
    `languages` are the only ones speech is heard in (`audio.transcribe_languages`): Whisper takes
    them as its allowlist; the GGUF engine takes one language only (checked 2026-12-02 on Voxtype
    1.3.0: a list there loses its whole section), so it is pinned to a single one and otherwise
    left detecting. Pinned, it is still only a hint to Qwen3-ASR (`foreign_language` catches what
    gets through).
    """
    text = (
        "[audio]\n"
        "keep_failed_recordings = false\n"
        "\n"
        "[whisper]\n"
        f"threads = {int(threads)}\n"
        f"context_window_optimization = {'true' if short_window else 'false'}\n"
    )
    if languages:
        listed = ", ".join(_toml_string(code) for code in languages)
        text += (
            f"language = {_toml_string(languages[0]) if len(languages) == 1 else f'[{listed}]'}\n"
        )
    pinned = f"language = {_toml_string(languages[0])}\n" if len(languages) == 1 else ""
    if model_in_settings(engine, model):
        text += f"\n[{engine}]\nmodel = {_toml_string(model)}\n"
        architecture = gguf_architecture(Path(model)) if engine == "gguf" else ""
        if architecture:
            text += f"architecture = {_toml_string(architecture)}\n"
        elif engine == "gguf":
            log.warning(
                "could not read the architecture of %r; Voxtype refuses a GGUF file without one",
                model,
            )
        if engine == "gguf":
            text += f"threads = {int(threads)}\n" + pinned
    elif engine == "gguf" and (backend or pinned):
        text += "\n[gguf]\n" + pinned
    if engine == "gguf" and backend:
        text += f"gguf_backend = {_toml_string(backend)}\n"
    return text


# Scripts that only some languages are written in, and those languages (Voxtype's codes). Latin
# letters are left out: every Latin-written language shares them.
_SCRIPTS: tuple[tuple[re.Pattern[str], frozenset[str]], ...] = (
    (re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]"), frozenset({"zh", "yue", "ja"})),
    (re.compile(r"[\u3040-\u30ff\u31f0-\u31ff]"), frozenset({"ja"})),
    (re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]"), frozenset({"ko"})),
    (re.compile(r"[\u0400-\u04ff]"), frozenset({"ru", "uk", "bg", "sr", "mk", "be", "kk"})),
    (re.compile(r"[\u0600-\u06ff]"), frozenset({"ar", "fa", "ur"})),
    (re.compile(r"[\u0900-\u097f]"), frozenset({"hi", "mr", "ne"})),
    (re.compile(r"[\u0e00-\u0e7f]"), frozenset({"th"})),
    (re.compile(r"[\u0370-\u03ff]"), frozenset({"el"})),
    (re.compile(r"[\u0590-\u05ff]"), frozenset({"he", "yi"})),
)


def foreign_script(text: str, languages: Sequence[str]) -> bool:
    """Whether `text` holds a script that none of `languages` is written in (English as Chinese)."""
    allowed = set(languages)
    return any(script.search(text) and not codes & allowed for script, codes in _SCRIPTS)


def foreign_language(text: str, languages: Sequence[str]) -> bool:
    """Whether `text` is in none of `languages`: by its script, or by its words (`textlang`).

    The GGUF engine's pinned language is only a hint to Qwen3-ASR, which writes French speech as
    French with English pinned (checked 2026-12-03 on Voxtype 1.3.0), so Latin letters are judged
    by their words too, against the configured languages written in them.
    """
    if foreign_script(text, languages):
        return True
    written = {code for _, codes in _SCRIPTS for code in codes}
    return bool(other_language(text, [code for code in languages if code not in written]))


def voxtype_command(
    wav: Path, engine: str = "", model: str = "", prompt: str = "", settings: Path | None = None
) -> list[str]:
    """Return the `voxtype transcribe` command; options override the owner's config for one run.

    `settings` is a config file of Jarvis's own (see `voxtype_settings`); the owner's Voxtype
    config is never changed. `-q` (errors only) keeps Voxtype's log lines off the transcript.
    """
    cmd = ["voxtype", "-q"]
    if settings is not None:
        cmd += ["-c", str(settings)]
    # The `--option=value` form keeps a value that starts with a dash (a song name in the hint)
    # from being read as another option.
    if model and not model_in_settings(engine, model):
        cmd.append(f"--model={model}")
    if engine:
        cmd.append(f"--engine={engine}")
    if prompt:
        cmd.append(f"--initial-prompt={prompt}")
    return [*cmd, "transcribe", str(wav)]


# The states `voxtype status` reports in which the owner's dictation is not running (Voxtype's
# docs/INTEGRATIONS.md lists idle, recording, streaming, transcribing and stopped); any other
# state, one added later included, counts as dictation.
_NOT_DICTATING = frozenset({"idle", "stopped"})


LOCK_QUERY: Final = tuple[str, ...](
    contract.doctor()["lock_query"]
)  # the Omarchy shell owns the lock screen


def lock_state(
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run, timeout_s: float = 2.0
) -> bool | None:
    """Whether the Omarchy lock screen is up, asked of the running Omarchy shell; None if unknown.

    (The shell does not tell logind, so `LockedHint` stays false while locked.)
    """
    try:
        done = run(list(LOCK_QUERY), capture_output=True, timeout=timeout_s, check=False)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("could not ask whether the screen is locked: %s", exc)
        return None
    answer = done.stdout.decode(errors="replace").strip()
    if done.returncode == 0 and answer in {"true", "false"}:
        return answer == "true"
    log.warning("could not read whether the screen is locked: exit %s", done.returncode)
    return None


def screen_locked(
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run, timeout_s: float = 2.0
) -> bool:
    """Whether to treat the screen as locked: an answer that cannot be had counts as locked.

    Asked only when `audio.listen_when_locked` is off, at each wake word, so a fault keeps
    Jarvis deaf at a locked screen rather than listening.
    """
    return lock_state(run, timeout_s) is not False


def installed_models(
    engine: str,
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
    timeout_s: float = 10.0,
) -> frozenset[str] | None:
    """Return the models Voxtype reports installed for `engine`; None when it cannot say.

    Read from `voxtype info models --json --engine <engine>`, which checks each installed model's
    size and header (#34, decision 1). An older Voxtype without the command says nothing, and
    `jarvisctl doctor` then looks for the file itself.
    """
    try:
        done = run(
            ["voxtype", "info", "models", "--json", "--engine", engine],
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("could not ask Voxtype for its models: %s", exc)
        return None
    if done.returncode != 0:
        return None
    try:
        listed = obj(obj(obj(json.loads(done.stdout)).get("engines")).get(engine)).get("models")
    except ValueError:
        return None
    if not isinstance(listed, list):
        return None
    return frozenset(
        str(model["name"])
        for model in objs(cast("object", listed))
        if model.get("installed") is True and isinstance(model.get("name"), str)
    )


@dataclass(frozen=True, slots=True)
class VoxtypeState:
    """What Voxtype's status says about the owner's own use of it."""

    dictating: bool  # dictation is recording or transcribing
    meeting: bool  # a `voxtype meeting` is running


# One long-lived reader (it costs nothing while Voxtype's state is the same) in place of a call
# every time the loop asks; `--extended` adds the meeting fields.
VOXTYPE_FOLLOW = ("voxtype", "status", "--follow", "--format", "json", "--extended")
VOXTYPE_RETRY_S = 1.0  # the wait before the status reader is started again, doubled each failure
VOXTYPE_RETRY_MAX_S = 30.0
VOXTYPE_STOP_S = 2.0  # how long the reader gets to end before it is killed


def parse_voxtype_status(line: bytes) -> VoxtypeState | None:
    """Read one JSON line of `voxtype status`; None when it cannot be read.

    Any state but idle and stopped counts as dictation, one added later included. A meeting is
    any `meeting_status` but idle, or `meeting_active`; a status without those fields has none.
    """
    try:
        fields = obj(json.loads(line))
    except ValueError:
        return None
    state = fields.get("class")
    if not isinstance(state, str):
        return None
    meeting = fields.get("meeting_status")
    return VoxtypeState(
        dictating=state not in _NOT_DICTATING,
        meeting=fields.get("meeting_active") is True
        or (isinstance(meeting, str) and meeting != "idle"),
    )


def next_retry_wait(wait: float, *, ran_s: float, first: float, longest: float) -> float:
    """Return how long to wait after a run of the status command that waited `wait` before it.

    A run that lasted `longest` or more was healthy and starts over at `first`; a shorter one
    (one that prints a line and dies, say) doubles the wait, up to `longest`.
    """
    return first if ran_s >= longest else min(wait * 2, longest)


def _end_process(proc: subprocess.Popen[bytes], wait_s: float) -> None:
    """Ask `proc` to end, kill it after `wait_s`, and reap it."""
    proc.terminate()
    try:
        proc.wait(wait_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


class VoxtypeWatch:
    """Follows `voxtype status` in the background, so asking is a read of what it last said.

    The state comes from `voxtype status`, a command AGENTS.md allows, read-only: Jarvis
    never starts or stops anything with it. A daemon that is not running is reported by the
    command itself (`stopped`: not dictating). A status that is not known yet, cannot be read, or
    cannot be had (the command will not start, or ends: an older Voxtype without these options,
    or a crash) is `None`. The command is started again after it ends.
    """

    def __init__(
        self,
        command: Sequence[str] = VOXTYPE_FOLLOW,
        *,
        retry_s: float = VOXTYPE_RETRY_S,
        max_retry_s: float = VOXTYPE_RETRY_MAX_S,
    ) -> None:
        """Follow the status that `command` prints; the reader starts with `start`."""
        super().__init__()
        self._command = list(command)
        self._retry_s = retry_s
        self._max_retry_s = max_retry_s
        self._state: VoxtypeState | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._complained = False

    @property
    def pid(self) -> int | None:
        """The status command's process ID while it runs."""
        with self._lock:
            return self._proc.pid if self._proc is not None else None

    def start(self) -> Self:
        """Start following the status on a thread of its own, which never blocks the caller."""
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="jarvis-voxtype-status", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop following and end the status command this started."""
        self._stop.set()
        with self._lock:
            proc, self._proc = self._proc, None
        if proc is not None:
            _end_process(proc, VOXTYPE_STOP_S)
        if self._thread is not None:
            self._thread.join(VOXTYPE_STOP_S)

    def dictating(self) -> bool | None:
        """Whether the owner's dictation is recording or transcribing; None when not known."""
        state = self._state
        return None if state is None else state.dictating

    def meeting(self) -> bool:
        """Whether a Voxtype meeting is running; one that cannot be seen counts as none."""
        state = self._state
        return state is not None and state.meeting

    def _run(self) -> None:
        wait = self._retry_s / 2  # so the first failure waits `retry_s`
        while not self._stop.is_set():
            started = time.monotonic()
            self._follow()
            ran_s = time.monotonic() - started
            wait = next_retry_wait(
                wait, ran_s=ran_s, first=self._retry_s, longest=self._max_retry_s
            )
            self._stop.wait(wait)

    def _follow(self) -> None:
        """Run the status command once, keeping the state it prints."""
        try:
            proc = subprocess.Popen(
                self._command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            )
        except OSError as exc:
            self._unreadable(f"cannot run {self._command[0]}: {exc.strerror or exc}")
            return
        with self._lock:
            if self._stop.is_set():
                proc.terminate()
            self._proc = proc
        try:
            with proc:  # closes the pipe and waits for the command to end
                try:
                    self._read_status(proc)
                except BaseException:
                    # The command still runs, and the wait that closes this block would be for it.
                    _end_process(proc, VOXTYPE_STOP_S)
                    raise
        finally:
            with self._lock:
                self._proc = None
            if not self._stop.is_set():
                self._state = None  # nothing follows the status until the command runs again

    def _read_status(self, proc: subprocess.Popen[bytes]) -> None:
        for line in proc.stdout or ():
            state = parse_voxtype_status(line)
            if state is None:
                self._unreadable(f"unreadable status of {len(line)} bytes")
                continue
            self._complained = False
            self._state = state

    def _unreadable(self, why: str) -> None:
        self._state = None
        if not self._complained:
            log.warning("could not read Voxtype's status: %s", why)
            self._complained = True


class StopRun:
    """Stops a transcription run from another thread: its `voxtype transcribe` ends at once.

    A run inside `stoppable(stop)` registers its process here. `stop` kills that process's group
    (Voxtype and the model worker it started), or the run as it starts when `stop` came first.
    Only a run Jarvis started is ever stopped, by the process group it was started in.
    """

    def __init__(self) -> None:
        """A stop not asked for yet."""
        super().__init__()
        self._lock = threading.Lock()
        self._stopped = False
        self._proc: subprocess.Popen[bytes] | None = None

    @property
    def stopped(self) -> bool:
        """Whether `stop` was called."""
        return self._stopped

    def stop(self) -> None:
        """End the run, now or as soon as its process starts."""
        with self._lock:
            self._stopped = True
            proc = self._proc
        if proc is not None and proc.returncode is None:  # never a group already gone
            _kill_group(proc)

    def adopt(self, proc: subprocess.Popen[bytes]) -> bool:
        """Keep `proc` as the run's process; False when the stop already came."""
        with self._lock:
            if self._stopped:
                return False
            self._proc = proc
            return True

    def release(self) -> None:
        """Forget the run's process: it has ended."""
        with self._lock:
            self._proc = None


_STOP: contextvars.ContextVar[StopRun | None] = contextvars.ContextVar(
    "jarvis_stt_stop", default=None
)


@contextmanager
def stoppable(stop: StopRun) -> Generator[None]:
    """Let `stop` end the transcription runs made on this thread (`transcribe`) meanwhile."""
    token = _STOP.set(stop)
    try:
        yield
    finally:
        _STOP.reset(token)


def stop_asked() -> bool:
    """Whether the `stoppable` block around the caller was stopped."""
    stop = _STOP.get()
    return stop is not None and stop.stopped


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """Kill the process group `proc` leads (it was started in a session of its own)."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def run_stoppable(
    cmd: list[str],
    *,
    timeout: float,
    capture_output: bool = True,
    check: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """`subprocess.run` for a transcription, in a process group of its own that can be stopped.

    The program and everything it starts (Voxtype's model worker) are killed together on a
    timeout or by the `StopRun` of the `stoppable` block around the call.

    Raises:
        AudioProgramStoppedError: the run was stopped.
        subprocess.TimeoutExpired: it ran past `timeout`.
    """
    del capture_output, check  # always captured, never checked: `transcribe` reads both
    stop = _STOP.get()
    with subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, env=env
    ) as proc:
        if stop is not None and not stop.adopt(proc):
            _kill_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            proc.communicate()
            raise
        finally:
            if stop is not None:
                stop.release()
    if stop is not None and stop.stopped:
        msg = "the transcription was stopped: its speech went on"
        raise AudioProgramStoppedError(msg)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def transcribe(  # ruff: ignore[too-many-parameters] - Voxtype's options plus a test seam
    samples: NDArray[np.int16],
    engine: str = "",
    model: str = "",
    prompt: str = "",
    timeout_s: float = 60.0,
    *,
    settings: Path | None = None,
    hide_card: bool = False,
    run: Callable[..., subprocess.CompletedProcess[bytes]] = run_stoppable,
) -> str:
    """Transcribe an utterance with `voxtype transcribe` on a private temporary WAV.

    `prompt` hints Whisper with words it should expect (the owner's artist names); `settings` is
    Jarvis's own Voxtype config file. Inside a `stoppable` block the run can be ended from
    another thread (`StopRun`), and raises `AudioProgramStoppedError` then. With
    `hide_card` the run finds no graphics card and uses the CPU (`cardroom`). `run` replaces
    `run_stoppable` in tests.

    Raises:
        AudioError: Voxtype is missing, could not be started with these options, failed or timed
            out.
    """
    with tempfile.TemporaryDirectory(prefix="jarvis-") as tmp:
        wav = Path(tmp) / "utterance.wav"
        write_wav(wav, samples)
        try:
            done = run(
                voxtype_command(wav, engine, model, prompt, settings),
                capture_output=True,
                timeout=timeout_s,
                check=False,
                env={**os.environ, **(NO_CARD if hide_card else {})},
            )
        except subprocess.TimeoutExpired as exc:
            msg = "transcription timed out"
            raise AudioError(msg) from exc
        except (OSError, ValueError) as exc:
            # ValueError: an argument the system cannot pass on (a NUL in the hint).
            msg = f"voxtype could not be started: {exc}"
            raise AudioError(msg) from exc
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", errors="replace").strip()[-200:]
        msg = f"voxtype transcribe failed ({done.returncode}): {detail}"
        raise AudioError(msg)
    return parse_transcript(done.stdout.decode("utf-8", errors="replace"))
