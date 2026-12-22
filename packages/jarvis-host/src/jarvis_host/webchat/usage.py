"""What each account used of its tier's limits, and the owner's changes to them (ADR 0061).

An account's five-hour window starts at its first call and ends five hours later; its week resets
at a fixed time set by its first use. The web chat and the CLI's gateway calls count together.
Tokens are those Strata reports, a prompt token read from Strata's cache at `cached_weight` of one.
The store keeps one line a call (who, which computer, when, how many tokens: no words) and one a
change the owner made, as the audit log of both.
"""

import math
import operator
import sqlite3
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Literal, get_args

from jarvis.config_testers import TestersConfig, TierLimits

if TYPE_CHECKING:
    from pathlib import Path

Tier = Literal["T0", "T1", "T2", "T3"]
TIERS: tuple[Tier, ...] = get_args(Tier)
TransferDirection = Literal["upload", "download"]
WindowName = Literal["five", "week", "upload", "download", "all"]
HOUR = 3600
FIVE_HOURS = 5 * 3600
WEEK = 7 * 86400
MAX_TOKENS_A_CALL = 10_000_000  # what one call may report: more is a damaged count, not a call
_SCHEMA = (
    (
        "CREATE TABLE IF NOT EXISTS account ("
        "profile TEXT PRIMARY KEY, tier TEXT, paused INTEGER NOT NULL DEFAULT 0, "
        "five_start REAL, five_used INTEGER NOT NULL DEFAULT 0, "
        "week_anchor REAL, week_start REAL, week_used INTEGER NOT NULL DEFAULT 0, "
        "upload_start REAL, upload_used INTEGER NOT NULL DEFAULT 0, "
        "download_start REAL, download_used INTEGER NOT NULL DEFAULT 0)"
    ),
    (
        "CREATE TABLE IF NOT EXISTS call ("
        "id INTEGER PRIMARY KEY, at REAL NOT NULL, profile TEXT NOT NULL, device TEXT NOT NULL, "
        "channel TEXT NOT NULL, prompt INTEGER NOT NULL, completion INTEGER NOT NULL, "
        "cached INTEGER NOT NULL, counted INTEGER NOT NULL)"
    ),
    "CREATE INDEX IF NOT EXISTS call_profile ON call (profile, at)",
    (
        "CREATE TABLE IF NOT EXISTS transfer ("
        "id INTEGER PRIMARY KEY, at REAL NOT NULL, profile TEXT NOT NULL, "
        "direction TEXT NOT NULL, bytes INTEGER NOT NULL, source TEXT NOT NULL)"
    ),
    "CREATE INDEX IF NOT EXISTS transfer_profile ON transfer (profile, at)",
    (
        "CREATE TABLE IF NOT EXISTS change ("
        "id INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL, profile TEXT NOT NULL, "
        "action TEXT NOT NULL, detail TEXT NOT NULL)"
    ),
)
_ACCOUNT_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("upload_start", "REAL"),
    ("upload_used", "INTEGER NOT NULL DEFAULT 0"),
    ("download_start", "REAL"),
    ("download_used", "INTEGER NOT NULL DEFAULT 0"),
)
_RESETS: dict[str, str] = {
    "all": (
        "UPDATE account SET five_start = NULL, five_used = 0, week_used = 0, "
        "upload_start = NULL, upload_used = 0, download_start = NULL, download_used = 0 "
        "WHERE profile = ?"
    ),
    "five": "UPDATE account SET five_start = NULL, five_used = 0 WHERE profile = ?",
    "week": "UPDATE account SET week_used = 0 WHERE profile = ?",
    "upload": "UPDATE account SET upload_start = NULL, upload_used = 0 WHERE profile = ?",
    "download": "UPDATE account SET download_start = NULL, download_used = 0 WHERE profile = ?",
}
_WINDOW_WORDS: dict[str, str] = {"five": "5-hour", "week": "weekly"}
_TRANSFER_WORDS: dict[TransferDirection, str] = {"upload": "upload", "download": "download"}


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

    def counted(self, cached_weight: float) -> int:
        """The tokens counted against a limit: a cached prompt token at `cached_weight` of one."""
        fresh = self.prompt - self.cached
        return math.ceil(fresh + self.cached * cached_weight + self.completion)

    def entry(self) -> dict[str, int]:
        """The counts as a stats entry (`spent`)."""
        return {"prompt": self.prompt, "completion": self.completion, "cached": self.cached}


