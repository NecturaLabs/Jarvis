"""Handing a song from the chat to the voice service: the file's form, its folder and the queue."""

import errno
import json
import os
import stat
import struct
import time
import wave
from dataclasses import replace
from pathlib import Path

import pytest

from jarvis.operations import Lyric, Sound
from jarvis_host.sing import handover
from jarvis_host.sing.handover import SongQueue, SongRefusedError

PCM = b"\x01\x00\x02\x00" * 6000  # 12000 samples: half a second at 24 kHz
SONG = Sound(PCM, 24000, (Lyric(0.0, 0.25, "la"), Lyric(0.25, 0.5, "la")), 1)


def _chunk(ident: bytes, body: bytes) -> bytes:
    return ident + struct.pack("<I", len(body)) + body + (b"\0" if len(body) % 2 else b"")


def _wav(
    pcm: bytes = PCM,
    *,
    rate: int = 24000,
    channels: int = 1,
    bits: int = 16,
    meta: bytes | None = b'{"times": 1, "lyrics": []}',
) -> bytes:
    """Return a WAV the way `encode` builds one, with any field changed for a test."""
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * 2, 2, bits)
    body = b"WAVE" + _chunk(b"fmt ", fmt) + _chunk(b"data", pcm)
    if meta is not None:
        body += _chunk(handover.LYRICS_CHUNK, meta)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _folder() -> Path:
    folder = handover.songs_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    return folder


def _put(data: bytes, name: str = "song-0123456789abcdef.wav", mode: int = 0o600) -> Path:
    path = _folder() / name
    path.write_bytes(data)
    path.chmod(mode)
    return path


# --- the file the chat writes ----------------------------------------------------------------


def test_a_song_survives_the_trip_through_a_file() -> None:
    path = handover.write(replace(SONG, times=3))

    assert handover.take(str(path)) == replace(SONG, times=3)


def test_the_chat_writes_a_private_file_in_a_private_folder() -> None:
    path = handover.write(SONG)

    assert path.parent == handover.songs_dir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert path.stat().st_uid == os.getuid()
    assert handover.NAME.fullmatch(path.name)


def test_two_songs_never_share_a_file() -> None:
    assert handover.write(SONG) != handover.write(SONG)


def test_the_chat_does_not_write_a_song_the_service_would_refuse() -> None:
    with pytest.raises(SongRefusedError):
        handover.write(replace(SONG, rate=100_000))
    with pytest.raises(SongRefusedError):
        handover.write(replace(SONG, pcm=b""))

    assert not list(handover.songs_dir().glob("*"))


def test_a_song_file_is_a_plain_wav_other_readers_can_play() -> None:
    path = handover.write(SONG)

    with wave.open(str(path), "rb") as reader:
        assert (reader.getnchannels(), reader.getsampwidth(), reader.getframerate()) == (
            1,
            2,
            24000,
        )
        assert reader.readframes(reader.getnframes()) == PCM


# --- what the service takes ------------------------------------------------------------------


def test_the_file_is_removed_once_it_was_read() -> None:
    path = handover.write(SONG)

    handover.take(str(path))

    assert not path.exists()


def test_the_longest_word_and_a_word_to_the_end_of_the_song_are_taken() -> None:
    song = Sound(PCM, 24000, (Lyric(0.0, 0.5, "a" * handover.MAX_WORD_CHARS),), 1)

    assert handover.take(str(handover.write(song))) == song


def test_a_word_a_little_past_the_end_of_the_song_is_taken() -> None:
    # What a singer renders may differ from the score by a fraction of a second.
    song = Sound(PCM, 24000, (Lyric(0.0, 0.5 + handover.LYRIC_SLACK_S / 2, "la"),), 1)

    assert handover.take(str(handover.write(song))) == song


