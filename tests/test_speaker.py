"""The speaker's queue: sentences in order through one player, spoken over at once on a hush,
failures reported at the wait, and a sentence that sounds like the wake word guarded."""

import contextlib
import os
import signal
import threading
from typing import TYPE_CHECKING, override

import numpy as np
import pytest

from jarvis_host.audio import (
    FRAME,
    LEAD_KEEP_S,
    TAIL_KEEP_S,
    AudioError,
    OwnVoiceCheck,
    Speaker,
    to_16k,
    trim_silence,
)
from jarvis_host.cli.run import WAKE_NAME

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from numpy.typing import NDArray

RATE = 24000
WAIT_S = 5.0


def _sound(level: int, seconds: float = 0.1) -> bytes:
    return np.full(int(RATE * seconds), level, dtype=np.int16).tobytes()


def _voice(text: str) -> tuple[bytes, int]:
    """A distinct, loud sound per text, so the order of what was played can be read back."""
    return _sound(1000 + len(text)), RATE


def _recorder(folder: Path) -> tuple[Callable[[int], list[str]], list[Path]]:
    """A player that writes what it was given to a new file in `folder` per start."""
    files: list[Path] = []

    def player(_rate: int) -> list[str]:
        target = folder / f"played-{len(files)}.raw"
        files.append(target)
        return ["sh", "-c", f"cat > {target}"]

    return player, files


def _endless(pid_file: Path) -> Callable[[int], list[str]]:
    return lambda _rate: ["sh", "-c", f"echo $$ > {pid_file}; cat > /dev/null; exec sleep 600"]


def _stuck(pid_file: Path) -> Callable[[int], list[str]]:
    """A player that takes nothing: once the pipe is full, handing it sound blocks, as with a
    real player that plays at the speed of speech."""
    return lambda _rate: ["sh", "-c", f"echo $$ > {pid_file}; exec sleep 600"]


def _end(pid_file: Path) -> None:
    with contextlib.suppress(OSError, ValueError):
        os.kill(int(pid_file.read_text(encoding="ascii")), signal.SIGKILL)


def _until(condition: Callable[[], bool]) -> None:
    pause = threading.Event()
    for _ in range(int(WAIT_S / 0.005)):
        if condition():
            return
        pause.wait(0.005)
    pytest.fail("a condition never came true")


def test_queued_sentences_play_in_order_through_one_player(tmp_path: Path) -> None:
    player, files = _recorder(tmp_path)
    speaker = Speaker(_voice, player=player)

    for text in ("a", "bb", "ccc"):
        speaker.queue(text)
    speaker.wait()

    assert len(files) == 1
    assert files[0].read_bytes() == _voice("a")[0] + _voice("bb")[0] + _voice("ccc")[0]
    assert not speaker.busy


def test_a_sentence_after_a_pause_gets_a_new_player(tmp_path: Path) -> None:
    player, files = _recorder(tmp_path)
    speaker = Speaker(_voice, player=player, linger_s=0.01)

    speaker.say("a")
    speaker.say("bb")

    assert [f.read_bytes() for f in files] == [_voice("a")[0], _voice("bb")[0]]