def clean_spent(raw: object) -> Spent | None:
    """A `spent` report from the sandboxed worker, when it is one: three token counts."""
    if not isinstance(raw, Mapping):
        return None
    counts = [raw.get(key) for key in ("prompt", "completion", "cached")]
    if not all(type(value) is int and 0 <= value <= MAX_TOKENS_A_CALL for value in counts):
        return None
    prompt, completion, cached = (int(str(value)) for value in counts)
    return Spent(prompt, completion, min(cached, prompt))


@dataclass(frozen=True, slots=True)
class Window:
    """One window's use: `resets` is when it ends, None while it has not started."""

    used: int
    limit: int | None
    resets: float | None

    def share(self) -> float:
        """How much of the limit is used, 0 with no limit."""
        return 0.0 if self.limit is None else self.used / self.limit

    def full(self) -> bool:
        """Whether the limit is reached."""
        return self.limit is not None and self.used >= self.limit

    def entry(self) -> dict[str, object]:
        """The window as the usage page and `jarvis usage` read it."""
        return {"used": self.used, "limit": self.limit, "resets": self.resets}


PAUSED = "The owner paused this account for now."


def in_words(seconds: float) -> str:
    """A wait as `3 d 4 h`, `1 h 12 min` or `5 min` (at least a minute)."""
    minutes = max(1, math.ceil(seconds / 60))
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h" if hours else f"{days} d"
    if hours:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    return f"{minutes} min"


def reset_words(resets: float, now: float, *, clock_time: bool = True) -> str:
    """When a window resets: `at 18:40, in 1 h 12 min`, a day name first when not today.

    The clock time is this computer's local time, so the gateway, whose clock is the owner's,
    sends the bare wait (`clock_time=False`) and the tester's own CLI adds the time.
    """
    wait = in_words(resets - now)
    if not clock_time:
        return f"in {wait}"
    when = datetime.fromtimestamp(resets).astimezone()
    today = datetime.fromtimestamp(now).astimezone().date()
    day = "" if when.date() == today else f"on {when:%a} "
    return f"{day}at {when:%H:%M}, in {wait}"


def refusal_words(window: str, resets: float, now: float, *, clock_time: bool = True) -> str:
    """The words that refuse a call over a limit."""
    return (
        f"You've reached your {_WINDOW_WORDS[window]} limit. "
        f"It resets {reset_words(resets, now, clock_time=clock_time)}."
    )


def transfer_refusal_words(
    direction: TransferDirection, resets: float | None, now: float, *, clock_time: bool = True
) -> str:
    """The words that refuse a workspace transfer over the hourly limit."""
    kind = _TRANSFER_WORDS[direction]
    if resets is None:
        return f"That {kind} is larger than your hourly {kind} limit."
    return (
        f"You've reached your hourly {kind} limit. "
        f"It resets {reset_words(resets, now, clock_time=clock_time)}."
    )


