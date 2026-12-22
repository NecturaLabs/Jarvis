"""Render one entry from the service journal for the live terminal view."""

import json
import re
from datetime import UTC, datetime
from string import octdigits
from typing import cast

from jarvis_host.services import JARVIS_UNIT, SPEECH_UNIT, STRATA_UNIT

FIELDS = "MESSAGE,PRIORITY,_SYSTEMD_USER_UNIT,USER_UNIT,COREDUMP_USER_UNIT"
_SOURCES = {JARVIS_UNIT: "Jarvis", STRATA_UNIT: "Strata", SPEECH_UNIT: "Speech"}
_PRIORITIES = ("CRIT", "CRIT", "CRIT", "ERROR", "WARN", "NOTE", "INFO", "DEBUG")
_PYTHON_LEVELS = {"CRITICAL": "CRIT", "WARNING": "WARN"}
_PYTHON_LOG = re.compile(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL) ([\w.]+): ")
_MODEL_PROBE = re.compile(r'HTTP Request: GET https?://[^\s?"#]+/v1/models "HTTP/[\d.]+ 200 OK"')
_TERMINAL_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
_MAX_OCTET = 255
_TRACEBACK = "Traceback (most recent call last):"
_SOURCE_COLOURS = {"Jarvis": "1;36", "Strata": "1;35", "Speech": "1;34"}
_LEVEL_COLOURS = {
    "CRIT": "1;31",
    "ERROR": "1;31",
    "WARN": "1;33",
    "NOTE": "1",
    "DEBUG": "2",
}


def _message(value: object) -> str:
    if isinstance(value, str):
        return value
    # Journal JSON represents messages containing non-printable or non-UTF-8 bytes as octets.
    if isinstance(value, list):
        octets = bytearray()
        for octet in value:
            if not isinstance(octet, int) or not 0 <= octet <= _MAX_OCTET:
                return ""
            octets.append(octet)
        return octets.decode("utf-8", errors="replace")
    return ""


def _timestamp(value: object) -> str:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            instant = datetime.fromtimestamp(int(value) // 1_000_000, tz=UTC)
            return instant.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        except OSError, OverflowError, ValueError:
            pass
    return " " * 19


def _source(entry: dict[str, object]) -> tuple[str, str]:
    unit = entry.get("_SYSTEMD_USER_UNIT")
    if isinstance(unit, str) and unit in _SOURCES:
        return _SOURCES[unit], ""
    for key in ("USER_UNIT", "COREDUMP_USER_UNIT"):
        target = entry.get(key)
        if isinstance(target, str) and target in _SOURCES:
            return _SOURCES[target], "systemd"
    return "System", ""


def _priority(value: object) -> str:
    if isinstance(value, str) and len(value) == 1 and value in octdigits:
        return _PRIORITIES[int(value)]
    return "LOG"


class LogView:
    """Format a stream of journal JSON lines, one entry at a time.

    journald keeps each line Jarvis writes as an entry of its own, so the lines after a log
    record's first (a traceback under `log.exception`, or an uncaught one) carry no level.
    Such a line takes the level of the record it follows, and a traceback is an error.
    """

    def __init__(self, *, colour: bool) -> None:
        """Format with terminal colours or without."""
        super().__init__()
        self._colour = colour
        self._carried = ""  # the level of the Jarvis record the next bare line belongs to

    def format(self, line: str) -> str | None:
        """Return the entry as local time, service, level and message; None to leave it out."""
        fields = _fields(line)
        message = _clean(fields.get("MESSAGE")) if fields is not None else ""
        if fields is None or not message.strip():
            return None

        source, component = _source(fields)
        level = _priority(fields.get("PRIORITY"))
        if source == "Jarvis" and not component:
            if match := _PYTHON_LOG.match(message):
                if level in {"INFO", "LOG"}:
                    level = _PYTHON_LEVELS.get(match[1], match[1])
                self._carried = level
                component = match[2].removeprefix("jarvis_host.").removeprefix("jarvis.")
                message = message[match.end() :]
                if level == "INFO" and component == "httpx" and _MODEL_PROBE.fullmatch(message):
                    return None
            elif level in {"INFO", "LOG"}:
                if message.startswith(_TRACEBACK):
                    self._carried = "ERROR"
                level = self._carried or level
        elif source == "Strata" and not component:
            message = message.removeprefix("[strata] ")
        return self._line(fields, source, component, level, message)

    def _line(
        self, fields: dict[str, object], source: str, component: str, level: str, message: str
    ) -> str:
        stamp = _timestamp(fields.get("__REALTIME_TIMESTAMP"))
        tag = f"{source:<6}"
        severity = f"{level:<5}"
        label = f"[{component}] " if component else ""
        indent = " " * (len(stamp) + len(tag) + len(severity) + len(label) + 6)
        if self._colour:
            stamp = _paint(stamp, "2")
            tag = _paint(tag, _SOURCE_COLOURS.get(source, "1"))
            if style := _LEVEL_COLOURS.get(level):
                severity = _paint(severity, style)
            label = _paint(label, "2") if label else ""
        return f"{stamp}  {tag}  {severity}  {label}" + message.replace("\n", "\n" + indent)


def _fields(line: str) -> dict[str, object] | None:
    try:
        entry: object = json.loads(line)
    except json.JSONDecodeError:
        return None
    return cast("dict[str, object]", entry) if isinstance(entry, dict) else None


def _clean(value: object) -> str:
    message = _TERMINAL_ESCAPE.sub("", _message(value)).replace("\r\n", "\n")
    return _CONTROLS.sub("\N{REPLACEMENT CHARACTER}", message).expandtabs(4).rstrip()


def format_entry(line: str, *, colour: bool) -> str | None:
    """Format one journal JSON line on its own, with no record before it."""
    return LogView(colour=colour).format(line)


def _paint(text: str, style: str) -> str:
    return f"\x1b[{style}m{text}\x1b[0m"
