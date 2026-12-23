"""The Rust program on videos in real sandboxes: yt-dlp, FFprobe and FFmpeg, in scopes of their own.

Runs with the test build of the program and on a PC with a user service manager:
`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -m local
tests/test_media_program.py`. The sites are this file's own: no request leaves the PC, and nothing
makes a sound. See ADR 0076.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from rust_relay import PUBLIC, RELAYED, Relay, World
from waiting import wait_until

from jarvis.operations import OperationError, OperationStoppedError, Result, request_scope
from jarvis_host.media.download import Downloads
from jarvis_host.media.watch import Watcher

if TYPE_CHECKING:
    import socket
    from collections.abc import Iterator

pytestmark = [
    pytest.mark.local,
    pytest.mark.skipif(not RELAYED, reason="needs the program's test build"),
]
CLIP = "http://site.example/watch/clip.mp4"  # a page about it, as yt-dlp asks how long it is


@pytest.fixture(scope="module")
def clip(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """Twelve seconds of a test picture with a tone."""
    file = tmp_path_factory.mktemp("clip") / "clip.mp4"
    picture, tone = "testsrc=s=320x180:d=12", "sine=f=300:d=12"
    subprocess.run(
        [
            *("/usr/bin/ffmpeg", "-v", "error"),
            *("-f", "lavfi", "-i", picture),
            *("-f", "lavfi", "-i", tone),
            *("-shortest", "-movflags", "+faststart", str(file)),
        ],
        check=True,
    )
    return file.read_bytes()


class Site:
    """One site with a clip, a page that leads to this PC and an answer that never ends."""

    def __init__(self, clip: bytes) -> None:
        self.clip = clip
        self.asked: list[str] = []
        self.reached: list[str] = []
        self.hangs = threading.Event()
        self.over = threading.Event()

    @staticmethod
    def resolve(host: str, port: int) -> list[str]:
        del port
        return ["192.168.7.7"] if host == "inside.example" else [PUBLIC]

    def connect(self, address: str, port: int, name: str, offered: str) -> None:
        del name, offered
        self.reached.append(f"{address}:{port}")

    def answer(self, connection: None, stream: socket.socket) -> None:
        del connection
        with stream.makefile("rb") as lines:
            method, path, _ = lines.readline().decode().split(" ")
            while (line := lines.readline()) not in {b"\r\n", b""}:
                self.asked.append(line.decode().strip())
        self.asked.append(f"{method} {path}")
        if path == "/inside.mp4":
            to = b"Location: http://inside.example/clip.mp4\r\n"
            stream.sendall(b"HTTP/1.1 302 Found\r\nContent-Length: 0\r\n" + to + b"\r\n")
            return
        if path.startswith("/watch/"):
            about = {
                "@context": "https://schema.org",
                "@type": "VideoObject",
                "name": "A clip",
                "duration": "PT12S",
                "contentUrl": f"http://site.example{path.removeprefix('/watch')}",
            }
            page = f'<script type="application/ld+json">{json.dumps(about)}</script>'.encode()
            head = f"Content-Type: text/html\r\nContent-Length: {len(page)}\r\n\r\n".encode()
            stream.sendall(b"HTTP/1.1 200 OK\r\n" + head + (page if method == "GET" else b""))
            return
        size, part = len(self.clip), self.clip
        if path == "/endless.mp4":
            part = part[:20_000]
        head = f"HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\nContent-Length: {size}\r\n\r\n"
        stream.sendall(head.encode() + (part if method == "GET" else b""))
        if path == "/endless.mp4" and method == "GET":
            self.hangs.set()
            self.over.wait(60)


class Place:
    """The program with its site, and the folders of its jobs."""

    def __init__(self, folder: Path, sockets: Path, site: Site) -> None:
        self.folder, self.sockets, self.site = folder, sockets, site
        self.units: list[str] = []
        self._world = World(time.monotonic, time.sleep, random.SystemRandom(), run=self._real)
        self.relay: Relay[Any] = Relay(site, folder, self._world)
        self.lines: list[str] = []
        self.ended = threading.Event()
        self.heard: list[int] = []

    def use(self, build: Path) -> None:
        """Go on with another file of the program."""
        self.relay.close()
        self.relay = Relay(self.site, self.folder, self._world, build=build)

    def _real(self, job: dict[str, Any]) -> dict[str, Any]:
        self.units.append(job["unit"])
        return {"real": True}

    def _tell(self, line: str) -> None:
        self.lines.append(line)
        self.ended.set()

    def download(self, url: str, kind: str = "video") -> Result:
        downloads = Downloads(
            self.relay.program,
            folder=lambda: self.folder / "down",
            tell=self._tell,
            sockets=lambda: self.sockets,
        )
        (op,) = downloads.operations()
        with request_scope(foreign=False, words=f"download {url}"):
            return op.run({"url": url, "kind": kind})

    def watch(self, source: str, **args: object) -> Result:
        def hear(samples: bytes, _limit: float) -> str:
            self.heard.append(len(samples))
            return "la la"

        watcher = Watcher(
            self.relay.program,
            lambda url: url,
            Path,
            hear,
            work=lambda: self.folder / "work",
            lock=lambda: self.folder / "lock",
            sockets=lambda: self.sockets,
        )
        return watcher.watch({"source": source, "frames": 2, **args})

    def files(self, name: str) -> list[str]:
        folder = self.folder / name
        return sorted(f.name for f in folder.iterdir()) if folder.is_dir() else []

    def is_clean(self) -> bool:
        """Whether no scope, socket or folder of a job is left."""
        return not any(map(_is_active, self.units)) and not (
            [*self.sockets.iterdir(), *self.files("work")]
            + [name for name in self.files("down") if name.startswith(".")]
        )


def _is_active(unit: str) -> bool:
    asked = ["/usr/bin/systemctl", "--user", "is-active", "--quiet", f"{unit}.scope"]
    return subprocess.run(asked, check=False).returncode == 0


@pytest.fixture
def place(tmp_path: Path, clip: bytes) -> Iterator[Place]:
    # A socket's path must be short.
    sockets = Path(tempfile.mkdtemp(prefix="jt-", dir=f"/run/user/{os.getuid()}"))
    place = Place(tmp_path, sockets, Site(clip))
    with request_scope(foreign=False, words=f"watch {CLIP}"):
        yield place
    place.site.over.set()
    place.relay.close()
    for unit in filter(_is_active, place.units):
        subprocess.run(["/usr/bin/systemctl", "--user", "kill", f"{unit}.scope"], check=False)
    shutil.rmtree(sockets)


def test_a_video_is_downloaded(place: Place, clip: bytes) -> None:
    result = place.download(CLIP)

    assert result.text.startswith("Started downloading the video from site.example.")
    assert place.ended.wait(60)
    (name,) = place.files("down")
    assert name == "A clip [clip].mp4"
    assert place.lines == [f"The video is downloaded: A clip [clip], in {place.folder / 'down'}."]
    assert (place.folder / "down" / name).stat().st_size >= len(clip) // 2
    assert set(place.site.reached) == {f"{PUBLIC}:80"}
    assert not any("proxy" in line.lower() for line in place.site.asked)
    assert place.is_clean()


def test_a_program_whose_file_is_replaced_goes_on_downloading(place: Place) -> None:
    """Regression: `jarvisctl update` builds it anew while it runs, and no download worked."""
    build = Path(shutil.copy2(RELAYED, place.folder / "built"))
    place.use(build)
    for name in ("A clip [clip].mp4", "A clip [clip] (2).mp4"):
        place.ended.clear()
        place.download(CLIP)
        assert place.ended.wait(60)
        assert name in place.files("down"), place.lines
        build.unlink()  # the file it runs from is gone, whatever stands there now
        build.write_bytes(b"")

    assert place.is_clean()


def test_what_a_killed_program_left_goes_with_the_next_download(place: Place) -> None:
    old, new = (place.sockets / f"download-{name}" for name in ("old", "new"))
    for left in (old, new):
        left.mkdir()
        (left / "proxy.sock").touch()
    long_ago = time.time() - 24 * 3600
    os.utime(old, (long_ago, long_ago))

    place.download(CLIP)

    assert place.ended.wait(60)
    assert list(place.sockets.iterdir()) == [new]  # one that another program may still use stays


def test_a_page_that_leads_to_the_home_network_ends_a_download(place: Place) -> None:
    place.download("http://site.example/watch/inside.mp4")

    assert place.ended.wait(60)
    assert place.lines[0].startswith("I couldn't download that video:")
    assert set(place.site.reached) == {f"{PUBLIC}:80"}
    assert place.files("down") == []
    assert place.is_clean()


@pytest.mark.parametrize("of", ["address", "file"])
def test_a_video_is_watched(place: Place, clip: bytes, of: str) -> None:
    file = place.folder / "mine.mp4"
    file.write_bytes(clip)

    result = place.watch(CLIP if of == "address" else str(file))

    assert "What it says:\n" in result.text
    assert "la la" in result.text
    assert [picture.name for picture in result.looks] == ["frame at 0m03s", "frame at 0m09s"]
    assert sum(place.heard) == pytest.approx(12 * 16_000 * 2, rel=0.02)
    assert bool(place.site.asked) is (of == "address")
    assert place.is_clean()


def test_a_request_that_is_stopped_leaves_nothing(place: Place) -> None:
    stop = place.site.hangs.is_set

    with (
        request_scope(foreign=False, words="watch it", cancelled=stop),
        pytest.raises(OperationStoppedError),
    ):
        place.watch("http://site.example/watch/endless.mp4")

    assert place.is_clean()


def test_a_program_that_is_killed_takes_its_sandbox_along(place: Place) -> None:
    place.download("http://site.example/watch/endless.mp4")
    assert place.site.hangs.wait(60)
    (unit,) = place.units
    assert _is_active(unit)

    os.kill(place.relay.program.pid, signal.SIGKILL)

    assert place.ended.wait(30)
    assert place.lines == ["The download failed."]
    assert wait_until(lambda: not _is_active(unit), 20)


def test_jarvis_ends_a_download_as_it_ends(place: Place) -> None:
    place.download("http://site.example/watch/endless.mp4")
    assert place.site.hangs.wait(60)
    began = time.monotonic()

    place.relay.program.close()  # as when the service stops: the other end hangs up

    assert time.monotonic() - began < 10
    assert place.is_clean()


def test_what_is_no_video_is_said_so(place: Place, caplog: pytest.LogCaptureFixture) -> None:
    file = place.folder / "notes.mp4"
    file.write_text("not a video")

    with pytest.raises(OperationError, match="not a video or recording"):
        place.watch(str(file))

    assert place.is_clean()
    assert _logged(caplog) == {"what": "probe", "outcome": "failed", "status": 1}


def test_a_download_that_failed_is_logged_without_its_address(
    place: Place, caplog: pytest.LogCaptureFixture
) -> None:
    place.download("http://site.example/watch/inside.mp4")

    assert place.ended.wait(60)
    fields = {"what": "download", "outcome": "failed", "status": 1, "reason": "other"}
    assert _logged(caplog) == fields
    assert "site.example" not in caplog.text


def _logged(caplog: pytest.LogCaptureFixture) -> dict[str, object]:
    """Return what the program logged of the one job that failed, once it is here."""

    def lines() -> list[dict[str, object]]:
        of = (vars(record) for record in caplog.records)
        return [line["fields"] for line in of if line.get("event") == "media.job.failed"]

    assert wait_until(lambda: bool(lines()), 10)
    (fields,) = lines()
    return {name: value for name, value in fields.items() if name not in {"request", "logger"}}
