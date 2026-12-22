"""PipeWire's graph: what plays and what captures, `pw-dump`, `wpctl` and `playerctl`."""

import codecs
import contextlib
import json
import logging
import os
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis.jsonutil import obj, objs
from jarvis_host.audio.base import RATE, STOP_WAIT_S
from jarvis_host.audioerror import AudioError, ControlTimeoutError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence


log = logging.getLogger(__name__)


# Session-manager (WirePlumber) properties that keep a stream on its target and end it otherwise.
PINNED_PROPERTIES = ("node.dont-reconnect", "node.dont-fallback", "node.dont-move")


def pw_record_command(
    target: str = "", *, capture_output: bool = False, pinned: bool = False
) -> list[str]:
    """Return `pw-record` writing raw 16 kHz mono int16 to stdout.

    `target` is a node name or serial (a microphone, or one app's playback stream); with
    `capture_output`, it records what the default output plays instead of a microphone.
    `pinned` ties the recorder to `target`: the session manager then ends it when the target is
    missing or goes away, where it would otherwise move it to the default microphone.
    """
    cmd = ["pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16"]
    cmd += ["--latency", "80ms"]
    if target:
        cmd += ["--target", target]
    properties = ["stream.capture.sink = true"] if capture_output else []
    if pinned:
        properties += [f"{key} = true" for key in PINNED_PROPERTIES]
    if properties:
        cmd += ["-P", "{ " + " ".join(properties) + " }"]
    return [*cmd, "-"]


def app_record_command(target: str) -> list[str]:
    """Return the capture command for one app's stream (pinned to it), or all PC output if empty."""
    if target:
        return pw_record_command(target, pinned=True)
    return pw_record_command(capture_output=True)


def _nodes(objects: object) -> Iterator[tuple[object, dict[str, object], dict[str, object]]]:
    """Yield (id, info, props) for every object with properties in `pw-dump` output."""
    for item in objs(objects):
        info = obj(item.get("info"))
        props = obj(info.get("props"))
        if props:
            yield item.get("id"), info, props


def _app_streams(objects: object, apps: list[str]) -> tuple[list[str], list[str]]:
    """Return the serials of the apps' playback streams that play and those that are idle."""
    wanted = [a.strip().casefold() for a in apps if a.strip()]
    playing: list[str] = []
    idle: list[str] = []
    for _id, info, props in _nodes(objects):
        if props.get("media.class") != "Stream/Output/Audio" or props.get("object.serial") is None:
            continue
        names = " ".join(
            str(props.get(key, ""))
            for key in ("application.process.binary", "application.name", "node.name")
        ).casefold()
        if any(app in names for app in wanted):
            pid = str(props.get("application.process.id", ""))
            if pid.isdigit() and _ours(int(pid)):
                continue
            group = playing if info.get("state", "running") == "running" else idle
            group.append(str(props["object.serial"]))
    return playing, idle


def match_app_streams(objects: object, apps: list[str]) -> list[str]:
    """Return the serials of playback streams (in `pw-dump` output) that belong to one of `apps`.

    An app matches by a case-insensitive part of its process binary, application or node name,
    so "discord" finds Discord's voice stream (its application name is "WEBRTC VoiceEngine").
    Streams that are playing come first: an app may also hold idle ones.
    """
    playing, idle = _app_streams(objects, apps)
    return playing + idle


def playing_app_streams(objects: object, apps: list[str]) -> list[str]:
    """Return the serials of every stream of `apps` that plays now.

    The apps are matched as in `match_app_streams`. All playing streams are recorded together,
    so an app that plays through several is heard whole. An idle stream is not recorded: a
    recorder on it hears nothing and would be started and stopped again and again; it is
    recorded once it plays.
    """
    playing, _idle = _app_streams(objects, apps)
    return playing


def others_playing(objects: object, ours: Callable[[int], bool]) -> bool:
    """Whether a playback stream (in `pw-dump` output) is running that is not Jarvis's own.

    `ours` says whether a process id is Jarvis or one of its players.
    """
    for _id, info, props in _nodes(objects):
        if props.get("media.class") != "Stream/Output/Audio" or info.get("state") != "running":
            continue
        pid = str(props.get("application.process.id", ""))
        if not (pid.isdigit() and ours(int(pid))):
            return True
    return False


