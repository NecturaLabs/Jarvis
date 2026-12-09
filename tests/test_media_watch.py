"""Watching a video: a transcript, frames and facts, all made on the PC (`jarvis.media.watch`)."""

import io
import json
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pytest
from PIL import Image

from jarvis.media import watch
from jarvis.media.watch import (
    FRAMES,
    MAX_FRAMES,
    MAX_WATCH_S,
    PIECE_S,
    SAMPLE_RATE,
    SOURCE_IN,
    Watcher,
    clock,
    frame_times,
    parse_facts,
    parse_probe,
    pieces,
    window,
)
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    request_scope,
    validate_args,
)
from jarvis.pc.shell import Ran
from jarvis.policy import Origin

if TYPE_CHECKING:
    from numpy.typing import NDArray

URL = "https://video.example/watch?v=abc123"
FACTS = {
    "title": "Launch day",
    "channel": "Space Channel",
    "upload_date": "20260402",
    "view_count": 1_530_000,
    "like_count": 11,
    "comment_count": 2,
}


def _probe(duration: float = 600.0, *, video: bool = True, audio: bool = True) -> str:
    streams = []
    if video:
        streams.append({"codec_type": "video", "width": 1280, "height": 720})
    if audio:
        streams.append({"codec_type": "audio"})
    return json.dumps({"streams": streams, "format": {"duration": str(duration)}})


def _speech(seconds: float) -> bytes:
    """A loud tone, standing in for speech, as 16 kHz 16-bit samples."""
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return (np.sin(2 * np.pi * 220 * t) * 8000).astype("<i2").tobytes()


def _frame() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (1280, 720), "navy").save(buffer, "PNG")
    return buffer.getvalue()


class _Proxy:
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


class _Programs:
    """Stands in for the scope and the sandboxes: yt-dlp, FFprobe and FFmpeg, by their argv."""

    def __init__(
        self, probe: str = "", download: int | None = 0, output: str = "", bot_checks: int = 0
    ) -> None:
        super().__init__()
        self.probe = probe or _probe()
        self.download, self.output = download, output
        self.bot_checks = bot_checks  # downloads refused by the site's bot check before one works
        self.calls: list[list[str]] = []
        self.folders: list[Path] = []

    def __call__(self, argv: list[str], unit: str, timeout_s: float, keep: int) -> Ran:
        del unit, timeout_s, keep
        self.calls.append(argv)
        if "--description=Jarvis download" in argv:
            return self._yt_dlp(Path(argv[-3]))
        folder = Path(argv[argv.index("--chdir") + 1])
        self.folders.append(folder)
        if watch.FFPROBE in argv:
            return Ran(0, self.probe)
        if "s16le" in argv:
            seconds = float(argv[argv.index("-t") + 1])
            (folder / "sound.raw").write_bytes(_speech(min(seconds, 130)))
            (folder / "cuts.txt").write_text("frame:1 pts_time:3.2\nframe:9 pts_time:40.1\n")
            return Ran(0, "")
        for arg in argv:
            if arg.endswith(".png"):
                Path(arg).write_bytes(_frame())
        return Ran(0, "")

    def _yt_dlp(self, folder: Path) -> Ran:
        job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
        self.url = (folder / "url.txt").read_text(encoding="utf-8").strip()
        self.job = job
        if self.bot_checks:
            self.bot_checks -= 1
            return Ran(1, "ERROR: [youtube] x: Sign in to confirm you're not a bot.")
        if self.download != 0:
            return Ran(self.download, self.output)
        made = folder / "Launch day [abc123].mp4"
        made.write_bytes(b"video")
        (folder / "done.txt").write_text(f"{made}\n", encoding="utf-8")
        (folder / "facts.json").write_text(json.dumps(FACTS), encoding="utf-8")
        return Ran(0, "")


