"""Videos through the program, seen from Python: what holds when the program fails (ADR 0076).

A small script stands in for the program. What the program itself does is tested in `host-rs`, and
in `test_media_download.py` and `test_media_watch.py`.
"""

from __future__ import annotations

import os
import threading
from typing import TYPE_CHECKING, override

import pytest
from scripted_program import scripts

from jarvis.config import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationStoppedError,
    Result,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host import toolprogram
from jarvis_host.audioerror import AudioError
from jarvis_host.media import download
from jarvis_host.media.watch import Watcher

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from scripted_program import Make, Scripted

URL = "https://video.example/watch?v=abc"
_STARTED = (
    "say(type='started', request=call['request'], id=call['id'], text='Begun.', note='On its own.')"
)


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    with scripts(tmp_path, monkeypatch) as make:
        yield make


# --- downloads ----------------------------------------------------------------------------------


class _Downloads(download.Downloads):
    """Notes how a download ended."""

    def __init__(self, script: Scripted, folder: Path) -> None:
        super().__init__(
            script.link, folder=lambda: folder / "down", sockets=lambda: folder / "sockets"
        )
        self.ends: list[str] = []
        self.ended = threading.Event()

    @override
    def _ended(self, line: str) -> None:
        self.ends.append(line)
        self.ended.set()


def _download(downloads: download.Downloads, kind: str = "video") -> Result:
    (op,) = downloads.operations()
    with request_scope(foreign=False, words=f"download {URL}"):
        return op.run({"url": URL, "kind": kind})


def test_a_download_starts_and_ends_as_the_program_says(tmp_path: Path, program: Make) -> None:
    script = program(f"""
        call = hear()
        {_STARTED}
        answer(call, line="It is there.")
        hear()
    """)
    downloads = _Downloads(script, tmp_path)

    result = _download(downloads, "audio")

    assert (result.text, result.note, result.acted) == ("Begun.", "On its own.", True)
    assert downloads.ended.wait(5)
    assert downloads.ends == ["It is there."]
    call = script.told[1]
    assert (call["name"], call["session"]) == ("media_download", "media")
    assert call["args"] | {"home": ""} == {
        "url": URL,
        "audio": True,
        "folder": str(tmp_path / "down"),
        "home": "",
        "sockets": str(tmp_path / "sockets"),
    }


def test_an_address_the_owner_did_not_give_never_reaches_the_program(
    tmp_path: Path, program: Make
) -> None:
    script = program("hear()\n")
    (op,) = _Downloads(script, tmp_path).operations()

    with (
        request_scope(foreign=False, words="download that"),
        pytest.raises(OperationError, match="address"),
    ):
        op.run({"url": URL, "kind": "video"})

    assert script.told == []


def test_a_download_that_cannot_start_says_why(tmp_path: Path, program: Make) -> None:
    script = program("""
        answer(hear(), failed={"kind": "operation", "text": "No room."})
        hear()
    """)
    downloads = _Downloads(script, tmp_path)

    with pytest.raises(OperationError, match=r"No room\."):
        _download(downloads)

    assert downloads.ends == []


def test_a_download_the_program_never_began_fails(tmp_path: Path, program: Make) -> None:
    downloads = _Downloads(program("hear()\n"), tmp_path)  # it ends with the call unanswered

    with pytest.raises(OperationError, match="download failed"):
        _download(downloads)

    assert downloads.ends == []


def test_a_download_the_program_had_begun_is_not_begun_again(tmp_path: Path, program: Make) -> None:
    downloads = _Downloads(program(f"call = hear()\n{_STARTED}\n"), tmp_path)

    assert _download(downloads).text == "Begun."

    assert downloads.ended.wait(5)
    assert downloads.ends == ["The download failed."]


# --- watching -----------------------------------------------------------------------------------


def _watcher(
    script: Scripted, folder: Path, words: str = "hello there", *, fails: bool = False
) -> tuple[Watcher, list[bytes]]:
    heard: list[bytes] = []

    def transcribe(samples: bytes, _limit: float) -> str:
        heard.append(samples)
        if fails:
            msg = "no speech server"
            raise AudioError(msg)
        return words

    watcher = Watcher(
        script.link,
        admit=lambda url: url,
        readable=lambda name: folder / name,
        transcribe=transcribe,
        work=lambda: folder / "work",
        lock=lambda: folder / "lock",
        sockets=lambda: folder / "sockets",
        single=lambda _: True,
    )
    return watcher, heard


_SEEN = {"text": "Seen.", "note": "Answer from it."}


def test_a_video_is_watched_by_the_program(tmp_path: Path, program: Make) -> None:
    script = program(f"""
        call = hear()
        answer(call, seen={_SEEN!r})
        hear()
    """)
    watcher, _ = _watcher(script, tmp_path)

    result = watcher.watch_admitted("", tmp_path / "clip.mkv", {"start": 5, "frames": 3})

    assert (result.text, result.origin, result.note) == ("Seen.", Origin.FILE, "Answer from it.")
    (_, call) = script.told
    assert call["name"] == "watch_video"
    assert call["args"] == {
        "source": {"file": {"path": str(tmp_path / "clip.mkv"), "single": True}},
        "start": 5,
        "end": None,
        "frames": 3,
        "work": str(tmp_path / "work"),
        "lock": str(tmp_path / "lock"),
        "sockets": str(tmp_path / "sockets"),
    }