def _ours(pid: int) -> bool:
    """Whether `pid` is this process or a child of it (a `pw-play` speaking a reply)."""
    if pid == os.getpid():
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    fields = stat.rpartition(")")[2].split()  # the name before it may hold spaces
    return len(fields) > 1 and fields[1] == str(os.getpid())


def audio_playing_elsewhere() -> bool | None:
    """Whether another program plays audio now, or None when PipeWire cannot be read."""
    try:
        done = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5, check=False)
        objects: object = json.loads(done.stdout)
    except OSError, subprocess.TimeoutExpired, ValueError:
        return None
    if done.returncode != 0:
        return None
    return others_playing(objects, _ours)


def capture_sources(objects: object, pid: int) -> list[str]:
    """Return the serials of the nodes that feed process `pid`'s streams (in `pw-dump` output)."""
    clients = {
        item_id
        for item_id, _info, props in _nodes(objects)
        if str(props.get("pipewire.sec.pid")) == str(pid)
    }
    serials: dict[object, str] = {}
    mine: set[object] = set()
    for item_id, _info, props in _nodes(objects):
        serials[item_id] = str(props.get("object.serial", ""))
        if props.get("client.id") in clients:
            mine.add(item_id)
    sources: list[str] = []
    for item in objs(objects):
        link = obj(item.get("info"))
        if link.get("input-node-id") in mine and link.get("output-node-id") in serials:
            source = serials[link.get("output-node-id")]
            if source not in sources:
                sources.append(source)
    return sources


def source_found(objects: object, source: str) -> bool:
    """Whether `source` (a node name or serial) names a microphone node in `pw-dump` output.

    `pw-record --target` takes either; a microphone is any `Audio/Source` node, a virtual or an
    internal one included. A graph that could not be read has none.
    """
    return any(
        str(props.get("media.class", "")).startswith("Audio/Source")
        and source in {str(props.get("node.name")), str(props.get("object.serial"))}
        for _id, _info, props in _nodes(objects)
    )


CONTROL_TIMEOUT_S = 5.0
NO_PLAYERS = "No players found"  # what `playerctl` says with no media player open


def _control(program: str, args: Sequence[str], who: str) -> str:
    """Run `program` with a fixed argument list and return its output; `who` names it in errors.

    Raises:
        ControlTimeoutError: the program did not answer in time; it may have done what it was told.
        AudioError: the program is missing or failed.
    """
    try:
        done = subprocess.run(
            [program, *args], capture_output=True, text=True, timeout=CONTROL_TIMEOUT_S, check=False
        )
    except subprocess.TimeoutExpired as exc:
        msg = f"{who} did not answer in time"
        raise ControlTimeoutError(msg) from exc
    except OSError as exc:
        log.warning("%s could not be run: %s", who, exc)
        msg = f"{who} did not answer"
        raise AudioError(msg) from exc
    if done.returncode != 0:
        said = done.stderr.strip()
        log.warning("%s refused a command: %s", who, said[:200] or done.returncode)
        # The program's own words stay in the log; `playerctl` finding no player is told apart.
        msg = NO_PLAYERS if NO_PLAYERS in said else f"{who} refused that"
        raise AudioError(msg)
    return done.stdout


def wpctl(args: Sequence[str]) -> str:
    """Run PipeWire's `wpctl` with `pc_volume`'s arguments and return its output.

    An `AudioError` says wpctl is missing, timed out or failed.
    """
    return _control("wpctl", args, "the sound server")


def playerctl(args: Sequence[str]) -> str:
    """Run `playerctl` (MPRIS media players) with `pc_media`'s arguments and return its output.

    An `AudioError` says playerctl is missing, timed out or failed; its own words come back in
    it, so "No players found" can be told apart.
    """
    return _control("playerctl", args, "the media players")


def pw_dump() -> object:
    """Return PipeWire's object graph, or an empty one when it cannot be read."""
    try:
        done = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5, check=False)
        return json.loads(done.stdout or "[]")
    except OSError, subprocess.TimeoutExpired, ValueError:
        return []


PW_DUMP_MONITOR = ("pw-dump", "--monitor", "--no-colors")
GRAPH_RETRY_S = (1.0, 30.0)  # a follower that ended starts again after 1 s, doubling up to 30 s