def _watcher(
    tmp_path: Path, programs: _Programs, heard: list[float] | None = None
) -> tuple[Watcher, list[str]]:
    admitted: list[str] = []
    sockets = Path(tempfile.mkdtemp(prefix="s", dir=tmp_path.parent))  # a short path

    def admit(url: str) -> str:
        if "refused" in url:
            msg = "that address came from neither a search nor the owner"
            raise OperationRefusedError(msg)
        admitted.append(url)
        return url

    def readable(raw: str) -> Path:
        path = Path(raw)
        if not path.is_relative_to(tmp_path / "Videos"):
            msg = f"{raw} is outside the folders that may be read."
            raise OperationRefusedError(msg)
        return path

    def transcribe(samples: NDArray[np.int16], timeout_s: float) -> str:
        if heard is not None:
            heard.append(timeout_s)
        return f"words for {len(samples) // SAMPLE_RATE} seconds"

    made = Watcher(
        admit,
        readable,
        transcribe,
        run=programs,
        proxy=_Proxy,  # ty: ignore[invalid-argument-type] - a stand-in
        work=lambda: tmp_path / "state" / "video",
        sockets=lambda: sockets,
        sleep=lambda _s: None,
    )
    return made, admitted


def _op(watcher: Watcher) -> Operation:
    (op,) = watcher.operations()
    return op


def _file(tmp_path: Path, name: str = "talk.mp4", size: int = 10) -> Path:
    folder = tmp_path / "Videos"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(b"v" * size)
    return path


def test_a_link_is_downloaded_then_heard_and_seen(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(130.0))
    watcher, admitted = _watcher(tmp_path, programs)
    op = _op(watcher)

    result = op.run(validate_args(op, {"source": URL}))

    assert admitted == [URL]
    assert programs.url == URL  # in its file, not on a command line
    assert URL not in " ".join(programs.job["argv"])
    assert "--ignore-config" in programs.job["argv"]
    assert "duration <= 3600" in " ".join(programs.job["argv"])
    assert result.origin is Origin.WEB
    assert '"Launch day" by Space Channel on video.example' in result.text
    assert "2:10 long, uploaded 2026-04-02, 1.5 million views, 11 likes, 2 comments" in result.text
    assert "2 cuts between shots" in result.text
    assert "[0:00] words for" in result.text
    # Marked a piece at a time: an even tone is cut at the first quietest moment near each mark.
    assert "[0:55] words for" in result.text
    assert len(result.looks) == FRAMES
    assert result.looks[0].name == "frame at 0m08s"
    assert max(result.looks[0].width, result.looks[0].height) <= watch.FRAME_SIDE
    assert f"{FRAMES} frames follow" in result.text
    assert not list((tmp_path / "state" / "video").iterdir())  # its private folder is gone


def test_the_tools_that_read_the_video_run_without_a_network(tmp_path: Path) -> None:
    programs = _Programs()
    watcher, _ = _watcher(tmp_path, programs)
    path = _file(tmp_path)

    _op(watcher).run({"source": str(path)})

    ffmpeg = [argv for argv in programs.calls if "--description=Jarvis video" in argv]
    assert len(ffmpeg) == 3  # probe, sound and cuts, frames
    for argv in ffmpeg:
        assert "--unshare-all" in argv
        assert "-p" in argv
        assert "MemoryMax=2G" in argv
        mount = argv.index("--ro-bind", argv.index("/usr") + 1)
        assert argv[mount : mount + 3] == ["--ro-bind", str(path), SOURCE_IN]
        tail = argv[argv.index("--", argv.index("--chdir")) + 1 :]
        assert tail[0] in {watch.FFMPEG, watch.FFPROBE}
        assert str(path) not in tail  # the file is read only where the sandbox sees it


def test_a_video_file_on_the_pc_is_watched_from_its_folder(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(90.0))
    watcher, admitted = _watcher(tmp_path, programs)
    path = _file(tmp_path)

    result = _op(watcher).run({"source": str(path), "frames": 2})

    assert admitted == []
    assert not any("--description=Jarvis download" in argv for argv in programs.calls)
    assert result.origin is Origin.FILE
    assert result.text.startswith("Video file talk.mp4: 1:30 long")
    assert len(result.looks) == 2


def test_a_part_of_the_video_is_watched_when_asked(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(7200.0))
    watcher, _ = _watcher(tmp_path, programs)
    path = _file(tmp_path)

    result = _op(watcher).run({"source": str(path), "start": 600, "end": 720, "frames": 3})

    sound = next(argv for argv in programs.calls if "s16le" in argv)
    assert sound[sound.index("-ss") + 1] == "600.000"
    assert sound[sound.index("-t") + 1] == "120.000"
    assert "Watched 10:00 to 12:00." in result.text
    assert "[10:00] words for" in result.text
    assert [look.name for look in result.looks] == [
        "frame at 10m20s",
        "frame at 11m00s",
        "frame at 11m40s",
    ]


