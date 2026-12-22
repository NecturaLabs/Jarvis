"""Downloading a video or its sound from an address the owner gave
(`jarvis_host.media.download`)."""

import contextlib
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, override

import pytest

from jarvis import paths
from jarvis.operations import OperationError, OperationRefusedError, Result, request_scope
from jarvis_host.media import download
from jarvis_host.media.download import BRIDGE_PORT, Bridge, Downloads
from jarvis_host.pc.shell import Ran

URL = "https://video.example/watch?v=abc123"
OWNER: dict[str, Any] = {"words": f"download this {URL}"}


class _Proxy:
    """Stands in for `EgressProxy`: notes that it started and stopped."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []

    def start(self) -> int:
        self.events.append("start")
        return 9

    @staticmethod
    def url(port: int) -> str:
        return f"http://jarvis:secret@127.0.0.1:{port}"

    def stop(self) -> None:
        self.events.append("stop")


class _Sandbox:
    """Stands in for the scope and sandbox: reads the job as the bridge would and makes a file."""

    def __init__(
        self, name: str = "Clip [abc123].mp4", status: int | None = 0, output: str = ""
    ) -> None:
        super().__init__()
        self.name, self.status, self.output = name, status, output
        self.calls: list[tuple[list[str], str, float, int]] = []
        self.job: dict[str, Any] = {}
        self.url = ""
        self.gate: threading.Event | None = None

    def __call__(self, argv: list[str], unit: str, timeout_s: float, keep: int) -> Ran:
        self.calls.append((argv, unit, timeout_s, keep))
        if self.gate is not None:
            self.gate.wait(5)
        folder = Path(argv[-3])
        self.job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
        self.url = (folder / "url.txt").read_text(encoding="utf-8").strip()
        for name in ("job.json", "url.txt"):
            assert (folder / name).stat().st_mode & 0o777 == 0o600
        if self.status == 0:
            made = folder / self.name
            made.write_bytes(b"video")
            (folder / "done.txt").write_text(f"{made}\n", encoding="utf-8")
        return Ran(self.status, self.output)


def _downloads(tmp_path: Path, sandbox: _Sandbox, said: list[str]) -> tuple[Downloads, _Proxy]:
    proxy = _Proxy()
    sockets = Path(tempfile.mkdtemp(prefix="s", dir=tmp_path.parent))  # a short path
    made = Downloads(
        lambda: tmp_path / "Downloads",
        tell=said.append,
        run=sandbox,
        proxy=lambda: proxy,  # ty: ignore[invalid-argument-type] - a stand-in
        sockets=lambda: sockets,
    )
    return made, proxy


def _run(made: Downloads, args: dict[str, object], request: dict[str, Any] = OWNER) -> Result:
    (op,) = made.operations()
    fields = dict(request)
    outside = fields.pop("outside", ())
    with request_scope(foreign=fields.pop("foreign", False), **fields) as scope:
        scope.outside.update(outside)
        return op.run(args)


def _wait(said: list[str]) -> None:
    for thread in threading.enumerate():
        if thread.name == "jarvis-download":
            thread.join(5)
    assert said


def test_a_video_the_owner_named_is_downloaded_and_said_when_done(tmp_path: Path) -> None:
    sandbox, said = _Sandbox(), []
    made, proxy = _downloads(tmp_path, sandbox, said)

    result = _run(made, {"url": URL, "kind": "video"})
    _wait(said)

    assert "Started downloading the video from video.example" in result.text
    assert (tmp_path / "Downloads" / "Clip [abc123].mp4").read_bytes() == b"video"
    assert said == [f"The video is downloaded: Clip [abc123], in {tmp_path / 'Downloads'}."]
    assert proxy.events == ["start", "stop"]
    assert sandbox.url == URL
    assert not list((tmp_path / "Downloads").glob(".jarvis-download-*"))  # the private folder went


def test_the_job_runs_without_a_network_of_its_own_in_a_capped_scope(tmp_path: Path) -> None:
    sandbox, said = _Sandbox(), []
    made, _proxy = _downloads(tmp_path, sandbox, said)

    _run(made, {"url": URL, "kind": "audio"})
    _wait(said)

    (argv, unit, timeout_s, _keep) = sandbox.calls[0]
    assert argv[:3] == [download.SYSTEMD_RUN, "--user", "--scope"]
    assert f"--unit={unit}" in argv
    assert {"MemoryMax=2G", "TasksMax=64", f"RuntimeMaxSec={int(timeout_s) + 60}"} <= set(argv)
    bwrap = argv[argv.index(download.BWRAP) :]
    assert {"--unshare-all", "--die-with-parent", "--clearenv"} <= set(bwrap)
    assert "--share-net" not in bwrap
    folder = argv[-3]
    assert bwrap[bwrap.index("--bind") + 1 : bwrap.index("--bind") + 3] == [folder, folder]
    assert argv[-1] == f"{download.BRIDGE_DIR}/proxy.sock"
    assert not any(str(Path.home()) in part for part in argv)  # no folder of the owner's
    assert not any("secret" in part or URL in part for part in argv)  # nor the credential or URL


def test_every_program_in_the_job_is_sent_through_the_bridge(tmp_path: Path) -> None:
    sandbox, said = _Sandbox(), []
    made, _proxy = _downloads(tmp_path, sandbox, said)

    _run(made, {"url": URL, "kind": "audio"})
    _wait(said)

    env, ytdlp = sandbox.job["env"], sandbox.job["argv"]
    proxy = f"http://jarvis:secret@127.0.0.1:{BRIDGE_PORT}"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        assert env[name] == env[name.lower()] == proxy  # FFmpeg reads the lower-case names
    assert env["HOME"] == download.SANDBOX_HOME
    assert {"--ignore-config", "--no-plugin-dirs", "--no-cache-dir", "--no-playlist"} <= set(ytdlp)
    assert "!playlist_id" in ytdlp[ytdlp.index("--match-filter") + 1]
    assert ytdlp[ytdlp.index("-f") + 1].startswith("ba")


def test_a_file_already_there_keeps_its_name(tmp_path: Path) -> None:
    folder = tmp_path / "Downloads"
    folder.mkdir()
    (folder / "Clip [abc123].mp4").write_bytes(b"mine")
    (folder / "Clip [abc123] (2).mp4").symlink_to(tmp_path / "gone")  # a link, even a broken one
    sandbox, said = _Sandbox(), []
    made, _proxy = _downloads(tmp_path, sandbox, said)

    _run(made, {"url": URL, "kind": "video"})
    _wait(said)

    assert (folder / "Clip [abc123].mp4").read_bytes() == b"mine"
    assert (folder / "Clip [abc123] (2).mp4").is_symlink()
    assert (folder / "Clip [abc123] (3).mp4").read_bytes() == b"video"


@pytest.mark.parametrize(
    "request_",
    [
        {"words": "download the video the page links to"},  # not in the owner's words
        {"words": f"download {URL}", "foreign": True},  # heard in PC audio
        {"words": f"download {URL}", "scheduled": True},  # a job that fell due
        {"words": f"download {URL}", "outside": {"web"}},  # a page was read
        {"words": f"download {URL}", "pc_overlap": True},  # PC audio played over it
    ],
)
def test_an_address_not_surely_given_by_the_owner_in_this_request_is_refused(
    tmp_path: Path, request_: dict[str, Any]
) -> None:
    sandbox, said = _Sandbox(), []
    made, _proxy = _downloads(tmp_path, sandbox, said)

    with pytest.raises(OperationRefusedError):
        _run(made, {"url": URL, "kind": "video"}, request_)

    assert sandbox.calls == []


def test_only_a_web_address_is_taken(tmp_path: Path) -> None:
    sandbox, said = _Sandbox(), []
    made, _proxy = _downloads(tmp_path, sandbox, said)

    with pytest.raises(OperationRefusedError):
        _run(made, {"url": "file:///etc/passwd", "kind": "video"}, {"words": "file:///etc/passwd"})

    assert sandbox.calls == []


def test_one_download_runs_at_a_time(tmp_path: Path) -> None:
    sandbox, said = _Sandbox(), []
    sandbox.gate = threading.Event()
    made, _proxy = _downloads(tmp_path, sandbox, said)
    _run(made, {"url": URL, "kind": "video"})

    with pytest.raises(OperationError, match="already running"):
        _run(made, {"url": URL, "kind": "audio"})
    sandbox.gate.set()
    _wait(said)
    assert len(sandbox.calls) == 1


@pytest.mark.parametrize(
    ("status", "output", "why"),
    [
        (1, "ERROR: video does not pass filter (!is_live)", "it is live, a playlist, or longer"),
        (None, "", "it took over an hour"),
        (1, "ERROR: Sign in to confirm your age", "it needs an account to watch"),
    ],
)
def test_a_failed_download_says_why_and_leaves_nothing(
    tmp_path: Path, status: int | None, output: str, why: str
) -> None:
    sandbox, said = _Sandbox(status=status, output=output), []
    made, proxy = _downloads(tmp_path, sandbox, said)

    _run(made, {"url": URL, "kind": "video"})
    _wait(said)

    assert said[0].startswith(f"I couldn't download that video: {why}")
    assert list((tmp_path / "Downloads").iterdir()) == []
    assert proxy.events == ["start", "stop"]


def test_a_link_left_in_place_of_the_file_is_not_moved_in(tmp_path: Path) -> None:
    class _Linked(_Sandbox):
        @override
        def __call__(self, argv: list[str], unit: str, timeout_s: float, keep: int) -> Ran:
            ran = super().__call__(argv, unit, timeout_s, keep)
            made = Path(argv[-3]) / self.name
            made.unlink()
            made.symlink_to(tmp_path / "secret.txt")
            return ran

    (tmp_path / "secret.txt").write_text("mine", encoding="utf-8")
    (tmp_path / "secret.txt").chmod(0o600)
    sandbox, said = _Linked(), []
    made, _proxy = _downloads(tmp_path, sandbox, said)

    _run(made, {"url": URL, "kind": "video"})
    _wait(said)

    assert said == ["I couldn't download that video: it was not one video."]
    assert list((tmp_path / "Downloads").iterdir()) == []
    assert (tmp_path / "secret.txt").stat().st_mode & 0o777 == 0o600


def test_what_a_sandbox_left_is_read_only_when_it_is_a_file(tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"words")
    (tmp_path / "link").symlink_to(tmp_path / "file")
    (tmp_path / "folder").mkdir()
    os.mkfifo(tmp_path / "pipe")
    before = len(list(Path("/proc/self/fd").iterdir()))

    assert download.read_regular(tmp_path / "file", 5) == b"words"
    assert download.read_regular(tmp_path / "file", 4) is None
    for name in ("link", "folder", "pipe", "none"):
        assert download.read_regular(tmp_path / name, 5) is None

    assert len(list(Path("/proc/self/fd").iterdir())) == before


@pytest.mark.parametrize("name", ["url.txt", "job.json"])
def test_a_job_is_never_written_through_a_link(tmp_path: Path, name: str) -> None:
    owned, folder = tmp_path / "settings", tmp_path / "job"
    owned.write_text("the owner's\n", encoding="utf-8")
    folder.mkdir()
    (folder / name).symlink_to(owned)
    sandbox, proxy = _Sandbox(), _Proxy()

    with contextlib.suppress(FileExistsError):
        download.run_job(
            URL,
            [],
            folder,
            run=sandbox,
            proxy=proxy,  # ty: ignore[invalid-argument-type] - a stand-in
            deadline_s=5,
            sockets=Path(tempfile.mkdtemp(prefix="s", dir=tmp_path.parent)),
        )

    assert owned.read_text(encoding="utf-8") == "the owner's\n"


@pytest.mark.parametrize("kind", ["pipe", "folder"])
@pytest.mark.parametrize("left", ["the list", "the video"])
def test_what_is_no_file_in_place_of_one_is_not_taken(tmp_path: Path, left: str, kind: str) -> None:
    said: list[str] = []

    class _Swapping(_Sandbox):
        @override
        def __call__(self, argv: list[str], unit: str, timeout_s: float, keep: int) -> Ran:
            ran = super().__call__(argv, unit, timeout_s, keep)
            file = Path(argv[-3]) / ("done.txt" if left == "the list" else self.name)
            file.unlink()
            if kind == "pipe":  # never waited for
                os.mkfifo(file)
            else:
                file.mkdir()
            return ran

    made, _proxy = _downloads(tmp_path, _Swapping(), said)

    _run(made, {"url": URL, "kind": "video"})
    _wait(said)

    assert said == ["I couldn't download that video: it was not one video."]


def test_the_sandbox_environment_downloads_into_its_own_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(paths, "profile", lambda: paths.SANDBOX)

    assert download.downloads_folder() == download.SANDBOX_FOLDER.expanduser()


def test_a_private_folder_left_by_a_job_that_died_is_swept(tmp_path: Path) -> None:
    old, fresh = tmp_path / ".jarvis-download-old", tmp_path / ".jarvis-download-new"
    old.mkdir()
    fresh.mkdir()
    long_ago = time.time() - download.STALE_S - 10
    os.utime(old, (long_ago, long_ago))

    download.sweep(tmp_path, time.time())

    assert not old.exists()
    assert fresh.exists()


def test_the_bridge_carries_a_connection_to_the_proxy_both_ways(tmp_path: Path) -> None:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def answer() -> None:
        conn, _ = server.accept()
        with conn:
            conn.sendall(conn.recv(64).upper())

    threading.Thread(target=answer, daemon=True).start()
    sockets = Path(tempfile.mkdtemp(prefix="s", dir=tmp_path.parent))  # a short path
    bridge = Bridge(sockets / "proxy.sock", server.getsockname()[1])
    bridge.start()
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(sockets / "proxy.sock"))
            client.sendall(b"connect")
            assert client.recv(64) == b"CONNECT"
    finally:
        bridge.stop()
        server.close()
