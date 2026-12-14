"""Each account's use of its tier's limits (ADR 0061): windows, tiers, refusals and the log."""

import sqlite3
from typing import TYPE_CHECKING

import pytest

from jarvis import config
from jarvis.config_testers import TierLimits
from jarvis_host.webchat.sandbox import WorkerEvents
from jarvis_host.webchat.usage import (
    FIVE_HOURS,
    HOUR,
    WEEK,
    Spent,
    UsageStore,
    clean_spent,
    in_words,
    reset_words,
)

if TYPE_CHECKING:
    from pathlib import Path

START = 1_800_000_000.0


class Clock:
    """A clock the store reads instead of the real one."""

    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


SMALL = config.TestersConfig(
    t1=TierLimits(five_hours=1000, week=3000), warn_at=0.8, cached_weight=0.1
)


def _store(tmp_path: Path, clock: Clock, *, owner: str = "") -> UsageStore:
    return UsageStore(tmp_path / "usage.sqlite3", SMALL, lambda p: p == owner, clock)


def test_an_account_is_t1_and_the_owner_t0_until_a_tier_is_set(
    tmp_path: Path, clock: Clock
) -> None:
    store = _store(tmp_path, clock, owner="you")
    assert store.usage("tester").tier == "T1"
    assert store.usage("you").tier == "T0"
    assert store.usage("you").five.limit is None
    store.set_tier("tester", "T3", actor="owner")
    used = store.usage("tester")
    assert used.tier == "T3"
    assert used.five.limit is None
    assert used.week.limit == config.TestersConfig().t3.week
    with pytest.raises(ValueError, match="T0"):
        store.set_tier("tester", "T9", actor="owner")  # ty: ignore[invalid-argument-type] - a bad tier on purpose


def test_the_five_hour_window_starts_at_the_first_call_and_ends_five_hours_later(
    tmp_path: Path, clock: Clock
) -> None:
    store = _store(tmp_path, clock)
    assert store.usage("tester").five.resets is None
    store.record("tester", Spent(prompt=300, completion=100))
    clock.now += 3600
    store.record("tester", Spent(prompt=100))
    used = store.usage("tester")
    assert used.five.used == 500
    assert used.five.resets == START + FIVE_HOURS
    clock.now = START + FIVE_HOURS
    assert store.usage("tester").five.used == 0
    store.record("tester", Spent(completion=10))
    assert store.usage("tester").five.resets == START + FIVE_HOURS + FIVE_HOURS


def test_the_week_resets_at_a_fixed_time_set_by_the_first_use(tmp_path: Path, clock: Clock) -> None:
    store = _store(tmp_path, clock)
    store.record("tester", Spent(prompt=100))
    clock.now = START + WEEK + 100  # into the second week: the reset stays on the anchor
    assert store.usage("tester").week.used == 0
    store.record("tester", Spent(prompt=50))
    used = store.usage("tester")
    assert used.week.used == 50
    assert used.week.resets == START + 2 * WEEK


def test_a_cached_prompt_token_counts_a_tenth(tmp_path: Path, clock: Clock) -> None:
    store = _store(tmp_path, clock)
    usage = Spent.from_usage(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 20,
            "prompt_tokens_details": {"cached_tokens": 900},
        }
    )
    assert usage == Spent(1000, 20, 900)
    assert usage.counted(0.1) == 100 + 90 + 20
    store.record("tester", usage)
    assert store.usage("tester").five.used == 210
    assert Spent.from_usage({"prompt_tokens": 1000}).counted(0.1) == 1000  # no cached count
    assert Spent.from_usage({"prompt_tokens": -5, "completion_tokens": "9"}) == Spent()


def test_over_a_limit_the_call_is_refused_with_its_reset(tmp_path: Path, clock: Clock) -> None:
    store = _store(tmp_path, clock)
    store.record("tester", Spent(prompt=850))
    used = store.usage("tester")
    assert not used.refusal(clock.now)
    assert used.warning(0.8) == "You've used 85% of your 5-hour limit."
    store.record("tester", Spent(prompt=200))
    used = store.usage("tester")
    assert used.blocking() == ("five", START + FIVE_HOURS)
    assert used.refusal(clock.now, clock_time=False) == (
        "You've reached your 5-hour limit. It resets in 5 h."
    )
    for hour in range(1, 4):  # the week fills too: the later reset is the one given
        clock.now = START + hour * FIVE_HOURS
        store.record("tester", Spent(prompt=1000))
    assert store.usage("tester").blocking() == ("week", START + WEEK)


def test_the_owner_pauses_and_resets_and_each_change_is_logged(
    tmp_path: Path, clock: Clock
) -> None:
    store = _store(tmp_path, clock)
    store.record("tester", Spent(prompt=1200), device="laptop-id")
    store.pause("tester", paused=True, actor="owner-profile")
    assert store.paused("tester")
    store.reset("tester", "five", actor="owner-profile")
    assert store.usage("tester").five.used == 0
    assert store.usage("tester").week.used == 1200
    store.reset("tester", "week", actor="owner-profile")
    assert store.usage("tester").week.used == 0
    with pytest.raises(ValueError, match="window"):
        store.reset("tester", "day", actor="owner-profile")  # ty: ignore[invalid-argument-type] - a bad window on purpose
    assert [(c["action"], c["detail"], c["actor"]) for c in store.changes()] == [
        ("reset", "week", "owner-profile"),
        ("reset", "five", "owner-profile"),
        ("pause", "", "owner-profile"),
    ]
    (call,) = store.calls("tester")
    assert call["device"] == "laptop-id"
    assert call["counted"] == 1200
    assert store.last_active("tester") == START


