"""When Jarvis first saw each plugin repository's newest commit, and which ones the owner accepted.

A plugin update waits `plugins.cooldown_days` before its text is used (docs/adr/0027, amended
2026-12-01). The wait counts from the day Jarvis first saw the commit as a repository's head, never
from the commit's own date, which the author sets. The record is one small file in Jarvis's own
plugins folder, written under the update lock; a file that cannot be read or does not have the
expected shape counts as empty, so a damaged one only restarts the waiting.
"""

import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from jarvis import config, plugins

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger(__name__)

FILE = ".seen.json"
MAX_BYTES = 262_144
MAX_PER_URL = 20  # heads kept for one repository; the oldest seen go first
MAX_URLS = 64
MAX_ADDRESS = config.MAX_PLUGIN_URL_CHARS  # a plugin repository's address, as config allows
PAIR = 2  # a commit and when it was first seen
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
DAY_S = 86_400


def is_commit(text: str) -> bool:
    """Return whether `text` is a full Git commit id (so it is safe to give Git as an argument)."""
    return _COMMIT.fullmatch(text) is not None


def _epoch(value: object) -> float | None:
    """Return a stored time as seconds, or None when it is not a plausible one."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _commits(raw: object) -> list[str] | None:
    if not isinstance(raw, list):
        return None
    found = cast("list[object]", raw)
    if not all(isinstance(c, str) and is_commit(c) for c in found):
        return None
    return cast("list[str]", found)


def _seen(raw: object) -> list[tuple[str, float]] | None:
    if not isinstance(raw, list):
        return None
    found: list[tuple[str, float]] = []
    for item in cast("list[object]", raw):
        pair = cast("list[object]", item)
        if not isinstance(item, list) or len(pair) != PAIR:
            return None
        commit, when = pair
        seconds = _epoch(when)
        if not isinstance(commit, str) or not is_commit(commit) or seconds is None:
            return None
        found.append((commit, seconds))
    return found


def _fill(heads: Heads, url: str, row: object) -> bool:
    """Add the stored row of `url` to `heads`; return whether it has the expected shape."""
    if not isinstance(row, dict):
        return False
    fields = cast("dict[str, object]", row)
    seen, accepted = _seen(fields.get("seen")), _commits(fields.get("accepted"))
    told = _seen([fields["held"]]) if "held" in fields else []
    if seen is None or accepted is None or told is None:
        return False
    heads.seen[url] = seen[-MAX_PER_URL:]
    heads.accepted[url] = accepted[-MAX_PER_URL:]
    if told:
        heads.held[url] = told[0]
    return True


@dataclass(slots=True)
class Heads:
    """The heads seen and accepted, by repository address."""

    seen: dict[str, list[tuple[str, float]]] = field(
        default_factory=dict[str, list[tuple[str, float]]]
    )
    accepted: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    # What the last update said about a held repository (its newest commit and when one may be
    # used), so a poll that finds the same thing is not audited again.
    held: dict[str, tuple[str, float]] = field(default_factory=dict[str, tuple[str, float]])
    # Plugin repositories an updated marketplace named that it did not before, not yet downloaded:
    # their first download waits like an update.
    fresh: set[str] = field(default_factory=set[str])
    changed: bool = False

    @classmethod
    def parse(cls, text: str) -> Heads:
        """Return what `text` holds; anything that is not exactly the saved shape is empty."""
        try:
            raw = json.loads(text)
        except ValueError:
            return cls()
        table = cast("dict[str, Any]", raw).get("urls") if isinstance(raw, dict) else None
        if not isinstance(table, dict) or len(cast("dict[str, Any]", table)) > MAX_URLS:
            return cls()
        heads = cls()
        fresh = cast("dict[str, Any]", raw).get("fresh", [])
        if not isinstance(fresh, list) or not all(
            isinstance(url, str) and len(url) <= MAX_ADDRESS for url in cast("list[object]", fresh)
        ):
            return cls()
        heads.fresh = set(cast("list[str]", fresh)[:MAX_URLS])
        for url, row in cast("dict[object, object]", table).items():
            if not isinstance(url, str) or len(url) > MAX_ADDRESS or not _fill(heads, url, row):
                return cls()
        return heads

    def text(self) -> str:
        """Return the file's text."""
        urls: dict[str, dict[str, object]] = {}
        for url, seen in self.seen.items():
            row: dict[str, object] = {
                "seen": [[c, t] for c, t in seen],
                "accepted": self.accepted.get(url, []),
            }
            if url in self.held:
                row["held"] = list(self.held[url])
            urls[url] = row
        return json.dumps({"urls": urls, "fresh": sorted(self.fresh)}, indent=1) + "\n"

    def see(self, url: str, commit: str, now: float) -> None:
        """Record `commit` as seen at `now`; one seen before keeps its first time.

        An address too long to keep is not recorded (it is logged), so one cannot make the whole
        record unreadable; its repository is then never moved on.
        """
        if len(url) > MAX_ADDRESS:
            log.warning(
                "a plugin repository address of %d characters is too long to record", len(url)
            )
            return
        rows = self.seen.setdefault(url, [])
        if all(known != commit for known, _ in rows):
            rows.append((commit, now))
            del rows[:-MAX_PER_URL]
            self.changed = True

    def first_seen(self, url: str, commit: str) -> float | None:
        """Return when `commit` was first seen as a head of `url`."""
        return next((when for known, when in self.seen.get(url, []) if known == commit), None)

    def accept(self, url: str, commit: str, now: float) -> None:
        """Record that the owner accepted `commit`: the next update takes it at once."""
        self.see(url, commit, now)
        if url not in self.seen:
            return
        rows = self.accepted.setdefault(url, [])
        if commit not in rows:
            rows.append(commit)
            del rows[:-MAX_PER_URL]
            self.changed = True

    def ready(self, url: str, installed: str, now: float, wait_s: float) -> list[str]:
        """Return the commits an update may move to, the newest seen first.

        They are the heads seen, other than the installed one, that have waited `wait_s` seconds
        or were accepted. A newer head seen later does not delay an older one that has waited.
        """
        accepted = set(self.accepted.get(url, []))
        found = [
            (when, c)
            for c, when in self.seen.get(url, [])
            if c != installed and (c in accepted or now - when >= wait_s)
        ]
        return [c for _, c in sorted(found, reverse=True)]

    def next_allowed(self, url: str, installed: str, now: float, wait_s: float) -> float:
        """Return when the oldest head seen, other than the installed one, has waited enough."""
        pending = [when for c, when in self.seen.get(url, []) if c != installed]
        return min(pending, default=now) + wait_s

    def announce(self, url: str, commit: str, until: float) -> bool:
        """Note that `commit` is held until `until`; return whether that is news."""
        if self.held.get(url) == (commit, until):
            return False
        self.held[url] = (commit, until)
        self.changed = True
        return True

    def moved(self, url: str, commit: str) -> None:
        """Forget `commit` and every head seen no later than it: they are used or passed over."""
        when = self.first_seen(url, commit)
        if when is not None:
            self.seen[url] = [(c, t) for c, t in self.seen[url] if t > when]
        self.accepted[url] = [c for c in self.accepted.get(url, []) if c != commit]
        self.held.pop(url, None)
        self.changed = True

    def drop(self, url: str, commit: str) -> None:
        """Forget `commit` alone: it is no longer on the repository's branch."""
        self.seen[url] = [(c, t) for c, t in self.seen.get(url, []) if c != commit]
        self.accepted[url] = [c for c in self.accepted.get(url, []) if c != commit]
        self.held.pop(url, None)
        self.changed = True

    def clear(self, url: str) -> None:
        """Forget what was seen of `url`: its head is the installed commit, so nothing waits."""
        self.held.pop(url, None)
        if self.seen.pop(url, None) or self.accepted.pop(url, None):
            self.changed = True

    def keep_only(self, urls: set[str]) -> None:
        """Forget every repository not in `urls`."""
        for url in [url for url in self.seen if url not in urls]:
            self.clear(url)
        if not self.fresh <= urls:
            self.fresh &= urls
            self.changed = True


def load(root: Path) -> Heads:
    """Return the record in the plugins folder `root`; none, or an unusable one, is empty."""
    try:
        folder = os.open(root, _DIR_FLAGS)
    except OSError:
        return Heads()
    try:
        return Heads.parse(plugins.read_file(folder, FILE, MAX_BYTES))
    except OSError, ValueError:
        return Heads()
    finally:
        os.close(folder)


def save(root: Path, heads: Heads) -> None:
    """Write the record into `root` whole or not at all, readable by the owner alone.

    A file that cannot be written raises `OSError`.
    """
    if not heads.changed:
        return
    folder = os.open(root, _DIR_FLAGS)
    try:
        temporary = f".{FILE}.tmp"
        with os.fdopen(os.open(temporary, _WRITE_FLAGS, 0o600, dir_fd=folder), "w") as out:
            out.write(heads.text())
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, FILE, src_dir_fd=folder, dst_dir_fd=folder)
    finally:
        os.close(folder)
    heads.changed = False
