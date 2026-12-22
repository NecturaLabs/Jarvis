"""The old reader of the settings checks the new one: what the logs then say, and never a value."""

import json
import logging
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from jarvis import config, paths
from jarvis_host import hostprogram, settingscheck

SECRET = "a-name-nobody-may-read-in-a-log"

type Answer = Callable[[object], None]


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.toml"
    monkeypatch.setattr(paths, "config_file", lambda: path)
    return path


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Answer:
    """Let a made-up program answer; a text is printed as it is."""
    built = tmp_path / "jarvis-ctl"
    monkeypatch.setattr(settingscheck, "BUILT", built)
    monkeypatch.setattr(hostprogram, "problem", lambda *_: "")

    def answers(answer: object) -> None:
        said = answer if isinstance(answer, str) else json.dumps(answer)
        built.write_text(
            f"#!{sys.executable}\nimport sys\n"
            "assert sys.argv[1:] == ['settings', 'check'] and sys.stdin.read()\n"
            f"print({said!r})\n",
            encoding="utf-8",
        )
        built.chmod(0o700)

    return answers


def _values(text: str) -> dict[str, dict[str, object]]:
    return config.parse(text, Path("config.toml")).model_dump(mode="json")


def _events(caplog: pytest.LogCaptureFixture) -> list[tuple[str, dict[str, object]]]:
    kept = [record for record in caplog.records if hasattr(record, "event")]
    return [(record.__dict__["event"], record.__dict__["fields"]) for record in kept]


def test_a_file_both_read_alike_gives_one_line(
    config_file: Path, program: Answer, caplog: pytest.LogCaptureFixture
) -> None:
    text = f'[owner]\nname = "{SECRET}"\n[agent]\nmemory_idle_s = inf\n'
    config_file.write_text(text, encoding="utf-8")
    values = _values(text)
    values["agent"]["memory_idle_s"] = None  # as JSON has it
    values["agent"]["max_seconds"] = 90  # and a whole number for 90.0
    program({"values": values, "found": 4, "notes": []})

    with caplog.at_level(logging.INFO):
        settingscheck.compare_readers()

    [(name, fields)] = _events(caplog)
    assert name == "settings.compared"
    assert (fields["outcome"], fields["differing"]) == ("ok", 0)


def test_a_difference_is_told_by_its_key_and_never_by_its_value(
    config_file: Path, program: Answer, caplog: pytest.LogCaptureFixture
) -> None:
    text = (
        f'[owner]\nname = "{SECRET}"\n'
        f'[apps.programs.{SECRET}]\ncommand = ["{SECRET}"]\nwindow = "x"\n'
    )
    config_file.write_text(text, encoding="utf-8")
    values = _values(text)
    values["owner"]["name"] = f"{SECRET}-2"
    values["apps"]["programs"] = {}
    values["clock"]["twelve_hour"] = 1
    del values["sing"]["device"]
    program({"values": values, "found": 4, "notes": []})

    with caplog.at_level(logging.INFO):
        settingscheck.compare_readers()

    told = [fields for name, fields in _events(caplog) if name == "settings.differed"]
    keys = ["apps.programs", "clock.twelve_hour", "owner.name", "sing.device"]
    assert told == [{"key": key, "what": "value"} for key in keys]
    assert SECRET not in "".join(str(record.__dict__) for record in caplog.records)


def test_a_file_the_new_reader_refuses_is_told_by_the_keys_it_names(
    config_file: Path, program: Answer, caplog: pytest.LogCaptureFixture
) -> None:
    config_file.write_text("[sing]\ndevice = 1\n", encoding="utf-8")
    program({"refused": f"1 validation error: {SECRET}", "keys": ["audio.rvc.voices.*.model"]})

    with caplog.at_level(logging.INFO):
        settingscheck.compare_readers()

    assert _events(caplog)[0] == (
        "settings.differed",
        {"key": "audio.rvc.voices.*.model", "what": "refused"},
    )
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "answer",
    ["not JSON", "{}", "[]", '{"values": []}', '{"refused": "x", "keys": 1}', "[" * 200000],
)
def test_a_program_that_fails_stops_nothing(
    config_file: Path, program: Answer, caplog: pytest.LogCaptureFixture, answer: str
) -> None:
    config_file.write_text("[sing]\ndevice = 1\n", encoding="utf-8")
    program(answer)

    with caplog.at_level(logging.INFO):
        settingscheck.compare_readers()

    [(name, fields)] = _events(caplog)
    assert (name, fields["outcome"]) == ("settings.compared", "failed")


def test_without_the_program_python_reads_alone(
    config_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config_file.write_text("[sing]\ndevice = 1\n", encoding="utf-8")
    monkeypatch.setattr(settingscheck, "BUILT", tmp_path / "nothing")

    with caplog.at_level(logging.INFO):
        settingscheck.compare_readers()

    assert _events(caplog) == [("settings.compared", {"outcome": "failed", "error": "no-program"})]


def test_a_missing_file_is_left_to_who_needs_it(
    config_file: Path, program: Answer, caplog: pytest.LogCaptureFixture
) -> None:
    program("")
    settingscheck.compare_readers()

    assert not config_file.exists()
    assert _events(caplog) == []


def test_a_file_only_the_new_reader_takes_is_told(
    config_file: Path, program: Answer, caplog: pytest.LogCaptureFixture
) -> None:
    config_file.write_text("[sing]\ndevice = 99\n", encoding="utf-8")
    program({"values": _values(""), "found": 4, "notes": []})

    with caplog.at_level(logging.INFO):
        settingscheck.compare_readers()

    assert _events(caplog)[0] == ("settings.differed", {"key": "file", "what": "accepted"})


@pytest.mark.parametrize("text", ["[sing]\ndevice = 99\n", "a = " + "[" * 100000])
def test_a_file_both_refuse_is_no_difference(
    config_file: Path, program: Answer, caplog: pytest.LogCaptureFixture, text: str
) -> None:
    config_file.write_text(text, encoding="utf-8")
    program({"refused": "1 validation error", "keys": ["sing.device"]})

    with caplog.at_level(logging.INFO):
        settingscheck.compare_readers()

    [(name, fields)] = _events(caplog)
    assert (name, fields["outcome"], fields["differing"]) == ("settings.compared", "ok", 0)