def test_a_video_longer_than_an_hour_needs_a_part(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(7200.0))
    watcher, _ = _watcher(tmp_path, programs)

    with pytest.raises(OperationError, match=r"2:00:00 long; I watch at most an hour"):
        _op(watcher).run({"source": str(_file(tmp_path))})

    assert not any("s16le" in argv for argv in programs.calls)


def test_a_link_no_search_or_owner_gave_is_refused_before_anything_runs(tmp_path: Path) -> None:
    programs = _Programs()
    watcher, _ = _watcher(tmp_path, programs)

    with pytest.raises(OperationRefusedError, match="neither a search"):
        _op(watcher).run({"source": "https://refused.example/v"})

    assert programs.calls == []


@pytest.mark.parametrize("source", ["file:///etc/passwd", "ftp://video.example/a.mp4"])
def test_another_kind_of_address_is_refused(tmp_path: Path, source: str) -> None:
    programs = _Programs()
    watcher, admitted = _watcher(tmp_path, programs)

    with pytest.raises(OperationRefusedError, match="web address"):
        _op(watcher).run({"source": source})

    assert programs.calls == []
    assert admitted == []


def test_a_file_outside_the_folders_that_may_be_read_is_refused(tmp_path: Path) -> None:
    programs = _Programs()
    watcher, _ = _watcher(tmp_path, programs)
    outside = tmp_path / "secret.mp4"
    outside.write_bytes(b"v")

    with pytest.raises(OperationRefusedError, match="outside the folders"):
        _op(watcher).run({"source": str(outside)})

    assert programs.calls == []


def test_a_folder_or_a_file_too_large_is_not_watched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    programs = _Programs()
    watcher, _ = _watcher(tmp_path, programs)
    folder = tmp_path / "Videos" / "clips"
    folder.mkdir(parents=True)
    monkeypatch.setattr(watch, "MAX_FILE_BYTES", 5)

    with pytest.raises(OperationError, match="is not a file"):
        _op(watcher).run({"source": str(folder)})
    with pytest.raises(OperationError, match="too large to watch"):
        _op(watcher).run({"source": str(_file(tmp_path, size=6))})

    assert programs.calls == []


@pytest.mark.parametrize(
    ("output", "said"),
    [
        ("ERROR: does not pass filter (duration <= 3600)", "longer than an hour"),
        ("ERROR: Private video. Sign in", "needs an account"),
        ("ERROR: Unsupported URL", "not one it can download from"),
    ],
)
def test_a_download_that_fails_says_why(tmp_path: Path, output: str, said: str) -> None:
    programs = _Programs(download=1, output=output)
    watcher, _ = _watcher(tmp_path, programs)

    with pytest.raises(OperationError, match=said):
        _op(watcher).run({"source": URL})

    assert not list((tmp_path / "state" / "video").iterdir())


def test_a_recording_without_pictures_is_only_heard(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(60.0, video=False))
    watcher, _ = _watcher(tmp_path, programs)

    result = _op(watcher).run({"source": str(_file(tmp_path, "talk.m4a"))})

    assert result.looks == ()
    assert "It has no pictures" in result.text
    assert not any(arg.endswith(".png") for argv in programs.calls for arg in argv)


def test_a_silent_video_is_not_transcribed(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(60.0, audio=False))
    heard: list[float] = []
    watcher, _ = _watcher(tmp_path, programs, heard)

    result = _op(watcher).run({"source": str(_file(tmp_path))})

    assert heard == []
    assert "It has no sound." in result.text
    sound = next(argv for argv in programs.calls if "-f" in argv and "null" in argv)
    assert "s16le" not in sound


def test_each_piece_gets_time_in_proportion_to_its_length(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(130.0))
    heard: list[float] = []
    watcher, _ = _watcher(tmp_path, programs, heard)

    _op(watcher).run({"source": str(_file(tmp_path))})

    assert len(heard) == 3  # 130 s in pieces of about a minute
    assert all(t >= watch.TRANSCRIBE_FLOOR_S for t in heard)