@dataclass(frozen=True, slots=True)
class Usage:
    """An account's tier, token windows and hourly transfer windows now."""

    tier: Tier
    paused: bool
    five: Window
    week: Window
    upload: Window = field(default_factory=lambda: Window(0, None, None))
    download: Window = field(default_factory=lambda: Window(0, None, None))

    def blocking(self) -> tuple[Literal["five", "week"], float] | None:
        """The full window that resets last, and when: the one that keeps the account out."""
        windows: tuple[tuple[Literal["five", "week"], Window], ...] = (
            ("five", self.five),
            ("week", self.week),
        )
        full = [
            (name, window.resets)
            for name, window in windows
            if window.full() and window.resets is not None
        ]
        return max(full, key=operator.itemgetter(1)) if full else None

    def refusal(self, now: float, *, clock_time: bool = True) -> str:
        """Why a call is refused now, or "" when it may go."""
        if self.paused:
            return PAUSED
        blocking = self.blocking()
        return refusal_words(*blocking, now, clock_time=clock_time) if blocking else ""

    def warning(self, warn_at: float) -> str:
        """A warning when a window is past `warn_at` of its limit, else ""."""
        for name, window in (("week", self.week), ("five", self.five)):
            if window.limit is not None and not window.full() and window.share() >= warn_at:
                return f"You've used {window.share():.0%} of your {_WINDOW_WORDS[name]} limit."
        return ""

    def entry(self) -> dict[str, object]:
        """The account's use as the usage page and `jarvis usage` read it."""
        return {
            "tier": self.tier,
            "paused": self.paused,
            "five_hours": self.five.entry(),
            "week": self.week.entry(),
            "upload": self.upload.entry(),
            "download": self.download.entry(),
        }


@dataclass(frozen=True, slots=True)
class _Row:
    tier: str | None = None
    paused: bool = False
    five_start: float | None = None
    five_used: int = 0
    week_anchor: float | None = None
    week_start: float | None = None
    week_used: int = 0
    upload_start: float | None = None
    upload_used: int = 0
    download_start: float | None = None
    download_used: int = 0


def _week_start(anchor: float, now: float) -> float:
    return anchor + math.floor((now - anchor) / WEEK) * WEEK