def test_a_hush_drops_what_is_queued_and_ends_the_sentence_playing(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    synthesized: list[str] = []

    def voice(text: str) -> tuple[bytes, int]:
        synthesized.append(text)
        return _sound(1000, seconds=2.0), RATE  # more than a pipe holds

    speaker = Speaker(voice, player=_stuck(pid_file))
    try:
        for text in ("first", "second", "third"):
            speaker.queue(text)
        _until(pid_file.exists)
        speaker.hush()
        waited = threading.Thread(target=speaker.wait, daemon=True)
        waited.start()
        waited.join(WAIT_S)

        assert not waited.is_alive()
        assert not speaker.busy
        assert "third" not in synthesized
    finally:
        _end(pid_file)


def test_speech_queued_after_a_hush_is_spoken(tmp_path: Path) -> None:
    player, files = _recorder(tmp_path)
    speaker = Speaker(_voice, player=player)

    speaker.hush()
    speaker.say("again")

    assert files[-1].read_bytes() == _voice("again")[0]


def test_a_failing_voice_is_reported_at_the_wait_and_the_next_sentence_still_plays(
    tmp_path: Path,
) -> None:
    player, files = _recorder(tmp_path)

    def voice(text: str) -> tuple[bytes, int]:
        if text == "bad":
            msg = "voice broke"
            raise RuntimeError(msg)
        return _voice(text)

    speaker = Speaker(voice, player=player)
    with pytest.raises(AudioError, match="voice broke"):
        speaker.say("bad")
    speaker.say("ok")

    assert files[-1].read_bytes() == _voice("ok")[0]


def test_a_sentence_that_sounds_like_the_wake_word_cannot_be_spoken_over(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "pid"
    speaker = Speaker(_voice, player=_endless(pid_file), own_wake=lambda _pcm, _rate, _text: True)
    try:
        assert speaker.interruptible
        speaker.queue("hey jarvis")
        _until(pid_file.exists)
        assert not speaker.interruptible
        speaker.hush()
        _until(lambda: not speaker.busy)
        assert speaker.interruptible
    finally:
        _end(pid_file)


def _timed_voice(text: str) -> tuple[bytes, int]:
    """Half a second for the wake-like sentence, four seconds for any other."""
    return _sound(1000, seconds=0.5 if text == "hey jarvis" else 4.0), RATE


def _wake_like(_pcm: bytes, _rate: int, text: str) -> bool:
    return text == "hey jarvis"


def _taking(pid_file: Path, heard: Path) -> Callable[[int], list[str]]:
    """A player that takes all it is given at once, keeps it in `heard`, and never exits."""
    return lambda _rate: ["sh", "-c", f"echo $$ > {pid_file}; cat > {heard}; exec sleep 600"]


def _guard_at(texts: tuple[str, ...], tmp_path: Path, moments: tuple[float, ...]) -> list[bool]:
    """Queue `texts` at time 0 and return whether the speaker can be spoken over at `moments`."""
    pid_file, heard = tmp_path / "pid", tmp_path / "heard.raw"
    now = [0.0]
    speaker = Speaker(
        _timed_voice, player=_taking(pid_file, heard), own_wake=_wake_like, clock=lambda: now[0]
    )
    try:
        for text in texts:
            speaker.queue(text)
        total = sum(len(_timed_voice(text)[0]) for text in texts)
        _until(lambda: heard.exists() and heard.stat().st_size == total)
        found: list[bool] = []
        for moment in moments:
            now[0] = moment
            found.append(speaker.interruptible)
        return found
    finally:
        speaker.hush()
        _end(pid_file)


def test_the_guard_of_a_wake_like_sentence_ends_with_it_not_with_the_reply(tmp_path: Path) -> None:
    # 0.5 s wake-like sentence, then 4 s of ordinary speech through the same player.
    found = _guard_at(("hey jarvis", "and then a long ordinary one"), tmp_path, (0.2, 1.6, 4.0))

    assert found == [False, True, True]


def test_the_guard_starts_when_the_wake_like_sentence_plays_not_when_it_is_made(
    tmp_path: Path,
) -> None:
    # 4 s of ordinary speech first; the wake-like sentence plays from 4 s to 4.5 s.
    found = _guard_at(("an ordinary first one", "hey jarvis"), tmp_path, (1.0, 4.2, 5.0, 5.6))

    assert found == [True, False, False, True]


def test_ordinary_speech_can_be_spoken_over(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    speaker = Speaker(_voice, player=_endless(pid_file), own_wake=lambda _pcm, _rate, _text: False)
    try:
        speaker.queue("paused")
        _until(pid_file.exists)
        assert speaker.busy
        assert speaker.interruptible
    finally:
        speaker.hush()
        _end(pid_file)


def test_silence_before_the_first_word_and_after_each_sentence_is_trimmed() -> None:
    lead, tail = int(0.5 * RATE), int(0.6 * RATE)
    pcm = np.concatenate([np.zeros(lead), np.full(RATE // 10, 1000), np.zeros(tail)]).astype(
        np.int16
    )

    trimmed = np.frombuffer(
        trim_silence(pcm.tobytes(), RATE, lead_s=LEAD_KEEP_S, tail_s=TAIL_KEEP_S), dtype=np.int16
    )
    kept_lead = np.frombuffer(
        trim_silence(pcm.tobytes(), RATE, lead_s=None, tail_s=TAIL_KEEP_S), dtype=np.int16
    )

    assert trimmed.size == int(LEAD_KEEP_S * RATE) + RATE // 10 + int(TAIL_KEEP_S * RATE)
    assert kept_lead.size == lead + RATE // 10 + int(TAIL_KEEP_S * RATE)
    assert trim_silence(np.zeros(RATE, dtype=np.int16).tobytes(), RATE, lead_s=0, tail_s=0) == b""


class _MarkWake:
    """A wake model that fires on a frame holding the marker level."""

    def __init__(self) -> None:
        super().__init__()
        self.resets = 0

    @staticmethod
    def heard(frame: NDArray[np.int16]) -> bool:
        return bool((frame == 7777).sum() > FRAME // 2)

    def reset(self) -> None:
        self.resets += 1


def test_the_own_voice_check_runs_the_sentence_through_its_own_wake_model() -> None:
    wake = _MarkWake()
    check = OwnVoiceCheck(wake)

    assert check(_sound(7777, seconds=0.5), RATE)
    assert not check(_sound(1000, seconds=0.5), RATE)
    assert wake.resets == 4  # fresh before and after each check, so checks never mix


class _BargeWake(_MarkWake):
    """A wake model that fires only at the lower score a barge-in needs."""

    def __init__(self) -> None:
        super().__init__()
        self.misses_asked = 0

    @staticmethod
    @override
    def heard(frame: NDArray[np.int16]) -> bool:
        return False

    @staticmethod
    def heard_over_speech(frame: NDArray[np.int16]) -> bool:
        return bool((frame == 7777).sum() > FRAME // 2)

    def closest_miss(self) -> str | None:
        self.misses_asked += 1
        return None


def test_the_own_voice_check_holds_a_sentence_to_the_score_a_barge_in_needs() -> None:
    # A sentence that would pass the idle threshold but trigger the lower one while Jarvis
    # speaks would stop its own speech, so it cannot be spoken over.
    wake = _BargeWake()

    assert OwnVoiceCheck(wake)(_sound(7777, seconds=0.5), RATE)
    assert wake.misses_asked == 1  # its own sentence's score is no miss of the owner's


def test_resampling_to_16k_keeps_the_length_in_time() -> None:
    assert to_16k(_sound(1000, seconds=1.0), RATE).size == 16000


def test_a_sentence_being_synthesized_when_hushed_is_never_played(tmp_path: Path) -> None:
    player, files = _recorder(tmp_path)
    started, release = threading.Event(), threading.Event()

    def voice(text: str) -> tuple[bytes, int]:
        started.set()
        release.wait(WAIT_S)
        return _voice(text)

    speaker = Speaker(voice, player=player)
    speaker.queue("slow")
    assert started.wait(WAIT_S)
    speaker.hush()
    release.set()
    speaker.wait()

    assert files == []


def test_a_sentence_right_after_a_hush_gets_a_fresh_player(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    record, files = _recorder(tmp_path)
    starts: list[int] = []

    def player(rate: int) -> list[str]:
        starts.append(rate)
        return _stuck(pid_file)(rate) if len(starts) == 1 else record(rate)

    speaker = Speaker(lambda _t: (_sound(1000, seconds=2.0), RATE), player=player)
    try:
        speaker.queue("first")
        _until(pid_file.exists)
        speaker.hush()
        speaker.say("again")  # within the linger: the hushed player must not be reused

        assert len(starts) == 2
        assert files[-1].read_bytes() == _sound(1000, seconds=2.0)
    finally:
        _end(pid_file)


def test_a_player_that_stops_taking_sound_is_ended_and_reported(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    speaker = Speaker(
        lambda _t: (_sound(1000, seconds=5.0), RATE), player=_stuck(pid_file), grace_s=0.3
    )
    failures: list[BaseException] = []

    def say() -> None:
        try:
            speaker.say("x")
        except AudioError as exc:
            failures.append(exc)

    talking = threading.Thread(target=say, daemon=True)
    try:
        talking.start()
        talking.join(WAIT_S)
        assert not talking.is_alive()
        assert len(failures) == 1
    finally:
        _end(pid_file)


def test_a_failing_own_voice_check_counts_as_wake_like_and_the_sentence_still_plays(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "pid"

    def broken(_pcm: bytes, _rate: int, _text: str) -> bool:
        msg = "wake model broke"
        raise RuntimeError(msg)

    speaker = Speaker(_voice, player=_endless(pid_file), own_wake=broken)
    try:
        speaker.queue("hello")
        _until(pid_file.exists)
        assert not speaker.interruptible
    finally:
        speaker.hush()
        _end(pid_file)


def test_a_sentence_hushed_while_it_is_made_keeps_nobody_waiting(tmp_path: Path) -> None:
    begun, finish = threading.Event(), threading.Event()

    def slow(text: str) -> tuple[bytes, int]:
        begun.set()
        finish.wait(10)
        return _voice(text)

    speaker = Speaker(slow, player=_endless(tmp_path / "pid"))
    try:
        speaker.queue("hello")
        assert begun.wait(10)
        assert speaker.busy
        speaker.hush()
        assert not speaker.busy
        speaker.queue("next")
        assert speaker.busy
    finally:
        speaker.hush()
        finish.set()


def test_a_hushed_speaker_is_not_busy_at_once(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    speaker = Speaker(_voice, player=_endless(pid_file), linger_s=5.0)
    try:
        speaker.queue("hello")
        _until(pid_file.exists)
        _until(lambda: speaker.busy)
        speaker.hush()
        assert not speaker.busy  # the next request need not wait for the old player to close
    finally:
        _end(pid_file)


def test_a_wake_like_sentence_after_a_hush_is_still_guarded(tmp_path: Path) -> None:
    pid_file, first_pid = tmp_path / "pid2", tmp_path / "pid1"
    starts: list[int] = []

    def player(rate: int) -> list[str]:
        starts.append(rate)
        return _stuck(first_pid if len(starts) == 1 else pid_file)(rate)

    speaker = Speaker(
        lambda _t: (_sound(1000, seconds=2.0), RATE),
        player=player,
        own_wake=lambda _pcm, _rate, _text: bool(starts),  # wake-like from the second sentence on
    )
    try:
        speaker.queue("ordinary")
        _until(first_pid.exists)
        speaker.hush()
        speaker.queue("hey jarvis")  # wake-like; the hushed player is closed before the check
        _until(pid_file.exists)
        assert not speaker.interruptible
    finally:
        speaker.hush()
        _end(first_pid)
        _end(pid_file)


def test_a_hush_during_the_own_voice_check_leaves_the_speaker_interruptible(
    tmp_path: Path,
) -> None:
    player, _ = _recorder(tmp_path)
    checking, release = threading.Event(), threading.Event()

    def slow_check(_pcm: bytes, _rate: int, _text: str) -> bool:
        checking.set()
        release.wait(WAIT_S)
        return True

    speaker = Speaker(_voice, player=player, own_wake=slow_check)
    speaker.queue("hey jarvis")
    assert checking.wait(WAIT_S)
    speaker.hush()
    release.set()
    speaker.wait()

    assert speaker.interruptible


def test_a_sound_plays_in_its_place_among_the_sentences_through_the_same_player(
    tmp_path: Path,
) -> None:
    player, files = _recorder(tmp_path)
    synthesized: list[str] = []

    def voice(text: str) -> tuple[bytes, int]:
        synthesized.append(text)
        return _voice(text)

    speaker = Speaker(voice, player=player)
    song = _sound(2000, seconds=0.2)

    speaker.queue("a")
    speaker.queue_sound(song, RATE, ((0.0, 0.2, "la"),))
    speaker.queue("bb")
    speaker.wait()

    assert synthesized == ["a", "bb"]  # the sound is played as it is, never synthesized
    assert len(files) == 1
    assert files[0].read_bytes() == _voice("a")[0] + song + _voice("bb")[0]


def test_each_chunk_of_a_sound_is_checked_with_the_words_sung_in_it(tmp_path: Path) -> None:
    checked: list[str] = []

    def own_wake(_pcm: bytes, _rate: int, text: str) -> bool:
        checked.append(text)
        return False

    player, _files = _recorder(tmp_path)
    speaker = Speaker(_voice, player=player, own_wake=own_wake)

    # Six seconds, in chunks of 0 to 2.5, 1.5 to 5 and 4 to 6 s (each with the second before it).
    lyrics = ((0.5, 1.0, "one"), (2.6, 3.0, "two"), (5.2, 5.6, "three"))
    speaker.queue_sound(_sound(2000, seconds=6.0), RATE, lyrics)
    speaker.wait()

    assert checked == ["one", "two", "three"]


class _NeverHears:
    """A wake model that hears nothing in any sound."""

    @staticmethod
    def heard(frame: NDArray[np.int16]) -> bool:
        return frame.size < 0

    def reset(self) -> None:
        pass


def test_a_song_that_names_the_assistant_once_is_guarded_only_where_it_is_sung(
    tmp_path: Path,
) -> None:
    # An Azure keyword model also wakes on the name alone, so the text check is what guards.
    own_wake = OwnVoiceCheck(_NeverHears(), WAKE_NAME)
    samples = np.full(RATE * 10, 1000, dtype=np.int16)
    lyrics = ((0.5, 1.0, "la"), (3.0, 3.5, "la"), (5.8, 6.2, "Jarvis"), (8.5, 9.0, "la"))
    pid_file, heard = tmp_path / "pid", tmp_path / "heard.raw"
    now = [0.0]
    speaker = Speaker(
        _voice, player=_taking(pid_file, heard), own_wake=own_wake, clock=lambda: now[0]
    )
    try:
        speaker.queue_sound(samples.tobytes(), RATE, lyrics)
        _until(lambda: heard.exists() and heard.stat().st_size == samples.nbytes)
        found: list[bool] = []
        for moment in (1.0, 3.0, 5.0, 6.0, 9.5):
            now[0] = moment
            found.append(speaker.interruptible)
    finally:
        speaker.hush()
        _end(pid_file)

    assert found == [True, True, False, False, True]  # only the chunk from 4 to 7.5 s


def test_a_song_keeps_the_rests_written_at_its_start_and_end(tmp_path: Path) -> None:
    player, files = _recorder(tmp_path)
    speaker = Speaker(_voice, player=player)
    rest = np.zeros(RATE, dtype=np.int16).tobytes()  # a second of silence, from the score
    song = rest + _sound(2000, seconds=0.5) + rest

    speaker.queue_sound(song, RATE, ((1.0, 1.5, "la"),))
    speaker.wait()

    assert files[0].read_bytes() == song


def test_a_hush_ends_a_sound_as_it_ends_speech(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    speaker = Speaker(_voice, player=_stuck(pid_file))
    try:
        speaker.queue_sound(_sound(1000, seconds=2.0), RATE, ((0.0, 2.0, "long"),))
        speaker.queue_sound(_sound(1000, seconds=2.0), RATE, ((0.0, 2.0, "another"),))
        _until(pid_file.exists)
        speaker.hush()
        waited = threading.Thread(target=speaker.wait, daemon=True)
        waited.start()
        waited.join(WAIT_S)

        assert not waited.is_alive()
        assert not speaker.busy
    finally:
        _end(pid_file)


def test_no_sound_is_queued_after_a_stop(tmp_path: Path) -> None:
    player, files = _recorder(tmp_path)
    speaker = Speaker(_voice, player=player)

    speaker.stop()
    speaker.queue_sound(_sound(1000), RATE, ((0.0, 0.1, "la"),))
    speaker.wait()

    assert not files


def test_a_wake_like_stretch_of_a_song_guards_only_that_stretch(tmp_path: Path) -> None:
    # Ten seconds of song with the wake phrase sung at 6.0 to 6.2 s (the one louder stretch).
    samples = np.full(RATE * 10, 1000, dtype=np.int16)
    samples[RATE * 6 : int(RATE * 6.2)] = 5000
    pid_file, heard = tmp_path / "pid", tmp_path / "heard.raw"
    now = [0.0]

    def own_wake(pcm: bytes, _rate: int, _text: str) -> bool:
        return bool((np.frombuffer(pcm, dtype=np.int16) == 5000).any())

    speaker = Speaker(
        _voice, player=_taking(pid_file, heard), own_wake=own_wake, clock=lambda: now[0]
    )
    try:
        speaker.queue_sound(samples.tobytes(), RATE, ((0.0, 1.0, "la"),))
        _until(lambda: heard.exists() and heard.stat().st_size == samples.nbytes)
        found: list[bool] = []
        for moment in (1.0, 3.0, 5.0, 8.0, 9.5):
            now[0] = moment
            found.append(speaker.interruptible)
    finally:
        speaker.hush()
        _end(pid_file)

    assert found == [True, True, False, False, True]


def test_a_wake_phrase_across_two_chunks_of_a_song_is_still_guarded(tmp_path: Path) -> None:
    # The phrase straddles the 2.5 s edge between two chunks; neither half alone sounds like it.
    samples = np.full(RATE * 6, 1000, dtype=np.int16)
    samples[int(RATE * 2.0) : int(RATE * 3.0)] = 5000
    pid_file, heard = tmp_path / "pid", tmp_path / "heard.raw"
    now = [0.0]

    def own_wake(pcm: bytes, _rate: int, _text: str) -> bool:
        return bool((np.frombuffer(pcm, dtype=np.int16) == 5000).sum() >= RATE)  # a whole second

    speaker = Speaker(
        _voice, player=_taking(pid_file, heard), own_wake=own_wake, clock=lambda: now[0]
    )
    try:
        speaker.queue_sound(samples.tobytes(), RATE, ((0.0, 1.0, "la"),))
        _until(lambda: heard.exists() and heard.stat().st_size == samples.nbytes)
        now[0] = 2.2
        guarded = not speaker.interruptible
    finally:
        speaker.hush()
        _end(pid_file)

    assert guarded


def test_a_sound_played_several_times_is_written_each_time_and_checked_once(
    tmp_path: Path,
) -> None:
    checked: list[str] = []

    def own_wake(_pcm: bytes, _rate: int, text: str) -> bool:
        checked.append(text)
        return False

    player, files = _recorder(tmp_path)
    speaker = Speaker(_voice, player=player, own_wake=own_wake)
    song = _sound(2000, seconds=6.0)
    lyrics = ((0.5, 1.0, "one"), (2.6, 3.0, "two"), (5.2, 5.6, "three"))

    speaker.queue_sound(song, RATE, lyrics, times=3)
    speaker.wait()

    assert files[0].read_bytes() == song * 3
    # One pass in chunks, then the seam where its end runs into its start.
    assert checked == ["one", "two", "three", "three one"]


def test_a_wake_like_stretch_of_a_repeated_song_is_guarded_in_every_pass(tmp_path: Path) -> None:
    samples = np.full(RATE * 10, 1000, dtype=np.int16)
    samples[RATE * 6 : int(RATE * 6.2)] = 5000
    pid_file, heard = tmp_path / "pid", tmp_path / "heard.raw"
    now = [0.0]

    def own_wake(pcm: bytes, _rate: int, _text: str) -> bool:
        return bool((np.frombuffer(pcm, dtype=np.int16) == 5000).any())

    speaker = Speaker(
        _voice, player=_taking(pid_file, heard), own_wake=own_wake, clock=lambda: now[0]
    )
    try:
        speaker.queue_sound(samples.tobytes(), RATE, ((0.0, 1.0, "la"),), times=2)
        _until(lambda: heard.exists() and heard.stat().st_size == 2 * samples.nbytes)
        found: list[bool] = []
        for moment in (3.0, 5.0, 9.5, 13.0, 15.0, 19.5):
            now[0] = moment
            found.append(speaker.interruptible)
    finally:
        speaker.hush()
        _end(pid_file)

    assert found == [True, False, True, True, False, True]


def test_a_hush_ends_a_repeated_sound_before_its_other_passes(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    speaker = Speaker(_voice, player=_stuck(pid_file))
    try:
        speaker.queue_sound(_sound(1000, seconds=2.0), RATE, ((0.0, 2.0, "long"),), times=50)
        _until(pid_file.exists)
        speaker.hush()
        waited = threading.Thread(target=speaker.wait, daemon=True)
        waited.start()
        waited.join(WAIT_S)

        assert not waited.is_alive()
        assert not speaker.busy
    finally:
        _end(pid_file)


def test_a_sound_with_nothing_in_it_is_checked_without_an_error(tmp_path: Path) -> None:
    speaker = Speaker(_voice, player=_taking(tmp_path / "pid", tmp_path / "heard.raw"))
    try:
        spans = speaker._song_spans(b"", RATE, (), 0)
    finally:
        speaker.hush()

    assert spans == []


class _Clock:
    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _stuck_then_recorded(
    pid_file: Path, folder: Path, take: int = 0
) -> tuple[Callable[[int], list[str]], list[Path]]:
    """A player that the first time it starts takes `take` bytes, marks `<pid_file>.got`, then
    takes nothing more; after that, a player that records what it is given."""
    record, files = _recorder(folder)
    started = [0]

    def stuck_after(_rate: int) -> list[str]:
        taken = f"head -c {take} > /dev/null; touch {pid_file}.got; " if take else ""
        return ["sh", "-c", f"echo $$ > {pid_file}; {taken}exec sleep 600"]

    def player(rate: int) -> list[str]:
        started[0] += 1
        return stuck_after(rate) if started[0] == 1 else record(rate)

    return player, files


def _held(
    seconds: float, *, at: float, tmp_path: Path, second_s: float = 0.2
) -> tuple[Speaker, list[Path], Path]:
    """A speaker held `at` seconds into sentences of `seconds` and `second_s`."""
    pid_file = tmp_path / "pid"
    # The speaker hands a sentence to the player before writing it, so once the player has taken
    # every sentence that has begun by `at`, a hold finds them handed over: without that wait, on
    # a slow runner the hold came first and none was heard yet.
    begun = len(_sound(1000 + len("first"), seconds))
    if seconds <= at:
        begun += len(_sound(1000 + len("second"), second_s))
    player, files = _stuck_then_recorded(pid_file, tmp_path, take=begun)
    clock = _Clock()
    lengths = {"first": seconds, "second": second_s, "third": 0.3}
    speaker = Speaker(
        lambda text: (_sound(1000 + len(text), lengths[text]), RATE), player=player, clock=clock
    )
    speaker.queue("first", track_reply=True)
    speaker.queue("second", track_reply=True)
    _until(pid_file.exists)
    _until(pid_file.with_name(pid_file.name + ".got").exists)
    clock.now = at
    speaker.hold()
    return speaker, files, pid_file


def test_a_hold_stops_the_playing_and_resume_says_the_cut_sentence_again(tmp_path: Path) -> None:
    speaker, files, pid_file = _held(2.0, at=0.5, tmp_path=tmp_path)
    try:
        speaker.queue("third")  # written on while the owner was heard
        speaker.resume()
        speaker.wait()

        assert files[0].read_bytes() == b"".join(
            _sound(1000 + len(text), seconds)
            for text, seconds in (("first", 2.0), ("second", 0.2), ("third", 0.3))
        )
        assert not speaker.busy
    finally:
        _end(pid_file)


def test_a_held_speaker_is_busy_and_plays_nothing_until_it_resumes(tmp_path: Path) -> None:
    speaker, files, pid_file = _held(2.0, at=0.5, tmp_path=tmp_path)
    try:
        waited = threading.Thread(target=speaker.wait, daemon=True)
        waited.start()
        waited.join(0.2)

        assert speaker.busy
        assert waited.is_alive()
        assert files == []  # no player was started for what was kept
        speaker.resume()
        waited.join(WAIT_S)
        assert not waited.is_alive()
    finally:
        _end(pid_file)


def test_a_sentence_heard_before_the_hold_is_not_said_again(tmp_path: Path) -> None:
    speaker, files, pid_file = _held(0.1, at=0.5, tmp_path=tmp_path, second_s=2.0)
    try:
        speaker.resume()
        speaker.wait()

        assert files[0].read_bytes() == _sound(1000 + len("second"), 2.0)
    finally:
        _end(pid_file)


def test_a_hush_ends_a_hold_and_drops_what_it_kept(tmp_path: Path) -> None:
    speaker, files, pid_file = _held(2.0, at=0.5, tmp_path=tmp_path)
    try:
        speaker.hush()
        speaker.wait()
        speaker.resume()  # nothing is held any more

        assert not speaker.busy
        assert files == []
    finally:
        _end(pid_file)


def test_a_held_song_goes_on_from_where_it_stopped(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    player, files = _stuck_then_recorded(pid_file, tmp_path)
    clock = _Clock()
    song = np.arange(3 * RATE, dtype=np.int16).tobytes()  # every sample tells its place
    speaker = Speaker(_voice, player=player, clock=clock)
    try:
        speaker.queue_sound(song, RATE, times=2)
        _until(pid_file.exists)
        clock.now = 4.0  # a second into the second pass
        speaker.hold()
        speaker.resume()
        speaker.wait()

        assert files[0].read_bytes() == song[2 * RATE :]
    finally:
        _end(pid_file)


def test_a_song_not_yet_begun_when_held_plays_whole_after_the_resume(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    player, files = _stuck_then_recorded(pid_file, tmp_path)
    clock = _Clock()
    song = np.arange(3 * RATE, dtype=np.int16).tobytes()
    speaker = Speaker(lambda _text: (_sound(1000, 0.1), RATE), player=player, clock=clock)
    try:
        speaker.queue("first")  # fits the pipe: the song is handed to the player behind it
        speaker.queue_sound(song, RATE, times=2)
        _until(pid_file.exists)
        clock.now = 0.05  # still in the first sentence
        speaker.hold()
        speaker.resume()
        speaker.wait()

        played = files[0].read_bytes()
        assert len(played) == len(_sound(1000, 0.1) + song + song)
        assert played == _sound(1000, 0.1) + song + song
    finally:
        _end(pid_file)


def test_the_sentences_heard_are_those_that_began_before_a_hush(tmp_path: Path) -> None:
    speaker, _files, pid_file = _held(0.1, at=0.5, tmp_path=tmp_path, second_s=2.0)
    try:
        speaker.queue("third")
        speaker.hush()  # the owner's request came: the second sentence was cut

        assert speaker.take_heard() == ["first", "second"]
        assert speaker.take_heard() == []  # each is given out once
    finally:
        _end(pid_file)


def test_a_sentence_said_again_after_a_resume_is_heard_once(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    player, _files = _stuck_then_recorded(pid_file, tmp_path)
    clock = _Clock()
    speaker = Speaker(
        lambda text: (_sound(1000 + len(text), 2.0 if text == "first" else 0.2), RATE),
        player=player,
        clock=clock,
    )
    try:
        speaker.queue("first", track_reply=True)
        speaker.queue("second", track_reply=True)
        _until(pid_file.exists)
        clock.now = 0.5
        speaker.hold()
        speaker.resume()
        speaker.wait()
        clock.now = 100.0  # all of it has played

        assert speaker.take_heard() == ["first", "second"]
    finally:
        _end(pid_file)


def test_a_sentence_handed_to_the_player_but_not_begun_is_not_heard(tmp_path: Path) -> None:
    player, _files = _recorder(tmp_path)
    clock = _Clock()
    speaker = Speaker(_voice, player=player, clock=clock)

    speaker.queue("a", track_reply=True)
    speaker.queue("bb", track_reply=True)
    speaker.wait()

    assert speaker.take_heard() == ["a"]  # on this clock the second has yet to begin


def test_a_sentence_told_to_follow_a_cue_is_made_meanwhile_and_plays_after_it(
    tmp_path: Path,
) -> None:
    player, files = _recorder(tmp_path)
    made, cue_over = threading.Event(), threading.Event()

    def voice(text: str) -> tuple[bytes, int]:
        made.set()
        return _voice(text)

    speaker = Speaker(voice, player=player)
    speaker.queue("after the cue", after=lambda: cue_over.wait(WAIT_S))

    assert made.wait(WAIT_S)  # made while the cue still plays ...
    pause = threading.Event()
    pause.wait(0.05)
    assert files == []  # ... and not played before it ends
    cue_over.set()
    speaker.wait()

    assert [f.read_bytes() for f in files] == [_voice("after the cue")[0]]


def _padded(text: str) -> tuple[bytes, int]:
    """A voice that pads each sentence with half a second of silence before it, as Kokoro does."""
    return _sound(0, seconds=0.5) + _voice(text)[0], RATE


def test_the_player_starts_while_the_first_sentence_is_made(tmp_path: Path) -> None:
    player, files = _recorder(tmp_path)
    making, made = threading.Event(), threading.Event()

    def voice(text: str) -> tuple[bytes, int]:
        if text == "slow":
            making.set()
            made.wait(2 * WAIT_S)  # past `_until`'s own wait: the player must start meanwhile
        return _padded(text)

    speaker = Speaker(voice, player=player)
    speaker.render("a line made ahead")  # the voice's rate is known from here
    speaker.queue("slow")

    assert making.wait(WAIT_S)
    _until(lambda: len(files) == 1)  # the player started before the sentence was made
    made.set()
    speaker.wait()

    # Still the player's first sentence: its leading silence is cut as before.
    expected = trim_silence(_padded("slow")[0], RATE, lead_s=LEAD_KEEP_S, tail_s=TAIL_KEEP_S)
    assert files[0].read_bytes() == expected


def test_a_voice_at_another_rate_gets_a_player_at_that_rate(tmp_path: Path) -> None:
    record, files = _recorder(tmp_path)
    rates: list[int] = []

    def player(rate: int) -> list[str]:
        rates.append(rate)
        return record(rate)

    speaker = Speaker(_voice, player=player, linger_s=0.01)
    speaker.say("at the first rate")
    speaker.set_synthesizer(lambda text: (_voice(text)[0], RATE // 2))
    speaker.say("at the second")

    assert rates == [RATE, RATE, RATE // 2]  # the one started ahead is not used
    assert files[1].read_bytes() == b""
    assert files[2].read_bytes() == _voice("at the second")[0]


def test_a_new_player_starts_its_sound_now_not_where_the_last_one_ended(tmp_path: Path) -> None:
    # The last player took its sound at once and was closed; its two seconds are no longer
    # ahead of anything, so the next sentence, on a player of its own, starts at once.
    player, files = _recorder(tmp_path)
    speaker = Speaker(
        lambda _text: (_sound(1000, seconds=2.0), RATE),
        player=player,
        linger_s=0.01,
        clock=lambda: 0.0,
    )
    speaker.say("first")
    speaker.take_first_audio()
    speaker.say("second")

    assert len(files) == 2
    assert speaker.take_first_audio() == pytest.approx(0.0)