class GraphWatch:
    """PipeWire's object graph, kept by one long-lived `pw-dump --monitor` instead of a poll.

    The first answer is the whole graph, then each change: an object again in full or in part
    (merged into what is known), or with `"info": null` once it is gone. Readers take a snapshot
    (`objects`) and may wait for the next change (`wait_changed`). While the follower is down,
    `objects` is None, so a reader falls back to one `pw-dump` of its own.
    """

    def __init__(self, command: tuple[str, ...] = PW_DUMP_MONITOR) -> None:
        """Follow the graph with `command` once started (a test gives a stand-in)."""
        super().__init__()
        self._command = command
        self._objects: dict[object, dict[str, object]] = {}
        self._ready = False
        self._version = 0
        self._changed = threading.Condition()
        self._stopping = threading.Event()
        self._process: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start following the graph on a thread of its own."""
        self._thread = threading.Thread(target=self._follow, name="jarvis-pw-graph", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop following, ending the `pw-dump` process."""
        self._stopping.set()
        process = self._process
        if process is not None:
            with contextlib.suppress(OSError):
                process.kill()
        self.poke()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(STOP_WAIT_S)

    def poke(self) -> None:
        """Wake every reader waiting for a change (one that must look again, or stop)."""
        with self._changed:
            self._changed.notify_all()

    @property
    def version(self) -> int:
        """A count that grows with each change read."""
        return self._version

    def objects(self) -> list[dict[str, object]] | None:
        """Return the graph as `pw-dump` would print it, or None while it is not followed."""
        with self._changed:
            return list(self._objects.values()) if self._ready else None

    def wait_changed(self, seen: int, timeout_s: float) -> None:
        """Wait until the graph changed after version `seen`, it is poked, or `timeout_s` passed."""
        with self._changed:
            if self._version == seen and not self._stopping.is_set():
                self._changed.wait(timeout_s)

    def _follow(self) -> None:
        wait_s = GRAPH_RETRY_S[0]
        while not self._stopping.is_set():
            try:
                self._read_one_run()
            except Exception:
                log.exception("following the PipeWire graph failed")
            with self._changed:
                self._ready = False
                self._objects.clear()
                self._version += 1
                self._changed.notify_all()
            if self._stopping.wait(wait_s):
                return
            wait_s = min(wait_s * 2, GRAPH_RETRY_S[1])

    def _read_one_run(self) -> None:
        try:
            process = subprocess.Popen(
                self._command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            )
        except OSError as exc:
            log.warning("cannot follow the PipeWire graph: %s", exc)
            return
        self._process = process
        try:
            stdout = process.stdout
            assert stdout is not None  # ruff: ignore[assert] - made with a pipe
            decoder = json.JSONDecoder()
            text = codecs_decoder()
            buffer = ""
            while chunk := os.read(stdout.fileno(), 65536):
                buffer += text.decode(chunk)
                buffer = self._take_answers(decoder, buffer)
        finally:
            with contextlib.suppress(OSError):
                process.kill()
            process.wait()
            if process.stdout is not None:
                process.stdout.close()
            self._process = None

    def _take_answers(self, decoder: json.JSONDecoder, buffer: str) -> str:
        """Apply every whole answer at the start of `buffer`; return what is left of it."""
        while True:
            start = len(buffer) - len(buffer.lstrip())
            if start == len(buffer):
                return ""
            try:
                answer, end = decoder.raw_decode(buffer, start)
            except json.JSONDecodeError:
                return buffer[start:]  # not whole yet
            self._apply(answer)
            buffer = buffer[end:]

    def _apply(self, answer: object) -> None:
        with self._changed:
            for item in objs(answer):
                key = item.get("id")
                if "info" in item and item["info"] is None:
                    self._objects.pop(key, None)
                    continue
                known = self._objects.get(key)
                if known is None:
                    self._objects[key] = dict(item)
                    continue
                info = {**obj(known.get("info")), **obj(item.get("info"))}
                self._objects[key] = {**known, **item, "info": info}
            self._ready = True
            self._version += 1
            self._changed.notify_all()


def codecs_decoder() -> codecs.IncrementalDecoder:
    """Return a UTF-8 decoder that keeps a character cut between two reads for the next."""
    return codecs.getincrementaldecoder("utf-8")(errors="replace")


def app_stream_serials(apps: list[str]) -> list[str]:
    """Return the serials of the given apps' streams to record now (`playing_app_streams`)."""
    return playing_app_streams(pw_dump(), apps)


def capture_source_serials(pid: int) -> list[str]:
    """Return the serials of the nodes feeding process `pid`'s capture stream now."""
    return capture_sources(pw_dump(), pid)