@pytest.mark.parametrize("fails", [False, True])
def test_python_hears_what_the_program_cut(tmp_path: Path, program: Make, *, fails: bool) -> None:
    sound = tmp_path / "sound.pcm"
    sound.write_bytes(bytes(range(20)))
    piece = {"file": str(sound), "first": 2, "end": 5, "limit": 60.0}
    script = program(f"""
        call = hear()
        say(type="hear", request=call["request"], id=call["id"], piece={piece!r})
        hear()
        answer(call, seen={_SEEN!r})
        hear()
    """)
    watcher, heard = _watcher(script, tmp_path, fails=fails)

    result = watcher.watch_admitted(URL, None, {})

    assert result.origin is Origin.WEB
    assert heard == [bytes(range(4, 10))]  # 16-bit samples 2, 3 and 4
    assert script.told[2]["words"] == (None if fails else "hello there")


def test_words_the_program_cannot_read_are_not_heard(tmp_path: Path, program: Make) -> None:
    sound = tmp_path / "sound.pcm"
    sound.write_bytes(bytes(20))
    piece = {"file": str(sound), "first": 0, "end": 5, "limit": 60.0}
    script = program(f"""
        call = hear()
        say(type="hear", request=call["request"], id=call["id"], piece={piece!r})
        hear()
        answer(call, seen={_SEEN!r})
        hear()
    """)
    watcher, _ = _watcher(script, tmp_path, words="half \ud800")

    assert watcher.watch_admitted(URL, None, {}).origin is Origin.WEB

    assert script.told[2]["words"] is None


@pytest.mark.parametrize("left", ["pipe", "folder", "link", "nothing"])
def test_only_a_file_is_heard(tmp_path: Path, program: Make, left: str) -> None:
    sound = tmp_path / "sound.pcm"
    if left == "pipe":  # as code in the sandbox can leave in its place
        os.mkfifo(sound)
    elif left == "folder":
        sound.mkdir()
    elif left == "link":
        (tmp_path / "words").write_bytes(bytes(20))
        sound.symlink_to(tmp_path / "words")
    piece = {"file": str(sound), "first": 0, "end": 5, "limit": 60.0}
    script = program(f"""
        call = hear()
        say(type="hear", request=call["request"], id=call["id"], piece={piece!r})
        hear()
        answer(call, seen={_SEEN!r})
        hear()
    """)
    watcher, heard = _watcher(script, tmp_path)

    watcher.watch_admitted(URL, None, {})

    assert heard == []
    assert script.told[2]["words"] is None


def test_a_frame_that_is_no_picture_is_not_shown(tmp_path: Path, program: Make) -> None:
    file = tmp_path / "frame.png"
    file.write_bytes(b"not a picture")
    script = program(f"""
        call = hear()
        frame = {{"name": "0.05.png", "file": {str(file)!r}}}
        say(type="show", request=call["request"], id=call["id"], **frame)
        hear()
        answer(call, seen={_SEEN!r})
        hear()
    """)
    watcher, _ = _watcher(script, tmp_path)

    result = watcher.watch_admitted(URL, None, {})

    assert result.looks == ()
    assert script.told[2]["ok"] is False


@pytest.mark.parametrize(
    ("kind", "error"), [("operation", OperationError), ("stopped", OperationStoppedError)]
)
def test_a_refusal_is_said_as_the_program_says_it(
    tmp_path: Path, program: Make, kind: str, error: type[Exception]
) -> None:
    failed = {"kind": kind, "text": "Not this one."}
    watcher, _ = _watcher(program(f"answer(hear(), failed={failed!r})\nhear()\n"), tmp_path)

    with pytest.raises(error, match=r"Not this one\."):
        watcher.watch_admitted(URL, None, {})


def test_a_request_that_is_stopped_stops_the_program(tmp_path: Path, program: Make) -> None:
    script = program("""
        call = hear()
        told = hear()
        assert told["type"] == "stop" and told["id"] == call["id"]
        answer(call, failed={"kind": "stopped", "text": "watching the video was stopped."})
        hear()
    """)
    watcher, _ = _watcher(script, tmp_path)
    over = threading.Event()
    timer = threading.Timer(0.3, over.set)
    timer.start()

    with (
        request_scope(foreign=False, words="watch it", cancelled=over.is_set),
        pytest.raises(OperationStoppedError),
    ):
        watcher.watch_admitted(URL, None, {})
    timer.join()


def test_a_video_without_an_answer_is_said_not_to_be_watched(tmp_path: Path, program: Make) -> None:
    watcher, _ = _watcher(program("hear()\n"), tmp_path)

    with pytest.raises(OperationError, match="could not be watched"):
        watcher.watch_admitted(URL, None, {})


# --- who does it --------------------------------------------------------------------------------


def test_videos_have_a_program_of_their_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """A window or a file that hangs ends the program that was asked, and so a download in it."""
    asked: list[str] = []

    def shared(path: Path, use: str = "") -> toolprogram.ToolProgram:
        asked.append(use)
        return toolprogram.ToolProgram(path)

    monkeypatch.setattr(toolprogram, "shared", shared)

    one = download.downloads(ToolsConfig())

    assert download.downloads(ToolsConfig(program="/other/jarvis-tools")) is not one
    assert set(asked) == {"media"}


def test_one_downloads_whichever_agent_asks() -> None:
    assert download.downloads(ToolsConfig()) is download.downloads(ToolsConfig())
