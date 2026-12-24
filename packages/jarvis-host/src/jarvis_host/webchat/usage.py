"""What each account used of its tier's limits, for `jarvisctl webchat` (ADR 0061).

`jarvis-web` counts it and keeps to the limits (`host-rs/accounts/src/usage.rs`). An account's
five-hour window starts at its first call and ends five hours later; its week resets at a fixed
time set by its first use. The file has one line a change the owner made, too.
"""

import math
import sqlite3
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, get_args

from jarvis import contract
from jarvis.config_testers import TestersConfig, TierLimits
from jarvis_host.webchat.waldb import write_ahead

if TYPE_CHECKING:
    from pathlib import Path

Tier = Literal["T0", "T1", "T2", "T3"]
TIERS: tuple[Tier, ...] = get_args(Tier)
FIVE_HOURS: int = contract.LIMITS["usage_window"]["five_hours_s"]
WEEK: int = contract.LIMITS["usage_window"]["week_s"]
MAX_TOKENS_A_CALL = 10_000_000  # what one call may report: more is a damaged count, not a call
# The tables of the file, and the columns that one of an earlier release may lack.
_MADE: dict[str, list[Any]] = contract.accounts()["usage"]


def _count(value: object) -> int:
    """A token count from Strata's answer: a whole number from 0 up, anything else 0."""
    if type(value) is int and 0 <= value <= MAX_TOKENS_A_CALL:
        return value
    return 0


@dataclass(frozen=True, slots=True)
class Spent:
    """The tokens one call (or one web chat request's calls) used, as Strata reported them."""

    prompt: int = 0
    completion: int = 0
    cached: int = 0

    @classmethod
    def from_usage(cls, usage: object) -> Spent:
        """Read an OpenAI `usage` object; a cached count is read where Strata gives one."""
        if not isinstance(usage, Mapping):
            return cls()
        details = usage.get("prompt_tokens_details")
        cached = _count(details.get("cached_tokens")) if isinstance(details, Mapping) else 0
        prompt = _count(usage.get("prompt_tokens"))
        return cls(prompt, _count(usage.get("completion_tokens")), min(cached, prompt))

    def __add__(self, other: Spent) -> Spent:
        """Both calls' tokens together."""
        return Spent(
            self.prompt + other.prompt,
            self.completion + other.completion,
            self.cached + other.cached,
        )


@dataclass(frozen=True, slots=True)
class Window:
    """One window's use: `resets` is when it ends, None while it has not started."""

    used: int
    limit: int | None
    resets: float | None


@dataclass(frozen=True, slots=True)
class Usage:
    """An account's tier and token windows now."""

    tier: Tier
    paused: bool
    five: Window
    week: Window


@dataclass(frozen=True, slots=True)
class _Row:
    tier: str | None = None
    paused: int = 0
    five_start: float | None = None
    five_used: int = 0
    week_anchor: float | None = None
    week_start: float | None = None
    week_used: int = 0


def _week_start(anchor: float, now: float) -> float:
    return anchor + math.floor((now - anchor) / WEEK) * WEEK


@dataclass(frozen=True, slots=True)
class UsageStore:
    """Each account's tier, windows and calls, in one SQLite file beside the web chat's state.

    `owner` says whether a profile is the owner's: an account with no tier set is T0 then, and
    T1 otherwise.
    """

    file: Path
    limits: TestersConfig = field(default_factory=TestersConfig)
    owner: Callable[[str], bool] = lambda _profile: False
    clock: Callable[[], float] = time.time

    @contextmanager
    def _open(self) -> Generator[sqlite3.Connection]:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.file, timeout=10, isolation_level=None)
        try:
            with suppress(OSError):
                self.file.chmod(0o600)
            write_ahead(db)
            for statement in _MADE["tables"]:
                db.execute(statement)
            columns = {row[1] for row in db.execute("PRAGMA table_info(account)").fetchall()}
            for table, name, kind in _MADE["columns"]:
                if name not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    @staticmethod
    def _row(db: sqlite3.Connection, profile: str) -> _Row:
        found = db.execute(
            "SELECT tier, paused, five_start, five_used, week_anchor, week_start, week_used "
            "FROM account WHERE profile = ?",
            (profile,),
        ).fetchone()
        return _Row() if found is None else _Row(*found)

    def _tier(self, profile: str, row: _Row) -> Tier:
        if row.tier in TIERS:
            return row.tier
        return "T0" if self.owner(profile) else "T1"

    def _tier_limits(self, tier: Tier) -> TierLimits:
        if tier == "T0":
            return TierLimits()
        return getattr(self.limits, tier.lower())

    def _usage(self, profile: str, row: _Row, now: float) -> Usage:
        tier = self._tier(profile, row)
        limits = self._tier_limits(tier)
        five = (
            Window(row.five_used, limits.five_hours, row.five_start + FIVE_HOURS)
            if row.five_start is not None and now < row.five_start + FIVE_HOURS
            else Window(0, limits.five_hours, None)
        )
        if row.week_anchor is None:
            week = Window(0, limits.week, None)
        else:
            start = _week_start(row.week_anchor, now)
            used = row.week_used if row.week_start == start else 0
            week = Window(used, limits.week, start + WEEK)
        return Usage(tier, bool(row.paused), five, week)

    def usage(self, profile: str) -> Usage:
        """The account's tier and windows now."""
        with self._open() as db:
            return self._usage(profile, self._row(db, profile), self.clock())

    def _change(
        self, db: sqlite3.Connection, actor: str, profile: str, action: str, detail: str
    ) -> None:
        db.execute(
            "INSERT INTO change (at, actor, profile, action, detail) VALUES (?, ?, ?, ?, ?)",
            (self.clock(), actor, profile, action, detail),
        )

    def set_tier(self, profile: str, tier: Tier, *, actor: str) -> None:
        """Give the account `tier` (the owner's change, logged with who made it).

        Raises:
            ValueError: `tier` is no tier.
        """
        if tier not in TIERS:
            msg = f"Use one of {', '.join(TIERS)}."
            raise ValueError(msg)
        with self._open() as db:
            db.execute(
                "INSERT INTO account (profile, tier) VALUES (?, ?) "
                "ON CONFLICT(profile) DO UPDATE SET tier = excluded.tier",
                (profile, tier),
            )
            self._change(db, actor, profile, "tier", tier)

    def reset_many(self, profiles: set[str], *, actor: str) -> None:
        """Reset counters and log each change in one transaction, preserving weekly anchors."""
        with self._open() as db:
            for profile in sorted(profiles):
                db.execute(
                    "UPDATE account SET five_start = NULL, five_used = 0, week_used = 0, "
                    "upload_start = NULL, upload_used = 0, download_start = NULL, "
                    "download_used = 0 WHERE profile = ?",
                    (profile,),
                )
                self._change(db, actor, profile, "reset", "all")

    def cache_share(self, since: float) -> float | None:
        """The share of prompt tokens Strata read from its cache since `since`, None with none."""
        with self._open() as db:
            prompt, cached = db.execute(
                "SELECT COALESCE(SUM(prompt), 0), COALESCE(SUM(cached), 0) FROM call WHERE at >= ?",
                (since,),
            ).fetchone()
        return cached / prompt if prompt else None
