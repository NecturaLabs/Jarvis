"""How a forecast and a clock time are put into words, for the model and for the owner's ears.

Built from numbers, codes and checked names only (`jarvis_host.web.openmeteo`): nothing here is
outside
text. `WebOps.time` and `WebOps.weather` (`jarvis_host.web.ops`) call these.
"""

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from jarvis import contract
from jarvis.operations import OperationError, Result

if TYPE_CHECKING:
    from jarvis_host.web.openmeteo import Day, Forecast

NOON = 12
_FACTS = contract.WEB["forecast"]
_SAID = contract.WEB["said"]["weather"]
WORTH_SAYING: int = _FACTS["worth_saying"]  # degrees between the temperature and how it feels
_UNIT_WORDS: dict[str, str] = _FACTS["units"]
_WIND_WORDS: dict[str, str] = {unit: wind["words"] for unit, wind in _FACTS["winds"].items()}
# From here the wind is worth saying.
_STRONG_WIND: dict[str, float] = {unit: wind["strong"] for unit, wind in _FACTS["winds"].items()}
WORTH_RAIN: int = _FACTS["worth_rain"]  # percent chance from which the rain is worth saying
# Conditions that read as a state ("partly cloudy"); the others name what falls ("light rain").
_STATES = frozenset(_FACTS["states"])


def _round(value: float) -> int:
    return round(value)


def spoken_time(moment: datetime, *, twelve_hour: bool) -> str:
    """Return a clock time as it is said: "15:42", or "3:42 PM" on a twelve-hour clock."""
    if not twelve_hour:
        return f"{moment.hour}:{moment.minute:02d}"
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {'AM' if moment.hour < NOON else 'PM'}"


def utc_offset(moment: datetime) -> str:
    """Return the offset of `moment`'s zone from UTC: "UTC+2", "UTC-3:30", "UTC+0"."""
    offset = moment.utcoffset()
    minutes = round(offset.total_seconds() / 60) if offset is not None else 0
    sign = "-" if minutes < 0 else "+"
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours}" + (f":{rest:02d}" if rest else "")


def zone_note(moment: datetime) -> str:
    """Return the zone a time is in, for the model to set a time given in another zone against."""
    note: str = contract.WEB["said"]["time"]["note"]
    return note.format(offset=utc_offset(moment), utc=f"{moment.astimezone(UTC):%H:%M}")


def spoken_date(day: date) -> str:
    """Return a date as it is said: "Saturday, 21 November"."""
    return f"{day:%A}, {day.day} {day:%B}"


def spoken_list(parts: list[str], last: str = " and ") -> str:
    """Join spoken parts: "a, b and c"."""
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + last + parts[-1]


def place_named(place: str, country: str, city: str = "") -> str:
    """Name a place for the model: with its country, and the city a region is answered at."""
    if city:
        return f"{place} ({country}, at {city})"
    return f"{place} ({country})" if country else place


def _unit(forecast: Forecast) -> str:
    return _UNIT_WORDS.get(forecast.temperature_unit, "degrees")


def _with_rain(chance: int | None, *, details: bool) -> str:
    """Return ", N percent chance of rain" when the chance is worth saying or was asked for.

    Nothing when the service gave no chance: an unknown chance is not a dry day.
    """
    if chance is None:
        return ""
    return f", {chance} percent chance of rain" if details or chance >= WORTH_RAIN else ""


def _day_line(day: Day, label: str, unit: str, *, details: bool = False) -> str:
    rain = _with_rain(day.rain_chance, details=details)
    return f"{label}: {day.condition}, {_round(day.low)} to {_round(day.high)} {unit}{rain}"


def _will_be(condition: str) -> str:
    """Return how a day is said to go: "be partly cloudy", "bring light rain"."""
    return f"be {condition}" if condition in _STATES else f"bring {condition}"


def _now_text(forecast: Forecast, where: str, *, details: bool) -> str:
    """Return the weather now for the model: the facts first, wind and rain only if they matter."""
    now, sign = forecast.now, _unit(forecast)
    parts = [f"{_round(now.temperature)} {sign}", now.condition]
    if abs(now.feels_like - now.temperature) >= WORTH_SAYING:
        parts.append(f"feels like {_round(now.feels_like)} {sign}")
    wind_unit = _WIND_WORDS.get(forecast.wind_unit, "")
    if wind_unit and (details or now.wind >= _STRONG_WIND.get(forecast.wind_unit, float("inf"))):
        parts.append(f"wind {_round(now.wind)} {wind_unit}")
    if details and now.precipitation:
        parts.append(f"{now.precipitation} millimetres of precipitation")
    return f"Weather in {where} now: {', '.join(parts)}."


