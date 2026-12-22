"""What Python's video tools work out and start, from the cases the Rust program is held to as well
(`contracts/cases/media.json`, `host-rs/tools-media/tests/cases.rs`)."""

import json
from array import array
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import pytest

from jarvis.operations import OperationError
from jarvis_host.media import download, watch

if TYPE_CHECKING:
    from collections.abc import Callable

FILE: Final = Path(__file__).parent.parent / "contracts" / "cases" / "media.json"
CASES: Final[dict[str, Any]] = json.loads(FILE.read_text("utf-8"))
FOLDER: Final = Path("/work/a")


def _done(case: dict[str, Any], make: Callable[[], object]) -> None:
    """Check that `make` gives what the case says, or fails with its words."""
    if "fails" in case:
        with pytest.raises(OperationError) as caught:
            make()
        assert str(caught.value) == case["fails"]
    else:
        assert make() == case["gives"]


def test_moments_are_written_as_the_cases_say() -> None:
    assert {s: watch.clock(float(s)) for s in CASES["clock"]} == CASES["clock"]
    names = {s: watch.frame_name(float(s)) for s in CASES["frame_names"]}
    assert names == CASES["frame_names"]


@pytest.mark.parametrize("case", CASES["windows"])
def test_a_part_is_chosen_as_the_case_says(case: dict[str, Any]) -> None:
    _done(case, lambda: list(watch.window(case["seconds"], case["start"], case["end"])))


@pytest.mark.parametrize("case", CASES["moments"])
def test_frames_are_spread_as_the_case_says(case: dict[str, Any]) -> None:
    assert watch.frame_times(*case["part"], case["count"]) == case["gives"]


@pytest.mark.parametrize("case", CASES["probes"])
def test_a_video_is_read_as_the_case_says(case: dict[str, Any]) -> None:
    def probed() -> list[object]:
        found = watch.parse_probe(case["said"])
        return [found.duration, found.video, found.audio]

    _done(case, probed)


@pytest.mark.parametrize("case", CASES["lines"])
def test_a_video_is_described_as_the_case_says(case: dict[str, Any]) -> None:
    probe = watch.Probe(case["seconds"], video=True, audio=True)
    facts = watch.parse_facts(case["facts"])

    assert watch.facts_line(facts, probe, case["cuts"], case["site"]) == case["gives"]


@pytest.mark.parametrize("case", CASES["whys"])
def test_a_failed_download_is_explained_as_the_case_says(case: dict[str, Any]) -> None:
    assert download.reason(case["status"], case["said"]) == case["download"]
    assert watch.reason(case["status"], case["said"]) == case["watch"]


@pytest.mark.parametrize("case", CASES["sounds"])
def test_sound_is_cut_where_the_case_says(case: dict[str, Any]) -> None:
    rate = watch.SAMPLE_RATE
    sound = array("h", bytes(2 * int(case["seconds"] * rate)))
    for start, length, level in case["loud"]:
        for index in range(int(start * rate), int((start + length) * rate)):
            sound[index] = level if index % 2 else -level

    cut = [[first, end, watch.quiet(sound[first:end])] for first, end in watch.pieces(sound)]

    assert cut == case["pieces"]


@pytest.mark.parametrize("case", CASES["yt_dlp"])
def test_yt_dlp_is_started_as_the_case_says(case: dict[str, Any]) -> None:
    watched = case["kind"] == "watch"
    longest = watch.MAX_WATCH_S if watched else download.MAX_MEDIA_S
    extra = ("--a", "b") if watched else ()

    command = download.command(case["kind"], FOLDER, longest_s=longest, extra=extra)

    assert command == case["command"]


def test_sandboxes_are_made_as_the_cases_say() -> None:
    shared = CASES["download_sandbox"]  # Python's bridge follows, and in Rust the program's own
    command = download.sandboxed(FOLDER, Path("/run/s"), "unit-1", 3600.0)
    assert command[: len(shared)] == shared
    assert command[len(shared) :][:2] == ["--", download.PYTHON]
    for case in CASES["watch_sandbox"]:
        file = 0 if case["shows"] else None
        command = watch.sandboxed(["/usr/bin/x", "-a"], FOLDER, file, "unit-1", 30.0)
        assert command == case["command"]


def test_ffmpeg_is_started_as_the_cases_say() -> None:
    source = watch.SOURCE_IN
    assert watch.probe_command(source) == CASES["probe_command"]
    for case in CASES["sound_commands"]:
        probe = watch.Probe(600.0, video=case["pictures"], audio=case["sound"])
        assert watch.sound_command(source, probe, *case["part"], FOLDER) == case["command"]
    case = CASES["frames_command"]
    assert watch.frames_command(source, case["moments"], FOLDER) == case["command"]
