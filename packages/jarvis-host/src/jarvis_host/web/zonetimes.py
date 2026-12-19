"""Times a page or a search result gives in a named zone, turned into the owner's own clock.

A page says "11:00 AM PST" or "7:00 PM UTC", and the model is asked whether that is over. Working
the offset out itself it got it wrong, so the web tools add what each such time is on the owner's
clock, and what the time is now, as Jarvis's own note under the result. Only a time with its zone
beside it counts. A zone name that stands for several zones (IST, BST, CST in China) is left out
or read as the one North American pages mean.
"""

import re
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from jarvis_host.web.forecast import NOON, spoken_time, utc_offset

MAX_TIMES = 6
_HOURS = {
    "UTC": 0, "GMT": 0, "PST": -8, "PDT": -7, "MST": -7, "MDT": -6, "CST": -6, "CDT": -5,
    "EST": -5, "EDT": -4, "CET": 1, "CEST": 2, "EET": 2, "EEST": 3, "JST": 9, "KST": 9,
    "AEST": 10, "AEDT": 11,
}  # fmt: skip
# Said without summer or winter: the one in force on the day.
_PLACES = {
    "PT": "America/Los_Angeles",
    "MT": "America/Denver",
    "CT": "America/Chicago",
    "ET": "America/New_York",
}
# ASCII: ignoring case, a Kelvin sign would count as the K of a zone.
_TIME = re.compile(
    r"(?<![\d:.])(?P<hour>\d{1,2})(?::(?P<minute>[0-5]\d))?\s{0,3}(?:(?P<half>[ap]\.?m\.?)\s{0,3})?"
    rf"\(?(?P<zone>{'|'.join([*_HOURS, *_PLACES])})\b(?![+-]\d)",
    re.IGNORECASE | re.ASCII,
)


def _zone(name: str) -> tzinfo:
    if name in _PLACES:
        return ZoneInfo(_PLACES[name])
    return timezone(timedelta(hours=_HOURS[name]), name)


def _clock_time(found: re.Match[str]) -> tuple[int, int] | None:
    """Return the hour and minute a match gives, or None when it is no time ("16 GMT")."""
    hour, minute, half = int(found["hour"]), found["minute"], found["half"]
    if half is not None:
        if not 1 <= hour <= NOON:
            return None
        hour = hour % NOON + (NOON if half.lower().startswith("p") else 0)
    elif minute is None or hour > 23:  # ruff: ignore[magic-value-comparison] - a bare number
        return None
    return hour, int(minute or 0)


def _away(at: datetime, now: datetime) -> str:
    """Return whether `at` was reached at `now`, and how far off it is."""
    minutes = round((at - now).total_seconds() / 60)
    hours, rest = divmod(abs(minutes), 60)
    span = " ".join([*([f"{hours} h"] if hours else []), *([f"{rest} min"] if rest else [])])
    if not span:
        return "right now"
    return f"NOT reached yet, {span} to go" if minutes > 0 else f"passed {span} ago"


def zone_times_note(text: str, now: datetime, *, twelve_hour: bool) -> str:
    """Return the zone times in `text` on the clock `now` is in, and the time now; "" for none.

    Each is read as today's in its own zone, and said as ahead or past: given the two clock times
    alone, the model still called a thing over that had an hour to go. A day the page names is not
    read, so the note says it holds for today only.
    """
    told: dict[str, str] = {}
    for found in _TIME.finditer(text):
        zone = found["zone"].upper()
        at = _clock_time(found) if found["zone"].isupper() else None
        if at is None:
            continue
        there = now.astimezone(_zone(zone)).replace(
            hour=at[0], minute=at[1], second=0, microsecond=0
        )
        here = there.astimezone(now.tzinfo)
        days = (here.date() - there.date()).days
        day = {1: " the next day", -1: " the day before"}.get(days, "")
        said = f"{spoken_time(there, twelve_hour=twelve_hour)} {zone}"
        clock = spoken_time(here, twelve_hour=twelve_hour)
        told.setdefault(said, f"{said} is {clock}{day}: {_away(here, now)}")
        if len(told) >= MAX_TIMES:
            break
    if not told:
        return ""
    clock = spoken_time(now, twelve_hour=twelve_hour)
    lines = "\n".join(f"- {line}" for line in told.values())
    return (
        f"The times above on the owner's clock ({utc_offset(now)}), if they mean today. It is now "
        f"{clock} on {now:%A}, {now.day} {now:%B} ({now.astimezone(UTC):%H:%M} UTC).\n{lines}\n"
        "Answer by these, not by your own sum: what ends at a time not reached yet still goes on."
    )