def test_the_words_of_a_song_played_many_times_are_timed_within_one_pass() -> None:
    # The sound is one pass and the words are its words: the passes play the same sound again.
    pass_end = json.dumps({"times": 3, "lyrics": [[0, 0.5, "la"]]}).encode()

    assert handover.take(str(_put(_wav(meta=pass_end)))).times == 3


def test_a_word_timed_past_one_pass_of_a_song_played_many_times_is_refused() -> None:
    # Within the three passes' 1.5 s, but past the one pass the file holds.
    later = json.dumps({"times": 3, "lyrics": [[0, 1.0, "la"]]}).encode()

    with pytest.raises(SongRefusedError):
        handover.take(str(_put(_wav(meta=later))))


def test_the_chat_closes_the_file_it_could_not_make_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = os.fchmod

    def refuse_the_file(fd: int, mode: int) -> None:
        if mode == 0o600:
            raise OSError(errno.EPERM, "not permitted")
        real(fd, mode)

    monkeypatch.setattr(handover.os, "fchmod", refuse_the_file)
    before = len(list(Path("/proc/self/fd").iterdir()))

    with pytest.raises(OSError, match="not permitted"):
        handover.write(SONG)

    assert len(list(Path("/proc/self/fd").iterdir())) == before
    assert not list(handover.songs_dir().glob("*"))  # and no file is left behind


def test_a_song_without_words_plays_once_with_none() -> None:
    path = _put(_wav(meta=None))

    assert handover.take(str(path)) == Sound(PCM, 24000, (), 1)


@pytest.mark.parametrize("where", ["elsewhere", "relative", "empty"])
def test_a_path_outside_the_songs_folder_is_refused_and_nothing_is_touched(
    tmp_path: Path, where: str
) -> None:
    elsewhere = tmp_path / "song-0123456789abcdef.wav"
    elsewhere.write_bytes(_wav())
    elsewhere.chmod(0o600)
    asked = {
        "elsewhere": str(elsewhere),
        "relative": "song-0123456789abcdef.wav",
        "empty": "",
    }[where]

    with pytest.raises(SongRefusedError, match="not a song file Jarvis made"):
        handover.take(asked)

    assert elsewhere.exists()  # a file the service was not asked to take is never deleted


def test_a_path_that_climbs_out_of_the_folder_is_refused_and_the_file_it_reaches_stays(
    tmp_path: Path,
) -> None:
    victim = tmp_path / "song-0123456789abcdef.wav"
    victim.write_bytes(_wav())
    victim.chmod(0o600)
    inside = _folder() / "sub"
    inside.mkdir()

    for tricky in (
        f"{_folder()}/../{os.path.relpath(victim, _folder().parent)}",
        f"{inside}/../song-0123456789abcdef.wav",
        f"{_folder()}/sub/song-0123456789abcdef.wav",
    ):
        with pytest.raises(SongRefusedError, match="not a song file Jarvis made"):
            handover.take(tricky)

    assert victim.exists()


@pytest.mark.parametrize(
    "name",
    [
        "song-0123456789abcde.wav",  # a digit short
        "song-0123456789ABCDEF.wav",
        "song-0123456789abcdef.wav.bak",
        "music-0123456789abcdef.wav",
        ".song-0123456789abcdef.wav",
    ],
)
def test_only_a_name_the_chat_writes_is_taken(name: str) -> None:
    path = _put(_wav(), name)

    with pytest.raises(SongRefusedError, match="not a song file Jarvis made"):
        handover.take(str(path))

    assert path.exists()  # not a name the service was meant to take: left alone


def test_a_link_in_the_folder_is_refused_and_what_it_points_at_stays(tmp_path: Path) -> None:
    target = tmp_path / "secret.wav"
    target.write_bytes(_wav())
    target.chmod(0o600)
    link = _folder() / "song-0123456789abcdef.wav"
    link.symlink_to(target)

    with pytest.raises(SongRefusedError):
        handover.take(str(link))

    assert target.exists()
    assert not link.is_symlink()  # the link itself is the file the service was asked to take


