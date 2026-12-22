"""Watching a video: a transcript, frames and facts, all made on the PC
(`jarvis_host.media.watch`)."""

import fcntl
import io
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pytest
from PIL import Image

from jarvis import paths
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    request_scope,
    validate_args,
)
from jarvis.policy import Origin
from jarvis_host.audioerror import SpeechServerError
from jarvis_host.media import watch
from jarvis_host.media.watch import (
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
from jarvis_host.pc.shell import Ran

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis_host.pc.shell import OpenRunner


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


@pytest.fixture
def _owner_asks() -> Iterator[None]:
    """Run each test in a request the owner made, as a watch needs (`refuse_unless_owner`)."""
    with request_scope(foreign=False, words="watch this video"):
        yield


pytestmark = pytest.mark.usefixtures("_owner_asks")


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
        self.passed: list[tuple[int, ...]] = []
        self.jobs: list[list[str]] = []
        self.read: list[bytes] = []  # what each run could read of the file it was given

    def __call__(
        self,
        argv: list[str],
        unit: str,
        timeout_s: float,
        keep: int,
        *,
        pass_fds: tuple[int, ...] = (),
    ) -> Ran:
        del unit, timeout_s, keep
        self.calls.append(argv)
        self.passed.append(pass_fds)
        for fd in pass_fds:
            self.read.append(os.pread(fd, 64, 0))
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
        self.jobs.append(job["argv"])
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
    tmp_path: Path,
    programs: OpenRunner,
    heard: list[float] | Callable[[bytes, float], str] | None = None,
    swap: Callable[[Path], None] | None = None,
    single: Callable[[Path], bool] = lambda _path: True,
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
        if swap is not None:
            swap(path)  # after the check, before the read
        return path

    def transcribe(pcm: bytes, timeout_s: float) -> str:
        if isinstance(heard, list):
            heard.append(timeout_s)
        return f"words for {len(pcm) // 2 // SAMPLE_RATE} seconds"

    made = Watcher(
        admit,
        readable,
        transcribe if heard is None or isinstance(heard, list) else heard,
        run=programs,
        proxy=_Proxy,  # ty: ignore[invalid-argument-type] - a stand-in
        work=lambda: tmp_path / "state" / "video",
        lock=lambda: tmp_path / "state" / "video" / watch.LOCK_FILE,
        single=single,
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
    assert not list((tmp_path / "state" / "video").glob("watch-*"))  # its private folder is gone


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
        mount = argv.index("--ro-bind-fd")
        assert argv[mount + 2] == SOURCE_IN
        assert str(path) not in argv  # handed over open, never by its path
        tail = argv[argv.index("--", argv.index("--chdir")) + 1 :]
        assert tail[0] in {watch.FFMPEG, watch.FFPROBE}
    assert set(programs.passed) == {(int(ffmpeg[0][ffmpeg[0].index("--ro-bind-fd") + 1]),)}
    assert programs.read == [b"v" * 10] * 3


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

    with pytest.raises(OperationError, match="is a folder"):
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

    assert not list((tmp_path / "state" / "video").glob("watch-*"))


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

    cuts = pieces(watch.samples_of(loud.tobytes()))

    assert len(cuts) == 2
    end = cuts[0][1]
    assert hush <= end <= hush + SAMPLE_RATE // 5
    assert cuts[1] == (end, len(loud))


def test_a_short_recording_is_one_piece() -> None:
    sound = watch.samples_of(bytes(2 * 10 * SAMPLE_RATE))

    assert pieces(sound) == [(0, 10 * SAMPLE_RATE)]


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
    assert programs.jobs[0].count("--extractor-args") == 0
    # Asked again as the kinds of player YouTube served while it checked the default ones.
    assert " ".join(watch.OTHER_PLAYERS) in " ".join(programs.jobs[1])
    assert '"Launch day"' in result.text


@pytest.mark.parametrize("left", ["link", "pipe"])
def test_nothing_is_written_through_what_a_failed_try_left(tmp_path: Path, left: str) -> None:
    owned = tmp_path / "settings"
    owned.write_text("the owner's\n", encoding="utf-8")
    programs = _Programs(probe=_probe(30.0), bot_checks=1)
    tries: list[Path] = []

    def swapping(
        argv: list[str],
        unit: str,
        timeout_s: float,
        keep: int,
        *,
        pass_fds: tuple[int, ...] = (),
    ) -> Ran:
        checked = programs.bot_checks
        assert not any(folder.exists() for folder in tries)
        ran = programs(argv, unit, timeout_s, keep, pass_fds=pass_fds)
        if checked:  # code in the first sandbox puts something else where the address was
            tries.append(Path(argv[-3]))
            address = tries[0] / "url.txt"
            address.unlink()
            if left == "link":
                address.symlink_to(owned)
            else:
                os.mkfifo(address)
        return ran

    watcher, _ = _watcher(tmp_path, swapping)

    result = _op(watcher).run({"source": URL})

    assert '"Launch day"' in result.text
    assert programs.url == URL
    assert owned.read_text(encoding="utf-8") == "the owner's\n"
    assert len(tries) == 1


@pytest.mark.parametrize("source", [f"{URL}\nrm -rf x", f"{URL}\r#", f"{URL} x", f"{URL}\x1b[2J"])
def test_an_address_is_one_word(tmp_path: Path, source: str) -> None:
    programs = _Programs()
    watcher, admitted = _watcher(tmp_path, programs)

    with pytest.raises(OperationRefusedError, match="only a web address"):
        _op(watcher).run({"source": source})

    assert not admitted
    assert not programs.calls


def test_an_address_met_before_is_one_word_as_well(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    programs = _Programs()
    watcher, _ = _watcher(tmp_path, programs)
    monkeypatch.setattr(watcher, "_admit", lambda url: f"{url}#\nhttps://second.example/x")

    with pytest.raises(OperationRefusedError, match="only a web address"):
        _op(watcher).run({"source": URL})

    assert not programs.calls


@pytest.mark.parametrize("name", ["facts.json", "sound.raw", "cuts.txt", "frame-0.png"])
def test_a_link_left_in_place_of_what_was_found_is_not_read(tmp_path: Path, name: str) -> None:
    programs = _Programs(probe=_probe(30.0))
    kept, one_at_a_time = tmp_path / "kept", threading.Lock()

    def linking(
        argv: list[str],
        unit: str,
        timeout_s: float,
        keep: int,
        *,
        pass_fds: tuple[int, ...] = (),
    ) -> Ran:
        ran = programs(argv, unit, timeout_s, keep, pass_fds=pass_fds)
        with one_at_a_time:  # the frames are taken beside the sound
            for made in (tmp_path / "state" / "video").glob(f"watch-*/**/{name}"):
                if not made.is_symlink():
                    made.rename(kept)
                    made.symlink_to(kept)
        return ran

    watcher, _ = _watcher(tmp_path, linking)

    result = _op(watcher).run({"source": URL})

    assert kept.stat().st_size
    assert ("Launch day" in result.text) is (name != "facts.json")
    assert ("words for" in result.text) is (name != "sound.raw")
    assert ("0 cuts" in result.text) is (name == "cuts.txt")
    assert len(result.looks) == (FRAMES - 1 if name == "frame-0.png" else FRAMES)


def test_a_bot_check_asked_twice_says_so(tmp_path: Path) -> None:
    programs = _Programs(bot_checks=2)
    watcher, _ = _watcher(tmp_path, programs)

    with pytest.raises(OperationError, match="confirm it is not a bot; try again in a minute"):
        _op(watcher).run({"source": URL})


def test_a_request_heard_in_pc_audio_cannot_start_a_watch(tmp_path: Path) -> None:
    programs = _Programs()
    watcher, admitted = _watcher(tmp_path, programs)

    with (
        request_scope(foreign=True, said="watch this video"),
        pytest.raises(OperationRefusedError, match="only the owner"),
    ):
        _op(watcher).run({"source": URL})

    assert admitted == []
    assert programs.calls == []


def test_pc_audio_under_the_owners_grant_may_start_a_watch(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(30.0))
    watcher, _ = _watcher(tmp_path, programs)

    with request_scope(foreign=True, delegated=True, said="watch this video"):
        result = _op(watcher).run({"source": URL})

    assert '"Launch day"' in result.text


def test_a_file_swapped_for_a_link_after_the_check_is_not_read(tmp_path: Path) -> None:
    programs = _Programs()
    secret = tmp_path / "secret.mp4"
    secret.write_bytes(b"secret")
    path = _file(tmp_path)

    def swapped(checked: Path) -> None:
        checked.unlink()
        checked.symlink_to(secret)

    watcher, _ = _watcher(tmp_path, programs, swap=swapped)

    with pytest.raises(OperationError, match="could not be opened"):
        _op(watcher).run({"source": str(path)})

    assert programs.calls == []


def test_a_file_with_a_second_name_on_disk_is_not_read(tmp_path: Path) -> None:
    programs = _Programs()
    secret = tmp_path / "secret.mp4"
    secret.write_bytes(b"secret")
    folder = tmp_path / "Videos"
    folder.mkdir()
    (folder / "talk.mp4").hardlink_to(secret)
    watcher, _ = _watcher(tmp_path, programs)

    with pytest.raises(OperationError, match="hard link"):
        _op(watcher).run({"source": str(folder / "talk.mp4")})

    assert programs.calls == []


def test_a_watch_another_process_holds_is_told_to_ask_again_after_it(tmp_path: Path) -> None:
    programs = _Programs()
    watcher, _ = _watcher(tmp_path, programs)
    work = tmp_path / "state" / "video"
    work.mkdir(parents=True)
    held = os.open(work / watch.LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    other = os.open(f"/proc/self/fd/{held}", os.O_RDWR)  # a second open: its own lock
    try:
        fcntl.flock(other, fcntl.LOCK_EX)
        with pytest.raises(OperationError, match="one is watched at a time"):
            _op(watcher).run({"source": URL})
    finally:
        os.close(other)
        os.close(held)

    assert programs.calls == []
    result = _op(watcher).run({"source": str(_file(tmp_path))})  # free again
    assert "Video file talk.mp4" in result.text


@pytest.mark.parametrize(
    ("missed", "asked", "said"),
    [
        ({1}, 3, "] (this part could not be transcribed)"),
        ({0, 1, 2}, 2, "[0:00] (nothing from here on could be transcribed)"),
    ],
    ids=["one piece", "one after another"],
)
def test_a_video_is_not_tried_to_its_end_when_nothing_can_hear_it(
    tmp_path: Path, missed: set[int], asked: int, said: str
) -> None:
    tries: list[float] = []

    def transcribe(_pcm: bytes, timeout_s: float) -> str:
        tries.append(timeout_s)
        if len(tries) - 1 in missed:
            msg = "the speech server gave no transcript: ReadTimeout"
            raise SpeechServerError(msg)
        return "words"

    watcher, _ = _watcher(tmp_path, _Programs(probe=_probe(300.0)), transcribe)
    told = str(_op(watcher).run({"source": str(_file(tmp_path))}))

    assert len(tries) == asked  # of the three pieces the stand-in's sound has
    assert said in told
    assert told.count("be transcribed)") == 1


def test_a_stopped_request_stops_transcribing(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(130.0))
    watcher, _ = _watcher(tmp_path, programs)

    with (
        request_scope(foreign=False, words="watch it", cancelled=lambda: True),
        pytest.raises(OperationStoppedError),
    ):
        _op(watcher).run({"source": str(_file(tmp_path))})

    assert not list((tmp_path / "state" / "video").glob("watch-*"))


def test_a_relayed_watch_goes_to_the_relay_once_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    programs = _Programs()
    watcher, admitted = _watcher(tmp_path, programs)
    sent: list[dict[str, object]] = []

    def relay(args: dict[str, object]) -> Result:
        sent.append(args)
        return Result("watched elsewhere", Origin.WEB)

    monkeypatch.setattr(watch, "RELAY", relay)

    result = _op(watcher).run({"source": URL, "frames": 4})

    assert result.text == "watched elsewhere"
    assert admitted == [URL]
    assert sent == [{"source": URL, "frames": 4}]
    assert programs.calls == []  # nothing runs here


def test_jarvis_in_the_sandbox_profile_shares_the_live_watch_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(paths, "_selected", [paths.LIVE])
    held_at = paths.live_state_dir() / "video" / watch.LOCK_FILE
    held_at.parent.mkdir(parents=True)
    held = os.open(held_at, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)  # the web chat's server, which runs in live, watches
    paths.select_profile(paths.SANDBOX)
    programs = _Programs()
    watcher = Watcher(str, Path, lambda *_a: "", run=programs)
    try:
        with pytest.raises(OperationError, match="one is watched at a time"):
            _op(watcher).run({"source": URL})
    finally:
        os.close(held)

    assert programs.calls == []


def test_a_hard_link_is_refused_only_where_read_file_refuses_one(tmp_path: Path) -> None:
    programs = _Programs(probe=_probe(30.0))
    elsewhere = tmp_path / "library" / "talk.mp4"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(b"v" * 10)
    folder = tmp_path / "Videos"
    folder.mkdir()
    (folder / "talk.mp4").hardlink_to(elsewhere)
    outside_home, _ = _watcher(
        tmp_path, programs, single=lambda path: path.is_relative_to(tmp_path / "home")
    )

    result = _op(outside_home).run({"source": str(folder / "talk.mp4")})

    assert "Video file talk.mp4" in result.text
