"""The `jarvis` command, run against a throw-away home: never the owner's config or services."""

import contextlib
import hashlib
import io
import json
import logging
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
import types
import wave
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, Self, cast
from zipfile import ZipFile

import numpy as np
import pytest
from strata_fixture import engine_run_config, install_engine

from jarvis import (
    __version__,
    acpstore,
    app,
    cli,
    config,
    control,
    models,
    modes,
    mutes,
    paths,
    pluginsync,
    privacy,
    services,
    update,
    voices,
)
from jarvis import audio as audio_module
from jarvis import voice as voice_module
from jarvis.agent import Hooks, Progress
from jarvis.askowner import Questions
from jarvis.audit import AuditLog
from jarvis.chat.app import ChatApp
from jarvis.chat.archive import ChatArchive
from jarvis.cli import common as cli_common
from jarvis.cli import data as cli_data
from jarvis.cli import doctor as cli_doctor
from jarvis.cli import entry as cli_entry
from jarvis.cli import frontends as cli_frontends
from jarvis.cli import lifecycle as cli_lifecycle
from jarvis.cli import main
from jarvis.cli import run as cli_run
from jarvis.cli import settings as cli_settings
from jarvis.cli import setup as cli_setup
from jarvis.cli import shared as cli_shared
from jarvis.cli import speech as cli_speech
from jarvis.cli import status as cli_status
from jarvis.cli import units as cli_units
from jarvis.cliout import strip
from jarvis.logview import LogView, format_entry
from jarvis.memory import Conversation, Turn
from jarvis.operations import OperationError, request_scope, validate_args
from jarvis.pc.hearing import Listening, PcAudioAuthority, saved_authority
from jarvis.secretfile import ensure_api_key, write_private, write_private_json
from jarvis.services import strata_profile_file
from jarvis.spotify.auth import SCOPES
from jarvis.todos import TodoList
from jarvis.voice import PcListener
from jarvis.wakeclips import WakeClips

if TYPE_CHECKING:
    import argparse
    from collections.abc import Generator

    from numpy.typing import NDArray

    from jarvis.agent import Agent
    from jarvis.audio import Converter


real_systemctl = cli_units.systemctl


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every XDG folder at `tmp_path` and stand in for systemd."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

    def inactive(_unit: str) -> str:
        return "inactive"

    def systemctl(*_args: str) -> int:
        return 0

    monkeypatch.setattr(cli_data, "unit_state", inactive)
    monkeypatch.setattr(cli_status, "unit_state", inactive)
    monkeypatch.setattr(cli_lifecycle, "unit_state", inactive)
    monkeypatch.setattr(cli_units, "unit_state", inactive)
    monkeypatch.setattr(cli_lifecycle, "systemctl", systemctl)
    monkeypatch.setattr(cli_units, "systemctl", systemctl)
    return tmp_path


pytestmark = pytest.mark.usefixtures("home", "voxtype_lists_no_models")


@pytest.fixture
def logger_levels() -> Iterator[None]:
    """Put back the levels `cli.setup_logging` sets, for the tests after this one."""
    names = ("", *cli.QUIET_LIBRARIES)
    before = {name: logging.getLogger(name).level for name in names}
    yield
    for name, level in before.items():
        logging.getLogger(name).setLevel(level)


@pytest.mark.usefixtures("logger_levels")
def test_the_service_logs_at_info_and_hides_library_request_traces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JARVIS_LOG_LEVEL", raising=False)

    cli.setup_logging()

    assert logging.getLogger().level == logging.INFO
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    assert not logging.getLogger("livekit.wakeword.model").isEnabledFor(logging.INFO)
    assert logging.getLogger("httpx").isEnabledFor(logging.WARNING)
    assert logging.getLogger("jarvis.voice").isEnabledFor(logging.INFO)
    assert not logging.getLogger("jarvis.voice").isEnabledFor(logging.DEBUG)


@pytest.mark.usefixtures("logger_levels")
@pytest.mark.parametrize(
    ("value", "level"),
    [("debug", logging.DEBUG), ("WARNING", logging.WARNING), ("loud", logging.INFO)],
)
def test_jarvis_log_level_sets_the_service_s_level_and_a_wrong_one_keeps_info(
    monkeypatch: pytest.MonkeyPatch, value: str, level: int
) -> None:
    monkeypatch.setenv("JARVIS_LOG_LEVEL", value)

    cli.setup_logging()

    assert logging.getLogger().level == level
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


def test_version_prints_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])

    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"jarvis {__version__}"


