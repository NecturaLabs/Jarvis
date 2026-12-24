"""Each account's use of its tier's limits (ADR 0061): windows, tiers, refusals and the log."""

import sqlite3
from typing import TYPE_CHECKING

import pytest
from web_accounts import Use

from jarvis import config
from jarvis.config_testers import TierLimits
from jarvis_host.webchat.usage import FIVE_HOURS, WEEK, Spent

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


def _store(tmp_path: Path, clock: Clock, *, owner: str = "") -> Use:
    return Use(tmp_path / "usage.sqlite3", SMALL, lambda p: p == owner, clock)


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


def test_the_cache_share_is_the_cached_part_of_every_prompt(tmp_path: Path, clock: Clock) -> None:
    store = _store(tmp_path, clock)
    assert store.cache_share(0) is None
    store.record("a", Spent(prompt=100, cached=80))
    store.record("b", Spent(prompt=100))
    assert store.cache_share(0) == pytest.approx(0.4)


def test_what_a_call_reports_is_counted_when_it_can_be() -> None:
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 20,
        "prompt_tokens_details": {"cached_tokens": 900},
    }
    assert Spent.from_usage(usage) == Spent(1000, 20, 900)
    assert Spent.from_usage({"prompt_tokens": 5}) == Spent(5)
    assert Spent.from_usage({"prompt_tokens": -5, "completion_tokens": "9"}) == Spent()
    assert Spent.from_usage(None) == Spent()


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
    assert store.transferred("tester", "upload") == 0
    store.reset_many({"tester"}, actor="owner")
    assert store.usage("tester").five.used == 0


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
        store.reset_many({"first", "second"}, actor="owner")
    assert store.usage("first").week.used == store.usage("second").week.used == 100
    assert store.changes() == []