def test_the_cache_share_is_the_cached_part_of_every_prompt(tmp_path: Path, clock: Clock) -> None:
    store = _store(tmp_path, clock)
    assert store.cache_share(0) is None
    store.record("a", Spent(prompt=100, cached=80))
    store.record("b", Spent(prompt=100))
    assert store.cache_share(0) == pytest.approx(0.4)


def test_a_wait_is_said_in_days_hours_and_minutes() -> None:
    assert in_words(30) == "1 min"
    assert in_words(72 * 60) == "1 h 12 min"
    assert in_words(3 * 86400 + 4 * 3600) == "3 d 4 h"
    assert reset_words(START + 600, START, clock_time=False) == "in 10 min"
    assert reset_words(START + 600, START).endswith(", in 10 min")


def test_the_workers_token_report_is_checked_and_added_up() -> None:
    assert clean_spent({"prompt": 10, "completion": 2, "cached": 50}) == Spent(10, 2, 10)
    assert clean_spent({"prompt": True, "completion": 2, "cached": 0}) is None
    assert clean_spent({"prompt": 10**12, "completion": 2, "cached": 0}) is None
    assert clean_spent("lots") is None
    stats: dict[str, object] = {}
    events = WorkerEvents(lambda _text: None, stats, None)
    for _call in range(2):
        assert events.accept(b'{"spent": {"prompt": 10, "completion": 2, "cached": 4}}') is None
    assert stats["spent"] == Spent(20, 4, 8)


def test_hourly_transfer_limits_window_reset_and_t0_unlimited(tmp_path: Path, clock: Clock) -> None:
    limits = config.TestersConfig(upload_bytes_per_hour=1000, download_bytes_per_hour=2000)
    store = UsageStore(tmp_path / "usage.sqlite3", limits, lambda p: p == "owner", clock)

    # Single transfer larger than limit is refused without starting the window
    words, resets = store.charge_transfer("tester", "upload", 1500, clock_time=False)
    assert "larger than your hourly upload limit" in words
    assert resets is None
    assert store.usage("tester").upload.used == 0

    # Within limit starts the 1-hour window
    assert store.charge_transfer("tester", "upload", 700, source="cli") == ("", None)
    words, resets = store.charge_transfer("tester", "upload", 400, clock_time=False)
    assert "hourly upload limit" in words
    assert resets == START + HOUR
    assert store.usage("tester").upload.used == 700

    # Advancing 1 hour resets the window
    clock.now = START + HOUR
    assert store.usage("tester").upload.used == 0
    assert store.charge_transfer("tester", "upload", 800, source="web") == ("", None)

    # Owner reset empties upload/download windows
    store.reset("tester", "upload", actor="owner")
    assert store.usage("tester").upload.used == 0
    store.record_transfer("tester", "download", 500, source="web")
    assert store.usage("tester").download.used == 500
    store.reset("tester", "download", actor="owner")
    assert store.usage("tester").download.used == 0

    # T0 is unlimited
    assert store.charge_transfer("owner", "upload", 50_000) == ("", None)
    assert store.charge_transfer("owner", "download", 50_000) == ("", None)
    assert store.usage("owner").upload.limit is None
    assert store.usage("owner").download.limit is None


def test_usage_store_migrates_older_account_table(tmp_path: Path, clock: Clock) -> None:
    db_path = tmp_path / "usage.sqlite3"
    db = sqlite3.connect(db_path)
    db.execute(
        "CREATE TABLE account ("
        "profile TEXT PRIMARY KEY, tier TEXT, paused INTEGER NOT NULL DEFAULT 0, "
        "five_start REAL, five_used INTEGER NOT NULL DEFAULT 0, "
        "week_anchor REAL, week_start REAL, week_used INTEGER NOT NULL DEFAULT 0)"
    )
    db.execute("INSERT INTO account (profile, tier, five_used) VALUES ('tester', 'T2', 42)")
    db.commit()
    db.close()

    store = _store(tmp_path, clock)
    used = store.usage("tester")
    assert used.tier == "T2"
    assert used.upload.used == 0
    assert used.download.used == 0
    assert store.charge_transfer("tester", "upload", 100) == ("", None)
    assert store.usage("tester").upload.used == 100


def test_bulk_reset_rolls_back_counters_and_log_together(tmp_path: Path, clock: Clock) -> None:
    store = _store(tmp_path, clock)
    for profile in ("first", "second"):
        store.record(profile, Spent(100))
    db = sqlite3.connect(store.file)
    try:
        db.execute(
            "CREATE TRIGGER fail_second BEFORE INSERT ON change WHEN NEW.profile = 'second' "
            "BEGIN SELECT RAISE(ABORT, 'log unavailable'); END"
        )
    finally:
        db.close()
    with pytest.raises(sqlite3.IntegrityError, match="log unavailable"):
        store.reset_many({"first", "second"}, "all", actor="owner")
    assert store.usage("first").week.used == store.usage("second").week.used == 100
    assert store.changes() == []