def test_a_file_with_a_second_link_is_refused(tmp_path: Path) -> None:
    path = _put(_wav())
    os.link(path, tmp_path / "other-name")

    with pytest.raises(SongRefusedError, match="not a private file"):
        handover.take(str(path))

    assert (tmp_path / "other-name").exists()
    assert not path.exists()


@pytest.mark.parametrize("mode", [0o644, 0o660, 0o604])
def test_a_file_others_can_read_or_write_is_refused_and_removed(mode: int) -> None:
    path = _put(_wav(), mode=mode)

    with pytest.raises(SongRefusedError, match="not a private file"):
        handover.take(str(path))

    assert not path.exists()


def test_a_folder_others_can_enter_is_refused() -> None:
    path = _put(_wav())
    path.parent.chmod(0o755)

    with pytest.raises(SongRefusedError, match="not a private folder"):
        handover.take(str(path))

    assert path.exists()  # not a folder to trust: nothing in it is touched


def test_a_folder_that_is_a_link_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir(mode=0o700)
    (real / "song-0123456789abcdef.wav").write_bytes(_wav())
    folder = handover.songs_dir()
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.symlink_to(real)

    with pytest.raises(SongRefusedError):
        handover.take(str(folder / "song-0123456789abcdef.wav"))

    assert (real / "song-0123456789abcdef.wav").exists()


def test_a_missing_file_is_refused() -> None:
    _folder()

    with pytest.raises(SongRefusedError, match="cannot be opened"):
        handover.take(str(handover.songs_dir() / "song-0123456789abcdef.wav"))


def test_a_file_that_is_not_a_regular_file_is_refused_without_waiting_on_it() -> None:
    fifo = _folder() / "song-0123456789abcdef.wav"
    os.mkfifo(fifo, 0o600)

    with pytest.raises(SongRefusedError, match="not a regular file"):
        handover.take(str(fifo))

    assert not fifo.exists()


def test_a_folder_named_like_a_song_is_refused_removed_and_leaks_no_descriptor() -> None:
    folder = _folder()
    before = len(list(Path("/proc/self/fd").iterdir()))
    for _ in range(50):
        (folder / "song-0123456789abcdef.wav").mkdir()
        with pytest.raises(SongRefusedError, match="not a regular file"):
            handover.take(str(folder / "song-0123456789abcdef.wav"))
        assert not (folder / "song-0123456789abcdef.wav").exists()
    assert len(list(Path("/proc/self/fd").iterdir())) <= before


def test_a_file_over_the_size_cap_is_refused_and_removed_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handover, "MAX_BYTES", 1000)
    path = _put(_wav())

    with pytest.raises(SongRefusedError, match="too big"):
        handover.take(str(path))

    assert not path.exists()


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (b"", "not a WAV"),
        (b"RIFF" + b"\x00" * 100, "not a WAV"),
        (b"not a wav at all, though it is long enough to be read", "not a WAV"),
        (_wav(channels=2), "16-bit mono PCM"),
        (_wav(bits=8), "16-bit mono PCM"),
        (_wav(rate=4000), "16-bit mono PCM"),
        (_wav(rate=96000), "16-bit mono PCM"),
        (_wav(b""), "empty or cut short"),
        (_wav(b"\x01\x00" * 24000 * 40), "too long"),
    ],
)
def test_a_file_that_is_not_a_song_is_refused_and_removed(data: bytes, why: str) -> None:
    path = _put(data)

    with pytest.raises(SongRefusedError, match=why):
        handover.take(str(path))

    assert not path.exists()


def test_a_wav_that_claims_more_than_it_holds_is_refused() -> None:
    whole = _wav()
    data_at = whole.index(b"data")
    # The data chunk says it is twice as long as the file: a cut-short or lying header.
    lying = whole[: data_at + 4] + struct.pack("<I", 2 * len(PCM)) + whole[data_at + 8 :]
    path = _put(lying)

    with pytest.raises(SongRefusedError):
        handover.take(str(path))

    assert not path.exists()


