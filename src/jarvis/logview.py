"""Render one entry from the service journal for the live terminal view."""

import json
import re
from datetime import UTC, datetime
from string import octdigits
from typing import cast

from jarvis.services import JARVIS_UNIT, STRATA_UNIT

FIELDS = "MESSAGE,PRIORITY,_SYSTEMD_USER_UNIT,USER_UNIT,COREDUMP_USER_UNIT"
_SOURCES = {JARVIS_UNIT: "Jarvis", STRATA_UNIT: "Strata"}
_PRIORITIES = ("CRIT", "CRIT", "CRIT", "ERROR", "WARN", "NOTE", "INFO", "DEBUG")
_PYTHON_LEVELS = {"CRITICAL": "CRIT", "WARNING": "WARN"}
_PYTHON_LOG = re.compile(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL) ([\w.]+): ")
_MODEL_PROBE = re.compile(r'HTTP Request: GET https?://[^\s?"#]+/v1/models "HTTP/[\d.]+ 200 OK"')
_TERMINAL_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
_MAX_OCTET = 255
_SOURCE_COLOURS = {"Jarvis": "1;36", "Strata": "1;35"}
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
        octets = cast("list[object]", value)
        if all(isinstance(octet, int) and 0 <= octet <= _MAX_OCTET for octet in octets):
            return bytes(cast("list[int]", octets)).decode("utf-8", errors="replace")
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


def format_entry(line: str, *, colour: bool) -> str | None:
    """Format journal JSON as local time, service, level, and message."""
    try:
        entry: object = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(entry, dict):
        return None
    fields = cast("dict[str, object]", entry)
    message = _TERMINAL_ESCAPE.sub("", _message(fields.get("MESSAGE"))).replace("\r\n", "\n")
    message = _CONTROLS.sub("�", message).expandtabs(4).rstrip()
    if not message.strip():
        return None

    source, component = _source(fields)
    level = _priority(fields.get("PRIORITY"))
    if source == "Jarvis" and not component and (match := _PYTHON_LOG.match(message)):
        if level in {"INFO", "LOG"}:
            level = _PYTHON_LEVELS.get(match[1], match[1])
        component = match[2].removeprefix("jarvis.")
        message = message[match.end() :]
        if level == "INFO" and component == "httpx" and _MODEL_PROBE.fullmatch(message):
            return None
    elif source == "Strata" and not component:
        message = message.removeprefix("[strata] ")

    stamp = _timestamp(fields.get("__REALTIME_TIMESTAMP"))
    tag = f"{source:<6}"
    severity = f"{level:<5}"
    label = f"[{component}] " if component else ""
    indent = " " * (len(stamp) + len(tag) + len(severity) + len(label) + 6)
    if colour:
        stamp = _paint(stamp, "2")
        tag = _paint(tag, _SOURCE_COLOURS.get(source, "1"))
        if style := _LEVEL_COLOURS.get(level):
            severity = _paint(severity, style)
        label = _paint(label, "2") if label else ""
    return f"{stamp}  {tag}  {severity}  {label}" + message.replace("\n", "\n" + indent)


def _paint(text: str, style: str) -> str:
    return f"\x1b[{style}m{text}\x1b[0m"
