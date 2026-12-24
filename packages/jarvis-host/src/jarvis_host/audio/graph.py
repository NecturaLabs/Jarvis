"""PipeWire's graph: what plays and what captures, by `pw-dump`."""

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis.jsonutil import obj, objs
from jarvis_host.audio.base import RATE

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


log = logging.getLogger(__name__)


def pw_record_command(target: str = "", *, capture_output: bool = False) -> list[str]:
    """Return `pw-record` writing raw 16 kHz mono int16 to stdout.

    `target` is a microphone's node name or serial; with `capture_output`, it records what the
    default output plays instead of a microphone.
    """
    cmd = ["pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16"]
    cmd += ["--latency", "80ms"]
    if target:
        cmd += ["--target", target]
    if capture_output:
        cmd += ["-P", "{ stream.capture.sink = true }"]
    return [*cmd, "-"]


def _nodes(objects: object) -> Iterator[tuple[object, dict[str, object], dict[str, object]]]:
    """Yield (id, info, props) for every object with properties in `pw-dump` output."""
    for item in objs(objects):
        info = obj(item.get("info"))
        props = obj(info.get("props"))
        if props:
            yield item.get("id"), info, props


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


def pw_dump() -> object:
    """Return PipeWire's object graph, or an empty one when it cannot be read."""
    try:
        done = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5, check=False)
        return json.loads(done.stdout or "[]")
    except OSError, subprocess.TimeoutExpired, ValueError:
        return []