def test_a_song_played_many_times_may_not_pass_the_loop_limit() -> None:
    meta = json.dumps({"times": 50, "lyrics": []}).encode()
    long_pass = b"\x01\x00" * 24000 * 20  # 20 s a pass, 50 passes: 1000 s

    path = _put(_wav(long_pass, meta=meta))

    with pytest.raises(SongRefusedError, match="too long"):
        handover.take(str(path))


@pytest.mark.parametrize(
    "meta",
    [
        b"not json",
        b"[]",
        b'{"times": 0, "lyrics": []}',
        b'{"times": 51, "lyrics": []}',
        b'{"times": true, "lyrics": []}',
        b'{"times": "2", "lyrics": []}',
        b'{"times": 1}',
        b'{"times": 1, "lyrics": "la"}',
        b'{"times": 1, "lyrics": [["a", 1, "la"]]}',
        b'{"times": 1, "lyrics": [[0, 1]]}',
        b'{"times": 1, "lyrics": [[2, 1, "la"]]}',
        b'{"times": 1, "lyrics": [[-1, 1, "la"]]}',
        b'{"times": 1, "lyrics": [[0, 1e999, "la"]]}',
        b'{"times": 1, "lyrics": [[0, 1, 5]]}',
        b'{"times": 1, "lyrics": [[0, 1, "' + b"x" * 65 + b'"]]}',
        b'{"times": 1, "lyrics": [[0, 1, "a\\u0000b"]]}',
        b'{"times": 1, "lyrics": ' + b'[[0, 1, "la"],' * 300 + b'[0, 1, "la"]]}',
    ],
)
def test_words_that_are_not_in_the_form_the_chat_writes_are_refused(meta: bytes) -> None:
    path = _put(_wav(meta=meta))

    with pytest.raises(SongRefusedError):
        handover.take(str(path))

    assert not path.exists()


def test_a_words_chunk_that_runs_past_the_file_is_refused() -> None:
    whole = _wav()
    at = whole.index(handover.LYRICS_CHUNK)
    cut = whole[: at + 4] + struct.pack("<I", 500) + whole[at + 8 :]
    path = _put(cut)

    with pytest.raises(SongRefusedError):
        handover.take(str(path))


def test_a_words_chunk_past_the_cap_is_refused() -> None:
    meta = json.dumps({"times": 1, "lyrics": [], "pad": "x" * 40000}).encode()
    path = _put(_wav(meta=meta))

    with pytest.raises(SongRefusedError, match="too long"):
        handover.take(str(path))


def test_a_chunk_that_claims_more_bytes_than_the_file_holds_is_refused() -> None:
    # Python's `wave` raises a bare RuntimeError for this: it must still be a refusal.
    path = _put(b"RIFF" + struct.pack("<I", 20) + b"WAVE" + b"junk" + struct.pack("<I", 100))

    with pytest.raises(SongRefusedError, match="not a WAV"):
        handover.take(str(path))

    assert not path.exists()


def _words_meta(start: bytes, end: bytes, text: bytes = b'"la"') -> bytes:
    return b'{"times": 1, "lyrics": [[' + start + b", " + end + b", " + text + b"]]}"