def test_the_frame_count_is_held_to_its_range(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(60.0))
    watcher, _ = _watcher(tmp_path, programs)
    op = _op(watcher)

    result = op.run(validate_args(op, {"source": str(_file(tmp_path)), "frames": 99}))

    assert len(result.looks) == MAX_FRAMES


def test_the_sound_is_cut_at_its_quietest_moment_near_each_mark() -> None:
    loud = np.frombuffer(_speech(PIECE_S + 30), dtype="<i2").copy()
    hush = (PIECE_S - 2) * SAMPLE_RATE
    loud[hush : hush + SAMPLE_RATE // 5] = 0

    cuts = pieces(loud)

    assert len(cuts) == 2
    end = cuts[0][1]
    assert hush <= end <= hush + SAMPLE_RATE // 5
    assert cuts[1] == (end, len(loud))


def test_a_short_recording_is_one_piece() -> None:
    samples = np.zeros(10 * SAMPLE_RATE, dtype=np.int16)

    assert pieces(samples) == [(0, len(samples))]


def test_frames_are_spread_evenly_over_the_part() -> None:
    assert frame_times(0.0, 80.0, 4) == [10.0, 30.0, 50.0, 70.0]


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        (700, None, "only 10:00 long"),
        (300, 200, "end must come after the start"),
        (0, None, None),
        (100, 9999, None),
    ],
)
def test_the_part_watched(start: int, end: int | None, message: str | None) -> None:
    if message is None:
        assert window(600.0, start, end) == (float(start), 600.0)
        return
    with pytest.raises(OperationError, match=message):
        window(600.0, start, end)


def test_the_longest_part_is_an_hour() -> None:
    assert window(7200.0, 0, MAX_WATCH_S) == (0.0, float(MAX_WATCH_S))
    with pytest.raises(OperationError, match="at most an hour"):
        window(7200.0, 0, MAX_WATCH_S + 1)


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        json.dumps({"streams": [{"codec_type": "data"}], "format": {"duration": "9"}}),
        json.dumps({"streams": [{"codec_type": "audio"}], "format": {"duration": "nan"}}),
        json.dumps({"streams": [{"codec_type": "audio"}], "format": {}}),
    ],
)
def test_what_ffprobe_cannot_read_is_not_a_video(text: str) -> None:
    with pytest.raises(OperationError, match="not a video"):
        parse_probe(text)


def test_a_cover_picture_is_not_video() -> None:
    cover = {"codec_type": "video", "disposition": {"attached_pic": 1}}
    probe = parse_probe(
        json.dumps({"streams": [cover, {"codec_type": "audio"}], "format": {"duration": "30"}})
    )

    assert not probe.video
    assert probe.audio


def test_facts_the_site_left_out_or_mangled_are_left_out() -> None:
    facts = parse_facts(json.dumps({"title": "A", "view_count": "many", "upload_date": "2026"}))

    assert facts.title == "A"
    assert facts.views is None
    assert not facts.uploaded
    assert parse_facts("[1, 2]") == watch.Facts()


@pytest.mark.parametrize(("seconds", "said"), [(0, "0:00"), (247, "4:07"), (3750, "1:02:30")])
def test_a_clock_reading(seconds: float, said: str) -> None:
    assert clock(seconds) == said


def test_the_time_watching_took_is_not_the_requests_own(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(30.0))
    watcher, _ = _watcher(tmp_path, programs)

    with request_scope(foreign=False, words="what does this video show?") as request:
        _op(watcher).run({"source": str(_file(tmp_path))})
        waited = request.take_waited()

    assert waited > 0  # the agent gives it back to the request's time limit


def test_a_bot_check_the_site_asked_once_is_passed_by_asking_again(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(30.0), bot_checks=1)
    watcher, _ = _watcher(tmp_path, programs)

    result = _op(watcher).run({"source": URL})

    downloads = [argv for argv in programs.calls if "--description=Jarvis download" in argv]
    assert len(downloads) == 2
    assert '"Launch day"' in result.text


def test_a_bot_check_asked_twice_says_so(tmp_path: Path) -> None:
    programs = _Programs(bot_checks=2)
    watcher, _ = _watcher(tmp_path, programs)

    with pytest.raises(OperationError, match="confirm it is not a bot; try again in a minute"):
        _op(watcher).run({"source": URL})