def test_no_arguments_exits_cleanly(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert "Jarvis is not running" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("args", "terminal", "no_colour"),
    [(["logs"], False, False), ([], True, False), (["logs"], True, True)],
)
def test_live_log_formats_both_services_and_hides_successful_probes(
    args: list[str],
    terminal: bool,
    no_colour: bool,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamp = 1_760_000_000
    jarvis = {"__REALTIME_TIMESTAMP": str(timestamp * 1_000_000), "PRIORITY": "6"}
    jarvis["_SYSTEMD_USER_UNIT"] = services.JARVIS_UNIT
    probe = 'INFO httpx: HTTP Request: GET http://localhost/v1/models "HTTP/1.1 '
    warning = b"WARNING jarvis.voice: \x1b[31mCapture ended\x1b[0m\n  Detail\x00"
    entries = [
        jarvis | {"MESSAGE": probe + '200 OK"'},
        jarvis | {"MESSAGE": probe + '503 Service Unavailable"'},
        jarvis | {"MESSAGE": list(warning)},
        jarvis | {"_SYSTEMD_USER_UNIT": services.STRATA_UNIT, "MESSAGE": "[strata] Model ready"},
        jarvis
        | {
            "_SYSTEMD_USER_UNIT": "init.scope",
            "USER_UNIT": services.JARVIS_UNIT,
            "MESSAGE": "Started",
        },
    ]
    payload = "\n".join(json.dumps(entry) for entry in entries)
    popen = subprocess.Popen
    called: list[str] = []

    def fake_journal(
        command: list[str], *, stdout: int | None, encoding: str
    ) -> subprocess.Popen[str]:
        called.extend(command)
        return popen(
            [sys.executable, "-c", "import sys; print(sys.argv[1])", payload],
            stdout=stdout,
            encoding=encoding,
        )

    def active(_unit: str) -> str:
        return "active"

    def fake_strata(_cfg: config.Config) -> SimpleNamespace:
        return SimpleNamespace(status=lambda: None)

    monkeypatch.setattr(subprocess, "Popen", fake_journal)
    monkeypatch.setattr(cli_status, "unit_state", active)
    monkeypatch.setattr(cli_status, "strata_client", fake_strata)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    if no_colour:
        monkeypatch.setenv("NO_COLOR", "1")

    assert main(args) == 0
    output = capfd.readouterr()
    plain = strip(output.out)
    local_time = datetime.fromtimestamp(timestamp, UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    assert plain.count(local_time) == 4
    assert "200 OK" not in plain
    assert "503 Service Unavailable" in plain
    assert "Jarvis  WARN   [voice] Capture ended" in plain
    warning_line = next(line for line in plain.splitlines() if "Capture ended" in line)
    assert "\n" + " " * (warning_line.index("Capture ended") + 2) + "Detail�" in plain
    assert "Strata  INFO   Model ready" in plain
    assert "Jarvis  INFO   [systemd] Started" in plain
    assert ("\x1b[" in output.out) is (terminal and not no_colour)
    assert called[:2] == ["journalctl", "--user"]
    assert "-f" in called
    assert not output.err


def test_a_traceback_split_over_journal_lines_shows_as_an_error_to_its_end() -> None:
    def entry(message: str) -> str:
        unit = {"_SYSTEMD_USER_UNIT": services.JARVIS_UNIT, "PRIORITY": "6"}
        return json.dumps(unit | {"MESSAGE": message})

    view = LogView(colour=False)
    lines = [
        view.format(entry(message))
        for message in (
            "INFO jarvis.voice: listening for the wake word",
            "Traceback (most recent call last):",
            '  File "jarvis", line 10, in <module>',
            "RuntimeError: the microphone is gone",
            "ERROR jarvis.agent: the model call failed",
            "  detail of that error",
            "INFO jarvis.voice: resumed: listening for the wake word",
            "a line of its own",
        )
    ]

    levels = [line.split()[1] if line else None for line in lines]
    assert levels == ["INFO", "ERROR", "ERROR", "ERROR", "ERROR", "ERROR", "INFO", "INFO"]


def test_live_log_uses_the_local_offset_at_the_time_of_each_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        with monkeypatch.context() as environment:
            environment.setenv("TZ", "CET-1CEST,M3.5.0,M10.5.0/3")
            time.tzset()
            winter = int(datetime(2025, 1, 1, 12, tzinfo=UTC).timestamp())
            summer = int(datetime(2025, 7, 1, 12, tzinfo=UTC).timestamp())
            for instant, local in [
                (winter, "2025-01-01 13:00:00"),
                (summer, "2025-07-01 14:00:00"),
            ]:
                entry = json.dumps(
                    {"__REALTIME_TIMESTAMP": str(instant * 1_000_000), "MESSAGE": "Model ready"}
                )
                line = format_entry(entry, colour=False)
                assert line is not None
                assert line.startswith(local)
    finally:
        time.tzset()


def _archive_wav(path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0\0")
    path.chmod(0o600)


def test_archive_keeps_chat_and_voice_transcripts_and_both_speakers_recordings(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = paths.state_dir()
    audit = AuditLog(state / "audit.jsonl.1", tags={"via": "voice"})
    audit.record("request", origin="owner_speech", text="First voice request")
    audit = AuditLog(paths.audit_file(), tags={"via": "voice"})
    audit.record("reply", text="First voice reply")
    audit.record("memory_expired")
    audit.record("request", origin="pc_audio", text="From a call")
    audit.record("reply", text="", stopped=True)
    archive = ChatArchive(state / "chat-archive", keep=2)
    archive.record({"event": "request", "text": "A typed request"})
    archive.record({"event": "reply", "text": "A typed reply"})
    archive.save(Conversation(1000))
    write_private(state / "unrelated.json", "do not include")
    microphone = home / "microphone"
    _archive_wav(microphone / "utterance-100.wav")
    _archive_wav(state / "recordings" / "output-200.wav")
    destination = home / "archive.zip"

    assert main(["archive", str(destination), "--input-recordings", str(microphone)]) == 0

    assert destination.stat().st_mode & 0o777 == 0o600
    assert "3 transcripts" in capsys.readouterr().out
    with ZipFile(destination) as saved:
        assert "First voice request" in saved.read("transcripts/voice-001.txt").decode()
        assert "First voice reply" in saved.read("transcripts/voice-001.txt").decode()
        assert "PC audio: From a call" in saved.read("transcripts/voice-002.txt").decode()
        assert "[stopped]" in saved.read("transcripts/voice-002.txt").decode()
        assert "A typed reply" in saved.read(f"transcripts/chat-{archive.current}.txt").decode()
        assert (
            saved.read("audio/user/utterance-100.wav")
            == (microphone / "utterance-100.wav").read_bytes()
        )
        assert (
            saved.read("audio/jarvis/output-200.wav")
            == (state / "recordings" / "output-200.wav").read_bytes()
        )
        assert all("unrelated" not in name for name in saved.namelist())


def test_archive_holds_no_token_from_a_request_reply_or_chat_log(home: Path) -> None:
    token = "xoxb-1234567890-0987654321-AbCdEfGhIjKl"
    state = paths.state_dir()
    audit = AuditLog(paths.audit_file(), tags={"via": "voice"})
    audit.record("request", origin="owner_speech", text=f"my token is {token}")
    audit.record("reply", text=f"Your token is {token}.")
    chat = AuditLog(None)  # the chat window archives the events it reads back from the log
    chat.record("request", text=f"is {token} still valid?")
    archive = ChatArchive(state / "chat-archive", keep=2)
    for entry in chat.events:
        archive.record(entry)
    archive.save(Conversation(1000))
    destination = home / "archive.zip"

    assert main(["archive", str(destination)]) == 0

    with ZipFile(destination) as saved:
        everything = b"".join(saved.read(name) for name in saved.namelist())
    assert b"Your token is xoxb-1[redacted]" in everything
    assert token.encode() not in everything


def test_archive_preserves_an_existing_destination(home: Path) -> None:
    destination = home / "archive.zip"
    destination.write_text("existing file", encoding="utf-8")

    assert main(["archive", str(destination)]) == 2
    assert destination.read_text(encoding="utf-8") == "existing file"


def test_archive_points_to_available_wavs_from_the_correct_voice_session(home: Path) -> None:
    state = paths.state_dir()
    audit = AuditLog(paths.audit_file(), tags={"via": "voice"})
    audit.record("request", text="Older voice session")
    audit.record("reply", text="Older reply")
    audit.record("memory_expired")
    audit.record("request", text="A new voice request", input_recording="utterance-100.wav")
    audit.record("reply", text="A new reply")
    audit.record("recording_saved", speaker="jarvis", filename="output-200.wav")
    audit.record("recording_saved", speaker="jarvis", filename="output-300.wav")
    microphone = home / "microphone"
    _archive_wav(microphone / "utterance-100.wav")
    _archive_wav(state / "recordings" / "output-200.wav")
    destination = home / "archive.zip"

    assert main(["archive", str(destination), "--input-recordings", str(microphone)]) == 0

    with ZipFile(destination) as saved:
        first = saved.read("transcripts/voice-001.txt").decode()
        second = saved.read("transcripts/voice-002.txt").decode()
        assert "../audio/" not in first
        assert "A new voice request\nOwner WAV: ../audio/user/utterance-100.wav" in second
        assert "Jarvis WAV saved: ../audio/jarvis/output-200.wav" in second
        assert "output-300.wav" not in second


def test_archive_refuses_a_recording_symlink_without_publishing_a_partial_zip(home: Path) -> None:
    wav = home / "elsewhere.wav"
    _archive_wav(wav)
    folder = paths.state_dir() / "recordings"
    folder.mkdir(parents=True)
    (folder / "output-100.wav").symlink_to(wav)
    destination = home / "archive.zip"

    assert main(["archive", str(destination)]) == 1

    assert not destination.exists()
    assert not list(home.glob(".jarvis-archive-*"))


def test_archive_keeps_only_retained_typed_sessions_and_labels_scheduled_requests(
    home: Path,
) -> None:
    state = paths.state_dir()
    retained = "jarvis-012345abcdef"
    write_private_json(state / "acp-sessions" / f"{retained}.json", {"model": "normal"})
    audit = AuditLog(paths.audit_file())
    audit.record("request", via="acp", session=retained, text="Retained ACP request")
    audit.record("reply", via="acp", session=retained, text="Retained ACP reply")
    audit.record("request", via="acp", session="jarvis-111111111111", text="Forgotten ACP request")
    audit.record("request", via="chat", session="forgotten", text="Forgotten chat request")
    audit.record("schedule_due", via="voice", action="do")
    audit.record("memory_expired", via="voice")
    audit.record("request", via="voice", text="Scheduled task")
    audit.record("reply", via="voice", text="Scheduled result")
    audit.record("request", via="voice", text="Ordinary turn")
    destination = home / "archive.zip"

    assert main(["archive", str(destination)]) == 0

    with ZipFile(destination) as saved:
        assert set(saved.namelist()) == {
            "README.txt",
            f"transcripts/acp-{retained}.txt",
            "transcripts/voice-001.txt",
        }
        assert (
            "Jarvis: Retained ACP reply" in saved.read(f"transcripts/acp-{retained}.txt").decode()
        )
        spoken = saved.read("transcripts/voice-001.txt").decode()
        assert "Scheduled request: Scheduled task" in spoken
        assert "Owner: Ordinary turn" in spoken


def test_archive_keeps_each_new_ask_in_its_own_transcript(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def build(_cfg: object, *, via: str, session: str = "", **_kwargs: object) -> object:
        audit = AuditLog(paths.audit_file(), tags={"via": via, "session": session})

        def handle(text: str, _hooks: Hooks) -> str:
            audit.record("request", text=text)
            reply = f"Reply to {text}"
            audit.record("reply", text=reply)
            return reply

        return SimpleNamespace(agent=SimpleNamespace(handle=handle))

    monkeypatch.setattr(cli_frontends, "build", build)
    AuditLog(paths.audit_file()).record("request", via="ask", text="Older request")
    assert main(["ask", "First request"]) == 0
    assert main(["ask", "Second request"]) == 0
    destination = home / "archive.zip"
    assert main(["archive", str(destination)]) == 0

    with ZipFile(destination) as saved:
        assert "Older request" in saved.read("transcripts/ask.txt").decode()
        typed = [
            saved.read(name).decode()
            for name in saved.namelist()
            if name.startswith("transcripts/ask-")
        ]
    assert len(typed) == 2
    for request in ("First request", "Second request"):
        (transcript,) = [text for text in typed if f"Owner: {request}" in text]
        assert f"Jarvis: Reply to {request}" in transcript
        assert transcript.count("Owner: ") == 1


def test_pc_audio_settings_are_saved_without_restarting_the_service(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    restarts: list[bool] = []
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: restarts.append(True) or True)

    assert main(["pc-audio", "on"]) == 0
    assert config.load().audio.listen_to_pc
    assert config.load().audio.pc_audio_apps == ["discord"]

    assert main(["pc-audio", "off"]) == 0
    assert not config.load().audio.listen_to_pc
    assert restarts == []
    assert "off" in capsys.readouterr().out.splitlines()[-1]


def test_turning_pc_audio_on_lifts_the_mute_kept_from_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at_reload: list[mutes.Saved] = []

    def send(command: str, *, timeout: float = 10.0) -> dict[str, object] | None:
        del timeout
        if command == control.RELOAD_PC_AUDIO:
            at_reload.append(mutes.read())
            return {"ok": True}
        return None  # no live unmute, so the command lifts the saved mute

    monkeypatch.setattr(control, "send", send)
    mutes.save(mutes.Saved(mic=True, pc=True))

    assert main(["pc-audio", "on"]) == 0

    assert at_reload == [mutes.Saved(mic=True, pc=False)]


def test_a_failed_pc_audio_reload_is_reported_without_restarting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def send(command: str, *, timeout: float = 10.0) -> dict[str, object]:
        del timeout
        return (
            {"ok": False, "error": "reload failed"}
            if command == control.RELOAD_PC_AUDIO
            else {"ok": True}
        )

    monkeypatch.setattr(control, "send", send)
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: pytest.fail("no restart"))

    assert main(["pc-audio", "on"]) == 1
    assert config.load().audio.listen_to_pc
    assert "reload failed" in capsys.readouterr().err


def test_a_pc_audio_mute_that_cannot_be_lifted_is_said(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def full(_saved: mutes.Saved) -> None:
        raise OSError(28, "No space left on device")

    mutes.save(mutes.Saved(pc=True))
    monkeypatch.setattr(mutes, "save", full)

    assert main(["pc-audio", "on"]) == 1
    assert "could not lift PC audio's mute" in capsys.readouterr().err


def test_pc_audio_authority_is_turned_on_and_off_and_lasts_until_changed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    restarts: list[bool] = []
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: restarts.append(True) or True)
    assert main(["pc-audio", "--authority", "on"]) == 0
    assert "authority on, for when listening is on" in capsys.readouterr().out
    assert main(["pc-audio", "on"]) == 0

    audio = config.load().audio
    assert saved_authority(audio, paths.audio_authority_file())
    assert "authority on" in capsys.readouterr().out.splitlines()[-1]
    restored = PcAudioAuthority(
        audio, paths.audio_authority_file(), AuditLog(None), clock=lambda: 5
    )
    assert restored.allows(6)  # the restarted service takes what it hears after it starts

    assert main(["pc-audio", "--authority", "off"]) == 0

    assert not saved_authority(config.load().audio, paths.audio_authority_file())
    # Changed on purpose (owner, 2026-12-02: never ask): no yes to last any more.
    assert "callers may change nothing" in capsys.readouterr().out.splitlines()[-1]
    assert len(restarts) == 2
    events = [json.loads(line) for line in paths.audit_file().read_text().splitlines()]
    granted = [e["granted"] for e in events if e["event"] == "pc_audio_authority"]
    assert granted == [True, False]


def test_pc_audio_without_arguments_changes_nothing(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: pytest.fail("no restart"))

    assert main(["pc-audio"]) == 0
    assert not (home / "config" / "jarvis" / "config.toml").exists()


def test_pc_audio_apps_are_one_comma_separated_value() -> None:
    assert main(["pc-audio", "--apps", " discord , Firefox "]) == 0

    assert config.load().audio.pc_audio_apps == ["discord", "Firefox"]


def test_listening_to_all_pc_output_needs_the_explicit_flag(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["pc-audio", "on"]) == 0

    assert main(["pc-audio", "--all-output"]) == 0

    saved = config.load().audio
    assert saved.pc_audio_apps == []
    assert saved.listen_to_pc
    assert "all PC audio" in capsys.readouterr().out.splitlines()[-1]


def test_a_second_app_name_is_not_taken_as_a_list(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["pc-audio", "--apps", "discord", "firefox"])

    assert exit_info.value.code == 2
    assert "invalid choice: 'firefox'" in capsys.readouterr().err
    assert not config.load().audio.listen_to_pc


@pytest.mark.parametrize("value", ["", " ", ",", "discord,", ",discord", "a,,b"])
def test_an_empty_apps_value_is_refused(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["pc-audio", "--apps", value])

    assert exit_info.value.code == 2
    assert "--all-output" in capsys.readouterr().err
    assert config.load().audio.pc_audio_apps == ["discord"]


def test_apps_and_all_output_together_are_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["pc-audio", "--apps", "discord", "--all-output"])

    assert exit_info.value.code == 2
    assert "not allowed with" in capsys.readouterr().err


def test_the_model_client_follows_the_strata_port(monkeypatch: pytest.MonkeyPatch) -> None:
    config.save(config.Config(strata=config.StrataConfig(port=9100)))
    seen: list[str] = []

    def fake_model(model: config.ModelConfig, _key: str, **_known: object) -> SimpleNamespace:
        seen.append(model.base_url)
        return SimpleNamespace(status=lambda: "unloaded")

    monkeypatch.setattr(app, "StrataModel", fake_model)  # the client `jarvis status` builds

    assert main(["status"]) == 0
    assert seen == ["http://127.0.0.1:9100/v1"]


def _known(role: str, content: bytes) -> models.KnownModel:
    return models.KnownModel(
        role=role,
        project=f"Example {role}",
        version="9.9",
        sha256=hashlib.sha256(content).hexdigest(),
        licence="MIT",
    )


def _cannot_say(_engine: str) -> frozenset[str] | None:
    return None


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every doctor run asks systemd
def user_manager_without_a_memlock_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """`jarvis doctor` asks systemd for the user manager's lock limit; here it has no answer."""
    monkeypatch.setattr(cli_doctor, "_user_memlock_limit", lambda: "")


@pytest.fixture
def voxtype_lists_no_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """`jarvis doctor` asks Voxtype for its models; here it cannot say, so the doctor falls back
    to the file check (tests of the Voxtype answer patch it themselves)."""
    monkeypatch.setattr(audio_module, "installed_models", _cannot_say)


def _doctor_config(data: Path) -> None:
    config.save(config.Config(data_dir=data, spotify=config.SpotifyConfig(client_id="abc")))


def _doctor_output(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return capsys.readouterr().out.splitlines()


def _doctor_lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    """The doctor's check and note lines, without its closing count (which names what failed)."""
    *lines, closing = _doctor_output(capsys)
    assert " check" in closing, closing
    return lines


def test_doctor_lines_up_its_checks_and_ends_with_a_count(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli.main(["doctor"])
    lines = _doctor_output(capsys)

    checks = [line for line in lines if line[:5] in {"ok   ", "FAIL ", "note "}]
    assert checks
    assert all(line[4] == " " and line[5] != " " for line in checks)
    failed = sum(line.startswith("FAIL") for line in lines)
    total = sum(line[:5] in {"ok   ", "FAIL "} for line in lines)
    assert not any(line.startswith("ok  ") and line[4] != " " for line in lines)
    assert lines[-1].startswith(f"{total} checks, {failed or 'none'} failed")


@pytest.mark.parametrize(
    ("cache", "said"),
    [
        (
            {},
            (
                "16384 MiB (strata.conversation_cache_mib)",
                "32 slots (strata.conversation_cache_slots)",
                "prompts of 2048+ tokens (strata.conversation_cache_min_tokens)",
            ),
        ),
        (
            {
                "conversation_cache_mib": 0,
                "conversation_cache_slots": 0,
                "conversation_cache_min_tokens": 0,
            },
            ("Strata's own budget", "Strata's own slots"),
        ),
        ({"conversation_cache_mib": 3072}, ("3072 MiB (strata.conversation_cache_mib)",)),
        (
            {"conversation_cache_slots": 16, "conversation_cache_min_tokens": 2048},
            (
                "16 slots (strata.conversation_cache_slots)",
                "prompts of 2048+ tokens (strata.conversation_cache_min_tokens)",
            ),
        ),
    ],
)
def test_doctor_shows_the_conversation_cache_settings(
    capsys: pytest.CaptureFixture[str], cache: dict[str, int], said: tuple[str, ...]
) -> None:
    config.save(config.Config(strata=config.StrataConfig.model_validate(cache)))
    cli.main(["doctor"])

    lines = [line for line in _doctor_output(capsys) if "conversation cache" in line]
    assert len(lines) == 1
    assert lines[0].startswith("note ")
    assert all(part in lines[0] for part in said)


def test_doctor_recommends_t3_code_where_missing_and_says_how_to_add_jarvis_where_set_up(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _t3_absent(monkeypatch)
    cli.main(["doctor"])
    recommended = [line for line in _doctor_output(capsys) if "T3 Code" in line]
    assert len(recommended) == 1
    assert recommended[0].startswith("note ")
    assert "not installed" in recommended[0]
    assert "normal and coding modes" in recommended[0]
    assert "another device" in recommended[0]
    assert "https://github.com/pingdotgg/t3code" in recommended[0]

    (Path.home() / ".t3").mkdir()

    def which(_name: str) -> str:
        return "/opt/bin/jarvis"

    monkeypatch.setattr(cli_doctor.shutil, "which", which)
    cli.main(["doctor"])

    said = [line for line in _doctor_output(capsys) if "T3 Code" in line]
    assert len(said) == 1
    assert said[0].startswith("note ")
    assert "not installed" not in said[0]
    assert "Local ACP command" in said[0]
    assert "/opt/bin/jarvis" in said[0]
    assert "and the argument acp;" in said[0]
    assert said[0].rstrip().endswith("it lists the normal and coding modes as models")


def test_doctor_does_not_recommend_t3_code_when_its_program_is_on_the_path(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = shutil.which

    def which(name: str, path: str | None = None) -> str | None:
        return "/usr/bin/t3" if name == "t3" else real(name, path=path)

    monkeypatch.setattr(shutil, "which", which)

    cli.main(["doctor"])  # no T3 data folder, but the program is there

    assert not any("T3 Code is not installed" in line for line in _doctor_output(capsys))


def test_doctor_gives_one_t3_note_when_pushing_is_on_and_t3_code_is_missing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _t3_absent(monkeypatch)
    config.save(config.Config(acp=config.AcpConfig(push_to_t3=True)))

    cli.main(["doctor"])

    said = [line for line in _doctor_output(capsys) if "T3 Code" in line]
    assert len(said) == 1  # the problem, which already says to install it
    assert "push_to_t3" in said[0]
    assert "https://github.com/pingdotgg/t3code" in said[0]


def test_doctor_looks_for_t3_code_where_t3code_home_says(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("T3CODE_HOME", str(elsewhere))

    cli.main(["doctor"])

    assert any("T3 Code" in line for line in _doctor_output(capsys))


def test_doctor_says_why_nothing_is_pushed_when_the_t3_provider_does_not_run_jarvis(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _t3_absent(monkeypatch)
    home = tmp_path / "t3"
    (home / "userdata").mkdir(parents=True)
    settings = {
        "providerInstances": {
            "jarvis": {"config": {"commandPath": "/usr/bin/jarvis", "commandArgs": ["acp"]}},
            "other": {"config": {"commandPath": "/usr/bin/other", "commandArgs": ["acp"]}},
        }
    }
    (home / "userdata" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setenv("T3CODE_HOME", str(home))
    config.save(config.Config(acp=config.AcpConfig(push_to_t3=True, t3_provider="other")))

    cli.main(["doctor"])

    notes = _doctor_output(capsys)
    assert any("push_to_t3 is on" in line for line in notes)
    said = [line for line in notes if "t3_provider" in line]
    assert len(said) == 1
    assert "other" in said[0]
    assert "nothing is pushed" in said[0]


def _t3_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    real = cli_doctor.shutil.which

    def which(name: str, path: str | None = None) -> str | None:
        return None if name == "t3" else real(name, path=path)

    monkeypatch.setattr(shutil, "which", which)  # the one module `cli` and `t3push` share


def test_doctor_says_t3_is_missing_when_pushing_to_it_is_on(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _t3_absent(monkeypatch)
    config.save(config.Config(acp=config.AcpConfig(push_to_t3=True)))

    cli.main(["doctor"])

    said = [line for line in _doctor_output(capsys) if "push_to_t3" in line]
    assert len(said) == 1
    assert said[0].startswith("note ")
    assert "`t3` is not installed" in said[0]
    assert "install T3 Code" in said[0]
    assert "set push_to_t3 to false" in said[0]


def test_doctor_does_not_call_t3_code_missing_when_its_data_is_here_and_pushing_is_off(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _t3_absent(monkeypatch)
    (Path.home() / ".t3").mkdir()  # T3 Code's data is here, its program is not on the path

    cli.main(["doctor"])

    lines = _doctor_output(capsys)
    assert not any("`t3`" in line or "not installed" in line for line in lines if "T3" in line)


def test_doctor_reports_a_missing_t3_in_the_agent_format(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _t3_absent(monkeypatch)
    config.save(config.Config(acp=config.AcpConfig(push_to_t3=True)))

    cli.main(["doctor", "--agent"])

    answer = json.loads(capsys.readouterr().out)
    assert [n for n in answer["notes"] if "push_to_t3" in n and "not installed" in n]


def test_acp_warns_once_at_start_when_pushing_to_a_missing_t3_is_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _t3_absent(monkeypatch)
    config.save(config.Config(acp=config.AcpConfig(push_to_t3=True)))

    with caplog.at_level("WARNING"):
        _Acp().run(monkeypatch)

    warned = [r for r in caplog.records if r.levelname == "WARNING" and "push_to_t3" in r.message]
    assert len(warned) == 1
    assert "`t3` is not installed" in warned[0].message


def test_acp_does_not_warn_of_a_missing_t3_while_pushing_is_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _t3_absent(monkeypatch)

    with caplog.at_level("WARNING"):
        _Acp().run(monkeypatch)

    assert not any("t3" in r.message for r in caplog.records)


class _Said:
    """The agent a fake `build` hands out, and what was asked of it."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str] = []
        self.thinking: list[tuple[str, str]] = []
        self.memory = Conversation(budget=10_000)

    def set_thinking(self, section: config.AgentConfig) -> None:
        self.thinking.append((section.thinking, section.thinking_max))

    def handle(self, text: str, hooks: Hooks, *, pictures: object = ()) -> str:  # ruff: ignore[unused-method-parameter] - the agent's call
        self.asked.append(text)
        return "answer"


@dataclass
class _Acp:
    """`jarvis acp` with the built agent, the model switch and the serve loop replaced."""

    built: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    configs: list[config.Config] = field(default_factory=list[config.Config])
    switched: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    switch_configs: list[config.Config] = field(default_factory=list[config.Config])
    reply: str = "Now in coding mode: flash-coder, loaded in 3 s."
    agent: _Said = field(default_factory=_Said)
    made: Callable[..., Any] | None = None
    models: list[Any] = field(default_factory=list[Any])

    def run(self, monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
        def build(cfg: config.Config, **kwargs: object) -> SimpleNamespace:
            self.configs.append(cfg)
            self.built.append(kwargs)
            return SimpleNamespace(agent=self.agent, todos=None)  # as `app.build` returns them

        def switch(
            cfg: config.Config, to: str, _say: object, source: str, *, only_if: Callable[[], bool]
        ) -> str:
            assert only_if()
            self.switch_configs.append(cfg)
            self.switched.append((to, source))
            if self.reply.startswith("Now in"):  # the real switch leaves the mode in the state file
                modes._write_state(modes.State("coding"))
            return self.reply

        def serve(_source: object, _out: object, make: Callable[..., Any], **kw: object) -> int:
            self.made = make
            self.models = list(cast("list[Any]", kw["models"]))
            return 0

        def claim() -> tuple[None, None]:
            return None, None

        monkeypatch.setattr(cli_frontends, "build", build)
        monkeypatch.setattr(cli_frontends, "switch_model", switch)
        monkeypatch.setattr(cli_frontends.acp, "serve", serve)
        monkeypatch.setattr(cli_frontends, "_claim_stdio", claim)
        assert main(["acp", *args]) == 0


def _own_coding_model(tmp_path: Path, name: str = "flash-coder-iq1_m") -> None:
    install_engine(tmp_path / "components")
    run = engine_run_config(tmp_path)
    coder = tmp_path / "coder.json"
    data = json.loads(run.read_text(encoding="utf-8")) | {"model_name": name}
    coder.write_text(json.dumps(data), encoding="utf-8")
    strata = config.StrataConfig.model_validate(
        {
            "home": tmp_path / "strata-home",
            "components_parent": tmp_path / "components",
            "run_config": run,
            "coding_run_config": coder,
        }
    )
    config.save(config.Config(strata=strata))


def test_acp_builds_the_normal_agent_that_follows_the_owners_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acp = _Acp()
    acp.run(monkeypatch)
    assert acp.made is not None
    acp.made("s1")

    assert acp.built[0].get("mode") is None
    assert acp.built[0]["units"] is not None
    assert acp.switched == []


def test_acp_lists_each_mode_by_its_models_short_name_with_its_use_below(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _own_coding_model(tmp_path)
    acp = _Acp()
    acp.run(monkeypatch)

    assert [(m.id, m.name, m.effort) for m in acp.models] == [
        ("normal", "Flash", "none"),
        ("coding", "Flash Coder", "medium"),
    ]
    assert [m.description for m in acp.models] == [
        modes.PURPOSE["normal"],
        modes.PURPOSE["coding"],
    ]
    assert modes.PURPOSE["normal"] != modes.PURPOSE["coding"]


def test_acp_adds_the_mode_when_both_modes_models_share_a_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _own_coding_model(tmp_path, name="flash-iq2_xs")
    acp = _Acp()
    acp.run(monkeypatch)

    assert [m.name for m in acp.models] == [
        "Normal \N{MIDDLE DOT} Flash",  # the mode first, so a cut name still tells them apart
        "Coding \N{MIDDLE DOT} Flash",
    ]


def test_acp_names_a_mode_whose_run_config_cannot_be_used_in_a_few_words(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _own_coding_model(tmp_path)
    (tmp_path / "coder.json").unlink()
    acp = _Acp()
    acp.run(monkeypatch)

    assert [m.name for m in acp.models] == ["Flash", "Coding model not ready"]
    assert [m.description for m in acp.models] == list(modes.PURPOSE.values())


def test_acp_tells_the_modes_apart_before_any_run_config_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acp = _Acp()
    acp.run(monkeypatch)

    assert [m.name for m in acp.models] == ["Normal model not ready", "Coding model not ready"]


def test_the_chat_model_menu_names_a_broken_run_config_in_a_few_words(tmp_path: Path) -> None:
    _own_coding_model(tmp_path)
    (tmp_path / "coder.json").write_bytes(b"[" * 100_000)

    choices = cli_frontends.model_choices()  # what the chat's menu is given

    assert choices["coding"] == ("Coding model not ready", modes.PURPOSE["coding"])


@pytest.mark.parametrize(
    "written", [None, b"\xff", b"= not toml"], ids=["unreadable", "not-utf-8", "not-toml"]
)
def test_the_chat_model_menu_offers_the_modes_alone_while_the_config_cannot_be_read(
    written: bytes | None,
) -> None:
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    if written is None:
        path.mkdir()  # reading it fails with an OSError
    else:
        path.write_bytes(written)

    assert cli_frontends.model_choices() == {}  # what the chat's menu is given


def test_acp_coding_lists_coding_mode_first(monkeypatch: pytest.MonkeyPatch) -> None:
    acp = _Acp()
    acp.run(monkeypatch, "--coding")

    assert [m.id for m in acp.models] == ["coding", "normal"]


def test_acp_makes_each_sessions_agent_for_the_mode_it_chose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acp = _Acp()
    acp.run(monkeypatch)
    assert acp.made is not None
    hooks = Hooks()

    normal, coding = acp.made("s1", "normal"), acp.made("s1", "coding")

    assert normal.handle("one", hooks) == "answer"
    assert coding.handle("two", hooks) == "answer"
    assert acp.built[0].get("mode") is None
    assert acp.built[0]["units"] is not None
    assert acp.built[1]["mode"] == "coding"


@pytest.mark.parametrize("mode", ["normal", "coding"])
def test_acp_sets_a_sessions_effort_raising_the_ceiling_with_it(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    config.save(config.Config(chat=config.ChatConfig(thinking_max="low")))
    if mode == "coding":
        config.save(
            config.Config(
                chat=config.ChatConfig(thinking_max="low"),
                coding=config.CodingConfig(
                    chat=config.CodingChatConfig(thinking="none", thinking_max="low")
                ),
            )
        )
    acp = _Acp()
    acp.run(monkeypatch)
    assert acp.made is not None
    session = acp.made("s1", mode)

    session.set_effort("high")
    session.set_effort("none")

    assert acp.agent.thinking == [("high", "high"), ("none", "low")]


class _InMode:
    """An agent in normal mode at `effort`, for the chat footer's effort."""

    def __init__(self, effort: str) -> None:
        super().__init__()
        self.effort = effort

    def thinking_effort(self, mode: str) -> str | None:
        return self.effort if mode == "normal" else None


def test_the_chat_footer_shows_the_agents_effort_or_the_other_modes_from_its_config() -> None:
    config.save(
        config.Config(coding=config.CodingConfig(chat=config.CodingChatConfig(thinking="high")))
    )
    effort = cli.shown_effort(cast("Agent", _InMode("medium")))
    chat = config.ChatConfig(thinking="low")

    assert effort("normal", chat) == "medium"  # the agent's own: an /effort there included
    assert effort("coding", chat) == "high"  # coding mode's own effort wins over the chat's
    assert cli.shown_effort(None)("normal", chat) == "low"


def test_acp_coding_keeps_the_chosen_effort_on_the_agent_made_for_a_new_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    acp = _Acp()
    acp.run(monkeypatch, "--coding")
    assert acp.made is not None
    session = acp.made("s1")
    session.set_effort("high")
    _own_coding_model(tmp_path)

    assert session.handle("hello", Hooks()) == "answer"

    assert len(acp.built) == 2  # the agent was made again for the coding model's config
    assert acp.agent.thinking[-1][0] == "high"


def test_acp_coding_builds_agents_fixed_in_coding_mode_without_touching_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acp = _Acp()
    acp.run(monkeypatch, "--coding")
    assert acp.made is not None
    session = acp.made("s1")
    hooks = Hooks()

    assert session.handle("hello", hooks) == "answer"

    assert acp.built[0]["mode"] == "coding"
    assert acp.built[0].get("units") is None
    assert acp.switched == []  # the same model: nothing to switch


def test_acp_coding_loads_the_coding_model_once_before_the_first_request_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _own_coding_model(tmp_path)
    acp = _Acp()
    acp.run(monkeypatch, "--coding")
    assert acp.made is not None
    first, second = acp.made("s1"), acp.made("s2")
    drafts: list[str] = []
    hooks = Hooks(draft=drafts.append)

    first.handle("one", hooks)
    second.handle("two", hooks)

    assert acp.switched == [("coding", "acp")]
    assert drafts == [acp.reply]
    assert acp.agent.asked == ["one", "two"]


def test_acp_coding_switches_back_to_coding_when_the_server_was_moved_to_another_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # `jarvis model normal`, or coding mode's idle return, moves the shared server off the coding
    # model: a later request must not be answered by it as if it were the coding model.
    _own_coding_model(tmp_path)
    acp = _Acp()
    acp.run(monkeypatch, "--coding")
    assert acp.made is not None
    session = acp.made("s1")
    hooks = Hooks()
    session.handle("one", hooks)
    assert acp.switched == [("coding", "acp")]
    modes._write_state(modes.State("normal"))

    session.handle("two", hooks)

    assert acp.switched == [("coding", "acp"), ("coding", "acp")]
    assert acp.agent.asked == ["one", "two"]


def test_acp_coding_without_a_model_of_its_own_never_switches_on_later_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acp = _Acp()
    acp.run(monkeypatch, "--coding")
    assert acp.made is not None
    session = acp.made("s1")
    hooks = Hooks()
    session.handle("one", hooks)
    modes._write_state(modes.State("normal"))

    assert session.handle("two", hooks) == "answer"

    assert acp.switched == []  # the one model serves both modes: there is nothing to put back
    assert acp.agent.asked == ["one", "two"]


def test_acp_coding_says_so_when_the_server_cannot_go_back_to_coding_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _own_coding_model(tmp_path)
    acp = _Acp()
    acp.run(monkeypatch, "--coding")
    assert acp.made is not None
    session = acp.made("s1")
    hooks = Hooks()
    session.handle("one", hooks)
    modes._write_state(modes.State("normal"))
    acp.reply = "Jarvis is answering a request. Try again when it has finished."

    assert session.handle("two", hooks) == acp.reply

    assert acp.agent.asked == ["one"]  # the second never reached the wrong model


def test_acp_coding_answers_with_the_failed_switch_and_tries_again_next_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _own_coding_model(tmp_path)
    acp = _Acp(reply="The voice service is busy; try again.")
    acp.run(monkeypatch, "--coding")
    assert acp.made is not None
    session = acp.made("s1")
    hooks = Hooks()

    assert session.handle("one", hooks) == acp.reply
    acp.reply = "Already in coding mode (flash-coder)."
    assert session.handle("two", hooks) == "answer"

    assert acp.switched == [("coding", "acp"), ("coding", "acp")]
    assert acp.agent.asked == ["two"]  # the first never reached the model


def test_acp_coding_rechecks_the_model_when_its_run_config_is_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _own_coding_model(tmp_path)
    acp = _Acp()
    acp.run(monkeypatch, "--coding")
    assert acp.made is not None
    session = acp.made("s1")
    cfg = config.load()
    config.save(
        cfg.model_copy(
            update={"strata": cfg.strata.model_copy(update={"coding_run_config": Path()})}
        )
    )

    assert session.handle("hello", Hooks()) == "answer"
    assert acp.switched == []
    assert acp.configs[-1].strata.coding_run_config == Path()


def test_acp_coding_does_not_switch_after_waiting_cancelled_for_the_first_switch_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _own_coding_model(tmp_path)
    acp = _Acp()
    acp.run(monkeypatch, "--coding")
    first = cli_frontends._CodingFirst()  # exercise the shared switch gate
    cancelled = threading.Event()

    @contextlib.contextmanager
    def wait_for_busy_switch() -> Generator[None]:
        cancelled.set()  # the request was stopped before the busy switch let go of the lock
        yield

    monkeypatch.setattr(first, "_lock", wait_for_busy_switch())
    first.ready(Hooks(cancelled=cancelled.is_set))

    assert acp.switched == []


def test_acp_coding_uses_the_first_requests_snapshot_for_the_new_model_and_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    acp = _Acp()
    acp.run(monkeypatch, "--coding")
    assert acp.made is not None
    session = acp.made("s1")
    _own_coding_model(tmp_path)

    assert session.handle("hello", Hooks()) == "answer"
    assert acp.switched == [("coding", "acp")]
    assert acp.switch_configs[0] is acp.configs[-1]


def test_acp_coding_keeps_a_reopened_sessions_talk_when_it_builds_the_new_models_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    acp = _Acp()
    acp.run(monkeypatch, "--coding")
    assert acp.made is not None
    session = acp.made("s1")
    acp.agent.memory.add(Turn("earlier question", "earlier answer", outside="web"))
    acp.agent.memory.summary, acp.agent.memory.summary_private = "older talk", True
    rebuilt = acp.agent = _Said()  # the next build hands out a new agent
    _own_coding_model(tmp_path)

    assert session.handle("hello", Hooks()) == "answer"
    assert rebuilt.asked == ["hello"]
    assert [(t.request, t.outside) for t in rebuilt.memory.turns] == [("earlier question", "web")]
    assert (rebuilt.memory.summary, rebuilt.memory.summary_private) == ("older talk", True)


def test_acp_coding_rechecks_cancellation_under_the_shared_mode_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _own_coding_model(tmp_path)
    cancelled = threading.Event()
    switched: list[str] = []

    class SharedSwitcher:
        @staticmethod
        def switch(
            to: modes.Mode,
            _by: modes.By,
            _say: Callable[[str], None],
            *,
            only_if: Callable[[], bool] = lambda: True,
            waiting: object = None,  # the real switch takes the progress line too
        ) -> modes.Switched:
            del waiting
            cancelled.set()  # cancelled by the time the shared mode lock is available
            if only_if():
                switched.append(to)
                return modes.Switched(to, changed=True)
            return modes.Switched("normal")

    def switcher(_cfg: config.Config, _source: str) -> SharedSwitcher:
        return SharedSwitcher()

    monkeypatch.setattr(cli_status, "_switcher", switcher)
    first = cli_frontends._CodingFirst()  # use the real switch wrapper
    first.ready(Hooks(cancelled=cancelled.is_set))

    assert not switched


def test_doctor_names_the_release_of_a_model_file_it_recognises(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = home / "models"
    (data / "wake").mkdir(parents=True)
    (data / "wake" / "hey_jarvis.onnx").write_bytes(b"wake bytes")
    _doctor_config(data)
    monkeypatch.setattr(models, "KNOWN_MODELS", (_known("wake", b"wake bytes"),))

    cli.main(["doctor"])

    out = _doctor_output(capsys)
    assert any(
        line.startswith("ok   hey_jarvis.onnx: ") and "Example wake 9.9" in line and "MIT" in line
        for line in out
    )
    assert not any("not a known release" in line for line in out)
    assert " failed" in out[-1]
    total = sum(line[:5] in {"ok   ", "FAIL "} for line in out)
    assert out[-1].startswith(f"{total} checks, ")


def test_a_quick_doctor_hashes_no_model_and_looks_for_no_update(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The Omarchy plugin runs it every minute: the same checks, without gigabytes read each time.
    data = home / "models"
    (data / "wake").mkdir(parents=True)
    (data / "wake" / "hey_jarvis.onnx").write_bytes(b"wake bytes")
    _doctor_config(data)

    def slow(*_args: object) -> list[str]:
        pytest.fail("a quick doctor did slow work")

    cli.main(["doctor"])
    full = [line for line in _doctor_output(capsys) if line[:5] in {"ok   ", "FAIL "}]
    monkeypatch.setattr(models, "sha256_file", slow)
    monkeypatch.setattr(update, "doctor_notes", slow)
    monkeypatch.setattr(pluginsync, "doctor_notes", slow)
    cli.main(["doctor", "--quick"])
    quick = [line for line in _doctor_output(capsys) if line[:5] in {"ok   ", "FAIL "}]

    assert quick == full


def test_a_quick_doctor_of_a_backend_looks_for_no_update(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_config(home / "models")
    cfg = config.load()
    backend = cfg.model_copy(update={"strata": cfg.strata.model_copy(update={"mode": "backend"})})
    monkeypatch.setattr(cli_doctor, "load_config", lambda: backend)
    monkeypatch.setattr(update, "strata_notes", lambda *_a: ["note an update is out"])

    cli.main(["doctor", "--no-service"])
    assert any("an update is out" in line for line in _doctor_output(capsys))
    cli.main(["doctor", "--no-service", "--quick"])
    assert not any("an update is out" in line for line in _doctor_output(capsys))


def test_doctor_notes_an_unknown_digest_without_failing_the_file(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = home / "models"
    (data / "vad").mkdir(parents=True)
    (data / "vad" / "silero_vad.onnx").write_bytes(b"other build")
    _doctor_config(data)
    monkeypatch.setattr(models, "KNOWN_MODELS", (_known("vad", b"the release"),))
    digest = hashlib.sha256(b"other build").hexdigest()

    cli.main(["doctor"])

    out = _doctor_lines(capsys)
    assert any(f"not a known release (sha256 {digest})" in line for line in out)
    assert not any("FAIL" in line and "silero_vad.onnx" in line for line in out)
    assert any(line.startswith("ok ") and "silero_vad.onnx" in line for line in out)


def test_doctor_verifies_the_picture_reader_when_pictures_are_on(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = engine_run_config(home)
    (home / "models" / "mmproj.gguf").write_bytes(b"reader bytes")
    strata = config.StrataConfig(run_config=run)
    config.save(config.Config(data_dir=home / "models", strata=strata))
    monkeypatch.setattr(models, "KNOWN_MODELS", (_known("vision", b"reader bytes"),))

    cli.main(["doctor"])

    out = _doctor_lines(capsys)
    assert any(line.startswith("ok ") and "mmproj.gguf" in line for line in out)


@pytest.mark.parametrize(
    ("sha256", "licence"),
    [
        ("71f3cbc1f7cc0f30d09d41cfa924c0060827ebc33bf15ace7e86661e856f0160", "Apache-2.0"),
        (
            "b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0",
            "LicenseRef-Qwen-Community-License-1.0",
        ),
        ("6589eff47f9c20bc3a032faa3d449f10bf4f04a84cc6b2ee8a44d51d2b6fc677", "Apache-2.0"),
    ],
)
def test_each_picture_reader_pin_is_the_release_strata_names(sha256: str, licence: str) -> None:
    (pin,) = [m for m in models.KNOWN_MODELS if m.role == "vision" and m.sha256 == sha256]
    assert pin.licence == licence


def test_doctor_reports_what_other_users_can_read_and_changes_nothing(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_config(home / "models")
    paths.config_file().chmod(0o644)
    paths.config_dir().chmod(0o755)

    assert cli.main(["doctor"]) == 1

    (line,) = [line for line in _doctor_lines(capsys) if "other users can read" in line]
    assert line.startswith("FAIL ")
    assert f"{paths.config_file()} (0644)" in line
    assert f"chmod go-rwx {paths.config_dir()} {paths.config_file()}" in line
    assert stat.S_IMODE(paths.config_file().stat().st_mode) == 0o644
    assert stat.S_IMODE(paths.config_dir().stat().st_mode) == 0o755


def test_doctor_says_the_files_are_private_when_they_are(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_config(home / "models")

    cli.main(["doctor"])

    out = _doctor_lines(capsys)
    assert "ok   config folder, state folder and model log are private" in out


def test_doctor_still_fails_a_missing_file_and_points_at_the_models_doc(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_config(home / "models")

    assert cli.main(["doctor"]) == 1

    out = _doctor_lines(capsys)
    assert any(
        line.startswith("FAIL wake word files: none found in ") and "see docs/models.md" in line
        for line in out
    )
    assert not any("docs/playbook" in line for line in out)
    assert not any("not a known release" in line for line in out)


@pytest.mark.parametrize(
    ("state", "line"),
    [(None, "FAIL lock screen state (unknown)"), (False, "ok   lock screen state (unlocked)")],
)
def test_doctor_checks_the_lock_screen_can_be_read_when_jarvis_must_not_listen_there(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: bool | None,
    line: str,
) -> None:
    config.save(config.Config(data_dir=home, audio=config.AudioConfig(listen_when_locked=False)))
    monkeypatch.setattr(audio_module, "lock_state", lambda: state)

    cli.main(["doctor"])

    assert any(shown.startswith(line) for shown in _doctor_lines(capsys))


def test_doctor_leaves_the_lock_screen_alone_while_jarvis_listens_there(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def asked() -> bool | None:
        pytest.fail("the lock screen was asked about")

    _doctor_config(home)
    monkeypatch.setattr(audio_module, "lock_state", asked)

    cli.main(["doctor"])

    assert not any("lock screen" in shown for shown in _doctor_lines(capsys))


_MIC_NODE = "alsa_input.usb-Example_Mic-00.analog-stereo"


def _fake_pw_dump(monkeypatch: pytest.MonkeyPatch, names: list[str]) -> None:
    """Make `pw-dump` list one microphone node per name (the real tool is never run)."""
    nodes = [
        {
            "id": 10 + number,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source",
                    "node.name": name,
                    "object.serial": 100 + number,
                }
            },
        }
        for number, name in enumerate(names)
    ]
    monkeypatch.setattr(audio_module, "pw_dump", lambda: nodes)


@pytest.mark.parametrize(
    ("source", "listed", "line"),
    [
        (_MIC_NODE, [_MIC_NODE], "ok "),
        ("100", [_MIC_NODE], "ok "),
        ("alsa_input.usb-Typo_Mic-00.analog-stereo", [_MIC_NODE], "FAIL"),
        (_MIC_NODE, [], "FAIL"),
    ],
)
def test_doctor_checks_that_the_configured_source_is_a_microphone_node(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    source: str,
    listed: list[str],
    line: str,
) -> None:
    config.save(config.Config(data_dir=home, audio=config.AudioConfig(source=source)))
    _fake_pw_dump(monkeypatch, listed)

    cli.main(["doctor"])

    (shown,) = [row for row in _doctor_lines(capsys) if f"audio.source {source}" in row]
    assert shown.startswith(line)
    assert ("audio.source" in shown and "pw-dump" in shown) is (line == "FAIL")


def test_doctor_says_when_pipewire_cannot_be_read_rather_than_blaming_the_source(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config(data_dir=home, audio=config.AudioConfig(source=_MIC_NODE)))
    monkeypatch.setattr(audio_module, "pw_dump", list)  # what `pw_dump` returns when it fails

    cli.main(["doctor"])

    (shown,) = [row for row in _doctor_lines(capsys) if f"audio.source {_MIC_NODE}" in row]
    assert shown.startswith("FAIL")
    assert "PipeWire" in shown
    assert "matches no microphone" not in shown


def test_doctor_leaves_the_default_microphone_alone(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def listed() -> object:
        pytest.fail("the PipeWire graph was read")

    _doctor_config(home)
    monkeypatch.setattr(audio_module, "pw_dump", listed)

    cli.main(["doctor"])

    assert not any("audio.source" in shown for shown in _doctor_lines(capsys))


def test_the_default_speech_model_is_whisper_large_v3_turbo() -> None:
    audio = config.AudioConfig()

    assert (audio.transcribe_engine, audio.transcribe_model) == ("whisper", "large-v3-turbo")


def test_doctor_asks_voxtype_whether_the_speech_model_is_installed(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    installed: frozenset[str] = frozenset()
    asked: list[str] = []

    def models(engine: str) -> frozenset[str]:
        asked.append(engine)
        return installed

    monkeypatch.setattr(audio_module, "installed_models", models)
    _doctor_config(home / "models")

    cli.main(["doctor"])

    assert any(
        line.startswith("FAIL") and "large-v3-turbo" in line and "voxtype setup model" in line
        for line in _doctor_lines(capsys)
    )
    installed = frozenset({"large-v3-turbo"})

    cli.main(["doctor"])

    assert any(
        line.startswith("ok ")
        and "speech model large-v3-turbo (Voxtype reports it installed)" in line
        for line in _doctor_lines(capsys)
    )
    assert asked == ["whisper", "whisper"]


def test_doctor_checks_the_whisper_model_is_downloaded(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A Voxtype that cannot list its models (the fixture above): the doctor looks for the file.
    _doctor_config(home / "models")

    cli.main(["doctor"])

    out = _doctor_lines(capsys)
    assert any(
        line.startswith("FAIL")
        and "ggml-large-v3-turbo.bin" in line
        and "voxtype setup model" in line
        for line in out
    )
    models_dir = home / "data" / "voxtype" / "models"
    models_dir.mkdir(parents=True)
    (models_dir / "ggml-large-v3-turbo.bin").write_bytes(b"model")

    cli.main(["doctor"])

    assert any(
        line.startswith("ok ") and "ggml-large-v3-turbo.bin" in line
        for line in _doctor_lines(capsys)
    )


def test_doctor_checks_a_gguf_engines_model_file_is_there(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model = home / "stt" / "parakeet.gguf"
    audio = config.AudioConfig(transcribe_engine="parakeet", transcribe_model=str(model))
    config.save(config.Config(data_dir=home / "models", audio=audio))

    cli.main(["doctor"])

    assert any(line.startswith("FAIL") and str(model) in line for line in _doctor_lines(capsys))
    model.parent.mkdir(parents=True)
    model.write_bytes(b"GGUF")

    cli.main(["doctor"])

    assert any(line.startswith("ok ") and str(model) in line for line in _doctor_lines(capsys))


def test_doctor_leaves_other_speech_engines_to_voxtype(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    audio = config.AudioConfig(
        transcribe_engine="parakeet", transcribe_model="parakeet-tdt-0.6b-v3"
    )
    config.save(config.Config(data_dir=home / "models", audio=audio))

    cli.main(["doctor"])

    assert not any("ggml-" in line for line in _doctor_lines(capsys))


def test_doctor_checks_the_kokoro_files_only_for_a_kokoro_voice(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = home / "models"
    kokoro = data / "voices" / "kokoro"
    kokoro.mkdir(parents=True)
    (kokoro / "kokoro-v1.0.onnx").write_bytes(b"model")
    (kokoro / "voices-v1.0.bin").write_bytes(b"voices")
    config.save(config.Config(data_dir=data))
    monkeypatch.setattr(
        models,
        "KNOWN_MODELS",
        (_known("kokoro-model", b"model"), _known("kokoro-voices", b"voices")),
    )

    cli.main(["doctor"])

    out = _doctor_lines(capsys)
    assert any("Example kokoro-model 9.9" in line for line in out)
    assert any("Example kokoro-voices 9.9" in line for line in out)

    piper = data / "voices"
    (piper / "en_GB-alan-medium.onnx").write_bytes(b"piper")
    (piper / "en_GB-alan-medium.onnx.json").write_bytes(b"{}")
    piper_voice = config.AudioConfig(voice="en_GB-alan-medium")
    singing_off = config.BoundariesConfig(classes={"sing": "deny"})
    config.save(config.Config(data_dir=data, audio=piper_voice, boundaries=singing_off))

    cli.main(["doctor"])

    out = _doctor_lines(capsys)
    assert not any("Example kokoro" in line or "kokoro-v1.0" in line for line in out)
    assert not any("not a known release" in line and "alan" in line for line in out)

    # Jarvis sings in a Kokoro voice whatever voice speaks, so singing on checks its files.
    config.save(config.Config(data_dir=data, audio=piper_voice))

    cli.main(["doctor"])

    out = _doctor_lines(capsys)
    assert any("Example kokoro-model 9.9" in line for line in out)
    assert any("ok   singing voice kokoro:af_heart" in line for line in out)


def test_doctor_fails_a_model_file_it_cannot_read(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = home / "models"
    (data / "wake").mkdir(parents=True)
    wake = data / "wake" / "hey_jarvis.onnx"
    wake.write_bytes(b"wake")
    wake.chmod(0)
    _doctor_config(data)

    assert cli.main(["doctor"]) == 1

    assert any(
        line.startswith("FAIL read ") and "hey_jarvis.onnx" in line
        for line in _doctor_lines(capsys)
    )


def _stub_subprocess(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(cli_setup.subprocess, "run", run)
    return calls


def test_setup_writes_the_config_profile_and_units_under_the_home(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _stub_subprocess(monkeypatch)
    run = engine_run_config(home)
    install_engine(home / "data")
    config.save(config.Config(strata=config.StrataConfig(vram_reserve_mib=12000)))

    assert main(["setup", "--run-config", str(run), "--spotify-client-id", "abc"]) == 0

    assert config.load().strata.run_config == run
    assert (home / "config" / "systemd" / "user" / "jarvis.service").is_file()
    assert (home / "config" / "jarvis" / "strata-profile.json").is_file()
    assert (home / "state" / "jarvis" / "strata.env").is_file()
    assert calls == [["systemctl", "--user", "daemon-reload"]]
    assert "next: jarvis spotify-login" in capsys.readouterr().out


def test_setup_starts_each_modes_learned_expert_profile(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_subprocess(monkeypatch)
    run = engine_run_config(home)
    install_engine(home / "data")
    generic = home / "models" / "q4.gguf"
    data = json.loads(run.read_text(encoding="utf-8"))
    data["args"] += ["--expert-profile", str(generic)]
    run.write_text(json.dumps(data), encoding="utf-8")
    coder = home / "coder.json"
    coder.write_text(json.dumps(data | {"model_name": "flash-coder"}), encoding="utf-8")
    config.save(config.Config(strata=config.StrataConfig(vram_reserve_mib=12000)))

    assert main(["setup", "--run-config", str(run), "--coding-run-config", str(coder)]) == 0

    cfg = config.load()
    for mode in modes.MODES:
        learned = services.expert_profile_file(modes.effective(cfg, mode))
        assert learned.read_bytes() == generic.read_bytes(), mode


def _coder_with_expert_profile(home: Path, seed: str) -> tuple[Path, Path]:
    """Return a run config and a coding one that starts its experts from `seed`."""
    run = engine_run_config(home)
    install_engine(home / "data")
    data = json.loads(run.read_text(encoding="utf-8"))
    args = [*data["args"], "--expert-profile", seed]
    coder = home / "coder.json"
    coder.write_text(
        json.dumps(data | {"model_name": "flash-coder", "args": args}), encoding="utf-8"
    )
    return run, coder


@pytest.mark.parametrize("seed", ["routing.bin", "HOME/models"], ids=["relative", "a-folder"])
def test_setup_refuses_a_coding_model_whose_expert_profile_cannot_start_before_saving(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], seed: str
) -> None:
    _stub_subprocess(monkeypatch)
    run, coder = _coder_with_expert_profile(home, seed.replace("HOME", str(home)))
    config.save(config.Config(strata=config.StrataConfig(vram_reserve_mib=12000)))
    before = paths.config_file().read_text(encoding="utf-8")

    assert main(["setup", "--run-config", str(run), "--coding-run-config", str(coder)]) == 2

    assert "--expert-profile" in capsys.readouterr().err
    assert paths.config_file().read_text(encoding="utf-8") == before
    assert not services.strata_profile_file().exists()


def test_setup_refuses_a_run_config_that_cannot_be_served_before_saving(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_subprocess(monkeypatch)
    run = engine_run_config(home)
    install_engine(home / "data")
    config.save(config.Config(strata=config.StrataConfig(run_config=run, vram_reserve_mib=12000)))
    before = paths.config_file().read_text(encoding="utf-8")

    assert main(["setup", "--run-config", str(home / "missing.json")]) == 2

    assert "missing.json" in capsys.readouterr().err
    assert paths.config_file().read_text(encoding="utf-8") == before
    assert not services.strata_profile_file().exists()


def test_setup_refuses_a_change_that_breaks_the_saved_coding_model_before_saving(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_subprocess(monkeypatch)
    run = engine_run_config(home)
    install_engine(home / "data")
    gone = home / "gone.json"  # a coding run config saved earlier, since deleted
    strata = config.StrataConfig(run_config=run, coding_run_config=gone, vram_reserve_mib=12000)
    config.save(config.Config(strata=strata))
    before = paths.config_file().read_text(encoding="utf-8")

    assert main(["setup", "--update-branch", "dev"]) == 2

    assert "gone.json" in capsys.readouterr().err
    assert paths.config_file().read_text(encoding="utf-8") == before


def test_setup_goes_on_when_only_the_other_modes_expert_profile_cannot_start(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_subprocess(monkeypatch)
    run, coder = _coder_with_expert_profile(home, "routing.bin")
    strata = config.StrataConfig(run_config=run, coding_run_config=coder, vram_reserve_mib=12000)
    config.save(config.Config(strata=strata))

    assert main(["setup"]) == 0

    assert "coding mode's expert profile was not started" in capsys.readouterr().err
    assert (services.unit_dir() / services.STRATA_UNIT).is_file()


def test_the_update_health_step_starts_each_modes_expert_profile(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_subprocess(monkeypatch)
    seed = home / "routing.bin"
    seed.write_bytes(b"routing")
    run, coder = _coder_with_expert_profile(home, str(seed))
    strata = config.StrataConfig(run_config=run, coding_run_config=coder, vram_reserve_mib=12000)
    config.save(config.Config(strata=strata))

    def coding_checks(cfg: config.Config) -> tuple[list[tuple[bool, str, str]], list[str]]:
        return cli_doctor._coding_checks(cfg), []  # the part under test

    monkeypatch.setattr(cli_doctor, "essential_checks", coding_checks)
    monkeypatch.setattr(sys, "argv", ["jarvis", "health"])

    assert cli.finish_update() == 0


def test_setup_with_enable_clears_a_failed_state_before_starting_the_units(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _stub_subprocess(monkeypatch)
    run = engine_run_config(home)
    install_engine(home / "data")
    config.save(config.Config(strata=config.StrataConfig(vram_reserve_mib=12000)))

    assert main(["setup", "--run-config", str(run), "--enable"]) == 0

    units = ["jarvis-strata.service", "jarvis.service"]
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "reset-failed", *units],
        ["systemctl", "--user", "enable", "--now", *units],
    ]


def test_a_config_command_clears_a_failed_state_before_restarting_jarvis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The start limit counts restarts too: five config changes in 15 minutes must not leave the
    # voice service stopped.
    calls: list[tuple[str, ...]] = []

    def systemctl(*args: str) -> int:
        calls.append(args)
        return 0

    monkeypatch.setattr(cli_units, "systemctl", systemctl)

    def active(_unit: str) -> str:
        return "active"

    monkeypatch.setattr(cli_units, "unit_state", active)

    cli_units.restart_if_running()

    assert calls == [("reset-failed", "jarvis.service"), ("restart", "jarvis.service")]


def test_setup_refuses_a_value_that_cannot_go_into_a_unit(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _stub_subprocess(monkeypatch)

    assert main(["setup", "--run-config", "/models/a\nExecStart=/bin/evil"]) == 2

    assert "run_config" in capsys.readouterr().err
    assert calls == []
    assert not (home / "config").exists()


def _login(authorized_days_ago: float | None) -> None:
    record: dict[str, object] = {
        "access_token": "example-access",
        "refresh_token": "example-refresh",
        "expires_at": time.time() + 3600,
        "scope": "",
    }
    if authorized_days_ago is not None:
        record["authorized_at"] = time.time() - authorized_days_ago * 86400
    write_private_json(paths.spotify_token_file(), record)


def _login_line(capsys: pytest.CaptureFixture[str]) -> str:
    cli.main(["doctor"])
    (line,) = [line for line in _doctor_lines(capsys) if "Spotify login" in line]
    return line


@pytest.mark.parametrize(
    ("days_ago", "ok", "shown"),
    [
        (9.5, True, "173 days"),
        (174.5, True, "8 days"),
        (200, False, "expired"),
        (None, True, "unknown"),
    ],
)
def test_doctor_says_how_long_the_spotify_login_lasts(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    days_ago: float | None,
    *,
    ok: bool,
    shown: str,
) -> None:
    _doctor_config(home / "models")
    _login(days_ago)

    line = _login_line(capsys)

    assert line.startswith("ok ") is ok
    assert shown in line


def test_doctor_without_a_spotify_login_fails_that_line(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_config(home / "models")

    assert _login_line(capsys).startswith("FAIL")


def _opened_chat(monkeypatch: pytest.MonkeyPatch) -> list[ChatApp]:
    opened: list[ChatApp] = []

    def run(self: ChatApp, *_args: object, **_kwargs: object) -> None:
        opened.append(self)

    monkeypatch.setattr(ChatApp, "run", run)
    return opened


def test_chat_opens_the_window_with_typing_off_until_setup_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = _opened_chat(monkeypatch)

    assert main(["chat"]) == 0

    (app,) = opened
    assert app._session is None  # the chat app's session, held until the first request
    assert (
        "jarvis setup" in app._unavailable
    )  # why the chat app is unavailable, shown in its window


def test_a_second_chat_window_is_not_opened_over_the_first(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Both would save the one conversation file after every request, the last write winning.
    opened = _opened_chat(monkeypatch)
    lock = cli.chat_window_lock()
    assert lock is not None

    try:
        assert main(["chat"]) == 1
    finally:
        os.close(lock)

    assert opened == []
    assert "already open" in capsys.readouterr().err


def test_chat_window_can_reopen_after_the_previous_one_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = _opened_chat(monkeypatch)

    assert main(["chat"]) == 0
    assert main(["chat"]) == 0
    assert len(opened) == 2


def test_chat_sends_typed_requests_to_an_agent_that_marks_its_audit_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = _opened_chat(monkeypatch)
    built: list[tuple[str | None, str]] = []
    todos, questions = TodoList(), Questions()

    def build(
        _config: object, *, via: str | None = None, session: str = "", **_kwargs: object
    ) -> object:
        built.append((via, session))

        def handle(text: str, _hooks: Hooks) -> str:
            return f"heard {text}"

        return SimpleNamespace(
            agent=SimpleNamespace(handle=handle), modes=None, todos=todos, questions=questions
        )

    monkeypatch.setattr(cli_frontends, "build", build)

    assert main(["chat"]) == 0

    (app,) = opened
    assert app._services.todos is todos  # what the window was given to show
    assert app._services.questions is questions  # what the window was given to show
    ((via, session),) = built
    assert via == "chat"
    assert session
    assert app._session_id == session  # the chat app's session id, which no public name shows
    agent = app._session  # the chat app's agent, built on the first request
    assert agent is not None
    assert agent.handle("pause", Hooks()) == "heard pause"


def test_a_chat_that_keeps_no_archive_deletes_the_one_kept_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = _opened_chat(monkeypatch)
    folder = cli.chat_archive_dir()
    earlier = ChatArchive(folder, keep=50)
    earlier.record({"event": "request", "text": "hello"})
    earlier.save(Conversation(budget=1000))
    assert earlier.listed()
    config.save(config.Config(chat=config.ChatConfig(archive_keep=0)))

    assert main(["chat"]) == 0

    (app,) = opened
    assert app._services.archive is None  # what the chat app was given
    assert not list(folder.iterdir())


def test_an_acp_session_hands_its_todo_list_to_the_plan_it_shows() -> None:
    ensure_api_key(paths.strata_key_file())
    session = cli_frontends._NormalSession(config.Config(), "s1")  # what jarvis acp makes
    seen: list[tuple[str, ...]] = []
    session.follow_plan(lambda items: seen.append(tuple(item.content for item in items)))
    todo = session._agent._registry.get("todo_write")  # the tool the model calls
    assert todo is not None

    todo.run({"todos": [{"content": "Read the logs", "status": "in_progress"}]})
    session.forget()

    assert seen == [("Read the logs",), ()]


def test_t3_code_sessions_are_not_kept_when_the_chat_keeps_no_archive() -> None:
    kept = paths.acp_sessions_dir()
    kept.mkdir(parents=True)
    (kept / "jarvis-0123456789ab.json").write_text("{}", encoding="utf-8")

    assert cli_frontends._acp_store(50) == kept  # the store jarvis acp is given
    assert cli_frontends._acp_store(0) is None  # the store jarvis acp is given
    # what an earlier setting kept is deleted; only the time it was forgotten stays
    assert [p.name for p in kept.iterdir()] == [acpstore.FORGOTTEN]


def _transcribed(monkeypatch: pytest.MonkeyPatch, text: str) -> list[tuple[str, Path | None]]:
    heard: list[tuple[str, Path | None]] = []

    def transcribe(
        _samples: object,
        _engine: str,
        _model: str,
        hint: str,
        *,
        settings: Path | None = None,
        hide_card: bool = False,
    ) -> str:
        del hide_card
        heard.append((hint, settings))
        return text

    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    return heard


SAMPLES = np.zeros(1600, dtype=np.int16)


def test_requests_are_transcribed_with_the_hint_and_answers_without(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heard = _transcribed(monkeypatch, "pause")
    request, answer = cli_run.transcribers(config.Config(), lambda: "Jarvis. play, pause.")

    assert request(SAMPLES) == "pause"
    assert answer(SAMPLES) == "pause"

    settings = paths.config_dir() / "voxtype.toml"
    assert [hint for hint, _ in heard] == ["Jarvis. play, pause.", ""]
    assert {used for _, used in heard} == {settings}
    assert settings.read_text() == audio_module.voxtype_settings(
        8, short_window=True, languages=["en"]
    )


@pytest.mark.parametrize("card", [True, False])
def test_a_request_is_heard_in_the_full_window_on_the_card_and_the_short_one_off_it(
    monkeypatch: pytest.MonkeyPatch, card: bool
) -> None:
    # 2026-12-09: "What time is it? What time is it?" was heard where it was said once: the window
    # cut to the clip makes Whisper repeat itself, and saves nothing on the card.
    asked: list[object] = []
    used: list[tuple[bool, bool]] = []

    def on_card(*about: object) -> bool:
        asked.append(about)
        return card

    def transcribe(*_args: object, settings: Path, hide_card: bool) -> str:
        whisper = tomllib.loads(settings.read_text(encoding="utf-8"))["whisper"]
        used.append((whisper["context_window_optimization"], hide_card))
        return "pause"

    monkeypatch.setattr("jarvis.audio.cardroom.on_card", on_card)
    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    cfg = config.Config()
    request, _ = cli_run.transcribers(cfg, lambda: "")

    request(SAMPLES)

    assert asked == [("whisper", cli_common.speech_model_file(cfg.audio))]
    assert used == [(not card, not card)]


def test_another_engine_is_never_kept_from_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    hidden: list[object] = []

    def transcribe(*_args: object, **options: object) -> str:
        hidden.append(options["hide_card"])
        return "pause"

    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    audio = config.AudioConfig(transcribe_engine="gguf", transcribe_model="/m/q.gguf")
    request, _ = cli_run.transcribers(config.Config(audio=audio), lambda: "")

    request(SAMPLES)

    assert hidden == [False]


def test_a_transcript_in_a_language_not_configured_is_not_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """English heard as Chinese is dropped, not answered, with English the only language."""
    _transcribed(monkeypatch, "\u4f60\u597d")
    request, answer = cli_run.transcribers(config.Config(), lambda: "")

    assert not request(SAMPLES)
    assert not answer(SAMPLES)


@pytest.mark.parametrize(
    "text",
    [
        # What Qwen3-ASR wrote with `language = "en"` pinned, for French, Portuguese and Dutch
        # speech made with Kokoro (2026-12-03).
        "Effacez le contexte, s'il vous plaît.",
        "Talvez amanhã eu possa ir ao mercado.",
        "Ik wil graaf Morgan naar de markt gaan.",
    ],
)
def test_a_transcript_in_another_latin_letter_language_is_not_accepted(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Regression (#117): the pinned language is only a hint, and these were taken as requests."""
    _transcribed(monkeypatch, text)
    request, answer = cli_run.transcribers(config.Config(), lambda: "")

    assert not request(SAMPLES)
    assert not answer(SAMPLES)


@pytest.mark.parametrize(
    "text",
    [
        "Play La Vie en Rose.",
        "Put on something by Los Del Rio.",
        "What's the weather in São Paulo today?",
        "Clear the context, please.",
    ],
)
def test_english_naming_something_in_another_language_is_accepted(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    _transcribed(monkeypatch, text)
    request, _ = cli_run.transcribers(config.Config(), lambda: "")

    assert request(SAMPLES) == text


def test_with_several_languages_another_latin_language_is_heard_again_in_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said = iter(["Talvez amanhã eu possa ir ao mercado.", "Maybe tomorrow I can go to the market."])
    used: list[Path | None] = []

    def transcribe(
        _samples: object,
        _engine: str,
        _model: str,
        _hint: str,
        *,
        settings: Path | None,
        **_: object,
    ) -> str:
        used.append(settings)
        return next(said)

    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    audio = config.AudioConfig(transcribe_languages=["en", "he"])
    request, _ = cli_run.transcribers(config.Config(audio=audio), lambda: "")

    assert request(SAMPLES) == "Maybe tomorrow I can go to the market."
    first, pinned = used  # heard, then heard again pinned
    assert pinned is not None
    assert pinned != first
    assert 'language = "en"' in pinned.read_text()


def test_with_several_languages_a_foreign_transcript_is_heard_again_in_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said = iter(["\u4f60\u597d", "hello there"])
    used: list[Path | None] = []

    def transcribe(
        _samples: object,
        _engine: str,
        _model: str,
        _hint: str,
        *,
        settings: Path | None,
        **_: object,
    ) -> str:
        used.append(settings)
        return next(said)

    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    audio = config.AudioConfig(transcribe_languages=["en", "fr"])
    request, _ = cli_run.transcribers(config.Config(audio=audio), lambda: "")

    assert request(SAMPLES) == "hello there"
    pinned = used[1]
    assert pinned is not None
    assert pinned != used[0]
    assert 'language = "en"' in pinned.read_text()


def test_the_settings_written_for_voxtype_are_private_in_a_private_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _transcribed(monkeypatch, "pause")
    paths.config_dir().mkdir(parents=True)
    paths.config_dir().chmod(0o755)

    cli_run.transcribers(config.Config(), lambda: "")

    settings = paths.config_dir() / "voxtype.toml"
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.config_dir().stat().st_mode) == 0o700


def test_a_gguf_engine_gets_its_model_in_jarvis_settings_and_no_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only Whisper reads `--initial-prompt`; the other engines would ignore the hint."""
    heard = _transcribed(monkeypatch, "pause")
    audio = config.AudioConfig(transcribe_engine="parakeet", transcribe_model="/m/p.gguf")
    request, _ = cli_run.transcribers(config.Config(audio=audio), lambda: "Jarvis. play.")

    request(SAMPLES)

    assert not heard[0][0]
    settings = (paths.config_dir() / "voxtype.toml").read_text()
    assert settings == audio_module.voxtype_settings(
        8, short_window=True, engine="parakeet", model="/m/p.gguf", languages=["en"]
    )


def test_the_gguf_backend_setting_reaches_jarvis_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    _transcribed(monkeypatch, "pause")
    audio = config.AudioConfig(
        transcribe_engine="gguf", transcribe_model="/m/q.gguf", transcribe_backend="cpu"
    )
    request, _ = cli_run.transcribers(config.Config(audio=audio), lambda: "")

    request(SAMPLES)

    settings = (paths.config_dir() / "voxtype.toml").read_text()
    assert settings == audio_module.voxtype_settings(
        8, short_window=True, engine="gguf", model="/m/q.gguf", backend="cpu", languages=["en"]
    )


def test_a_transcript_that_only_repeats_the_hint_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hint = "Jarvis. play, pause, skip, queue songs."
    _transcribed(monkeypatch, "play, pause, skip, queue songs.")
    request, _ = cli_run.transcribers(config.Config(), lambda: hint)

    assert not request(SAMPLES)


def test_without_the_vocabulary_hint_requests_get_none(monkeypatch: pytest.MonkeyPatch) -> None:
    heard = _transcribed(monkeypatch, "pause")
    cfg = config.Config(audio=config.AudioConfig(vocabulary_hint=False))
    request, _ = cli_run.transcribers(cfg, lambda: "Jarvis.")

    request(SAMPLES)

    assert not heard[0][0]


class _Part:
    """A stand-in for a device or listener: records that it was started and stopped."""

    def __init__(self, *_args: object, **kwargs: object) -> None:
        super().__init__()
        self.kwargs = kwargs
        self.started = False
        self.stopped = threading.Event()

    def start(self) -> Self:
        self.started = True
        return self

    def stop(self) -> None:
        graph = self.kwargs.get("graph")
        if isinstance(graph, _Part):
            graph.stop()
        self.stopped.set()

    @staticmethod
    def dictating() -> bool | None:
        return False

    @staticmethod
    def meeting() -> bool:
        return False

    voice = 0  # as the speaker's, whose lines the spoken acknowledgements are made with

    @staticmethod
    def render(_text: str) -> tuple[bytes, int]:
        return b"\x00\x01", 24000

    @staticmethod
    def play_clip(_pcm: bytes, _rate: int, _started: Callable[[], None] | None = None) -> None:
        pass


@dataclass
class _Run:
    """What `cmd_run` built and did, with a voice loop scripted by the test."""

    handlers: dict[int, Callable[[int, object], None]] = field(
        default_factory=dict[int, Callable[[int, object], None]]
    )
    parts: list[_Part] = field(default_factory=list[_Part])
    kinds: dict[str, list[_Part]] = field(default_factory=dict[str, list[_Part]])
    refresh: list[threading.Event] = field(default_factory=list[threading.Event])
    warmed: threading.Event = field(default_factory=threading.Event)
    primed: threading.Event = field(default_factory=threading.Event)
    loops: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    audit: AuditLog = field(default_factory=lambda: AuditLog(None))
    listening: list[Listening | None] = field(default_factory=list[Listening | None])
    pc_inputs: list[PcListener | None] = field(default_factory=list[PcListener | None])
    vias: list[object] = field(default_factory=list[object])
    voice_controls: list[voices.VoiceControl | None] = field(
        default_factory=list[voices.VoiceControl | None]
    )
    watch: object = field(default_factory=object)  # the service's screen watches, as built

    def part(self, *args: object, **kwargs: object) -> _Part:
        made = _Part(*args, **kwargs)
        self.parts.append(made)
        return made

    def maker(self, kind: str) -> Callable[..., _Part]:
        def make(*args: object, **kwargs: object) -> _Part:
            made = self.part(*args, **kwargs)
            self.kinds.setdefault(kind, []).append(made)
            return made

        return make


def _cmd_run(
    monkeypatch: pytest.MonkeyPatch,
    body: Callable[[_Run, Callable[[], bool]], None],
    cfg: config.Config | None = None,
    run: _Run | None = None,
    *,
    switcher: SimpleNamespace | None = None,
) -> tuple[_Run, int]:
    run = run or _Run()
    for name in (
        "Microphone",
        "Speaker",
        "Vad",
        "WakeWord",
        "AppAudio",
        "GraphWatch",
        "VoxtypeWatch",
    ):
        monkeypatch.setattr(audio_module, name, run.maker(name))

    def no_voice(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(audio_module, "make_synthesizer", no_voice)
    _transcribed(monkeypatch, "")

    def signal_handler(signum: int, handler: Callable[[int, object], None]) -> None:
        run.handlers[signum] = handler

    monkeypatch.setattr(cli_run.signal, "signal", signal_handler)
    monkeypatch.setattr(cli_run, "load_config", lambda: cfg or config.Config())
    model = SimpleNamespace(
        warm=lambda **_kw: run.warmed.set() or True,  # a stand-in
        is_loaded=lambda: True,
        load=lambda: True,
        status=lambda: "failed",  # what a suspend can leave behind
        file_missing=lambda: False,
    )
    ops = SimpleNamespace(start_refresh=run.refresh.append)

    agent = SimpleNamespace(
        prime=run.primed.set, prime_if_changed=lambda: False, prime_conversation=lambda: None
    )
    jarvis = SimpleNamespace(
        agent=agent,
        model=model,
        ops=ops,
        hint=lambda: "",
        audit=run.audit,
        switcher=switcher,
        watch=run.watch,
    )

    def build(
        _cfg: config.Config,
        *,
        listening: Listening | None = None,
        voice_control: voices.VoiceControl | None = None,
        **_kwargs: object,
    ) -> SimpleNamespace:
        run.listening.append(listening)
        run.vias.append(_kwargs.get("via"))
        run.voice_controls.append(voice_control)
        return jarvis

    monkeypatch.setattr(cli_run, "build", build)

    class Loop:
        state = "idle"

        def __init__(self, *_args: object, **kwargs: object) -> None:
            super().__init__()
            run.loops.append(kwargs)

        @staticmethod
        def set_pc_listener(pc: PcListener | None) -> None:
            pc_mute = run.loops[0]["pc_mute"]
            assert isinstance(pc_mute, mutes.PcMute)
            pc_mute.enable(enabled=pc is not None)
            run.pc_inputs.append(pc)

        @staticmethod
        def run(should_stop: Callable[[], bool]) -> None:
            body(run, should_stop)

    monkeypatch.setattr(voice_module, "VoiceLoop", Loop)
    return run, main(["run"])


@pytest.mark.parametrize("on", [False, True])
def test_the_voice_service_keeps_wake_clips_only_when_asked_and_closes_them_as_it_stops(
    monkeypatch: pytest.MonkeyPatch, *, on: bool
) -> None:
    closed: list[WakeClips] = []
    close = WakeClips.close

    def closing(clips: WakeClips) -> None:
        closed.append(clips)
        close(clips)

    monkeypatch.setattr(WakeClips, "close", closing)
    cfg = config.Config(audio=config.AudioConfig(keep_wake_clips=on))

    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        clips = run.loops[0]["clips"]
        assert isinstance(clips, WakeClips) is on

    run, code = _cmd_run(monkeypatch, body, cfg)

    assert code == 0
    assert closed == ([run.loops[0]["clips"]] if on else [])


def test_a_second_voice_service_refuses_to_start_before_it_opens_the_microphone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two would both listen and act on the same request.
    lock = cli.voice_service_lock()
    assert lock is not None

    def body(_run: _Run, _should_stop: Callable[[], bool]) -> None:
        pytest.fail("the voice loop ran")

    try:
        run, code = _cmd_run(monkeypatch, body)
    finally:
        os.close(lock)

    assert code == 1
    assert not run.kinds.get("Microphone")
    assert "already running" in capsys.readouterr().err


def test_the_voice_service_makes_what_an_older_version_left_open_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.save(config.Config())
    paths.config_file().chmod(0o644)
    paths.config_dir().chmod(0o755)
    seen: list[int] = []

    def body(_run: _Run, _should_stop: Callable[[], bool]) -> None:
        seen.append(stat.S_IMODE(paths.config_file().stat().st_mode))
        seen.append(stat.S_IMODE(paths.config_dir().stat().st_mode))

    _, code = _cmd_run(monkeypatch, body)

    assert code == 0
    assert seen == [0o600, 0o700]


def test_a_voice_service_can_start_again_once_the_last_one_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[bool] = []

    def body(_run: _Run, _should_stop: Callable[[], bool]) -> None:
        ran.append(True)

    for _ in range(2):
        _, code = _cmd_run(monkeypatch, body)
        assert code == 0

    assert ran == [True, True]


@pytest.mark.parametrize("installed", [True, False])
def test_the_spoken_voice_change_saves_only_after_the_new_voice_loads(
    monkeypatch: pytest.MonkeyPatch, *, installed: bool
) -> None:
    old = config.Config(audio=config.AudioConfig(speech_speed=1.2))
    config.save(old)
    loaded: list[str] = []
    swapped: list[Callable[[str], tuple[bytes, int]]] = []

    def speak(_text: str) -> tuple[bytes, int]:
        return b"", 24000

    def load(cfg: config.Config) -> Callable[[str], tuple[bytes, int]]:
        loaded.append(cfg.audio.voice)
        if not installed:
            msg = "the voice pack is missing"
            raise OSError(msg)
        return speak

    def swap(
        synthesize: Callable[[str], tuple[bytes, int]], _converter: Converter | None = None
    ) -> None:
        swapped.append(synthesize)

    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        (control,) = run.voice_controls
        assert control is not None
        (speaker,) = run.kinds["Speaker"]
        monkeypatch.setattr(
            speaker,
            "set_synthesizer",
            swap,
            raising=False,
        )
        monkeypatch.setattr(cli_run, "_speech_synthesizer", load)
        operation = control.operation()
        args = validate_args(operation, {"voice": "bf_emma"})
        with request_scope(foreign=False, words="Use a gentle British voice"):
            if installed:
                assert operation.run(args).ok
            else:
                with pytest.raises(OperationError, match="couldn't switch"):
                    operation.run(args)
        assert control.setting() == ("kokoro:bf_emma" if installed else old.audio.voice)
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)

    _, code = _cmd_run(monkeypatch, body, old)

    assert code == 0
    assert loaded == ["kokoro:bf_emma"]
    assert swapped == ([speak] if installed else [])
    assert config.load() == (voices.with_voice(old, "kokoro:bf_emma") if installed else old)


def test_the_run_hears_pc_audio_for_pc_audio_listen_through_the_pc_watcher_only_when_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, should_stop: Callable[[], bool]) -> None:
        del should_stop
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)

    on = config.Config(audio=config.AudioConfig(listen_to_pc=True, pc_audio_recall_s=10))
    run, code = _cmd_run(monkeypatch, body, on)

    assert code == 0
    (listening,) = run.listening
    assert listening is not None
    assert listening.hearing.recall_s == 10
    pc = run.pc_inputs[0]
    assert isinstance(pc, PcListener)
    assert pc.hearing is listening.hearing
    stopped = threading.Event()
    for _ in range(500):  # the stopper thread ends every listen
        if listening.hearing.listen(0) is None:
            stopped.set()
            break
        threading.Event().wait(0.01)
    assert stopped.is_set()

    off, code = _cmd_run(monkeypatch, body, config.Config())

    assert code == 0
    assert off.listening[0] is not None
    assert all(pc is None for pc in off.pc_inputs)


def test_a_stop_signal_only_raises_the_flag_and_the_stopper_ends_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, should_stop: Callable[[], bool]) -> None:
        assert not should_stop()
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert should_stop()
        assert all(part.stopped.wait(5) for part in run.parts if part.started)

    cfg = config.Config(audio=config.AudioConfig(listen_to_pc=True))
    run, code = _cmd_run(monkeypatch, body, cfg)

    assert code == 0
    assert set(run.handlers) == {signal.SIGTERM, signal.SIGINT}
    (refresh,) = run.refresh
    assert refresh.wait(5)
    assert run.warmed.wait(5)
    assert run.primed.wait(5)  # loaded: the model reads its prompt ahead of the first request
    (mic,), (speaker,), (pc_audio,) = (run.kinds[k] for k in ("Microphone", "Speaker", "AppAudio"))
    assert mic.started
    assert all(part.stopped.is_set() for part in (mic, speaker, pc_audio))
    assert run.pc_inputs[0] is not None
    (graph,) = run.kinds["GraphWatch"]  # one follower of PipeWire's graph, handed to the finder
    assert graph.started
    assert pc_audio.kwargs["graph"] is graph


@pytest.mark.parametrize("mode_lock_error", [False, True])
def test_startup_checks_for_expired_coding_mode_before_warming_the_model(
    monkeypatch: pytest.MonkeyPatch, *, mode_lock_error: bool
) -> None:
    run = _Run()
    checked = threading.Event()
    warmed_during_check: list[bool] = []

    def back_if_idle() -> None:
        warmed_during_check.append(run.warmed.is_set())
        checked.set()
        if mode_lock_error:
            msg = "cannot open the mode lock"
            raise OSError(msg)

    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        assert run.warmed.wait(5)
        assert checked.is_set()
        assert warmed_during_check == [False]
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)

    _cmd_run(monkeypatch, body, run=run, switcher=SimpleNamespace(back_if_idle=back_if_idle))


def test_a_loop_failure_after_a_stop_ends_the_run_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        run.handlers[signal.SIGINT](signal.SIGINT, None)
        msg = "the microphone stream ended"
        raise audio_module.AudioError(msg)

    _, code = _cmd_run(monkeypatch, body)

    assert code == 0


def test_a_loop_failure_without_a_stop_is_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    def body(_run: _Run, _should_stop: Callable[[], bool]) -> None:
        msg = "the microphone stream ended"
        raise audio_module.AudioError(msg)

    with pytest.raises(audio_module.AudioError):
        _cmd_run(monkeypatch, body)


def test_the_run_reopens_a_lost_microphone_and_notices_one_gone_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = _cmd_run(monkeypatch, lambda _run, _should_stop: None)

    (mic,) = run.kinds["Microphone"]
    assert mic.kwargs["stall_s"] == audio_module.MIC_STALL_S
    assert callable(run.loops[0]["reopen"])
    assert run.loops[0]["watching"] is run.watch  # the loop makes the screen watches' checks


@pytest.mark.parametrize(
    ("engine", "model", "expected"),
    [
        ("", "small.en", "{data}/voxtype/models/ggml-small.en.bin"),
        ("whisper", "base.en", "{data}/voxtype/models/ggml-base.en.bin"),
        ("whisper", "/models/ggml-own.bin", "/models/ggml-own.bin"),
        ("gguf", "/models/speech.gguf", "/models/speech.gguf"),
        ("parakeet", "/models/parakeet.gguf", "/models/parakeet.gguf"),
        ("gguf", "speech.gguf", None),  # a file engine reads only a full path
        ("moonshine", "base", None),  # an engine that keeps its models in its own form
        ("moonshine", "/models/base", None),
        ("", "", None),
    ],
)
def test_the_speech_model_file_is_the_one_voxtype_will_read(
    engine: str, model: str, expected: str | None
) -> None:
    audio = config.AudioConfig(transcribe_engine=engine, transcribe_model=model)

    found = cli_common.speech_model_file(audio)

    data = str(paths.xdg_data_home())
    assert (None if found is None else str(found)) == (expected and expected.format(data=data))


def test_the_run_reads_the_speech_model_into_memory_at_start_and_on_each_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[tuple[Path | None, list[None]]] = []

    class Warmer:
        def __init__(self, path: Path | None) -> None:
            super().__init__()
            self.starts: list[None] = []
            made.append((path, self.starts))

        def start(self) -> None:
            self.starts.append(None)

    monkeypatch.setattr(audio_module, "FileWarmer", Warmer)

    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        prewarm = run.loops[0]["prewarm"]
        assert callable(prewarm)
        prewarm()

    cfg = config.Config(
        audio=config.AudioConfig(transcribe_engine="gguf", transcribe_model="/models/speech.gguf")
    )
    _cmd_run(monkeypatch, body, cfg)

    ((path, starts),) = made
    assert str(path) == "/models/speech.gguf"
    assert len(starts) == 2  # as the service starts, and at the wake word


def test_with_a_speech_server_the_run_wakes_it_and_reads_no_model_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    woken: list[object] = []

    def read_here() -> None:
        pytest.fail("the speech model was read from the disk here")

    server = SimpleNamespace(wake=woken.append)
    monkeypatch.setattr("jarvis.audio.speechserver.speech_server", lambda _url: server)
    monkeypatch.setattr(audio_module, "FileWarmer", lambda _path: SimpleNamespace(start=read_here))

    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        prewarm = run.loops[0]["prewarm"]
        assert callable(prewarm)
        prewarm()

    _cmd_run(monkeypatch, body)

    assert len(woken) == 2  # as the service starts, and at the wake word


def test_the_run_follows_voxtypes_status_off_the_voice_thread_and_stops_it_with_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, should_stop: Callable[[], bool]) -> None:
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert should_stop()
        assert run.kinds["VoxtypeWatch"][0].stopped.wait(5)

    run, code = _cmd_run(monkeypatch, body)

    assert code == 0
    (watch,) = run.kinds["VoxtypeWatch"]
    assert watch.started
    kwargs = run.loops[0]
    assert (kwargs["dictating"], kwargs["meeting"]) == (watch.dictating, watch.meeting)
    assert kwargs["audit"] is run.audit


def test_a_failure_before_the_loop_runs_leaves_no_status_reader_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def serve(*_args: object, **_kwargs: object) -> object:
        msg = "the control socket is taken"
        raise OSError(msg)

    monkeypatch.setattr(cli_run, "_serve_controls", serve)
    run = _Run()

    with pytest.raises(OSError, match="socket is taken"):
        _cmd_run(monkeypatch, lambda _run, _should_stop: None, run=run)

    (watch,) = run.kinds["VoxtypeWatch"]
    assert not watch.started or watch.stopped.is_set()


@pytest.mark.parametrize("phoneme_map", [False, True])
def test_the_speaker_is_built_with_the_kokoro_phoneme_map_setting(
    monkeypatch: pytest.MonkeyPatch, *, phoneme_map: bool
) -> None:
    made: list[tuple[object, ...]] = []

    def synthesizer(*args: object, **kwargs: object) -> None:
        made.append((*args, kwargs))

    monkeypatch.setattr(audio_module, "make_synthesizer", synthesizer)

    def speaker(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(audio_module, "Speaker", speaker)
    cfg = config.Config(audio=config.AudioConfig(barge_in=False, kokoro_phoneme_map=phoneme_map))

    cli_run._speaker(cfg)  # the helper that builds the speaker from config

    ((_data, voice, speed, options),) = made
    assert isinstance(options, dict)
    kwargs = cast("dict[str, object]", options)
    language = kwargs.pop("language")
    assert (voice, speed, kwargs) == (
        "kokoro:af_heart",
        1.0,
        {
            "phoneme_map": phoneme_map,
            "fallback_voice": "",
            "bluetts": cfg.audio.bluetts,
            "pockettts": cfg.audio.pockettts,
        },
    )
    assert callable(language)
    assert not language()  # English until set_persona chooses another language


def test_the_lock_screen_is_not_asked_about_while_listening_there_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def asked() -> bool:
        pytest.fail("the lock screen was asked about")

    monkeypatch.setattr(audio_module, "screen_locked", asked)
    run, _ = _cmd_run(monkeypatch, lambda _run, _should_stop: None)

    locked = run.loops[0]["locked"]
    assert callable(locked)
    assert locked() is False


def test_with_listening_at_the_lock_screen_off_the_run_asks_the_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_module, "screen_locked", lambda: True)
    cfg = config.Config(audio=config.AudioConfig(listen_when_locked=False))
    run, _ = _cmd_run(monkeypatch, lambda _run, _should_stop: None, cfg)

    locked = run.loops[0]["locked"]
    assert callable(locked)
    assert locked() is True


def test_after_a_suspend_the_run_loads_a_failed_model_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        assert run.warmed.wait(5)  # the load at start
        run.warmed.clear()
        after_sleep = run.loops[0]["after_sleep"]
        assert callable(after_sleep)
        after_sleep()
        assert run.warmed.wait(5)

    _, code = _cmd_run(monkeypatch, body)

    assert code == 0


def test_pc_audio_switch_changes_the_running_services_listener_over_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: pytest.fail("no restart"))

    def body(run: _Run, should_stop: Callable[[], bool]) -> None:
        assert "AppAudio" not in run.kinds
        assert main(["pc-audio", "on"]) == 0
        (first,) = run.kinds["AppAudio"]
        (first_graph,) = run.kinds["GraphWatch"]
        assert first_graph.started
        report = control.send("status")
        assert report is not None
        assert report["hears_pc"]
        assert not report["pc_muted"]

        assert main(["pc-audio", "off"]) == 0
        assert first.stopped.is_set()
        assert first_graph.stopped.is_set()
        report = control.send("status")
        assert report is not None
        assert not report["hears_pc"]

        assert main(["pc-audio", "on"]) == 0
        _, second = run.kinds["AppAudio"]
        assert not second.stopped.is_set()
        (mic,), (speaker,) = run.kinds["Microphone"], run.kinds["Speaker"]
        assert not mic.stopped.is_set()
        assert not speaker.stopped.is_set()
        assert not should_stop()
        assert len(run.loops) == 1

    _, code = _cmd_run(monkeypatch, body)
    assert code == 0


def test_voice_and_speed_replace_the_running_synthesis_without_restarting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: pytest.fail("no restart"))
    built: list[tuple[str, float]] = []
    swaps: list[bool] = []

    def load(cfg: config.Config) -> Callable[[str], tuple[bytes, int]]:
        built.append((cfg.audio.voice, cfg.audio.speech_speed))
        return lambda _text: (b"", 24000)

    def swap(
        _synthesize: Callable[[str], tuple[bytes, int]],
        _converter: Converter | None = None,
        *,
        keep_converter: bool = False,
    ) -> None:
        swaps.append(keep_converter)

    def body(run: _Run, should_stop: Callable[[], bool]) -> None:
        (speaker,) = run.kinds["Speaker"]
        (mic,) = run.kinds["Microphone"]
        (voice_control,) = run.voice_controls
        assert voice_control is not None
        monkeypatch.setattr(speaker, "set_synthesizer", swap, raising=False)
        monkeypatch.setattr(cli_run, "_speech_synthesizer", load)
        assert main(["speed", "1.5"]) == 0
        assert main(["voice", "bf_emma"]) == 0
        assert voice_control.setting() == "kokoro:bf_emma"
        assert built == [("kokoro:af_heart", 1.5), ("kokoro:bf_emma", 1.5)]
        assert swaps == [True, False]
        assert not mic.stopped.is_set()
        assert not speaker.stopped.is_set()
        assert len(run.loops) == 1
        assert not should_stop()

    _, code = _cmd_run(monkeypatch, body)
    assert code == 0


def test_pc_audio_is_not_followed_unless_it_is_switched_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = _cmd_run(monkeypatch, lambda _run, _should_stop: None)

    assert all(pc is None for pc in run.pc_inputs)
    assert "AppAudio" not in run.kinds


def _record_systemctl(monkeypatch: pytest.MonkeyPatch, *, fails: str = "") -> list[tuple[str, ...]]:
    """Record every `systemctl` call, answer 0 (1 for the `fails` one), and let a unit that was
    started or restarted read as running afterwards, as systemd leaves it."""
    calls: list[tuple[str, ...]] = []
    began: set[str] = set()
    before = cli_units.unit_state

    def systemctl(*args: str) -> int:
        calls.append(args)
        if args[0] in {"start", "restart"}:
            began.update(args[1:])
        return 1 if args[0] == fails else 0

    def state(unit: str) -> str:
        return "active" if unit in began else before(unit)

    monkeypatch.setattr(cli_lifecycle, "systemctl", systemctl)
    monkeypatch.setattr(cli_units, "systemctl", systemctl)
    monkeypatch.setattr(cli_lifecycle, "unit_state", state)
    monkeypatch.setattr(cli_units, "unit_state", state)
    return calls


def _restart_calls(
    monkeypatch: pytest.MonkeyPatch, started_at: float | None
) -> list[tuple[str, ...]]:
    calls = _record_systemctl(monkeypatch)

    def started(_unit: str) -> float | None:
        return started_at

    monkeypatch.setattr(cli_lifecycle, "_started_at", started)
    assert cli.main(["restart"]) == 0
    return calls


def test_restart_restarts_strata_when_its_settings_changed_after_it_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = strata_profile_file()
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("{}")

    calls = _restart_calls(monkeypatch, profile.stat().st_mtime - 60)

    assert ("restart", "jarvis-strata.service") in calls
    assert ("restart", "jarvis.service") in calls


def test_restart_leaves_a_running_strata_alone_when_nothing_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = strata_profile_file()
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("{}")

    calls = _restart_calls(monkeypatch, profile.stat().st_mtime + 60)

    assert ("start", "jarvis-strata.service") in calls
    assert ("restart", "jarvis-strata.service") not in calls


def test_restart_writes_a_context_changed_in_the_config_to_strata_and_restarts_it(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression: only `jarvis setup` wrote Strata's profile, so a context changed in the config
    # never reached the server, which kept its old window while Jarvis planned for the new one.
    run = engine_run_config(home)
    install_engine(home / "data")
    cfg = config.Config(
        strata=config.StrataConfig(run_config=run, context=24576, vram_reserve_mib=12000)
    )
    services.write_strata_profile(cfg)
    services.write_units(cfg, paths.strata_key_file())
    written = strata_profile_file().stat().st_mtime
    config.save(cfg.model_copy(update={"strata": cfg.strata.model_copy(update={"context": 49152})}))

    calls = _restart_calls(monkeypatch, written)  # Strata started on the old profile

    args = json.loads(strata_profile_file().read_text(encoding="utf-8"))["args"]
    assert args[args.index("--max-context") + 1] == "49152"
    assert ("daemon-reload",) in calls
    assert ("restart", "jarvis-strata.service") in calls


def test_restart_leaves_strata_loaded_when_the_config_holds_what_it_runs(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = engine_run_config(home)
    install_engine(home / "data")
    cfg = config.Config(strata=config.StrataConfig(run_config=run, vram_reserve_mib=12000))
    config.save(cfg)
    services.write_strata_profile(cfg)
    services.write_units(cfg, paths.strata_key_file())

    calls = _restart_calls(monkeypatch, time.time() + 1)

    assert ("restart", "jarvis-strata.service") not in calls


def test_restart_with_a_broken_config_says_so_and_still_restarts_jarvis(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = strata_profile_file()
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("{}")
    before = profile.stat().st_mtime_ns
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text("[strata\n", encoding="utf-8")  # not TOML

    calls = _restart_calls(monkeypatch, time.time() + 1)

    assert "model server's settings were left as they were" in capsys.readouterr().out
    assert profile.read_text() == "{}"
    assert profile.stat().st_mtime_ns == before
    assert ("daemon-reload",) not in calls
    assert ("restart", "jarvis.service") in calls


def test_restart_with_a_run_config_strata_cannot_use_leaves_its_files_and_restarts_jarvis(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config(strata=config.StrataConfig(run_config=home / "gone.json")))
    services.unit_dir().mkdir(parents=True)
    (services.unit_dir() / "jarvis-strata.service").write_text("[Unit]\n", encoding="utf-8")

    calls = _restart_calls(monkeypatch, time.time() + 1)

    assert "model server's settings were left as they were" in capsys.readouterr().out
    assert not strata_profile_file().exists()
    assert (services.unit_dir() / "jarvis-strata.service").read_text(encoding="utf-8") == "[Unit]\n"
    assert ("daemon-reload",) not in calls
    assert ("restart", "jarvis.service") in calls


def test_restart_leaves_the_voice_unit_pointing_where_setup_put_it(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression: restart rewrote both units, so run from another checkout's environment it
    # pointed the owner's voice service at that checkout.
    run = engine_run_config(home)
    install_engine(home / "data")
    cfg = config.Config(strata=config.StrataConfig(run_config=run, vram_reserve_mib=12000))
    config.save(cfg)
    services.write_units(cfg, paths.strata_key_file())
    voice = services.unit_dir() / "jarvis.service"
    voice.write_text("[Service]\nExecStart=/the/owners/checkout/jarvis run\n", encoding="utf-8")

    _restart_calls(monkeypatch, time.time() + 1)

    assert (
        voice.read_text(encoding="utf-8")
        == "[Service]\nExecStart=/the/owners/checkout/jarvis run\n"
    )


def test_restart_before_setup_writes_no_unit(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = engine_run_config(home)
    install_engine(home / "data")
    config.save(config.Config(strata=config.StrataConfig(run_config=run, vram_reserve_mib=12000)))

    calls = _restart_calls(monkeypatch, None)

    assert not services.unit_dir().exists() or not any(services.unit_dir().iterdir())
    assert ("daemon-reload",) not in calls


def test_restart_that_cannot_write_strata_files_says_so_and_still_restarts_jarvis(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = engine_run_config(home)
    install_engine(home / "data")
    cfg = config.Config(strata=config.StrataConfig(run_config=run, vram_reserve_mib=12000))
    config.save(cfg)
    services.write_units(cfg, paths.strata_key_file())

    def full(_cfg: config.Config) -> Path:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(services, "write_strata_profile", full)

    calls = _restart_calls(monkeypatch, time.time() + 1)

    assert "No space left on device" in capsys.readouterr().out
    assert ("restart", "jarvis.service") in calls


def test_restart_starts_a_stopped_strata(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _restart_calls(monkeypatch, None)

    assert ("start", "jarvis-strata.service") in calls


def _states(monkeypatch: pytest.MonkeyPatch, **states: str) -> None:
    """Answer `systemctl is-active` per unit (`jarvis`, `strata`), "inactive" otherwise."""
    names = {"jarvis.service": "jarvis", "jarvis-strata.service": "strata"}

    def state(unit: str) -> str:
        return states.get(names[unit], "inactive")

    monkeypatch.setattr(cli_lifecycle, "unit_state", state)
    monkeypatch.setattr(cli_units, "unit_state", state)


def test_start_clears_a_failed_state_before_starting_both_units(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A unit that hit its start limit stays `failed` until reset (#33).
    _states(monkeypatch, jarvis="failed", strata="failed")
    calls = _record_systemctl(monkeypatch)

    assert cli.main(["start"]) == 0
    assert calls == [
        ("reset-failed", "jarvis-strata.service", "jarvis.service"),
        ("start", "jarvis-strata.service", "jarvis.service"),
    ]


def test_start_resets_only_a_unit_that_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: `reset-failed` on a stopped unit systemd had unloaded printed
    # "Unit jarvis.service not loaded" on every `jarvis start`.
    calls: list[tuple[str, ...]] = []

    def systemctl(*args: str) -> int:
        calls.append(args)
        return 0

    monkeypatch.setattr(cli_lifecycle, "systemctl", systemctl)
    monkeypatch.setattr(cli_units, "systemctl", systemctl)
    _states(monkeypatch, jarvis="inactive", strata="active")

    assert cli.main(["start"]) == 0
    assert calls == [("start", "jarvis-strata.service", "jarvis.service")]


def test_a_failed_reset_does_not_stop_start(monkeypatch: pytest.MonkeyPatch) -> None:
    # `reset-failed` fails for a unit that is not loaded; `start` then says what is wrong.
    _states(monkeypatch, jarvis="failed")
    calls = _record_systemctl(monkeypatch, fails="reset-failed")

    assert cli.main(["start"]) == 0
    assert calls[-1][0] == "start"


def test_restart_clears_a_failed_state_before_starting_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _states(monkeypatch, jarvis="failed", strata="failed")
    calls = _restart_calls(monkeypatch, None)

    assert calls[0] == ("reset-failed", "jarvis-strata.service", "jarvis.service")


def test_a_strata_start_time_is_read_to_the_microsecond() -> None:
    assert services.parse_systemd_time("Sat 2026-11-21 04:40:30.157367 UTC") == pytest.approx(
        1795236030.157367
    )
    assert services.parse_systemd_time("") is None
    assert services.parse_systemd_time("n/a") is None


def test_files_written_just_before_strata_started_in_the_same_second_are_no_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = strata_profile_file()
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("{}")

    calls = _restart_calls(monkeypatch, profile.stat().st_mtime + 0.001)

    assert ("restart", "jarvis-strata.service") not in calls


def test_doctor_fails_a_saved_model_url_that_misses_the_strata_port(
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text(
        '[model]\nbase_url = "http://127.0.0.1:8080/v1"\n[strata]\nport = 9100\n', encoding="utf-8"
    )

    assert cli.main(["doctor"]) == 1

    assert any(
        line.startswith("FAIL") and "model.base_url" in line and "9100" in line
        for line in _doctor_lines(capsys)
    )


def test_doctor_takes_a_full_path_as_the_speech_model(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model = home / "whisper" / "ggml-custom.bin"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"model")
    audio = config.AudioConfig(transcribe_model=str(model))
    config.save(config.Config(data_dir=home / "models", audio=audio))

    cli.main(["doctor"])

    assert any(line.startswith("ok ") and str(model) in line for line in _doctor_lines(capsys))


def test_screenshots_are_looked_for_where_omarchy_saves_them_then_in_pictures(
    tmp_path: Path,
) -> None:
    home = tmp_path
    env = {"OMASNAP_SCREENSHOT_DIR": str(tmp_path / "Shots")}

    assert cli_frontends._screenshot_folders(
        home, env
    ) == (  # the helper that finds the screenshot folders
        tmp_path / "Shots",
        home / "Pictures" / "Screenshots",
        home / "Pictures",
    )
    assert cli_frontends._screenshot_folders(
        home, {}
    ) == (  # the helper that finds the screenshot folders
        home / "Pictures" / "Screenshots",
        home / "Pictures",
    )


def test_doctor_says_what_the_next_save_writes_into_an_older_config() -> None:
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("schema_version = 1\n", encoding="utf-8")

    notes = cli_doctor._migration_notes()

    assert notes[0].startswith("note config file is at schema 1")
    assert str(config.backup_file(path, 1)) in notes[0]
    assert any("bypass_consent" in note for note in notes[1:])
    config.save(config.load(), base=config.load())
    assert cli_doctor._migration_notes() == []


def test_the_voice_service_records_the_seconds_of_each_start_phase_once_it_listens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        # It is recorded before the loop listens, so nothing here ran first.
        assert [e["event"] for e in run.audit.events][-1] == "service_ready"

    run, code = _cmd_run(monkeypatch, body)

    assert code == 0
    ready = [e for e in run.audit.events if e["event"] == "service_ready"]
    assert len(ready) == 1
    phases = {name: value for name, value in ready[0].items() if name not in {"ts", "event"}}
    assert set(phases) == {*cli.START_PHASES, "total"}
    seconds = [value for value in phases.values() if isinstance(value, float)]
    assert len(seconds) == len(phases)  # every phase is a number
    assert min(seconds) >= 0
    assert phases["total"] == max(seconds)


def test_the_start_clock_names_each_phase_and_the_whole() -> None:
    now = iter([0.0, 0.5, 1.25, 4.0])
    start = cli_run._StartClock(lambda: next(now))  # the run's own timer

    start.phase("config")
    start.phase("agent")

    assert start.seconds() == {"config": 0.5, "agent": 0.75, "total": 4.0}


def test_a_systemctl_call_that_hangs_is_given_up(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    timeouts: list[object] = []

    def hangs(cmd: list[str], **kwargs: object) -> object:
        timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd, 1.0)

    monkeypatch.setattr(cli_units.subprocess, "run", hangs)

    assert real_systemctl("stop", "jarvis.service") == 1
    assert "did not finish" in capsys.readouterr().out
    assert timeouts == [cli.SYSTEMCTL_S]


def test_doctor_points_an_unreachable_strata_at_jarvis_start(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No Strata key here, so the server counts as unreachable. `jarvis start` also clears a start
    # limit, which a bare `systemctl --user start` would be refused by.
    _doctor_config(home / "models")

    cli.main(["doctor"])

    line = next(shown for shown in _doctor_lines(capsys) if "Strata server" in shown)
    assert line.startswith("FAIL")
    assert line.endswith("-> jarvis start (it clears a start limit first)")


def _terminal() -> io.StringIO:
    shown = io.StringIO()
    shown.isatty = lambda: True
    return shown


def test_jarvis_ask_on_a_terminal_shows_how_the_answer_is_going(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A long think shows lines on the terminal's error stream, never in the reply on standard out.
    def handle(_text: str, hooks: Hooks) -> str:
        assert hooks.progress is not None
        hooks.progress(Progress("thinking", 120, 3.0))
        return "Done."

    def build(_cfg: object, **_kwargs: object) -> object:
        return types.SimpleNamespace(agent=types.SimpleNamespace(handle=handle))

    shown = _terminal()
    monkeypatch.setattr(cli_frontends, "build", build)
    monkeypatch.setattr(cli_entry.sys, "stderr", shown)

    assert main(["ask", "think"]) == 0

    assert shown.getvalue() == "Thinking · about 120 tokens · 40 tok/s\n"
    assert capsys.readouterr().out == "Done.\n"


def test_jarvis_ask_that_is_piped_shows_no_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Hooks] = []

    def handle(_text: str, hooks: Hooks) -> str:
        seen.append(hooks)
        return "Done."

    def build(_cfg: object, **_kwargs: object) -> object:
        return types.SimpleNamespace(agent=types.SimpleNamespace(handle=handle))

    monkeypatch.setattr(cli_frontends, "build", build)
    monkeypatch.setattr(cli_entry.sys, "stderr", io.StringIO())

    assert main(["ask", "think"]) == 0

    assert seen[0].progress is None  # nothing to show it on: the model is not asked to stream


def test_help_lists_the_commands_as_dash_dash_help_does(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["help"]) == 0
    shown = capsys.readouterr().out

    cli.build_parser().print_help()
    assert shown == capsys.readouterr().out
    assert "doctor" in shown


def _help(capsys: pytest.CaptureFixture[str], *args: str) -> str:
    """Return a command's help as a wide colour terminal would get it."""
    with contextlib.suppress(SystemExit):
        cli.main([*args, "--help"])
    return capsys.readouterr().out


def test_help_lists_every_command_once_in_groups_within_80_columns(
    capsys: pytest.CaptureFixture[str],
) -> None:
    shown = _help(capsys)
    lines = shown.splitlines()

    assert lines[0] == "usage: jarvis [<command> [options]]"
    assert "{" not in shown  # no list of every command's name in a brace
    assert "positional arguments" not in shown
    for command in cli.COMMANDS:
        if command != "overview":
            assert sum(line.split()[:1] == [command] for line in lines) == 1, command
    assert all(len(line) <= 80 for line in lines)
    for group in ("Everyday", "Running Jarvis", "Settings", "First-time setup"):
        assert f"  {group}" in lines
    assert "Run `jarvis <command> --help` for a command's options." in shown


@pytest.mark.parametrize("command", ["pause", "doctor", "unload", "chat", "logs", "status"])
def test_each_command_says_what_it_does_in_its_own_help(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    lines = _help(capsys, command).splitlines()

    description = lines[2]
    assert description[:1].isupper()
    assert description.endswith(".")


def test_every_argument_of_every_command_is_explained(capsys: pytest.CaptureFixture[str]) -> None:
    parser = cli.build_parser()
    actions = parser._actions
    commands = next(a.choices for a in actions if a.dest == "command")
    for name, command in cast("dict[str, argparse.ArgumentParser]", commands).items():
        for action in command._actions:
            assert action.help, f"{name} {action.dest}"
        assert "_" not in _help(capsys, name).split("options:")[0], name


@pytest.mark.parametrize("command", [None, *[n for _g, c in cli.COMMAND_GROUPS for n, _s in c]])
def test_every_help_page_is_plain_text_within_80_columns_on_a_wide_colour_terminal(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, command: str | None
) -> None:
    monkeypatch.setenv("COLUMNS", "160")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)

    shown = _help(capsys, *([command] if command else []))

    assert "\x1b[" not in shown
    assert all(len(line) <= 80 for line in shown.splitlines()), command


@pytest.mark.parametrize(
    ("command", "said"),
    [
        ("restart", "model server"),
        ("spotify-login", "waits"),
        ("pc-audio", "with no argument"),
        ("wake", "with no argument"),
    ],
)
def test_help_says_what_each_option_really_does(
    capsys: pytest.CaptureFixture[str], command: str, said: str
) -> None:
    assert said in " ".join(_help(capsys, command).split()).casefold()


def test_the_overview_asks_systemd_for_each_unit_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[str] = []

    def state(unit: str) -> str:
        asked.append(unit)
        return "inactive"

    monkeypatch.setattr(cli_status, "unit_state", state)

    assert main([]) == 0
    capsys.readouterr()
    assert len(asked) <= 4, asked  # each one can take seconds when systemd is slow


def test_a_mistyped_command_gets_a_suggestion(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["stauts"])

    assert "maybe you meant 'status'?" in capsys.readouterr().err


def test_no_arguments_names_the_units_in_plain_words_and_points_at_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([]) == 0
    lines = capsys.readouterr().out.splitlines()

    assert lines[0] == "jarvis: stopped   model server: stopped"
    assert not any(line.startswith("commands:") for line in lines)
    assert "All commands: jarvis help" in lines


def test_setup_without_a_run_config_saves_the_config_and_says_what_comes_next(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _stub_subprocess(monkeypatch)

    assert main(["setup", "--spotify-client-id", "abc"]) == 0

    assert config.load().spotify.client_id == "abc"
    assert "strata launch" in capsys.readouterr().out
    assert not (home / "config" / "systemd" / "user" / "jarvis-strata.service").exists()
    assert calls == []


@pytest.mark.usefixtures("home")
def test_setup_flags_write_the_persona(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_subprocess(monkeypatch)

    assert (
        main(
            [
                "setup",
                "--name",
                "Friday",
                "--personality",
                "a calm assistant for the owner's PC",
                "--traits",
                "warm, but brief; patient",
                "--address",
                "boss",
            ]
        )
        == 0
    )

    persona = config.load().persona
    assert persona.name == "Friday"
    assert persona.personality == "a calm assistant for the owner's PC"
    assert persona.traits == ("warm, but brief", "patient")  # split on semicolons, not commas
    assert persona.address == "boss"


@pytest.mark.usefixtures("home")
def test_setup_with_persona_flags_still_answers_an_agent_in_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_subprocess(monkeypatch)

    assert main(["setup", "--agent", "--name", "Friday"]) == 0

    answer = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (answer["command"], answer["ok"], answer["exit"]) == ("setup", True, 0)
    assert config.load().persona.name == "Friday"


@pytest.mark.usefixtures("home")
def test_setup_leaves_the_persona_alone_without_its_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_subprocess(monkeypatch)
    config.save(config.Config(persona=config.PersonaConfig(name="Friday", address="boss")))

    assert main(["setup", "--address", ""]) == 0  # an empty value clears it

    persona = config.load().persona
    assert (persona.name, persona.address) == ("Friday", "")
    assert persona.traits == config.PERSONA_TRAITS


@pytest.mark.parametrize(
    ("flags", "said"),
    [
        (["--name", "  "], "name must not be empty"),
        (["--name", "n" * 41], "persona.name must be one line of at most 40"),
        (["--personality", "p\x07q"], "persona.personality must be one line"),
        (["--traits", ";".join(["trait"] * 9)], "at most 8 traits"),
        (["--address", "a" * 31], "persona.address must be one line of at most 30"),
    ],
)
def test_setup_refuses_an_invalid_persona_and_writes_nothing(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    said: str,
) -> None:
    calls = _stub_subprocess(monkeypatch)

    assert main(["setup", *flags]) == 2

    err = capsys.readouterr().err
    assert said in err
    assert "Value error" not in err  # the message alone, not pydantic's wrapping
    assert calls == []
    assert not (home / "config").exists()


def test_the_chat_sets_the_persona_as_text_and_audits_it() -> None:
    config.save(config.Config())

    cli_shared.set_shared("persona.name", "  Friday ")
    cli_shared.set_shared("persona.traits", "calm; precise ;; warm, but brief")
    cli_shared.set_shared("persona.address", "")

    persona = config.load().persona
    assert persona.name == "Friday"
    assert persona.traits == ("calm", "precise", "warm, but brief")
    shown = {s.key: s for s in cli_shared.shared_settings()}
    assert shown["persona.name"].value == "Friday"
    assert shown["persona.traits"].value == "calm; precise; warm, but brief"
    assert shown["persona.name"].text
    assert shown["persona.name"].section == "Persona"
    assert shown["persona.name"].values == ()
    events = [json.loads(line) for line in paths.audit_file().read_text().splitlines()]
    assert [(e["event"], e["setting"]) for e in events] == [
        ("setting_changed", "persona.name"),
        ("setting_changed", "persona.traits"),
        ("setting_changed", "persona.address"),
    ]


def test_the_default_traits_survive_a_round_trip_through_the_chats_text_row() -> None:
    config.save(config.Config())
    shown = {s.key: s for s in cli_shared.shared_settings()}

    cli_shared.set_shared("persona.traits", str(shown["persona.traits"].value))

    assert config.load().persona.traits == config.PERSONA_TRAITS


@pytest.mark.parametrize(
    ("key", "value", "said"),
    [
        ("persona.name", "", "The name must not be empty"),
        ("persona.personality", "x" * 4001, "The personality must be one line of at most 4000"),
        ("persona.traits", ";".join(["t"] * 9), "The traits list holds at most 8 traits"),
        ("persona.traits", "t" * 101, "Each trait must be one line of at most 100"),
        ("persona.address", "a\x07", "The form of address must be one line of at most 30"),
    ],
)
def test_the_chat_refuses_an_invalid_persona_in_plain_words_and_saves_nothing(
    key: str, value: str, said: str
) -> None:
    config.save(config.Config())
    before = paths.config_file().read_text(encoding="utf-8")

    with pytest.raises(config.ConfigError, match=f"^{said}"):
        cli_shared.set_shared(key, value)

    assert paths.config_file().read_text(encoding="utf-8") == before
    assert not paths.audit_file().exists()


def test_doctor_fails_a_run_config_it_cannot_use_and_says_how_to_fix_it(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config(strata=config.StrataConfig(run_config=home / "gone.json")))

    assert cli.main(["doctor"]) == 1

    out = _doctor_lines(capsys)
    assert any(line.startswith("FAIL") and "gone.json" in line for line in out)


def test_doctor_checks_the_learned_expert_profile_when_the_engine_learns(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = engine_run_config(home)
    data = json.loads(run.read_text(encoding="utf-8"))
    data["args"] += ["--expert-profile", str(home / "models" / "q4.gguf")]
    run.write_text(json.dumps(data), encoding="utf-8")
    config.save(config.Config(strata=config.StrataConfig(run_config=run)))

    cli.main(["doctor"])

    out = _doctor_lines(capsys)
    assert any(line.startswith("FAIL") and "expert profile" in line for line in out)


def test_setup_refuses_an_engine_that_would_fill_the_card_and_says_how_to_fix_it(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_subprocess(monkeypatch)
    run = engine_run_config(home)
    install_engine(home / "data")
    config.save(config.Config(strata=config.StrataConfig(vram_reserve_mib=0)))  # none set

    assert main(["setup", "--run-config", str(run)]) == 2

    assert "strata.vram_reserve_mib" in capsys.readouterr().err


def test_doctor_names_a_missing_model_drive_and_fails_vram_left_for_games(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = engine_run_config(home)
    (home / "models" / "q4.gguf").unlink()
    config.save(config.Config(strata=config.StrataConfig(run_config=run, vram_reserve_mib=0)))

    cli.main(["doctor"])

    out = _doctor_lines(capsys)
    assert any(
        line.startswith("FAIL") and "q4.gguf" in line and "mount its drive" in line for line in out
    )
    assert any(line.startswith("FAIL") and "VRAM left for games" in line for line in out)


def test_doctor_fails_an_empty_learned_expert_profile(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = engine_run_config(home)
    data = json.loads(run.read_text(encoding="utf-8"))
    data["args"] += ["--expert-profile", str(home / "models" / "q4.gguf")]
    run.write_text(json.dumps(data), encoding="utf-8")
    cfg = config.Config(strata=config.StrataConfig(run_config=run, vram_reserve_mib=12000))
    config.save(cfg)
    learned = services.expert_profile_file(cfg)
    learned.parent.mkdir(parents=True, exist_ok=True)
    learned.write_bytes(b"")

    cli.main(["doctor"])

    out = _doctor_lines(capsys)
    assert any(line.startswith("FAIL") and "expert profile" in line for line in out)


def _fake_jarvis(monkeypatch: pytest.MonkeyPatch, heard: str) -> list[config.Config]:
    """Build a Jarvis whose request transcriber hears `heard`; return the configs it was given."""
    given: list[config.Config] = []

    def build(_cfg: config.Config, *, via: str | None = None, session: str = "") -> object:
        assert via == "speech-test"
        assert not session
        ops = SimpleNamespace(refresh=lambda: None, artist_names=lambda: ["Glass Harbor"])
        return SimpleNamespace(ops=ops, hint=lambda: "")

    def transcribe(_samples: object) -> str:
        return heard

    def transcribers(
        cfg: config.Config, _hint: Callable[[], str], _settings_file: str = ""
    ) -> tuple[object, object]:
        given.append(cfg)
        return transcribe, transcribe

    monkeypatch.setattr(cli_speech, "build", build)
    monkeypatch.setattr(cli_speech, "transcribers", transcribers)
    return given


def test_a_speech_test_score_reports_and_saves_each_result_privately(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from jarvis import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis.audio, as the command does

    folder = home / "set"
    answers = iter(["", "play glass harbor"])
    speechtest.record(
        folder,
        [speechtest.Card("artist", "Ask.", "Glass Harbor")],
        lambda: np.ones(1600, dtype=np.int16),
        lambda _samples: "play grass harbor",
        ask=lambda _prompt: next(answers),
        show=lambda _line: None,
    )
    given = _fake_jarvis(monkeypatch, "play grass harbor")
    out = home / "score.json"

    code = main(["speech-test", "score", "--dir", str(folder), "--out", str(out), "--no-hint"])

    assert code == 0
    assert "names heard 0 of 1" in capsys.readouterr().out
    assert json.loads(out.read_text(encoding="utf-8"))[0]["errors"] == 1
    assert out.stat().st_mode & 0o777 == 0o600
    assert not given[0].audio.vocabulary_hint


def test_a_speech_test_score_can_try_another_engine_and_model(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given = _fake_jarvis(monkeypatch, "")

    assert main(["speech-test", "score", "--dir", str(home / "none"), "--engine", "parakeet"]) == 0
    assert main(["speech-test", "score", "--dir", str(home / "none"), "--model", "base.en"]) == 0

    assert (given[0].audio.transcribe_engine, given[1].audio.transcribe_model) == (
        "parakeet",
        "base.en",
    )
    assert given[0].audio.vocabulary_hint == config.Config().audio.vocabulary_hint


@pytest.mark.parametrize(
    ("options", "asked"),
    [([], True), (["--engine", "gguf"], False), (["--model", "base.en"], False)],
)
def test_a_speech_test_of_another_engine_or_model_is_not_heard_by_the_speech_server(
    home: Path, monkeypatch: pytest.MonkeyPatch, options: list[str], asked: bool
) -> None:
    given = _fake_jarvis(monkeypatch, "")
    server = "http://127.0.0.1:8178"
    config.save(config.Config(audio=config.AudioConfig(speech_server=server)))

    assert main(["speech-test", "score", "--dir", str(home / "none"), *options]) == 0

    assert given[0].audio.speech_server == (server if asked else "")


def test_a_speech_test_score_leaves_the_settings_of_a_running_jarvis_alone(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running Jarvis rereads its Voxtype settings for each request; others' would break it."""
    _fake_build(monkeypatch)
    running = paths.config_dir() / "voxtype.toml"
    running.parent.mkdir(parents=True, exist_ok=True)
    running.write_text("# Jarvis's own\n")
    model = "/m/p.gguf"
    args = ["speech-test", "score", "--dir", str(home / "none"), "--engine", "parakeet"]

    assert main([*args, "--model", model]) == 0

    assert running.read_text() == "# Jarvis's own\n"
    tried = tomllib.loads((paths.config_dir() / "voxtype-speech-test.toml").read_text())
    assert tried["parakeet"] == {"model": model}


def _fake_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build a Jarvis with no artists, keeping the real transcribers."""

    def build(_cfg: config.Config, *, via: str | None = None) -> object:
        assert via == "speech-test"
        ops = SimpleNamespace(refresh=lambda: None, artist_names=list)
        return SimpleNamespace(ops=ops, hint=str)

    monkeypatch.setattr(cli_speech, "build", build)


def test_a_speech_test_says_when_a_model_path_cannot_go_in_voxtype_settings(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A path given on the command line can hold bytes that are not UTF-8; no traceback."""
    _fake_build(monkeypatch)
    args = ["speech-test", "score", "--dir", str(home / "none"), "--engine", "parakeet"]

    assert main([*args, "--model", "/m/\udcff.gguf"]) == 1

    assert "UTF-8" in capsys.readouterr().err


def test_a_speech_test_compares_two_saved_scores(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    row = {"id": "0001", "kind": "artist", "music": False, "heard": "", "words": 3, "seconds": 0.1}
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    first.write_text(json.dumps([{**row, "errors": 1, "name_heard": False}]), encoding="utf-8")
    second.write_text(json.dumps([{**row, "errors": 0, "name_heard": True}]), encoding="utf-8")

    assert main(["speech-test", "compare", str(first), str(second)]) == 0

    assert "0 heard only by the first, 1 only by the second (p = 1.000" in capsys.readouterr().out


def test_a_speech_test_compare_needs_two_scores(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["speech-test", "compare", "only-one.json"]) == 2

    assert "two score files" in capsys.readouterr().err


def test_a_speech_test_records_the_cards_with_music_marked_and_lets_the_mic_go(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from jarvis import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis.audio, as the command does

    _fake_jarvis(monkeypatch, "play glass harbor")
    stopped: list[bool] = []

    def listener(_cfg: config.Config) -> tuple[object, object]:
        return (lambda: np.ones(1600, dtype=np.int16)), (lambda: stopped.append(True))

    monkeypatch.setattr(cli_speech, "_listener", listener)
    starts: list[str] = []

    def answer(prompt: str = "") -> str:
        """Speak for the first card, confirm what was heard, then stop at the second."""
        if "Press Enter" not in prompt:
            return ""
        starts.append(prompt)
        return "q" if len(starts) > 1 else ""

    monkeypatch.setattr("builtins.input", answer)
    folder = home / "set"

    assert main(["speech-test", "record", "--dir", str(folder), "--count", "3", "--music"]) == 0

    saved = speechtest.read_set(folder)
    assert [entry["music"] for entry in saved] == [True]
    assert stopped == [True]
    assert "Saved 1 requests" in capsys.readouterr().out


def test_a_speech_test_will_not_record_while_jarvis_is_listening(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_jarvis(monkeypatch, "")
    opened: list[bool] = []

    def send(_command: str, _path: object = None, timeout: float = 10.0) -> dict[str, object]:
        assert timeout <= 1
        return {"ok": True, "paused": False}

    def listener(_cfg: config.Config) -> None:
        opened.append(True)

    monkeypatch.setattr(cli_speech.control, "send", send)
    monkeypatch.setattr(cli_speech, "_listener", listener)

    assert main(["speech-test", "record", "--dir", str(home / "set")]) == 1

    assert "jarvis pause" in capsys.readouterr().err
    assert not opened


@pytest.mark.parametrize("count", ["0", "-2", "many"])
def test_a_speech_test_needs_a_positive_count(
    count: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        main(["speech-test", "record", "--count", count])

    assert "--count" in capsys.readouterr().err


def test_a_speech_test_compare_says_when_a_score_cannot_be_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")

    assert main(["speech-test", "compare", str(broken), str(tmp_path / "missing.json")]) == 2

    assert "could not be read" in capsys.readouterr().err


def test_a_speech_test_records_while_jarvis_is_paused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_jarvis(monkeypatch, "")
    opened: list[bool] = []

    def send(_command: str, _path: object = None, timeout: float = 10.0) -> dict[str, object]:
        assert timeout <= 1
        return {"ok": True, "paused": True}

    def listener(_cfg: config.Config) -> tuple[object, object]:
        opened.append(True)
        return (lambda: None), (lambda: None)

    monkeypatch.setattr(cli_speech.control, "send", send)
    monkeypatch.setattr(cli_speech, "_listener", listener)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "q")

    assert main(["speech-test", "record", "--dir", str(home / "set")]) == 0
    assert opened == [True]


def test_a_speech_test_compare_says_when_a_score_has_the_wrong_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    odd = tmp_path / "odd.json"
    odd.write_text('{"id": "0001"}', encoding="utf-8")

    assert main(["speech-test", "compare", str(odd), str(odd)]) == 2

    assert "could not be read" in capsys.readouterr().err


# --- what setup leaves to the owner, said by the doctor ---------------------------------------


def _doctor_with_tools(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], missing: set[str]
) -> list[str]:
    real = shutil.which

    def which(name: str) -> str | None:
        return None if name in missing else real(name)

    monkeypatch.setattr(cli_doctor.shutil, "which", which)
    cli.main(["doctor"])
    return _doctor_lines(capsys)


def test_doctor_checks_the_volume_tool(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_config(home / "models")
    lines = _doctor_with_tools(monkeypatch, capsys, {"wpctl"})
    assert any(line.startswith("FAIL tool wpctl") for line in lines)


def test_doctor_notes_a_missing_media_player_tool_without_failing(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_config(home / "models")
    lines = _doctor_with_tools(monkeypatch, capsys, {"playerctl"})
    (line,) = [line for line in lines if "playerctl" in line]
    assert line.startswith("note ")
    assert "pacman -S playerctl" in line


@pytest.mark.parametrize(("tool", "package"), [("grim", "grim"), ("wl-copy", "wl-clipboard")])
def test_doctor_notes_a_missing_screenshot_tool_without_failing(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool: str,
    package: str,
) -> None:
    _doctor_config(home / "models")
    lines = _doctor_with_tools(monkeypatch, capsys, {tool})
    (line,) = [line for line in lines if f"tool {tool}" in line]
    assert line.startswith("note ")
    assert f"pacman -S {package}" in line


def test_doctor_fails_a_missing_browser(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The browser is part of Jarvis: with it switched on (the chat's default), it must be there.
    _doctor_config(home / "models")
    lines = _doctor_with_tools(monkeypatch, capsys, {"agent-browser"})
    (line,) = [line for line in lines if "agent-browser" in line]
    assert line.startswith("FAIL tool agent-browser")
    assert "install.sh" in line or "README" in line


def test_doctor_says_nothing_of_the_browser_when_it_is_switched_off(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_config(home / "models")
    cfg = config.load()
    config.save(cfg.model_copy(update={"chat": cfg.chat.model_copy(update={"browser": False})}))
    lines = _doctor_with_tools(monkeypatch, capsys, {"agent-browser"})
    assert not [line for line in lines if "agent-browser" in line]


def _doctor_with_agent_browser(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> list[str]:
    """Run doctor with agent-browser on PATH and no system Chrome, Chromium or Brave."""
    real = shutil.which

    def which(name: str) -> str | None:
        if name == "agent-browser":
            return "/usr/bin/agent-browser"
        if "chrom" in name or "brave" in name:
            return None
        return real(name)

    monkeypatch.setattr(cli_doctor.shutil, "which", which)
    cli.main(["doctor"])
    return [line for line in _doctor_lines(capsys) if "agent-browser" in line]


def test_doctor_fails_agent_browser_without_a_chrome_to_drive(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_config(home / "models")

    found, chrome = _doctor_with_agent_browser(monkeypatch, capsys)

    assert found.startswith("ok   tool agent-browser")
    assert chrome.startswith("FAIL Chrome for agent-browser")
    assert "agent-browser install" in chrome


@pytest.mark.parametrize(
    "chrome",
    [
        ".agent-browser/browsers/chrome-158.0.1/chrome-linux64/chrome",
        ".agent-browser/browsers/chrome-158.0.1/chrome",
        ".cache/puppeteer/chrome/linux-158.0.1/chrome-linux64/chrome",
        ".cache/ms-playwright/chromium-1200/chrome-linux/chrome",
    ],
)
def test_doctor_passes_agent_browser_with_its_chrome(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], chrome: str
) -> None:
    _doctor_config(home / "models")
    (home / chrome).parent.mkdir(parents=True)
    (home / chrome).write_bytes(b"")

    lines = _doctor_with_agent_browser(monkeypatch, capsys)

    assert len(lines) == 2
    assert all(line.startswith("ok ") for line in lines)


@pytest.mark.parametrize(
    ("audio", "checked"),
    [
        (config.AudioConfig(), True),  # follow-ups shut while other audio plays: pw-dump tells
        (config.AudioConfig(follow_up_over_audio=True), False),
        (config.AudioConfig(follow_up_over_audio=True, listen_to_pc=True), True),
    ],
)
def test_doctor_checks_pw_dump_when_jarvis_needs_what_plays(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    audio: config.AudioConfig,
    *,
    checked: bool,
) -> None:
    config.save(config.Config(data_dir=home / "models", audio=audio))

    lines = _doctor_with_tools(monkeypatch, capsys, {"pw-dump"})

    assert any(line.startswith("FAIL tool pw-dump") for line in lines) is checked


def test_doctor_notes_a_spotify_login_without_the_playlist_permissions(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_config(home / "models")
    _login(9.5)
    stored = json.loads(paths.spotify_token_file().read_text(encoding="utf-8"))
    write_private_json(paths.spotify_token_file(), {**stored, "scope": "user-read-playback-state"})

    cli.main(["doctor"])
    notes = [
        line for line in _doctor_lines(capsys) if line.startswith("note ") and "Spotify" in line
    ]

    assert len(notes) == 1
    assert "jarvis spotify-login" in notes[0]


@pytest.mark.parametrize("changes", [False, True])
def test_doctor_asks_for_the_playlist_changing_permissions_only_when_they_are_on(
    home: Path, capsys: pytest.CaptureFixture[str], *, changes: bool
) -> None:
    spotify = config.SpotifyConfig(client_id="abc", playlist_changes=changes)
    config.save(config.Config(data_dir=home / "models", spotify=spotify))
    _login(9.5)
    stored = json.loads(paths.spotify_token_file().read_text(encoding="utf-8"))
    granted = " ".join(SCOPES)  # everything but changing playlists
    write_private_json(paths.spotify_token_file(), {**stored, "scope": granted})

    cli.main(["doctor"])
    notes = [
        line for line in _doctor_lines(capsys) if line.startswith("note ") and "Spotify" in line
    ]

    assert len(notes) == int(changes)
    assert all("playlist-modify-private" in note for note in notes)


@pytest.mark.parametrize(("limit", "noted"), [("8388608", True), ("infinity", False), ("", False)])
def test_doctor_notes_when_the_model_cannot_be_locked_in_ram(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    limit: str,
    *,
    noted: bool,
) -> None:
    _doctor_config(home / "models")
    monkeypatch.setattr(cli_doctor, "_user_memlock_limit", lambda: limit)

    cli.main(["doctor"])
    notes = [line for line in _doctor_lines(capsys) if "lock" in line and line.startswith("note ")]

    assert bool(notes) is noted
    if noted:
        assert "keeping-the-model-in-ram" in notes[0]


@pytest.mark.parametrize(("limit", "noted"), [("1999", True), ("2000", False)])
def test_doctor_says_nothing_of_a_lock_limit_the_model_fits_in(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    *,
    noted: bool,
) -> None:
    model = home / "models" / "q4.gguf"
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_bytes(b"x" * 2000)
    run = engine_run_config(home, model)
    config.save(config.Config(data_dir=home / "models", strata=config.StrataConfig(run_config=run)))
    monkeypatch.setattr(cli_doctor, "_user_memlock_limit", lambda: limit)

    notes = cli_doctor._memlock_notes(config.load())  # the note itself

    assert bool(notes) is noted


def test_doctor_notes_a_lock_limit_that_only_coding_mode_meets(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = home / "models" / "q4.gguf"
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_bytes(b"x" * 2000)
    run = engine_run_config(home, model)
    config.save(
        config.Config(
            data_dir=home / "models",
            strata=config.StrataConfig(run_config=run, keep_in_ram=False),
            coding=config.CodingConfig(keep_in_ram=True),
        )
    )
    monkeypatch.setattr(cli_doctor, "_user_memlock_limit", lambda: "1000")

    notes = cli_doctor._memlock_notes(config.load())  # the note itself

    assert len(notes) == 1
    assert "in coding mode" in notes[0]


def _drafting_run_config(home: Path, name: str, sampling: dict[str, float] | None = None) -> Path:
    """A run config whose engine drafts with MTP, as `strata launch` writes for Flash-Next."""
    run = engine_run_config(home / name)
    data = json.loads(run.read_text(encoding="utf-8"))
    data["args"] = [*data["args"], "--mtp", str(home / name / "mtp")]
    if sampling is not None:
        data["sampling"] = sampling
    run.write_text(json.dumps(data), encoding="utf-8")
    return run


@pytest.mark.parametrize(
    ("temperature", "sampling", "warned"),
    [("model", None, True), (1.0, None, False), ("model", {"temperature": 0.6}, False)],
)
def test_doctor_warns_when_coding_mode_would_be_sampled_greedily(
    home: Path,
    temperature: float | Literal["model"],
    sampling: dict[str, float] | None,
    *,
    warned: bool,
) -> None:
    # Strata keeps a request with no sampling fields greedy when its engine drafts with MTP.
    config.save(
        config.Config(
            strata=config.StrataConfig(
                run_config=_drafting_run_config(home, "normal"),
                coding_run_config=_drafting_run_config(home, "coder", sampling),
            ),
            model=config.ModelConfig(thinking_temperature=1.0),
            coding=config.CodingConfig(temperature=temperature),
        )
    )

    notes = cli_doctor._greedy_notes(config.load())  # the note itself

    assert bool(notes) is warned
    if warned:
        assert notes[0].startswith("warning: coding mode")
        assert "coding.temperature" in notes[0]


@pytest.mark.parametrize(
    ("model", "key"),
    [
        (config.ModelConfig(temperature=None, thinking_temperature=1.0), "model.temperature"),
        # #159: a thinking call sends no temperature by default, so it is greedy there too.
        (config.ModelConfig(), "model.thinking_temperature"),
    ],
)
def test_doctor_warns_of_greedy_sampling_in_the_normal_mode_too(
    home: Path, model: config.ModelConfig, key: str
) -> None:
    cfg = config.Config(
        strata=config.StrataConfig(run_config=_drafting_run_config(home, "normal")),
        model=model,
        coding=config.CodingConfig(temperature=0.6),
    )

    notes = cli_doctor._greedy_notes(cfg)  # the note itself

    assert len(notes) == 1
    assert notes[0].startswith("warning: the normal mode")
    assert f"{key} is" in notes[0]


def test_doctor_warns_of_greedy_sampling_only_on_a_strata_that_still_decodes_so(
    home: Path,
) -> None:
    # Strata 0.2.22 (Control 0.1.69) samples a request that names no sampling as the card says.
    cfg = config.Config(
        strata=config.StrataConfig(run_config=_drafting_run_config(home, "normal")),
        model=config.ModelConfig(temperature=None, thinking_temperature=1.0),
        coding=config.CodingConfig(temperature=0.6),
    )
    control = services.strata_components(cfg) / "control"
    control.mkdir(parents=True)
    active = control / "active.json"
    greedy = cli_doctor._greedy_notes  # the note itself

    active.write_text('{"version": "0.1.70", "folder": "0.1.70"}', encoding="utf-8")
    assert greedy(cfg) == []
    active.write_text('{"version": "0.1.66", "folder": "0.1.66"}', encoding="utf-8")
    assert len(greedy(cfg)) == 1


def test_doctor_says_nothing_of_sampling_without_mtp_drafting(home: Path) -> None:
    cfg = config.Config(
        strata=config.StrataConfig(run_config=engine_run_config(home)),
        model=config.ModelConfig(temperature=None),
    )

    assert cli_doctor._greedy_notes(cfg) == []  # the note itself


def test_tools_lists_every_tool_with_its_setting(capsys: pytest.CaptureFixture[str]) -> None:
    config.save(config.Config(spotify=config.SpotifyConfig(client_id="id")))

    assert main(["tools"]) == 0

    out = capsys.readouterr().out
    assert any(line.split()[:2] == ["web_search", "on"] for line in out.splitlines())
    assert any(line.split()[:2] == ["stop_process", "on"] for line in out.splitlines())


def test_tools_sets_one_saves_audits_and_restarts_the_voice_service(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config(spotify=config.SpotifyConfig(client_id="id")))
    restarts: list[bool] = []
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: restarts.append(True) or True)

    assert main(["tools", "reddit_search", "off"]) == 0
    assert capsys.readouterr().out.strip() == "reddit_search: off"
    assert config.load().boundaries.classes == {"reddit_search": "deny"}
    assert main(["tools", "reddit_search", "default"]) == 0
    assert config.load().boundaries.classes == {}

    events = [json.loads(line) for line in paths.audit_file().read_text().splitlines()]
    assert [(e["event"], e["op"], e["was"], e["to"], e["source"]) for e in events] == [
        ("tool_class_changed", "reddit_search", "safe", "deny", "cli"),
        ("tool_class_changed", "reddit_search", "deny", "safe", "cli"),
    ]
    assert len(restarts) == 2


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (["tools", "no_such_tool", "off"], "no tool is called"),
        (["tools", "web_search"], "say how to set it"),
    ],
)
def test_tools_refuses_what_it_cannot_set(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str], said: str
) -> None:
    config.save(config.Config(spotify=config.SpotifyConfig(client_id="id")))
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: True)

    assert main(argv) == 2
    assert said in capsys.readouterr().err
    assert config.load().boundaries.classes == {}


def test_speed_shows_and_sets_how_fast_jarvis_speaks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config())
    restarts: list[bool] = []
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: restarts.append(True) or True)

    assert main(["speed"]) == 0
    assert capsys.readouterr().out.strip() == "speech speed: 1"
    assert main(["speed", "2.5"]) == 0
    assert config.load().audio.speech_speed == pytest.approx(2.5)
    assert capsys.readouterr().out.strip() == "speech speed: 2.5"
    assert restarts == []


@pytest.mark.parametrize("value", ["3.5", "0.2", "fast", "nan"])
def test_speed_refuses_a_value_outside_its_range(
    capsys: pytest.CaptureFixture[str], value: str
) -> None:
    config.save(config.Config())

    with pytest.raises(SystemExit):
        main(["speed", value])

    assert "a speed from 0.5 to 3" in capsys.readouterr().err
    assert config.load().audio.speech_speed == pytest.approx(1.0)


def test_the_config_takes_a_speed_up_to_three() -> None:
    assert config.AudioConfig(speech_speed=3.0).speech_speed == pytest.approx(3.0)
    with pytest.raises(ValueError, match="less than or equal to 3"):
        config.AudioConfig(speech_speed=3.1)


def test_a_tool_changed_from_the_chat_is_audited_as_such_and_restarts_nothing_yet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.save(config.Config(spotify=config.SpotifyConfig(client_id="id")))
    restarts: list[bool] = []
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: restarts.append(True) or True)

    now = cli_settings.next_tool_setting("write_file")

    assert now.label == "off"
    (event,) = [json.loads(line) for line in paths.audit_file().read_text().splitlines()]
    assert (event["was"], event["to"], event["source"]) == ("safe", "deny", "chat")
    assert restarts == []


def test_a_tool_stepped_back_from_the_chat_goes_the_other_way_round_its_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.save(config.Config(spotify=config.SpotifyConfig(client_id="id")))
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: True)

    back = cli_settings.next_tool_setting("write_file", -1)
    on = cli_settings.next_tool_setting("write_file")

    assert back.label == "off"  # on and off: back is the same turn
    assert on.label == "on"
    events = [json.loads(line) for line in paths.audit_file().read_text().splitlines()]
    assert [(e["was"], e["to"]) for e in events] == [("safe", "deny"), ("deny", "safe")]


def test_the_chat_sets_jarvis_settings_and_audits_them() -> None:
    config.save(config.Config())

    cli_shared.set_shared("audio.speech_speed", 1.5)

    loaded = config.load()
    assert loaded.audio.speech_speed == pytest.approx(1.5)
    events = [json.loads(line) for line in paths.audit_file().read_text().splitlines()]
    assert [(e["event"], e.get("setting"), e["source"]) for e in events] == [
        ("setting_changed", "audio.speech_speed", "chat"),
    ]
    shown = {s.key: s.value for s in cli_shared.shared_settings()}
    assert shown["audio.speech_speed"] == pytest.approx(1.5)


def test_the_chat_sets_the_voice_browser_and_when_the_browser_closes() -> None:
    config.save(config.Config())

    cli_shared.set_shared("agent.browser", True)
    cli_shared.set_shared("browser.idle_close_s", 300.0)

    loaded = config.load()
    assert loaded.agent.browser is True
    assert loaded.browser.idle_close_s == pytest.approx(300.0)
    events = [json.loads(line) for line in paths.audit_file().read_text().splitlines()]
    assert [(e["event"], e.get("setting"), e["source"]) for e in events] == [
        ("setting_changed", "agent.browser", "chat"),
        ("setting_changed", "browser.idle_close_s", "chat"),
    ]
    shown = {s.key: s for s in cli_shared.shared_settings()}
    assert shown["agent.browser"].value is True
    assert shown["agent.browser"].section == "Voice"
    assert shown["browser.idle_close_s"].value == pytest.approx(300.0)
    assert shown["browser.idle_close_s"].section == "Chat"
    for value in shown["browser.idle_close_s"].values:  # each one the config takes
        config.BrowserConfig(idle_close_s=cast("float", value))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("audio.voice", "x"),
        ("audio.speech_speed", 9.0),
        ("strata.port", 1),
        ("browser.idle_close_s", 45.0),
        ("chat.browser", False),  # the chat's own setting, not one of Jarvis's
    ],
)
def test_the_chat_cannot_set_what_it_does_not_offer(key: str, value: object) -> None:
    config.save(config.Config())

    with pytest.raises(config.ConfigError, match="cannot set"):
        cli_shared.set_shared(key, value)


def test_a_restart_that_fails_says_the_old_settings_still_hold(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unit_state(_unit: str) -> str:
        return "active"

    def systemctl(*args: str) -> int:
        return 1 if args[0] == "restart" else 0

    monkeypatch.setattr(cli_units, "unit_state", unit_state)
    monkeypatch.setattr(cli_units, "systemctl", systemctl)

    cli_units.restart_if_running()

    assert "still runs on the old settings" in capsys.readouterr().err


def test_a_setting_the_chat_could_not_save_is_not_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    config.save(config.Config(spotify=config.SpotifyConfig(client_id="id")))

    def broken(_cfg: config.Config, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(config, "save", broken)
    with pytest.raises(OSError, match="disk full"):
        cli_shared.set_shared("audio.speech_speed", 1.5)
    with pytest.raises(OSError, match="disk full"):
        cli_settings.next_tool_setting("write_file")

    assert not paths.audit_file().exists() or not paths.audit_file().read_text()


def test_a_setting_saved_from_the_chat_is_not_said_to_have_failed_when_its_audit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.save(config.Config())

    def broken(_self: AuditLog, _path: Path, _line: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(AuditLog, "_append", broken)
    cli_shared.set_shared("audio.speech_speed", 1.5)

    assert config.load().audio.speech_speed == pytest.approx(1.5)


def test_the_chats_own_settings_are_audited_once_saved() -> None:
    config.save(config.Config())

    chat = config.load().chat.model_copy(update={"thinking": "high", "toolbar": False})
    cli_frontends._save_chat_settings(chat)  # the chat's hook

    assert config.load().chat.thinking == "high"
    events = [json.loads(line) for line in paths.audit_file().read_text().splitlines()]
    assert sorted((e["setting"], e["was"], e["to"], e["source"]) for e in events) == [
        ("chat.thinking", "none", "high", "chat"),
        ("chat.toolbar", True, False, "chat"),
    ]


def test_the_chat_saves_only_the_settings_the_owner_changed() -> None:
    config.save(config.Config())
    opened = config.load().chat
    config.save(
        config.load().model_copy(update={"chat": opened.model_copy(update={"toolbar": False})})
    )  # another command changed one while the window was open

    chat = opened.model_copy(update={"thinking": "high"})
    cli_frontends._save_chat_settings(chat, None, opened)  # the chat's hook

    saved = config.load().chat
    assert saved.thinking == "high"
    assert saved.toolbar is False
    events = [json.loads(line) for line in paths.audit_file().read_text().splitlines()]
    assert [e["setting"] for e in events] == ["chat.thinking"]


def test_a_restart_from_the_chat_that_fails_is_raised_for_the_window_to_show(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unit_state(_unit: str) -> str:
        return "active"

    def systemctl(*args: str) -> int:
        return 1 if args[0] == "restart" else 0

    monkeypatch.setattr(cli_units, "unit_state", unit_state)
    monkeypatch.setattr(cli_units, "systemctl", systemctl)

    with pytest.raises(cli.RestartError, match="still runs on the old settings"):
        cli_frontends._apply_from_chat()  # the chat's hook


def test_pc_audio_listen_reads_with_the_unhinted_transcriber_and_says_its_failures() -> None:
    pc_listening = cli_run._pc_listening  # the voice service's wiring
    on = config.Config(audio=config.AudioConfig(listen_to_pc=True))
    heard: list[int] = []

    def answer(samples: NDArray[np.int16]) -> str:
        heard.append(len(samples))
        return "they said hello"

    listening = pc_listening(on, answer, paused=lambda: False)
    assert listening is not None
    frames = [np.ones(audio_module.FRAME, dtype=np.int16)] * 3

    assert listening.transcribe(frames) == "they said hello"
    assert heard == [3 * audio_module.FRAME]
    muted = pc_listening(on, answer, paused=lambda: False, muted=lambda: True)
    assert muted is not None
    assert muted.muted()
    assert muted.hearing.listen(3, cancelled=lambda: False) is None  # PC audio muted: ends at once

    phantom = pc_listening(on, lambda _s: "Thank you for watching!", paused=lambda: False)
    assert phantom is not None
    assert not phantom.transcribe(frames)

    def broken(_samples: NDArray[np.int16]) -> str:
        msg = "voxtype exited 1"
        raise audio_module.AudioError(msg)

    failing = pc_listening(on, broken, paused=lambda: False)
    assert failing is not None
    with pytest.raises(OperationError, match="speech-to-text failed"):
        failing.transcribe(frames)


def _mode_lock_free() -> bool:
    with modes._locked(wait=False) as free:
        return free


def test_restart_keeps_mode_switches_out_while_it_writes_and_restarts_strata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression: a restart wrote the model server's files and restarted it in the middle of a
    # switch of modes, which writes and restarts the same.
    profile = strata_profile_file()
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("{}")
    free: dict[tuple[str, ...], bool] = {}
    begins: dict[tuple[str, ...], bool] = {}

    def systemctl(*args: str) -> int:
        free[args] = _mode_lock_free()
        with modes.nobody_answering() as nobody:  # False: the restart holds requests off
            begins[args] = nobody
        return 0

    def started(_unit: str) -> float | None:
        return profile.stat().st_mtime - 60

    def running(_unit: str) -> str:
        return "active"

    monkeypatch.setattr(cli_lifecycle, "systemctl", systemctl)
    monkeypatch.setattr(cli_units, "systemctl", systemctl)
    monkeypatch.setattr(cli_lifecycle, "unit_state", running)
    monkeypatch.setattr(cli_units, "unit_state", running)
    monkeypatch.setattr(cli_lifecycle, "_started_at", started)

    assert cli.main(["restart"]) == 0

    assert free["restart", "jarvis-strata.service"] is False
    assert free["restart", "jarvis.service"] is True  # the voice service takes the lock itself
    assert begins["restart", "jarvis-strata.service"] is False
    assert begins["restart", "jarvis.service"] is True


def test_restart_says_when_it_cut_a_request_that_was_being_answered(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = strata_profile_file()
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("{}")

    with modes.Answering():  # a chat window is in the middle of a request
        calls = _restart_calls(monkeypatch, profile.stat().st_mtime - 60)

    assert ("restart", "jarvis-strata.service") in calls  # the owner's own restart is made
    assert "was being answered" in capsys.readouterr().out


def test_setup_keeps_mode_switches_out_while_it_writes_the_model_servers_files(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_subprocess(monkeypatch)
    run = engine_run_config(home)
    install_engine(home / "data")
    config.save(config.Config(strata=config.StrataConfig(vram_reserve_mib=12000)))
    free: list[bool] = []
    write = services.write_strata_profile

    def watched(cfg: config.Config) -> Path:
        free.append(_mode_lock_free())
        return write(cfg)

    monkeypatch.setattr(services, "write_strata_profile", watched)

    assert main(["setup", "--run-config", str(run)]) == 0

    assert free == [False]


def test_restart_is_made_when_the_modes_lock_cannot_be_opened(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_lock(_path: Path) -> int:
        raise PermissionError

    monkeypatch.setattr(modes, "_open_lock", no_lock)

    calls = _restart_calls(monkeypatch, None)

    assert ("restart", "jarvis.service") in calls
    assert "lock" in capsys.readouterr().out


def test_doctor_treats_unconfigured_spotify_as_optional(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config.save(config.Config())
    cli.main(["doctor"])
    lines = _doctor_lines(capsys)
    assert any(line.startswith("note") and "Spotify" in line for line in lines)
    assert not any(line.startswith("FAIL") and "Spotify" in line for line in lines)


def test_setup_reports_failed_systemd_reload(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(args: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(cli_setup.subprocess, "run", failing)
    run = engine_run_config(home)
    install_engine(home / "data")
    config.save(config.Config(strata=config.StrataConfig(vram_reserve_mib=12000)))

    assert main(["setup", "--run-config", str(run), "--enable"]) != 0


def test_essential_doctor_does_not_require_spotify_login(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config.save(config.Config(spotify=config.SpotifyConfig(client_id="abc")))
    cli.main(["doctor", "--essential", "--no-service"])
    lines = _doctor_lines(capsys)
    assert any(line.startswith("note") and "Spotify login" in line for line in lines)
    assert not any(line.startswith("FAIL") and "Spotify" in line for line in lines)


def _agent_answer(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out = capsys.readouterr().out
    assert out.count("\n") == 1, out  # one line, nothing else around it
    return json.loads(out)


def test_the_doctor_gives_an_agent_each_check_and_fails_as_it_does_for_people(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config(data_dir=tmp_path / "missing"))

    code = main(["doctor", "--agent", "--no-service"])

    answer = _agent_answer(capsys)
    assert code == 1
    assert answer["ok"] is False
    assert answer["exit"] == 1
    failed = [c for c in answer["checks"] if c["status"] == "fail"]
    assert failed
    assert all(set(c) == {"status", "what", "fix"} for c in answer["checks"])
    assert all(c["fix"] for c in failed)
    assert answer["summary"].startswith(f"{len(answer['checks'])} checks")


def test_the_doctor_tells_people_what_failed_in_its_last_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(config.Config(data_dir=tmp_path / "missing"))

    assert main(["doctor", "--no-service"]) == 1

    lines = capsys.readouterr().out.splitlines()
    assert ", failed" not in lines[-1]
    assert " failed: " in lines[-1]
    assert all(line[:5] in {"ok   ", "FAIL ", "note "} for line in lines[:-1])


def test_colour_never_reaches_a_pipe(capsys: pytest.CaptureFixture[str]) -> None:
    main(["doctor", "--no-service"])

    assert "\x1b[" not in capsys.readouterr().out


def test_voice_lists_and_selects_a_configured_rvc_voice(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = config.RvcConfig(
        directory=home,
        voices={"example": config.RvcVoiceConfig(model=home / "example.pth", about="a test voice")},
    )
    config.save(config.Config(audio=config.AudioConfig(rvc=runtime)))

    assert main(["voice"]) == 0
    assert "rvc:example" in capsys.readouterr().out
    assert main(["voice", "rvc:example"]) == 0
    assert config.load().audio.voice == "rvc:example"
    capsys.readouterr()
    assert main(["voice", "--agent"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["voice"] == "rvc:example"
    assert result["voices"][-1] == {
        "id": "rvc:example",
        "accent": "",
        "gender": "",
        "grade": "RVC",
        "about": "a test voice",
        "current": True,
        "default": False,
    }


def test_doctor_says_to_move_an_old_tone_into_traits() -> None:
    assert cli.persona_notes(config.PersonaConfig()) == []
    (note,) = cli.persona_notes(config.PersonaConfig(tone="Calm."))
    assert "move it into traits" in note


def _tool_saved(c: config.Config) -> bool:
    return c.boundaries.classes == {"reddit_search": "deny"}


def _wake_saved(c: config.Config) -> bool:
    return c.audio.wake_words == ["hey_jarvis"]


@pytest.mark.parametrize(
    ("argv", "saved"),
    [
        (["tools", "reddit_search", "off"], _tool_saved),
        (["wake", "--words", "hey_jarvis.onnx"], _wake_saved),
    ],
)
def test_a_setting_whose_restart_failed_is_saved_and_exits_with_an_error(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    saved: Callable[[config.Config], bool],
) -> None:
    config.save(config.Config())
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: False)

    assert main(argv) == 1

    assert saved(config.load())  # saved, and taken once the voice service restarts


def test_every_setting_command_saves_only_its_change(monkeypatch: pytest.MonkeyPatch) -> None:
    config.save(config.Config())
    real = config.save
    bases: list[bool] = []

    def save(
        cfg: config.Config, path: Path | None = None, *, base: config.Config | None = None
    ) -> None:
        bases.append(base is not None)
        real(cfg, path, base=base)

    monkeypatch.setattr(config, "save", save)
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: True)

    for argv in (
        ["speed", "1.5"],
        ["voice", "af_heart"],
        ["tools", "reddit_search", "off"],
        ["pc-audio", "on"],
        ["wake", "--words", "hey_jarvis"],
    ):
        assert main(argv) == 0, argv

    assert bases == [True] * 5  # each passes the config it began from


def test_a_command_whose_settings_save_times_out_says_so_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Review: a save that gave up on a held lock ended the command with a traceback.
    def held(_args: object) -> int:
        msg = "config.toml stayed locked for 5.0 s"
        raise TimeoutError(msg)

    monkeypatch.setitem(cli.COMMANDS, "speed", held)

    assert cli.main(["speed", "1.2"]) == 1
    assert "stayed locked" in capsys.readouterr().err


# --- jarvis forget ----------------------------------------------------------------------------


def _typed(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """Answer the confirmation with `answers`, one per question; return the questions asked."""
    asked: list[str] = []
    given = iter(answers)

    def fake_input(question: str = "") -> str:
        asked.append(question)
        try:
            return next(given)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", fake_input)
    return asked


def _stopped(monkeypatch: pytest.MonkeyPatch, state: str = "inactive") -> None:

    def unit_state(_unit: str) -> str:
        return state

    monkeypatch.setattr(cli_data, "unit_state", unit_state)


def _keep_something() -> tuple[Path, Path]:
    """Make a conversation and a note (what forget deletes) and the config (what it keeps)."""
    config.save(config.Config())
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    paths.conversation_file().write_text("{}", encoding="utf-8")
    paths.notes_file().write_text("{}", encoding="utf-8")
    return paths.conversation_file(), paths.config_file()


def test_forget_without_saying_what_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        main(["forget"])

    assert refused.value.code == 2
    assert "--everything" in capsys.readouterr().err


def test_forget_lists_what_it_deletes_and_deletes_it_once_the_phrase_is_typed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conversation, configured = _keep_something()
    _stopped(monkeypatch)
    asked = _typed(monkeypatch, "  Forget Everything ")

    assert main(["forget", "--everything"]) == 0

    out = capsys.readouterr().out
    assert asked == ['Type "forget everything" to go on: ']
    assert "the conversation, shared by voice and chat" in out
    assert "notes, reminders and the style you asked for" in out
    assert "the audit log" not in out  # nothing of it is kept, so nothing is listed
    assert "ok   deleted the conversation, shared by voice and chat" in out
    assert not conversation.exists()
    assert not paths.notes_file().exists()
    assert configured.exists()


@pytest.mark.parametrize("typed", ["", "yes", "forget it all", "forget everything now"])
def test_forget_deletes_nothing_for_any_other_answer(
    typed: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conversation, _ = _keep_something()
    _stopped(monkeypatch)
    _typed(monkeypatch, typed)

    assert main(["forget", "--everything"]) == 1

    assert "Nothing was deleted." in capsys.readouterr().out
    assert conversation.exists()
    assert paths.notes_file().exists()


def test_forget_deletes_nothing_when_nobody_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation, _ = _keep_something()
    _stopped(monkeypatch)
    _typed(monkeypatch)  # the input ends

    assert main(["forget", "--everything"]) == 1

    assert conversation.exists()


@pytest.mark.parametrize("state", ["active", "activating", "reloading"])
def test_forget_is_refused_while_jarvis_runs_and_deletes_nothing(
    state: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conversation, _ = _keep_something()
    _stopped(monkeypatch, state)
    asked = _typed(monkeypatch, "forget everything")

    assert main(["forget", "--everything"]) == 2

    assert "stop Jarvis first" in capsys.readouterr().err
    assert asked == []
    assert conversation.exists()


def test_forget_is_refused_while_the_model_server_runs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conversation, _ = _keep_something()

    def unit_state(unit: str) -> str:
        return "active" if unit == services.STRATA_UNIT else "inactive"

    monkeypatch.setattr(cli_data, "unit_state", unit_state)
    asked = _typed(monkeypatch, "forget everything")

    assert main(["forget", "--everything"]) == 2

    assert "the model server is writing its log" in capsys.readouterr().err
    assert asked == []
    assert conversation.exists()


def test_forget_is_refused_while_a_foreground_jarvis_run_holds_the_voice_lock(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conversation, _ = _keep_something()
    _stopped(monkeypatch)  # no unit: the voice loop runs in a terminal
    asked = _typed(monkeypatch, "forget everything")
    lock = cli.voice_service_lock()
    assert lock is not None

    try:
        assert main(["forget", "--everything"]) == 2
    finally:
        os.close(lock)

    assert "the voice service would write it all again" in capsys.readouterr().err
    assert asked == []
    assert conversation.exists()


def test_forget_is_refused_while_a_request_is_being_answered(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A `jarvis ask`, a `jarvis acp` request, a chat or a voice one holds this mark.
    conversation, _ = _keep_something()
    _stopped(monkeypatch)
    asked = _typed(monkeypatch, "forget everything")

    with modes.Answering():
        assert main(["forget", "--everything"]) == 2

    assert "a request is being answered" in capsys.readouterr().err
    assert asked == []
    assert conversation.exists()


def _locks_are_free() -> bool:
    chat, voice = cli.chat_window_lock(), cli.voice_service_lock()
    for fd in (chat, voice):
        if fd is not None:
            os.close(fd)
    return chat is not None and voice is not None


@pytest.mark.parametrize(("typed", "code"), [("no", 1), ("forget everything", 0)])
def test_forget_lets_go_of_its_locks_once_it_is_done_or_declined(
    typed: str, code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_something()
    _stopped(monkeypatch)
    _typed(monkeypatch, typed)

    assert main(["forget", "--everything"]) == code

    assert _locks_are_free()


def test_forget_lets_go_of_its_locks_when_it_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _keep_something()
    _stopped(monkeypatch, "active")

    assert main(["forget", "--everything"]) == 2

    assert _locks_are_free()


def test_forget_is_refused_while_a_chat_window_is_open(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conversation, _ = _keep_something()
    _stopped(monkeypatch)
    asked = _typed(monkeypatch, "forget everything")
    lock = cli.chat_window_lock()
    assert lock is not None

    try:
        assert main(["forget", "--everything"]) == 2
    finally:
        os.close(lock)

    assert "close the chat window" in capsys.readouterr().err
    assert asked == []
    assert conversation.exists()


def test_forget_says_so_when_nothing_is_kept(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stopped(monkeypatch)
    asked = _typed(monkeypatch, "forget everything")

    assert main(["forget", "--everything"]) == 0

    assert "Nothing is kept" in capsys.readouterr().out
    assert asked == []


def test_forget_fails_and_says_what_it_could_not_delete(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _keep_something()
    _stopped(monkeypatch)
    _typed(monkeypatch, "forget everything")
    monkeypatch.setattr(
        privacy,
        "forget_everything",
        lambda: (["the audit log"], ["the chat archive: busy"]),
    )

    assert main(["forget", "--everything"]) == 1

    out = capsys.readouterr().out
    assert "ok   deleted the audit log" in out
    assert "FAIL could not delete the chat archive: busy" in out


def test_the_chat_archive_drops_a_conversation_older_than_the_days_kept_as_it_saves() -> None:
    long_ago = datetime.now(UTC) - timedelta(days=40)
    old = ChatArchive(paths.chat_archive_dir(), 50, clock=lambda: long_ago)
    old.record({"event": "request", "text": "old talk"})
    memory = Conversation(budget=1000)
    memory.add(Turn("old talk", "An answer.", "", "", 1.0))
    old.save(memory)
    archive = cli_frontends._chat_archive(50, 30)  # the chat's archive, as the window opens it
    assert archive is not None

    archive.record({"event": "request", "text": "new talk"})
    fresh = Conversation(budget=1000)
    fresh.add(Turn("new talk", "An answer.", "", "", 1.0))
    archive.save(fresh)

    assert [a.name for a in archive.listed()] == ["new talk"]


def test_the_speech_model_is_pinned_only_when_asked_and_known(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from jarvis.audio import warm as audio_warm  # ruff: ignore[import-outside-top-level] - loads numpy

    pinned: list[Path] = []

    def pin_into_memory(path: Path) -> None:
        pinned.append(path)

    monkeypatch.setattr(audio_warm, "pin_into_memory", pin_into_memory)
    model = tmp_path / "model.bin"
    pin = cli_run._pin_speech_model  # the run's own step

    assert pin(config.AudioConfig(), model) is None
    with caplog.at_level(logging.WARNING, logger="jarvis.cli"):
        assert pin(config.AudioConfig(transcribe_pin=True), None) is None
    pinner = pin(config.AudioConfig(transcribe_pin=True), model)
    assert pinner is not None
    pinner.release()  # waits for the pin, taken on its own thread

    assert pinned == [model]
    assert any("cannot tell" in r.getMessage() for r in caplog.records)