@pytest.mark.parametrize(
    "meta",
    [
        _words_meta(b"9" * 400, b"9" * 400),  # an integer too big for a float
        _words_meta(b"0", b"1", b'"a\\u0007b"'),  # a control character
        _words_meta(b"0", b"1", b'"a\\ud800b"'),  # a lone surrogate
        _words_meta(b"0", b"1", b'"a\\u202eb"'),  # a bidirectional override
        _words_meta(b"0", b"1", b'"a\\nb"'),  # a newline, JSON-escaped inside valid JSON
        _words_meta(b"0", b"1", b'"a\\u00adb"'),  # a soft hyphen (a format character)
        _words_meta(b"0", b"1", b'"a\\u0378b"'),  # a code point nobody assigned
        _words_meta(b"0", b"1", b'"a\\u2028b"'),  # a line separator
        _words_meta(b"0", b"1", b'"a\\u2029b"'),  # a paragraph separator
        _words_meta(b"0", b"1", b'"a\\u00a0b"'),  # a no-break space
        _words_meta(b"0", b"1", b'"a\\u3000b"'),  # an ideographic space
        _words_meta(b"0", b"1e9"),  # a huge but finite time: past the end of the song
        _words_meta(b"1e9", b"1e9"),
        _words_meta(b"0", b"600"),  # past the end of a half-second song
    ],
)
def test_words_a_singer_could_not_have_written_are_refused(meta: bytes) -> None:
    path = _put(_wav(meta=meta))

    with pytest.raises(SongRefusedError, match="not in the form"):
        handover.take(str(path))

    assert not path.exists()


def test_old_song_files_left_in_the_folder_are_swept_and_nothing_else() -> None:
    old = _put(_wav(), "song-0123456789abcdef.wav")
    fresh = _put(_wav(), "song-fedcba9876543210.wav")
    other = _put(b"mine", "notes.txt")
    long_ago = time.time() - 3600
    os.utime(old, (long_ago, long_ago))
    os.utime(other, (long_ago, long_ago))

    handover.sweep()

    assert not old.exists()
    assert fresh.exists()  # a song being handed over right now
    assert other.exists()  # not one of ours


def test_sweeping_without_a_folder_does_nothing() -> None:
    assert handover.sweep() == 0


def _aged(path: Path) -> None:
    long_ago = time.time() - 3600
    os.utime(path, (long_ago, long_ago), follow_symlinks=False)


def test_sweeping_counts_what_it_removed_and_says_so(caplog: pytest.LogCaptureFixture) -> None:
    for name in ("song-0123456789abcdef.wav", "song-fedcba9876543210.wav"):
        _aged(_put(_wav(), name))

    with caplog.at_level("INFO", logger=handover.log.name):
        assert handover.sweep() == 2

    assert "2" in caplog.text


def test_sweeping_nothing_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    _folder()

    with caplog.at_level("INFO", logger=handover.log.name):
        assert handover.sweep() == 0

    assert not caplog.records


def test_a_link_left_in_the_folder_is_swept_and_what_it_points_at_stays(tmp_path: Path) -> None:
    target = tmp_path / "keep.txt"
    target.write_bytes(b"mine")
    link = _folder() / "song-0123456789abcdef.wav"
    link.symlink_to(target)
    _aged(link)

    assert handover.sweep() == 1

    assert not link.is_symlink()
    assert target.read_bytes() == b"mine"


def test_an_empty_folder_made_to_look_like_a_song_is_swept() -> None:
    fake = _folder() / "song-0123456789abcdef.wav"
    fake.mkdir()
    _aged(fake)

    assert handover.sweep() == 1

    assert not fake.exists()


def test_what_cannot_be_removed_is_not_counted() -> None:
    fake = _folder() / "song-0123456789abcdef.wav"
    fake.mkdir()
    (fake / "inside").write_bytes(b"x")  # a folder that is not empty cannot be removed
    _aged(fake)

    assert handover.sweep() == 0

    assert (fake / "inside").exists()


def test_a_folder_that_cannot_be_listed_does_not_stop_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _folder()

    def broken(*_args: object, **_kwargs: object) -> list[str]:
        raise OSError(errno.EIO, "input/output error")

    monkeypatch.setattr(handover.os, "listdir", broken)

    assert handover.sweep() == 0


def test_a_folder_that_cannot_be_checked_does_not_stop_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _folder()

    def broken(_fd: int) -> None:
        raise OSError(errno.EIO, "input/output error")

    monkeypatch.setattr(handover, "_check_folder", broken)

    assert handover.sweep() == 0


