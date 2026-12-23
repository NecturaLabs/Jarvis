"""Zone times in web text, said on the owner's clock so the model works out no offset itself."""

import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from looked_up import look_up, needs_program, ops_on, web_programs

from jarvis import contract
from jarvis.config import ClockConfig, Config
from jarvis.web.page import Page

__all__ = ["web_programs"]  # asks the program from here

pytestmark = needs_program

HERE = datetime(2026, 12, 9, 19, 34, tzinfo=ZoneInfo("Europe/Berlin"))


def _note(text: str, now: datetime = HERE, *, twelve_hour: bool = False) -> str:
    """Return what is told with a page that has this text."""
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text="x")))
    config = Config(clock=ClockConfig(twelve_hour=twelve_hour))
    page = Page("https://tides.example/", "", text)
    ops = ops_on(client, config, clock=lambda: now, local_zone=now.tzinfo, turn=lambda _: page)
    return look_up(ops, "web_read", url=page.url).note


@pytest.mark.parametrize(
    ("text", "told"),
    [
        ("from 11:00 AM PST", "11:00 PST is 20:00: NOT reached yet, 26 min to go"),
        ("ends 11 a.m. PST", "11:00 PST is 20:00: NOT reached yet, 26 min to go"),
        ("at 19:00 (UTC)", "19:00 UTC is 20:00: NOT reached yet, 26 min to go"),
        ("at 12 AM EST", "0:00 EST is 6:00: passed 13 h 34 min ago"),
        ("at 12 PM ET", "12:00 ET is 18:00: passed 1 h 34 min ago"),
        ("at 9 PM CT", "21:00 CT is 4:00 the next day: NOT reached yet, 8 h 26 min to go"),
        ("at 3 AM AEDT", "3:00 AEDT is 17:00 the day before: passed 2 h 34 min ago"),
    ],
)
def test_a_time_with_its_zone_is_told_on_the_owners_clock(text: str, told: str) -> None:
    note = _note(text)

    assert told in note
    assert "It is now 19:34 on Wednesday, 9 December (18:34 UTC)" in note
    assert "UTC+1" in note


def test_a_place_zone_follows_summer_time() -> None:
    summer = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)

    assert "10:00 PT is 17:00" in _note("10 AM PT", summer)
    assert "10:00 PT is 18:00" in _note("10 AM PT", datetime(2026, 12, 1, 12, 0, tzinfo=UTC))


@pytest.mark.parametrize(
    "text",
    ["", "at 11 AM", "version 16 GMT", "25:00 UTC", "13 PM PST", "1.11:30 UTC", "GMT+2", "5 AM pst",
     "11:30 UTC+2", "10 AM IST"],
)  # fmt: skip
def test_what_is_no_time_in_a_known_zone_adds_nothing(text: str) -> None:
    assert not _note(text)


def test_a_time_said_twice_is_told_once_and_only_so_many_are() -> None:
    assert _note("7 AM PST, again 7:00 AM PST").count("PST is") == 1
    many = " ".join(f"{hour}:00 UTC" for hour in range(20))
    assert _note(many).count("UTC is") == contract.WEB["answers"]["zone_times"]


def test_the_owners_clock_format_is_kept() -> None:
    assert "11:00 AM PST is 8:00 PM" in _note("11 AM PST", twelve_hour=True)


def test_a_time_that_is_now_is_said_so() -> None:
    assert "19:34 CET is 19:34: right now" in _note("at 19:34 CET")


def test_the_note_says_a_thing_that_ends_later_is_not_over() -> None:
    # Tried on the model, 2026-12-10: told it was 7:34 PM and the end 9 PM, it said "it's over".
    note = _note("maintenance from 7:00 AM PST to 11:00 AM PST")

    assert "7:00 PST is 16:00: passed 3 h 34 min ago" in note
    assert "11:00 PST is 20:00: NOT reached yet, 26 min to go" in note
    assert "still goes on" in note


def test_a_letter_that_only_looks_like_a_zones_is_no_zone() -> None:
    assert not _note("at 9:00 \u212aST")  # a Kelvin sign, which ignoring case matches a K


def test_a_long_run_of_spaces_is_read_quickly() -> None:
    began = time.monotonic()

    assert not _note(("1" + " " * 20_000) * 2)
    assert time.monotonic() - began < 1