def _week_text(forecast: Forecast, where: str, *, details: bool) -> str:
    """Return the week for the model: a one-line summary, then a line for each day.

    Raises:
        OperationError: the forecast has no days.
    """
    sign = _unit(forecast)
    days = forecast.days
    if not days:
        msg = _SAID["no_when"].format(when="the week")
        raise OperationError(msg)
    wet = [
        f"{date.fromisoformat(d.date):%A}"
        for d in days
        if d.rain_chance is not None and d.rain_chance >= WORTH_RAIN
    ]
    known = all(d.rain_chance is not None for d in days)  # a day without one: no dry claim
    rain = f"rain likely on {spoken_list(wet)}" if wet else "little rain expected" if known else ""
    low, high = _round(min(d.low for d in days)), _round(max(d.high for d in days))
    summary = f"Week in {where}: {low} to {high} {sign}{f', {rain}' if rain else ''}."
    lines = [
        _day_line(day, f"{date.fromisoformat(day.date):%A}", sign, details=details) for day in days
    ]
    return summary + " " + "; ".join(lines) + "."


def weather_result(forecast: Forecast, when: str, where: str, *, details: bool = False) -> Result:
    """Word a forecast for the model and, for the owner, as one spoken sentence.

    Raises:
        OperationError: the forecast lacks the day asked about.
    """
    if when == "now":
        now = forecast.now
        differs = abs(now.feels_like - now.temperature) >= WORTH_SAYING
        feels = f", feeling like {_round(now.feels_like)}" if differs else ""
        # "and" also joins a condition that holds a "with", not "with thunderstorms with hail".
        joiner = " and " if now.condition in _STATES or " with " in now.condition else ", with "
        spoken = f"It's {_round(now.temperature)} degrees{joiner}{now.condition}{feels}."
        return Result(_now_text(forecast, where, details=details), spoken=spoken)
    index = {"today": 0, "tomorrow": 1}.get(when)
    if index is not None:
        if len(forecast.days) <= index:
            msg = _SAID["no_when"].format(when=when)
            raise OperationError(msg)
        day = forecast.days[index]
        label = when.capitalize()
        text = f"Weather in {where}. " + _day_line(day, label, _unit(forecast), details=details)
        rain = _with_rain(day.rain_chance, details=details).replace(", ", " and a ")
        spoken = (
            f"{label} will {_will_be(day.condition)}, with temperatures from {_round(day.low)} "
            f"to {_round(day.high)} degrees{rain}."
        )
        return Result(text + ".", spoken=spoken)
    return Result(_week_text(forecast, where, details=details))


def hour_result(
    forecast: Forecast,
    asked: tuple[str, int],
    where: str,
    *,
    twelve_hour: bool,
    details: bool = False,
) -> Result:
    """Word the forecast for one hour of today or tomorrow (`asked` is `when` and the hour).

    With `when` left at "now", the hour is the next one of that number: today's if it has not
    passed at the place, else tomorrow's.

    Raises:
        OperationError: the forecast lacks that hour.
    """
    when, hour = asked
    today = forecast.local_now[:10] or (forecast.days[0].date if forecast.days else "")
    if not today:
        msg = _SAID["no_day"]
        raise OperationError(msg)
    try:
        day = date.fromisoformat(today)
    except ValueError as exc:  # the service's own clock, malformed
        msg = _SAID["bad_day"]
        raise OperationError(msg) from exc
    passed = bool(forecast.local_now) and int(forecast.local_now[11:13]) > hour
    tomorrow = when == "tomorrow" or (when == "now" and passed)
    if tomorrow:
        day += timedelta(days=1)
    found = next((h for h in forecast.hours if h.time == f"{day.isoformat()}T{hour:02d}:00"), None)
    if found is None:
        msg = _SAID["no_hour"].format(hour=hour, day="tomorrow" if tomorrow else "today")
        raise OperationError(msg)
    label = "Tomorrow" if tomorrow else "Today"
    clock = spoken_time(datetime(day.year, day.month, day.day, hour), twelve_hour=twelve_hour)  # ruff: ignore[call-datetime-without-tzinfo] - only its hour is said
    rain = _with_rain(found.rain_chance, details=details)
    text = (
        f"Weather in {where}. {label} at {hour:02d}:00: {found.condition}, "
        f"{_round(found.temperature)} {_unit(forecast)}{rain}."
    )
    spoken = (
        f"{label} at {clock} will {_will_be(found.condition)}, at "
        f"{_round(found.temperature)} degrees{rain.replace(', ', ', with a ')}."
    )
    return Result(text, spoken=spoken)