@dataclass(frozen=True, slots=True)
class _Transfer:
    direction: TransferDirection
    amount: int
    source: str
    enforce: bool = True
    clock_time: bool = True
    count: bool = True  # False asks whether it would be allowed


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
            db.execute("PRAGMA journal_mode=WAL")
            for statement in _SCHEMA:
                db.execute(statement)
            columns = {row[1] for row in db.execute("PRAGMA table_info(account)").fetchall()}
            for name, kind in _ACCOUNT_MIGRATIONS:
                if name not in columns:
                    db.execute(f"ALTER TABLE account ADD COLUMN {name} {kind}")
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
            "SELECT tier, paused, five_start, five_used, week_anchor, week_start, week_used, "
            "upload_start, upload_used, download_start, download_used "
            "FROM account WHERE profile = ?",
            (profile,),
        ).fetchone()
        if found is None:
            return _Row()
        (
            tier,
            paused,
            five_start,
            five_used,
            anchor,
            week_start,
            week_used,
            upload_start,
            upload_used,
            download_start,
            download_used,
        ) = found
        return _Row(
            tier,
            bool(paused),
            five_start,
            five_used,
            anchor,
            week_start,
            week_used,
            upload_start,
            upload_used,
            download_start,
            download_used,
        )

    def _tier(self, profile: str, row: _Row) -> Tier:
        if row.tier in TIERS:
            return row.tier
        return "T0" if self.owner(profile) else "T1"

    def _tier_limits(self, tier: Tier) -> TierLimits:
        if tier == "T0":
            return TierLimits()
        return getattr(self.limits, tier.lower())

    def _transfer_limit(self, tier: Tier, direction: TransferDirection) -> int | None:
        if tier == "T0":
            return None
        return (
            self.limits.upload_bytes_per_hour
            if direction == "upload"
            else self.limits.download_bytes_per_hour
        )

    @staticmethod
    def _hour_window(start: float | None, used: int, limit: int | None, now: float) -> Window:
        if start is not None and now < start + HOUR:
            return Window(used, limit, start + HOUR)
        return Window(0, limit, None)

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
        upload = self._hour_window(
            row.upload_start, row.upload_used, self._transfer_limit(tier, "upload"), now
        )
        download = self._hour_window(
            row.download_start, row.download_used, self._transfer_limit(tier, "download"), now
        )
        return Usage(tier, row.paused, five, week, upload, download)

    def usage(self, profile: str) -> Usage:
        """The account's tier and windows now."""
        with self._open() as db:
            return self._usage(profile, self._row(db, profile), self.clock())

    def record(
        self, profile: str, spent: Spent, *, device: str = "", channel: str = "cli"
    ) -> Usage:
        """Count a call's tokens against the account's windows; return its use after it.

        A window that had not started, or had ended, starts with this call.
        """
        now = self.clock()
        counted = spent.counted(self.limits.cached_weight)
        with self._open() as db:
            row = self._row(db, profile)
            five_start, five_used = row.five_start, row.five_used
            if five_start is None or now >= five_start + FIVE_HOURS:
                five_start, five_used = now, 0
            anchor = row.week_anchor if row.week_anchor is not None else now
            week_start = _week_start(anchor, now)
            week_used = row.week_used if row.week_start == week_start else 0
            db.execute(
                "INSERT INTO account (profile, five_start, five_used, week_anchor, week_start, "
                "week_used) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(profile) DO UPDATE SET "
                "five_start = excluded.five_start, five_used = excluded.five_used, "
                "week_anchor = excluded.week_anchor, week_start = excluded.week_start, "
                "week_used = excluded.week_used",
                (profile, five_start, five_used + counted, anchor, week_start, week_used + counted),
            )
            db.execute(
                "INSERT INTO call (at, profile, device, channel, prompt, completion, cached, "
                "counted) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now,
                    profile,
                    device,
                    channel,
                    spent.prompt,
                    spent.completion,
                    spent.cached,
                    counted,
                ),
            )
            return self._usage(profile, self._row(db, profile), now)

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

    def pause(self, profile: str, *, paused: bool, actor: str) -> None:
        """Pause or resume the account: a paused one makes no call, from the CLI or the web chat."""
        with self._open() as db:
            db.execute(
                "INSERT INTO account (profile, paused) VALUES (?, ?) "
                "ON CONFLICT(profile) DO UPDATE SET paused = excluded.paused",
                (profile, int(paused)),
            )
            self._change(db, actor, profile, "pause" if paused else "resume", "")

    def paused(self, profile: str) -> bool:
        """Whether the owner paused the account."""
        with self._open() as db:
            return self._row(db, profile).paused

    def reset(self, profile: str, window: WindowName, *, actor: str) -> None:
        """Reset the selected counters for one account."""
        self.reset_many({profile}, window, actor=actor)

    def reset_many(self, profiles: set[str], window: WindowName, *, actor: str) -> None:
        """Reset counters and log each change in one transaction, preserving weekly anchors.

        Raises:
            ValueError: the window is unknown.
        """
        statement = _RESETS.get(window)
        if statement is None:
            msg = "Choose a usage window or all counters."
            raise ValueError(msg)
        with self._open() as db:
            for profile in sorted(profiles):
                db.execute(statement, (profile,))
                self._change(db, actor, profile, "reset", window)

    def calls(self, profile: str | None = None, limit: int = 100) -> list[dict[str, object]]:
        """The newest calls, all or one account's: who, which computer, when, how many tokens."""
        with self._open() as db:
            rows = db.execute(
                "SELECT at, profile, device, channel, prompt, completion, cached, counted "
                "FROM call WHERE ? IS NULL OR profile = ? ORDER BY id DESC LIMIT ?",
                (profile, profile, limit),
            ).fetchall()
        keys = ("at", "profile", "device", "channel", "prompt", "completion", "cached", "counted")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def changes(self, limit: int = 100) -> list[dict[str, object]]:
        """The owner's newest changes to accounts: who changed what, and when."""
        with self._open() as db:
            rows = db.execute(
                "SELECT at, actor, profile, action, detail FROM change ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        keys = ("at", "actor", "profile", "action", "detail")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def last_active(self, profile: str) -> float | None:
        """When the account last made a call, if it ever did."""
        with self._open() as db:
            found = db.execute("SELECT MAX(at) FROM call WHERE profile = ?", (profile,)).fetchone()
        return found[0] if found else None

    def cache_share(self, since: float) -> float | None:
        """The share of prompt tokens Strata read from its cache since `since`, None with none."""
        with self._open() as db:
            prompt, cached = db.execute(
                "SELECT COALESCE(SUM(prompt), 0), COALESCE(SUM(cached), 0) FROM call WHERE at >= ?",
                (since,),
            ).fetchone()
        return cached / prompt if prompt else None

    def _write_transfer(
        self, db: sqlite3.Connection, profile: str, op: _Transfer, now: float
    ) -> tuple[str, float | None]:
        row = self._row(db, profile)
        tier = self._tier(profile, row)
        limit = self._transfer_limit(tier, op.direction)
        start = row.upload_start if op.direction == "upload" else row.download_start
        used = row.upload_used if op.direction == "upload" else row.download_used
        if start is None or now >= start + HOUR:
            start, used = None, 0
        if op.enforce and limit is not None and used + op.amount > limit:
            resets = start + HOUR if start is not None else None
            return transfer_refusal_words(op.direction, resets, now, clock_time=op.clock_time), (
                resets
            )
        if not op.count:
            return "", None
        new_start = now if start is None else start
        new_used = used + op.amount
        if op.direction == "upload":
            db.execute(
                "INSERT INTO account (profile, upload_start, upload_used) VALUES (?, ?, ?) "
                "ON CONFLICT(profile) DO UPDATE SET "
                "upload_start = excluded.upload_start, upload_used = excluded.upload_used",
                (profile, new_start, new_used),
            )
        else:
            db.execute(
                "INSERT INTO account (profile, download_start, download_used) VALUES (?, ?, ?) "
                "ON CONFLICT(profile) DO UPDATE SET "
                "download_start = excluded.download_start, download_used = excluded.download_used",
                (profile, new_start, new_used),
            )
        db.execute(
            "INSERT INTO transfer (at, profile, direction, bytes, source) VALUES (?, ?, ?, ?, ?)",
            (now, profile, op.direction, op.amount, op.source),
        )
        return "", None

    def charge_transfer(
        self,
        profile: str,
        direction: TransferDirection,
        amount: int,
        *,
        source: str = "web",
        clock_time: bool = True,
    ) -> tuple[str, float | None]:
        """Check and charge `amount` bytes against the hourly transfer limit.

        Returns `(refusal_message, resets_at)`: empty string when allowed (and charged), or the
        refusal message with reset timestamp when over the hourly limit (nothing charged).
        """
        if amount <= 0:
            return "", None
        op = _Transfer(direction, amount, source, enforce=True, clock_time=clock_time)
        with self._open() as db:
            return self._write_transfer(db, profile, op, self.clock())

    def check_transfer(
        self, profile: str, direction: TransferDirection, amount: int, *, clock_time: bool = True
    ) -> tuple[str, float | None]:
        """Say what `charge_transfer` would answer for `amount` bytes, and charge nothing."""
        op = _Transfer(direction, amount, "", clock_time=clock_time, count=False)
        with self._open() as db:
            return self._write_transfer(db, profile, op, self.clock())

    def record_transfer(
        self,
        profile: str,
        direction: TransferDirection,
        amount: int,
        *,
        source: str = "agent",
    ) -> Usage:
        """Record `amount` bytes already written into or read from a workspace, returning usage."""
        now = self.clock()
        with self._open() as db:
            if amount > 0:
                self._write_transfer(
                    db, profile, _Transfer(direction, amount, source, enforce=False), now
                )
            return self._usage(profile, self._row(db, profile), now)

    def transfers(self, profile: str | None = None, limit: int = 100) -> list[dict[str, object]]:
        """The newest workspace transfers, all or one account's (counts only, never paths)."""
        with self._open() as db:
            rows = db.execute(
                "SELECT at, profile, direction, bytes, source FROM transfer "
                "WHERE ? IS NULL OR profile = ? ORDER BY id DESC LIMIT ?",
                (profile, profile, limit),
            ).fetchall()
        keys = ("at", "profile", "direction", "bytes", "source")
        return [dict(zip(keys, row, strict=True)) for row in rows]
