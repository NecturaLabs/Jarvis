"""`watch_video` in the web chat: what the server watches for a request (`webchat.videos`)."""

import base64
import io
from pathlib import Path
from typing import Any

import pytest
from made_media import Watcher, media_program
from PIL import Image
from run_commands import Ran

from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis.pictures import prepare
from jarvis.policy import Origin
from jarvis_host.media import watch
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.toolprogram import ToolProgram
from jarvis_host.webchat.videos import (
    VideoHost,
)

__all__ = ["media_program"]  # it works beside every test here

BUSY = watch.say("watch", "busy")
URL = "https://video.example/watch?v=abc123"


def _png(side: int = 1600) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (side, side // 2), (40, 90, 160)).save(out, format="PNG")
    return out.getvalue()


class _Watcher:
    """Stands in for `media.watch.Watcher` on the server: records what it was asked."""

    def __init__(self, error: Exception | None = None) -> None:
        self.asked: list[tuple[str, Path | None, dict[str, Any]]] = []
        self.stopped: list[bool] = []
        self.error = error
        self.real = watch.Watcher(ToolProgram(Path("/none")), str, Path, lambda *_a: "")

    def operations(self) -> list[Any]:
        return self.real.operations()

    def watch_admitted(self, url: str, path: Path | None, args: dict[str, Any]) -> Result:
        self.asked.append((url, path, args))
        request = current_request()
        assert request is not None
        self.stopped.append(request.cancelled())
        if self.error is not None:
            raise self.error
        frame = prepare(_png(), "frame at 0m08s", max_side=watch.FRAME_SIDE)
        return Result("Video: 2:10 long.", Origin.WEB, looks=(frame,), note="Answer from it.")


def _host(fake: _Watcher) -> VideoHost:
    return VideoHost(lambda: fake)  # ty: ignore[invalid-argument-type] - a stand-in


def test_the_server_watches_a_link_and_encodes_its_frames(tmp_path: Path) -> None:
    fake = _Watcher()

    answer = _host(fake).answer({"id": 3, "source": URL, "frames": 2}, tmp_path, lambda: False)

    assert fake.asked == [(URL, None, {"source": URL, "frames": 2})]
    assert answer["id"] == 3
    assert answer["text"] == "Video: 2:10 long."
    assert base64.b64decode(answer["looks"][0]["data"]).startswith(b"\x89PNG")
    assert fake.stopped == [False]


def test_the_server_reads_a_workspace_file_from_that_workspace_only(tmp_path: Path) -> None:
    fake = _Watcher()

    _host(fake).answer({"source": "/workspace/clips/a.mp4"}, tmp_path, lambda: False)

    assert fake.asked == [
        ("", tmp_path.resolve() / "clips" / "a.mp4", {"source": "/workspace/clips/a.mp4"})
    ]


@pytest.mark.parametrize(
    "source",
    [
        "/workspace/../etc/passwd",
        "/home/owner/secret.mp4",
        "/workspace",
        "workspace/a.mp4",
        "file:///etc/passwd",
        "https:///no-host",
        f"{URL}\nrm -rf x",
    ],
)
def test_the_server_refuses_what_is_neither_a_link_nor_in_the_workspace(
    tmp_path: Path, source: str
) -> None:
    fake = _Watcher()

    answer = _host(fake).answer({"id": 1, "source": source}, tmp_path, lambda: False)

    assert answer["refused"] is True
    assert fake.asked == []


@pytest.mark.parametrize(
    "asked",
    [{"source": URL, "rm": "-rf"}, {"source": URL, "frames": "all"}, {"frames": 2}, ["source"]],
)
def test_the_server_refuses_a_call_its_schema_does_not_allow(tmp_path: Path, asked: object) -> None:
    fake = _Watcher()

    answer = _host(fake).answer(asked, tmp_path, lambda: False)

    assert answer["refused"] is True
    assert fake.asked == []


def test_the_server_says_why_a_watch_failed(tmp_path: Path) -> None:
    fake = _Watcher(OperationError(BUSY))

    answer = _host(fake).answer({"id": 2, "source": URL}, tmp_path, lambda: False)

    assert answer == {"id": 2, "error": BUSY}


def test_the_server_hides_an_unexpected_failure(tmp_path: Path) -> None:
    fake = _Watcher(RuntimeError("/home/owner/.local/state/jarvis/video: disk full"))

    answer = _host(fake).answer({"source": URL}, tmp_path, lambda: False)

    assert answer == {"id": None, "error": "the video could not be watched."}


def test_the_server_runs_a_profiles_watch_as_no_owners_request(tmp_path: Path) -> None:
    refused: list[str] = []
    fake = _Watcher()
    plain = fake.watch_admitted

    def checks(url: str, path: Path | None, args: dict[str, Any]) -> Result:
        try:
            refuse_unless_owner(current_request(), "do an owner's thing")
        except OperationRefusedError as exc:
            refused.append(str(exc))
        return plain(url, path, args)

    fake.watch_admitted = checks

    _host(fake).answer({"source": URL}, tmp_path, lambda: False)

    assert len(refused) == 1


def test_the_owners_switch_for_watch_video_holds_for_the_web_chat() -> None:
    assert VideoHost(classes=dict).offered()
    assert not VideoHost(classes=lambda: {watch.NAME: "deny"}).offered()


def _real_host(tmp_path: Path, runs: list[list[str]]) -> VideoHost:
    def run(argv: list[str], unit: str, timeout_s: float, keep: int, **_kw: object) -> Ran:
        del unit, timeout_s, keep
        runs.append(argv)
        return Ran(1, "")

    def made() -> watch.Watcher:
        return Watcher(
            str,
            Path,
            lambda *_a: "",
            run=run,
            work=lambda: tmp_path / "state" / "video",
            lock=lambda: tmp_path / "state" / "video" / watch.LOCK_FILE,
            single=lambda _path: True,
        )

    return VideoHost(made)


@pytest.mark.parametrize("kind", ["link", "linked folder", "hard link"])
def test_the_server_reads_no_file_through_a_link_in_the_workspace(
    tmp_path: Path, kind: str
) -> None:
    secret = tmp_path / "owner" / "secret.mp4"
    secret.parent.mkdir()
    secret.write_bytes(b"secret")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if kind == "link":
        (workspace / "a.mp4").symlink_to(secret)
        source = "/workspace/a.mp4"
    elif kind == "linked folder":
        (workspace / "clips").symlink_to(secret.parent)
        source = "/workspace/clips/secret.mp4"
    else:
        (workspace / "a.mp4").hardlink_to(secret)
        source = "/workspace/a.mp4"
    runs: list[list[str]] = []

    answer = _real_host(tmp_path, runs).answer(
        {"id": 1, "source": source}, workspace, lambda: False
    )

    assert "error" in answer
    assert runs == []  # no sandbox ever saw it
