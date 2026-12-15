"""Use the configured clock for local CLI timestamps, including saved ones."""

from __future__ import annotations

import io
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import Mock

import httpx
import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from jarvis import config
from jarvis.client import client
from jarvis.client.timestamps import format_timing
from jarvis.tui.composer import Composer
from jarvis.tui.console import TuiConsole
from jarvis.tui.footer import StatusInfo
from jarvis.tui.frames import FrameOutput
from jarvis.tui.modes import PermissionMode
from jarvis.tui.sessions import SessionSummary
from jarvis.tui.settings import Settings
from jarvis.tui.slash import handle_slash
from jarvis.tui.transcript import reply_turn

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("hour", "short", "full"),
    [
        (0, "12:15 AM", "00:15"),
        (2, "2:15 AM", "02:15"),
        (12, "12:15 PM", "12:15"),
        (14, "2:15 PM", "14:15"),
    ],
)
def test_clock_in_usage_and_resume(hour: int, short: str, full: str) -> None:
    when = datetime(2026, 1, 15, hour, 15).astimezone()
    reset = when.timestamp()
    assert client.format_local_reset(reset, now=reset) == short
    status = StatusInfo("work")
    session = SessionSummary("aa", ".", reset, "", 1, "Test")
    windows: dict[str, object] = {
        key: {"used": 1, "limit": 3, "resets_at": reset}
        for key in ("five_hours", "week", "upload", "download")
    }
    panel = Settings(status, tab="Usage", usage=windows)
    for mode, expected in (("12h", short), ("24h", full)):
        status.time_format = mode
        assert session.last_active_at(mode).endswith("  " + expected)
        assert fragment_list_to_text(panel.render(80, 45)).count(expected) == 4
        for days in (0, 2, 10):
            now = (when - timedelta(days=days)).timestamp()
            lines = client.format_usage_lines(windows, now=now, time_format=mode)
            assert sum(expected + ")" in line for line in lines) == 4


def test_clock_picker_changes_setting_and_limit_errors() -> None:
    assert config.load().chat.time_format == "12h"
    status = StatusInfo("work")
    panel = Settings(status)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("/time\r\x1b[B\r\x03")
        assert panel.choose() == "/time-format 24h"
    ctx = Mock(status=status, console=TuiConsole(file=io.StringIO()))
    reset = datetime.now().astimezone().replace(hour=14, minute=15).timestamp()
    response = httpx.Response(429, json={"resets_at": reset})
    for mode, expected in (("24h", "14:15"), ("12h", "2:15 PM")):
        handle_slash("/time-format " + mode, ctx)
        assert config.load().chat.time_format == status.time_format == mode
        session = Mock(request=Mock(return_value=response))
        with pytest.raises(client.GatewayError) as error:
            client.get_usage(session)
        assert expected in str(error.value)


@pytest.mark.parametrize("width", [24, 80])
def test_change_reformats_visible_metrics_only(tmp_path: Path, width: int) -> None:
    status = StatusInfo("work")
    output = FrameOutput(
        io.StringIO(), lambda: Size(rows=20, columns=width), term="xterm", enable_cpr=False
    )
    output.start_chat(status)
    console = TuiConsole(file=io.StringIO(), force_terminal=True)
    console.frames = output
    console.transcript.width = width
    console.transcript.height = 20
    ctx = Mock(status=status, console=console)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(
            tmp_path, status, on_cycle_mode=lambda: PermissionMode.ASK, console=console
        )
        composer.viewport.show_reply(
            reply_turn("Meet at 2:15 PM", "99 TPS", links=True, clock="2:15 PM", elapsed=1.5)
        )
        output.show_history(12)
        handle_slash("/time-format 24h", ctx)
        width = 80
        output.show_history(12)
        assert "Meet at 2:15 PM" in str(output.opening)
        assert "99 TPS · 14:15" in str(output.opening)
        handle_slash("/time-format 12h", ctx)
        output.show_history(12)
        assert "99 TPS · 2:15 PM" in str(output.opening)


def test_clock_changes_are_limited_to_valid_formats() -> None:
    status = StatusInfo("work")
    ctx = Mock(status=status, console=TuiConsole(file=io.StringIO()))
    handle_slash("/time-format 24h", ctx)
    handle_slash("/time-format unknown", ctx)
    assert status.time_format == config.load().chat.time_format == "24h"


def test_late_or_malformed_saved_clock_preserves_metrics() -> None:
    for label in ("unknown", "99:99 PM", "00:30 PM", "25:00", "2:04 PM extra"):
        timing = "Done in 0.35s · 20 TPS · " + label
        assert format_timing(timing, "24h") == timing
    for short, full in (("12:00 AM", "00:00"), ("12:09 PM", "12:09"), ("9:22 PM", "21:22")):
        prefix = "Done in 1m 2s · 42.5 TPS · "
        assert format_timing(prefix + short, "24h") == prefix + full
        assert format_timing(prefix + full, "12h") == prefix + short


def test_clock_picker_uses_one_current_local_time_per_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = Mock()
    monkeypatch.setattr("jarvis.tui.settings.datetime", now, raising=False)
    panel = Settings(StatusInfo("work"))
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        now.now.return_value = datetime(2026, 4, 10, 23, 59).astimezone()
        pipe.send_text("/time\r\x03")
        assert panel.choose() is None
    for hour, minute, short, full in ((23, 59, "11:59 PM", "23:59"), (0, 0, "12:00 AM", "00:00")):
        now.now.return_value = datetime(2026, 4, 10, hour, minute).astimezone()
        now.reset_mock()
        text = fragment_list_to_text(panel.render(80, 20))
        assert f"12-hour ({short})" in text
        assert f"24-hour ({full})" in text
        now.now.assert_called_once()