# --- the songs that wait ---------------------------------------------------------------------


def test_songs_wait_in_the_order_they_came() -> None:
    queue = SongQueue()
    first, second = SONG, replace(SONG, times=2)

    queue.put(first)
    queue.put(second)

    assert queue.waiting
    assert queue.take() == first
    assert queue.take() == second
    assert queue.take() is None
    assert not queue.waiting


def test_only_so_many_songs_wait() -> None:
    queue = SongQueue()
    for _ in range(handover.MAX_WAITING):
        queue.put(SONG)

    with pytest.raises(SongRefusedError, match="waiting already"):
        queue.put(SONG)


def test_a_stop_drops_the_waiting_songs_and_refuses_the_next_part_of_a_request() -> None:
    queue = SongQueue()
    seen = queue.put(SONG)  # the first verse of a request: it learns the count
    queue.put(SONG, seen)  # the second, before any stop: taken

    queue.stop()  # `jarvisctl hush`, a pause or speech over the song

    assert queue.take() is None
    with pytest.raises(SongRefusedError) as stopped:
        queue.put(SONG, seen)  # the third verse of that request
    assert stopped.value.stopped
    assert "stopped the song" in str(stopped.value)
    assert not queue.waiting


def test_a_new_request_may_sing_again_after_a_stop() -> None:
    queue = SongQueue()
    queue.stop()

    queue.put(SONG)  # a request that has seen no count yet is a new one

    assert queue.take() == SONG


def test_a_song_that_waited_too_long_is_dropped() -> None:
    now = [100.0]
    queue = SongQueue(lambda: now[0])
    queue.put(SONG)

    now[0] += handover.WAIT_S + 1

    assert queue.take() is None
    assert not queue.waiting


def test_a_song_is_aged_from_when_the_loop_could_first_play_it() -> None:
    now = [0.0]
    queue = SongQueue(lambda: now[0])
    seen = queue.put(SONG)  # the first verse
    assert queue.take() == SONG  # it plays for a long time: the loop takes nothing meanwhile
    now[0] = 20.0
    queue.put(SONG, seen)  # the next verse is written while the first plays
    now[0] = 90.0  # the first ended just now

    assert queue.take() == SONG


def test_a_song_still_dropped_counts_as_a_stop_and_the_request_is_told() -> None:
    now = [0.0]
    queue = SongQueue(lambda: now[0])
    seen = queue.put(SONG)
    now[0] = handover.WAIT_S + 1  # the owner dictated for a minute: nothing could play

    assert queue.take() is None
    with pytest.raises(SongRefusedError, match="waited too long") as dropped:
        queue.put(SONG, seen)
    assert dropped.value.stopped


class _Audit:
    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, dict[str, object]]] = []

    def record(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))


def test_a_dropped_song_is_audited_with_numbers_only() -> None:
    now = [0.0]
    audit = _Audit()
    queue = SongQueue(lambda: now[0], audit)
    queue.put(SONG)
    queue.put(SONG)
    now[0] = handover.WAIT_S + 4.4

    assert queue.take() is None

    assert audit.events == [("song_dropped", {"songs": 2, "waited_s": handover.WAIT_S + 4.4})]


def test_a_song_that_was_played_is_not_audited_as_dropped() -> None:
    audit = _Audit()
    queue = SongQueue(audit=audit)
    queue.put(SONG)

    assert queue.take() == SONG

    assert not audit.events


def test_whether_the_voice_runs_is_asked_once_in_a_few_seconds() -> None:
    now = [0.0]
    asked: list[int] = []
    running = [True]

    def probe() -> bool:
        asked.append(1)
        return running[0]

    runs = handover.cached(probe, 3.0, lambda: now[0])

    assert runs()
    running[0] = False
    assert runs()  # remembered
    now[0] += 3.5
    assert not runs()
    assert len(asked) == 2
