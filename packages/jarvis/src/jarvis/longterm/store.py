"""Long-term memory: facts the owner asked Jarvis to keep, found again by their words (ADR 0040).

One SQLite file in Jarvis's state folder (0600 in a 0700 folder), opened for each call and closed
again: no service, nothing running while Jarvis is idle. A memory is one printable line of at
most `MAX_TEXT` characters with the day it was saved and changed, whether outside text was in the
request that saved it, and the days it was last used. Its words, and the `topics` the model added
for finding it, are in an FTS5 index over the same file.

Finding is by shared words, ranked so a word few memories hold counts for more than one most hold
(`_weight`), with grammar words left out (`words`). `search` gives whatever shares a word, best
first; `recall` gives the few that clearly bear on a request's words and nothing otherwise, and
notes the day they were used. The index adds the weights up, and a lookup reads a bounded part of
it (`SCAN_ROWS`, and a few dozen candidates weighed in full), so it costs about the same at 100,000
memories as at 2,000. There are no embeddings: the model server has no route for them and a second
model is not loaded for this.

Hygiene is the store's own: a memory that looks like a key, token or card number is refused
(`looks_secret`); one already kept is not kept twice; one close to a kept one is shown, not added,
so it is corrected or kept apart on purpose; a forgotten or corrected memory's words are wiped
from the file (`secure_delete`, in the table and in the index, with the rollback journal, which
is gone once a change is written; a file found in another journal mode is put back or refused);
and the store refuses to grow past `MAX_ITEMS`, where it says so. Nothing is ever written here by
anything but `save`. A correction keeps the mark of outside text while any of the old words stay
(the same text, or its topics), and a change can be held to the exact words the caller read.
"""

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import starmap
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from jarvis import contract
from jarvis.longterm.words import grammar_words
from jarvis.posixutil import HAS_POSIX_PERMS, O_CLOEXEC, O_NOFOLLOW, is_effective_owner_uid
from jarvis.redact import redact
from jarvis.secretfile import private_folder

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Sequence

log = logging.getLogger(__name__)

SCHEMA: Final[int] = contract.MEMORY["version"]  # `PRAGMA user_version` of the file; none before it
_LIMITS: Final = contract.LIMITS["memory"]
_RANKING: Final = contract.MEMORY["ranking"]
MAX_TEXT: Final[int] = _LIMITS["characters"]  # a memory may take
MAX_ITEMS: Final[int] = _LIMITS["kept"]  # one more is refused, never an older one dropped
MAX_TOPICS: Final[int] = _LIMITS["topics"]  # words the model may add for finding a memory
MAX_TOPIC: Final[int] = _LIMITS["topic_characters"]  # of one
SEARCH_HITS: Final[int] = _RANKING["search_hits"]  # memories one search gives
RECALL_ITEMS: Final[int] = _RANKING["recall_items"]  # memories given with a request
RECALL_CHARS: Final[int] = _RANKING["recall_characters"]  # ... and their characters together
RECALL_READ: Final[int] = _RANKING["recall_read"]  # characters read of one request, from its start
RECALL_WORDS: Final[int] = _RANKING["recall_words"]  # ... and its longest words looked up
# Memories the best of a search reaches, however many share its words.
SEARCH_DEPTH: Final[int] = contract.MEMORY["search_depth"]
# Memories ranked by the index that a recall weighs in full.
RECALL_CANDIDATES: Final[int] = _RANKING["recall_candidates"]
# ... and that a save weighs for being close to the new one.
CLOSE_CANDIDATES: Final[int] = _RANKING["close_candidates"]
# Holders of the request's words that the index reads to pick candidates.
SCAN_ROWS: Final[int] = _RANKING["scan_rows"]
# Holders of a request's words counted without overlap, in all.
COUNT_ROWS: Final[int] = _RANKING["count_rows"]
HISTORY: Final[int] = contract.MEMORY["days_of_use"]  # kept for a memory, the newest
# How long a call waits for the other process (the voice, the chat).
LOCK_WAIT_S: Final[float] = contract.MEMORY["lock_wait_s"]
JOURNAL = "delete"  # the rollback journal: beside the file only while a change is written
# Ranking. Counts from a store smaller than `SMALL` say little, so a word's weight is worked out
# as if the store held that many. A request recalls a memory when the words they share weigh at
# least `RECALL_SHARE` of one word that a single memory holds, and are at least `RECALL_COVER` of
# the request's own words, a word found only in another form counting `NEAR_MATCH`: a request
# about something else shares one word in several, often a verb in another form. A new memory is
# close to a kept one when the words they share weigh `CLOSE_SHARE` of all the words of both.
# Chosen on the invented set in `tests/fixtures/longterm/recall.json` (`test_longterm_recall.py`).
SMALL: Final[int] = _RANKING["small"]
RECALL_SHARE: Final[float] = _RANKING["recall_share"]
RECALL_COVER: Final[float] = _RANKING["recall_cover"]
NEAR_MATCH: Final[float] = _RANKING["near_match"]
CLOSE_SHARE: Final[float] = _RANKING["close_share"]
# A use `d` days ago counts d ** -0.5: the power law of practice and forgetting.
STRENGTH_DECAY: Final[float] = _RANKING["strength_decay"]
_DAY_S = 86_400.0
_COPY_KEPT_S: Final[float] = contract.MEMORY["backup_kept_days"] * _DAY_S
_COPY_MARK: Final = int(contract.MEMORY["backup_mark"]).to_bytes(4)
_HEADER = 100  # the bytes of a SQLite file's header
_MARK_AT = slice(68, 72)  # where it holds `PRAGMA application_id`
_TOKENIZER: Final[str] = contract.MEMORY["tokenizer"]
# The tables, a statement each, and at the end the version they are of.
_SCHEMA: Final = (*contract.MEMORY["tables"], f"PRAGMA user_version = {SCHEMA}")
_BY_IDS = (
    "SELECT id, text, topics, saved, changed, outside, recalled, revision FROM memories"
    " WHERE id IN (SELECT value FROM json_each(?))"
)
_KNOWN = (
    "SELECT id, text, topics, saved, changed, outside, recalled, revision FROM memories"
    " WHERE same = ? AND id != ?"
)
_NEWEST = (
    "SELECT id, text, topics, saved, changed, outside, recalled, revision FROM memories"
    " ORDER BY changed DESC, id DESC LIMIT ? OFFSET ?"
)
_BEFORE = (
    "SELECT id, text, topics, saved, changed, outside, recalled, revision FROM memories"
    " WHERE changed < ?"
)
_TEXTS: Final = contract.TEXTS["memory"]
_FILE: Final = contract.TEXTS["memory_file"]
_WORD = re.compile(r"[^\W_]+")
# Shapes of a secret beyond the ones `redact` masks: an unbroken run of 32 or more letters and
# digits that mixes both (a key, a hash, a seed), and 13 to 19 digits that pass a card number's
# checksum (`_numbers`).
_LONG_KEY = re.compile(contract.MEMORY["secret"]["long_key"])
_CARD_DIGITS: Final[dict[str, int]] = contract.MEMORY["secret"]["card_digits"]
_CARD_BEGINS = re.compile(contract.MEMORY["secret"]["card_begins"])
_CARD_GROUPS: Final = [
    [int(size) for size in shape.split()] for shape in contract.MEMORY["secret"]["card_groups"]
]
_DIGITS = re.compile(r"-?\d(?:[ -]?\d)*-?")


class StoreError(Exception):
    """The memory file cannot be used: not private, damaged, busy or written by a newer Jarvis."""


class UnknownError(StoreError):
    """A change was sent to the program that keeps the file, and whether it was made is unknown."""


class SecretError(ValueError):
    """A memory that looks like it holds a secret, which is never stored; the message says why."""


class FullError(Exception):
    """The store holds as many memories as it keeps."""


class ChangedError(Exception):
    """The memory is not the one the caller read: it was changed since."""


@dataclass(frozen=True, slots=True)
class Memory:
    """One memory as kept: its text, when it was saved and changed, and the days it was used.

    `outside` says outside text (a page, a file, a call) was in the request that saved it, which
    the owner then allowed. `recalled` are UTC days (`YYYY-MM-DD`), oldest first. `revision`
    counts its corrections, so a change can be held to the text that was read.
    """

    id: int
    text: str
    topics: tuple[str, ...]
    saved: float
    changed: float
    outside: bool
    recalled: tuple[str, ...]
    revision: int

    @property
    def stamp(self) -> str:
        """What tells this memory from any other: a digest of all of it but the days it was used.

        A change held to it runs only on the memory that was read: not on one corrected since,
        nor on another that got its number, even with the same words, in a file made anew.
        """
        whole = [self.id, self.revision, self.text, self.topics, self.saved, self.changed]
        return hashlib.sha256(json.dumps([*whole, self.outside]).encode()).hexdigest()

    @property
    def used(self) -> float:
        """When it was last saved, corrected or recalled, as seconds since the epoch (UTC)."""
        if not self.recalled:
            return self.changed
        day = datetime.fromisoformat(self.recalled[-1]).replace(tzinfo=UTC)
        return max(self.changed, day.timestamp())

    def entry(self) -> dict[str, object]:
        """Return the memory as programs read it, with its times in UTC."""

        def when(seconds: float) -> str:
            return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")

        return {
            "id": self.id,
            "text": self.text,
            "topics": list(self.topics),
            "saved": when(self.saved),
            "changed": when(self.changed),
            "used": when(self.used),
            "outside": self.outside,
        }


@dataclass(frozen=True, slots=True)
class Saved:
    """What `save` did: "saved", "replaced", "known" (kept already) or "similar" (nothing kept).

    `memory` is the one kept (the one already there for "known"), none for "similar", whose
    `similar` are the kept memories the new one is close to, closest first.
    """

    status: Literal["saved", "replaced", "known", "similar"]
    memory: Memory | None = None
    similar: tuple[Memory, ...] = ()


@dataclass(frozen=True, slots=True)
class _Word:
    """A word asked for, the index words that are it or a form of it, and how many hold one."""

    word: str
    forms: tuple[str, ...]
    holders: int


@dataclass(frozen=True, slots=True)
class _Ask:
    """What a lookup asks of the index: words and what sharing each is worth, and how many to give.

    `viable(weight, shared)` says whether a memory that shares that much, or could with all the
    words not read yet, is still wanted. `column` limits the index to one of its columns.
    """

    words: Sequence[_Word]
    weights: Sequence[float]
    depth: int
    viable: Callable[[float, float], bool]
    column: str = ""


def one_line(text: str, most: int = MAX_TEXT) -> str:
    """Return `text` as one line of printable words, at most `most` characters.

    Raises:
        ValueError: the line is longer than `most`.
    """
    line = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    if len(line) > most:
        msg = _TEXTS["too_long"].format(characters=most)
        raise ValueError(msg)
    return line


def luhn(digits: str) -> bool:
    """Whether digits pass the checksum of a card number."""
    total = 0
    for place, digit in enumerate(reversed(digits)):
        value = int(digit) * (2 if place % 2 else 1)
        total += value - 9 if value > 9 else value  # ruff: ignore[magic-value-comparison] - Luhn
    return total % 10 == 0


def _numbers(run: str) -> Generator[str]:
    """Yield the digits of each part of `run` that could be one card number, of any length.

    `run` is digits with at most one space or `-` between two, and maybe a `-` at either end. The
    parts are its digits cut at the most a card has, as many whole groups between spaces as fit
    one card (from the start, and on after them), each group alone, and groups as cards are written
    ("gate 5 4111 1111 1111 1111").
    """
    most = _CARD_DIGITS["most"]
    digits = re.sub(r"[ -]", "", run)
    for start in range(0, len(digits), most):
        yield digits[start : start + most]
    spaced, start = run.split(" "), 0
    while start < len(spaced):
        after = start + 1
        for end in range(min(len(spaced), start + most), start, -1):  # each group has a digit
            part = " ".join(spaced[start:end])
            number = re.sub(r"[ -]", "", part)
            if _CARD_DIGITS["least"] <= len(number) <= most and part.strip("-") == part:
                yield number
                after = end
                break
        start = after
    groups = re.findall(r"\d+", run)
    yield from groups
    for shape in _CARD_GROUPS:
        for start in range(len(groups) - len(shape) + 1):
            part = groups[start : start + len(shape)]
            if [len(group) for group in part] == shape:
                yield "".join(part)


def _is_card(number: str) -> bool:
    """Whether `number` is as long as a card's, begins as one and passes the checksum.

    Of digits in another script, the length alone counts.
    """
    if not _CARD_DIGITS["least"] <= len(number) <= _CARD_DIGITS["most"]:
        return False
    return not number.isascii() or (_CARD_BEGINS.match(number) is not None and luhn(number))


def looks_secret(text: str) -> str:
    """Return why `text` looks like it holds a secret ("" when it does not).

    By shape only: the tokens and keys `redact` masks, a long unbroken run of letters and digits,
    and a card number. A password said in plain words has no shape to go by; the tool's
    description tells the model not to save one.
    """
    if redact(text) != text:
        return _TEXTS["credential"]
    for run in _LONG_KEY.findall(text):
        if any(c.isdigit() for c in run) and any(c.isalpha() for c in run):
            return _TEXTS["long_key"]
    if any(_is_card(number) for run in _DIGITS.findall(text) for number in _numbers(run)):
        return _TEXTS["card"]
    return ""


def _same(text: str) -> str:
    """Return the form two memories share when they say the same in other case or punctuation."""
    return " ".join(_WORD.findall(unicodedata.normalize("NFKC", text).casefold()))


def has_words(text: str) -> bool:
    """Whether `text` has a word to find it by: a letter or a digit as written, in any script."""
    return _WORD.search(text) is not None


def _weight(count: int, holders: int) -> float:
    """Return what sharing a word is worth when `holders` of `count` memories hold it."""
    count = max(count, SMALL, holders)
    return math.log(1 + (count - holders + 0.5) / (holders + 0.5))


def _day(when: float) -> str:
    return f"{datetime.fromtimestamp(when, UTC):%Y-%m-%d}"


def _near(asked: str, kept: str) -> bool:
    """Whether two index words are one word in two forms: one is the other plus an ending.

    An ending of one letter on a word of four, of up to two on a longer one ("bike", "bikes";
    "birthday", "birthdays"). Crude, and the same in every language.
    """
    short, long = sorted((asked, kept), key=len)
    if not long.startswith(short):
        return False
    return len(long) - len(short) <= (1 if len(short) == _STEM else 2 if len(short) > _STEM else 0)


_STEM = 4  # the shortest word that is looked for with an ending
_ENDING = 2  # the most letters one form of a word may have more or fewer than another


def _quoted(terms: Iterable[str]) -> str:
    """Return an FTS5 query for any of `terms`, each a quoted string, never syntax."""
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


def _is_copy(file: Path) -> bool:
    """Whether `file` is a copy that Jarvis made: the mark in SQLite's header says so.

    An empty one was cut off before its first byte. One that is not there, or cannot be read, is an
    `OSError`.
    """
    status = file.lstat()
    if not stat.S_ISREG(status.st_mode):
        return False
    if not status.st_size:
        return True
    with file.open("rb") as opened:
        start = opened.read(_HEADER)
    return start.startswith(b"SQLite format 3\0") and start[_MARK_AT] == _COPY_MARK


class MemoryStore:
    """The memories kept in one private SQLite file.

    Every call opens the file, does its work in one transaction and closes it, so the voice and
    the chat can use one store at once. Reading a store that was never written makes no file.
    """

    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], float] = time.time,
        limit: int = MAX_ITEMS,
        language: Callable[[], str] = lambda: "",
    ) -> None:
        """Keep the memories in `path`; `language` is the code replies are in ("": English)."""
        super().__init__()
        self._path = path
        self._clock = clock
        self._limit = limit
        self._language = language

    def drop_copy(self) -> str:
        """Delete the copy that the store in Rust made before its first change; say why it stays.

        Words that are gone from the file must not stay in the copy. Each change that takes words
        out tries it before it is there for good, since the program may end right after: whoever
        says that one is done, or does not know it, asks here first.
        """
        copy = self._path.with_name(self._path.name + contract.MEMORY["backup"])
        try:
            if not _is_copy(copy):
                return _FILE["foreign"].format(name=copy.name)
            copy.unlink()
        except FileNotFoundError:
            return ""
        except OSError:
            return _FILE["copy"].format(name=copy.name)
        return ""

    def _drop_old_copy(self) -> None:
        """Delete a copy older than `_COPY_KEPT_S`, or dated in the future, which has no age."""
        copy = self._path.with_name(self._path.name + contract.MEMORY["backup"])
        try:
            age = time.time() - copy.lstat().st_mtime
        except OSError:
            return
        if not -_DAY_S <= age <= _COPY_KEPT_S:
            self.drop_copy()  # tried again with the next use

    # --- the file ---------------------------------------------------------------------------

    def _check(self) -> os.stat_result | None:
        """Return the file's status if it is there, after checking it is the owner's private file.

        Its folder is checked first, on every open: one widened since the file was made is made
        private again, and one of another user's is not used.

        Raises:
            StoreError: it is a link, not a regular file, another user's or open to others, or
                its folder is another user's.
        """
        self._check_folder()
        try:
            status = self._path.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            msg = f"the memory file could not be read ({exc.strerror})"
            raise StoreError(msg) from exc
        if stat.S_ISLNK(status.st_mode):
            msg = _FILE["link"]
            raise StoreError(msg)
        if not stat.S_ISREG(status.st_mode) or not is_effective_owner_uid(status.st_uid):
            msg = _FILE["owner"]
            raise StoreError(msg)
        if HAS_POSIX_PERMS and status.st_mode & 0o077:
            msg = _FILE["private"]
            raise StoreError(msg)
        return status

    def _check_folder(self) -> None:
        """Make the file's folder private again if it was widened; refuse another user's.

        Raises:
            StoreError: the folder is another user's.
        """
        folder = self._path.parent
        try:
            status = folder.stat()
        except FileNotFoundError:
            return
        except OSError as exc:
            msg = f"the memory folder could not be read ({exc.strerror})"
            raise StoreError(msg) from exc
        if not is_effective_owner_uid(status.st_uid):
            msg = _FILE["folder"]
            raise StoreError(msg)
        if HAS_POSIX_PERMS and stat.S_IMODE(status.st_mode) & 0o077:
            try:
                folder.chmod(0o700)
            except OSError as exc:
                msg = f"the memory folder could not be made private ({exc.strerror})"
                raise StoreError(msg) from exc

    def _real_name(self) -> str:
        """Return the file's path with the links and dots above it resolved, and none at the file.

        Raises:
            StoreError: the folder cannot be read.
        """
        try:
            return str(self._path.parent.resolve(strict=True) / self._path.name)
        except OSError as exc:
            msg = f"the memory file could not be checked once open ({exc.strerror})"
            raise StoreError(msg) from exc

    def _is_own(self, db: sqlite3.Connection, checked: os.stat_result) -> None:
        """Make sure SQLite opened the file that was checked, and by its own name.

        SQLite resolves a link at the name and keeps the path it led to, also when the link is gone
        again. `_opened_is` would not see that while another thread has the right file open, so the
        path is compared first, before anything of the file is read.

        Raises:
            StoreError: SQLite holds another file, or it could not be checked.
        """
        if db.execute("PRAGMA database_list").fetchone()[2] != self._real_name():
            msg = _FILE["swapped"]
            raise StoreError(msg)
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("PRAGMA schema_version")  # SQLite opens the file to read its header
        self._opened_is(checked)

    def _opened_is(self, checked: os.stat_result) -> None:
        """Make sure the file SQLite holds open is the file that was checked.

        The file is checked by its name and opened by SQLite by the same name; in between it
        could be replaced. The process's descriptors open on that name, as the kernel spells it
        (the folder's links and dots resolved: `/proc/self/fd`), must include one and all be the
        checked file. A descriptor whose name changed while it was read is another thread's, closed
        and its number reused, and is passed over.

        Raises:
            StoreError: SQLite holds another file than the one checked, or none could be found.
        """
        name = self._real_name()
        try:
            entries = list(Path("/proc/self/fd").iterdir())
        except OSError as exc:
            msg = f"the memory file could not be checked once open ({exc.strerror})"
            raise StoreError(msg) from exc
        held = False
        for entry in entries:
            try:
                if str(entry.readlink()) != name:
                    continue
                status = entry.stat()  # follows the descriptor to the open file
                if str(entry.readlink()) != name:
                    continue  # another thread closed it and opened another file on its number
            except OSError:
                continue  # closed meanwhile, or the listing's own descriptor
            if (status.st_dev, status.st_ino) != (checked.st_dev, checked.st_ino):
                msg = _FILE["swapped"]
                raise StoreError(msg)
            held = True
        if not held:
            msg = _FILE["swapped"]
            raise StoreError(msg)

    def _create(self) -> None:
        private_folder(self._path.parent)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW | O_CLOEXEC
        with contextlib.suppress(FileExistsError):  # the other front end made it just now
            os.close(os.open(self._path, flags, 0o600))

    def _present(self, *, write: bool) -> os.stat_result | None:
        """Return the checked file's status, making the file first for a write; None: no file.

        Raises:
            StoreError: the file cannot be used or made.
        """
        if status := self._check():
            return status
        if not write:
            return None
        try:
            self._create()
        except OSError as exc:
            msg = f"the memory file could not be made ({exc.strerror})"
            raise StoreError(msg) from exc
        if status := self._check():
            return status
        msg = _FILE["gone"]
        raise StoreError(msg)

    @staticmethod
    def _begin(db: sqlite3.Connection, *, write: bool) -> bool:
        """Start a transaction, making the tables on first use; False when a read finds none yet.

        Raises:
            StoreError: the file was written by a newer Jarvis, or another program holds it in
                a journal mode Jarvis does not use.
        """
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("PRAGMA secure_delete = ON")  # a deleted row's bytes are wiped, not left free
        db.execute("PRAGMA temp_store = MEMORY")
        # A write-ahead log would keep a changed page's old bytes beside the file.
        mode = str(db.execute(f"PRAGMA journal_mode = {JOURNAL}").fetchone()[0]).lower()
        if mode != JOURNAL:
            msg = _FILE["journal"].format(mode=mode)
            raise StoreError(msg)
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA:
            msg = _FILE["newer"]
            raise StoreError(msg)
        if version == 0:
            if not write:  # made by the other front end just now, not yet filled
                return False
            for statement in _SCHEMA:
                db.execute(statement)
        return True

    @contextlib.contextmanager
    def _open(
        self, *, write: bool, wait: float | None = None
    ) -> Generator[sqlite3.Connection | None]:
        """Open the file inside one transaction; None for a read when nothing was ever kept.

        `wait` is how long to wait for the other process, `LOCK_WAIT_S` when none is given.

        Raises:
            StoreError: the file cannot be used.
        """
        checked = self._present(write=write)
        if checked is None:
            yield None
            return
        self._drop_old_copy()
        timeout = LOCK_WAIT_S if wait is None else wait
        # `mode=rw` makes no file: at this name there may by now be a link to where none is yet.
        uri = f"{self._path.absolute().as_uri()}?mode=rw"
        try:
            db = sqlite3.connect(uri, timeout=timeout, isolation_level=None, uri=True)
        except sqlite3.Error as exc:
            msg = f"the memory file could not be opened ({exc})"
            raise StoreError(msg) from exc
        try:
            self._is_own(db, checked)  # a replaced file is refused before anything else is done
            yield db if self._begin(db, write=write) else None
            db.execute("COMMIT")
        except sqlite3.Error as exc:
            msg = f"the memory file could not be used ({exc})"
            raise StoreError(msg) from exc
        finally:
            if db.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    db.execute("ROLLBACK")
            db.close()

    # --- words ------------------------------------------------------------------------------

    @staticmethod
    def _scratch(db: sqlite3.Connection, *names: str) -> None:
        """Make the connection's temporary tables `names` that are not there yet.

        `asked` is an index to read the words of a text with, and `asked_vocab` its words;
        `asked_where` holds each word's place in each text; `memory_column` counts the words of
        the memories' index for each of its columns.
        """
        made = {str(row[0]) for row in db.execute("SELECT name FROM temp.sqlite_master")}
        for name in names:
            if name in made:
                continue
            if name == "asked":
                db.execute(
                    f"CREATE VIRTUAL TABLE temp.asked USING fts5(words, tokenize='{_TOKENIZER}')"
                )
            elif name == "memory_column":
                db.execute(
                    "CREATE VIRTUAL TABLE temp.memory_column"
                    " USING fts5vocab('main', 'memory_words', 'col')"
                )
            else:
                kind = "row" if name == "asked_vocab" else "instance"
                db.execute(
                    f"CREATE VIRTUAL TABLE temp.{name} USING fts5vocab('temp', 'asked', '{kind}')"
                )

    @classmethod
    def _index_words(cls, db: sqlite3.Connection, text: str) -> list[str]:
        """Return the words of `text` exactly as the index keeps them, each once."""
        cls._scratch(db, "asked", "asked_vocab")
        db.execute("INSERT INTO temp.asked(rowid, words) VALUES (1, ?)", (text,))
        found = [str(row[0]) for row in db.execute("SELECT term FROM temp.asked_vocab")]
        db.execute("DELETE FROM temp.asked")
        return found

    def _content_words(self, db: sqlite3.Connection, text: str) -> list[str]:
        """Return the words of `text` that say what it is about: no grammar word, no lone letter."""
        grammar = grammar_words(self._language())
        return [w for w in self._index_words(db, text) if len(w) > 1 and w not in grammar]

    @staticmethod
    def _column(query: str, column: str) -> str:
        """Return `query` limited to `column` of the index, when one is named."""
        return f"{{{column}}} : ({query})" if column else query

    @staticmethod
    def _match(forms: Iterable[str], column: str) -> str:
        """Return the index query for any of `forms`, in `column` when one is named."""
        return MemoryStore._column(_quoted(forms), column)

    @staticmethod
    def _queries(word: _Word) -> list[tuple[float, str]]:
        """Return the index queries for the memories that hold `word`, and what each is worth.

        The memories that hold the word itself, and the ones that hold it only in another form
        (`NEAR_MATCH`); no memory is in both.
        """
        exact = _quoted([word.word]) if word.word in word.forms else ""
        near = [form for form in word.forms if form != word.word]
        queries = [(1.0, exact)] if exact else []
        if near:
            queries.append(
                (NEAR_MATCH, f"({_quoted(near)}) NOT {exact}" if exact else _quoted(near))
            )
        return queries

    @staticmethod
    def _forms(db: sqlite3.Connection, word: str, column: str) -> list[tuple[str, int]]:
        """Return the index's words that are `word` or a form of it (`_near`), with holders."""
        stem = word[: max(_STEM, len(word) - 2)] if len(word) >= _STEM else word
        # One read of the vocabulary for each word, and no more rows than a form can have.
        if column:
            MemoryStore._scratch(db, "memory_column")
        terms = "temp.memory_column" if column else "memory_vocab"
        rows = db.execute(
            f"SELECT term, doc FROM {terms} WHERE term >= ? AND term < ?"  # ruff: ignore[suspicious-sql-string-construction] - the table is one of two names
            " AND length(term) BETWEEN ? AND ?" + (" AND col = ?" if column else ""),
            (stem, stem + "\U0010ffff", len(word) - _ENDING, len(word) + _ENDING)
            + ((column,) if column else ()),
        )
        return [
            (str(term), int(doc)) for term, doc in rows if term == word or _near(word, str(term))
        ]

    def _words(self, db: sqlite3.Connection, words: Sequence[str], column: str = "") -> list[_Word]:
        """Return each of `words` that some memory holds, in some form, with how many do.

        The holders of a word are read off the index's own counts. A memory that holds two forms
        of it counts once, for as many words as `COUNT_ROWS` holders allow in all (the first
        words, so an ordinary request is weighed exactly); past that the counts of the forms are
        added, which makes a word held in several forms look a little commoner than it is.
        """
        found: list[_Word] = []
        room = COUNT_ROWS
        for word in words:
            forms = self._forms(db, word, column)
            if not forms:
                continue
            holders = sum(held for _form, held in forms)
            if len(forms) > 1 and holders <= room:
                room -= holders
                query = self._match([form for form, _held in forms], column)
                holders = int(
                    db.execute(
                        "SELECT count(*) FROM memory_words WHERE memory_words MATCH ?", (query,)
                    ).fetchone()[0]
                )
            found.append(_Word(word, tuple(form for form, _held in forms), holders))
        return found

    def _rank(self, db: sqlite3.Connection, ask: _Ask) -> dict[int, tuple[float, float]]:
        """Return what up to `ask.depth` memories share of `ask.words`: the weight and the words.

        A memory counts a word it holds itself as 1 and one it holds only in another form as
        `NEAR_MATCH`. The index does the adding, best first and the newest among equals, and the
        work is bounded: words are taken rarest first until their holders add up to `SCAN_ROWS`.
        The words left out are weighed for the candidates afterwards, in full, from the text of
        each, and only for those that `ask.viable(weight, shared)` says could still be wanted
        given all the left-out words could add; the rest are dropped. When even the rarest word
        has more holders than `SCAN_ROWS`, none can be told from the others by it, so the newest
        of its holders are the candidates; and where the words read give fewer memories than
        `ask.depth`, the newest holders of the others fill the rest.
        """
        order = sorted(range(len(ask.words)), key=lambda at: ask.words[at].holders)
        chosen: list[int] = []
        rows = 0
        for at in order:
            if chosen and rows + ask.words[at].holders > SCAN_ROWS:
                break
            chosen.append(at)
            rows += ask.words[at].holders
        if not chosen:
            return {}
        scanned = rows <= SCAN_ROWS
        left = order[len(chosen) :] if scanned else order
        found = self._scan(db, ask, chosen) if scanned else {}
        if left and len(found) < ask.depth:
            for number in self._newest(db, ask, left if scanned else chosen):
                if len(found) < ask.depth:
                    found.setdefault(number, (0.0, 0.0))
        return self._completed(db, ask, found, left) if left else found

    @classmethod
    def _scan(
        cls, db: sqlite3.Connection, ask: _Ask, chosen: Sequence[int]
    ) -> dict[int, tuple[float, float]]:
        """Return the weight and words that `ask.depth` memories share of the words `chosen`."""
        parts: list[str] = []
        args: list[object] = []
        for at in chosen:
            for share, query in cls._queries(ask.words[at]):
                parts.append(
                    "SELECT rowid AS n, ? AS w, ? AS s FROM memory_words WHERE memory_words MATCH ?"
                )
                args += [ask.weights[at], share, cls._column(query, ask.column)]
        rows = db.execute(
            f"SELECT n, sum(w), sum(s) FROM ({' UNION ALL '.join(parts)})"  # ruff: ignore[suspicious-sql-string-construction] - only the number of parts varies
            " GROUP BY n ORDER BY sum(w) DESC, n DESC LIMIT ?",
            (*args, ask.depth),
        )
        return {int(n): (float(w), float(s)) for n, w, s in rows}

    @classmethod
    def _newest(cls, db: sqlite3.Connection, ask: _Ask, among: Sequence[int]) -> list[int]:
        """Return the numbers of the newest `ask.depth` memories that hold any of `among` words."""
        query = cls._match([form for at in among for form in ask.words[at].forms], ask.column)
        rows = db.execute(
            "SELECT rowid FROM memory_words WHERE memory_words MATCH ? ORDER BY rowid DESC LIMIT ?",
            (query, ask.depth),
        )
        return list(starmap(int, rows))

    def _completed(
        self,
        db: sqlite3.Connection,
        ask: _Ask,
        found: dict[int, tuple[float, float]],
        left: Sequence[int],
    ) -> dict[int, tuple[float, float]]:
        """Return `found` plus what each memory shares of the words `left`, where it can count."""
        more = sum(ask.weights[at] for at in left)
        todo = {n: ws for n, ws in found.items() if ask.viable(ws[0] + more, ws[1] + len(left))}
        held = self._terms(db, self._by_ids(db, list(todo)), ask.column)
        done: dict[int, tuple[float, float]] = {}
        for number, (weight, shared) in todo.items():
            gain = [0.0, 0.0]
            for at in left:
                terms = held[number]
                if ask.words[at].word in terms:
                    sure = 1.0
                elif not terms.isdisjoint(ask.words[at].forms):
                    sure = NEAR_MATCH
                else:
                    continue
                gain[0] += ask.weights[at]
                gain[1] += sure
            done[number] = (weight + gain[0], shared + gain[1])
        return done

    def _terms(
        self, db: sqlite3.Connection, memories: Sequence[Memory], column: str
    ) -> dict[int, set[str]]:
        """Return the index words each of `memories` holds: its text's, and its topics' too."""
        self._scratch(db, "asked", "asked_where")
        db.executemany(
            "INSERT INTO temp.asked(rowid, words) VALUES (?, ?)",
            [
                (memory.id, memory.text if column else "\n".join((memory.text, *memory.topics)))
                for memory in memories
            ],
        )
        held: dict[int, set[str]] = {memory.id: set() for memory in memories}
        for number, term in db.execute("SELECT doc, term FROM temp.asked_where"):
            held[int(number)].add(str(term))
        db.execute("DELETE FROM temp.asked")
        return held

    @staticmethod
    def _count(db: sqlite3.Connection) -> int:
        return int(db.execute("SELECT count(*) FROM memories").fetchone()[0])

    @staticmethod
    def _memory(row: Sequence[object]) -> Memory:
        number, text, topics, saved, changed, outside, recalled, revision = row
        return Memory(
            int(str(number)),
            str(text),
            tuple(str(topics).split("\n")) if topics else (),
            float(str(saved)),
            float(str(changed)),
            bool(outside),
            tuple(str(recalled).split()),
            int(str(revision)),
        )

    def _by_ids(self, db: sqlite3.Connection, ids: Sequence[int]) -> list[Memory]:
        """Return the memories with `ids`, in that order."""
        if not ids:
            return []
        rows = db.execute(_BY_IDS, (json.dumps(list(ids)),))
        found = {memory.id: memory for memory in map(self._memory, rows)}
        return [found[number] for number in ids if number in found]

    def _strength(self, memory: Memory) -> float:
        """Return how lately and how often `memory` was saved, corrected or recalled."""
        now = self._clock()
        days = [
            memory.changed,
            *(
                datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp()
                for day in memory.recalled
            ),
        ]
        return sum(max(1.0, (now - when) / _DAY_S) ** -STRENGTH_DECAY for when in days)

    # --- keeping ----------------------------------------------------------------------------

    def save(  # ruff: ignore[too-many-parameters] - one memory's own fields, keyword-only
        self,
        text: str,
        *,
        topics: Sequence[str] | None = None,
        outside: bool = False,
        replaces: int = 0,
        revision: int | None = None,
        stamp: str | None = None,
        separate: bool = False,
    ) -> Saved:
        """Keep `text`, or put it in place of memory `replaces`; say what was done (`Saved`).

        `topics` are words to find it by; a correction given none keeps the old ones, and given
        an empty list drops them. `outside` marks that outside text was in the request. A
        correction keeps an old mark unless nothing of the old memory stays: other words, and
        none of its topics. A memory already kept is not kept twice, and one close to a kept one
        is not added unless `separate` says both are wanted. `revision` and `stamp` hold a
        correction to the memory that was read (`Memory.stamp`).

        A correction also raises what `_held` does (no such memory, or changed since), and any
        call `StoreError` when the file cannot be used.

        Raises:
            ValueError: the text has no words or is too long.
            SecretError: the text or a topic looks like a secret.
            FullError: the store holds as many memories as it keeps.
        """
        line = one_line(text)
        if not has_words(line):  # nothing a search could find, and every such line "the same"
            msg = _TEXTS["no_words"]
            raise ValueError(msg)
        found = dict.fromkeys(one_line(topic, MAX_TOPIC) for topic in (topics or ())[:MAX_TOPICS])
        about = tuple(topic for topic in found if topic)
        for part in (line, *about):
            if why := looks_secret(part):
                raise SecretError(why)
        now = self._clock()
        with self._open(write=True) as db:
            assert db is not None  # ruff: ignore[assert] - a write always has the file
            old = self._held(db, replaces, revision, stamp) if replaces else None
            known = db.execute(_KNOWN, (_same(line), replaces)).fetchone()
            if known is not None:
                return Saved("known", self._used(db, [self._memory(known)], now)[0])
            if old is not None:
                kept = old.topics if topics is None else about
                # The mark goes only when nothing of the old memory stays: neither its words
                # nor any of its topics, kept or given again.
                were = {_same(topic) for topic in old.topics}
                stays = _same(line) == _same(old.text) or any(_same(t) in were for t in kept)
                db.execute(
                    "UPDATE memories SET text = ?, topics = ?, same = ?, changed = ?, outside = ?,"
                    " revision = revision + 1 WHERE id = ?",
                    (
                        line,
                        "\n".join(kept),
                        _same(line),
                        now,
                        outside or (old.outside and stays),
                        replaces,
                    ),
                )
                saved = Saved("replaced", self._by_ids(db, [replaces])[0])
                self.drop_copy()
            elif not separate and (close := self._close(db, line)):
                return Saved("similar", similar=tuple(close))
            elif self._count(db) >= self._limit:
                raise FullError
            else:
                made = db.execute(
                    "INSERT INTO memories(text, topics, same, saved, changed, outside)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (line, "\n".join(about), _same(line), now, now, outside),
                ).lastrowid
                saved = Saved("saved", self._by_ids(db, [int(made or 0)])[0])
        return saved

    def _held(
        self, db: sqlite3.Connection, number: int, revision: int | None, stamp: str | None = None
    ) -> Memory:
        """Return memory `number`, which must be there and the one the caller read.

        `revision` and `was` are its revision and its text as read, each checked when given. The
        text also tells a memory from another that got its number in a file made anew.

        Raises:
            LookupError: there is no such memory.
            ChangedError: it is not at `revision`, or not the memory `stamp` was taken of.
        """
        found = self._by_ids(db, [number])
        if not found:
            raise LookupError(number)
        if revision is not None and found[0].revision != revision:
            raise ChangedError(number)
        if stamp is not None and found[0].stamp != stamp:
            raise ChangedError(number)
        return found[0]

    def _close(self, db: sqlite3.Connection, line: str) -> list[Memory]:
        """Return the kept memories `line` is close to, closest first, at most three.

        Closeness is the weight of the words two memories share over the weight of all the words
        of both, each word weighed as if `line` were kept too. Only the `CLOSE_CANDIDATES` the
        index ranks highest for the words of `line` are weighed.
        """
        words = self._content_words(db, line)
        count = self._count(db) + 1
        held = {word.word: word for word in self._words(db, words, column="text")}
        weights = {
            word: _weight(count, (held[word].holders if word in held else 0) + 1) for word in words
        }
        whole = sum(weights.values())
        if not whole:
            return []
        shared = {
            number: weight
            for number, (weight, _shared) in self._rank(
                db,
                _Ask(
                    list(held.values()),
                    [weights[word] for word in held],
                    CLOSE_CANDIDATES,
                    lambda weight, _shared: weight / whole >= CLOSE_SHARE,
                    column="text",
                ),
            ).items()
        }
        # All of both weighs at least all of `line`, so only these can be close enough.
        likely = sorted(
            (n for n, w in shared.items() if w / whole >= CLOSE_SHARE), key=lambda n: (shared[n], n)
        )
        close: list[tuple[float, Memory]] = []
        for memory in self._by_ids(db, likely[-SEARCH_HITS:]):
            own = [
                word
                for word in self._content_words(db, memory.text)
                if not any(word == other or _near(word, other) for other in words)
            ]
            others = {word.word: word.holders for word in self._words(db, own, column="text")}
            rest = sum(_weight(count, others.get(word, 0)) for word in own)
            share = shared[memory.id] / (whole + rest)
            if share >= CLOSE_SHARE:
                close.append((share, memory))
        close.sort(key=lambda found: (-found[0], -found[1].changed))
        return [memory for _share, memory in close[:RECALL_ITEMS]]

    def _used(self, db: sqlite3.Connection, memories: Sequence[Memory], now: float) -> list[Memory]:
        """Note today as a day each of `memories` was used, and return them as they are then."""
        today = _day(now)
        for memory in memories:
            if today in memory.recalled:
                continue
            days = sorted({*memory.recalled, today})[-HISTORY:]
            db.execute("UPDATE memories SET recalled = ? WHERE id = ?", (" ".join(days), memory.id))
        return self._by_ids(db, [memory.id for memory in memories])

    def forget(
        self, number: int, *, revision: int | None = None, stamp: str | None = None
    ) -> Memory:
        """Delete memory `number` and return it as it was.

        Raises what `_held` does (no such memory, or not the one read: `revision`, `stamp`), and
        `StoreError` when the file cannot be used.
        """
        with self._open(write=True) as db:
            assert db is not None  # ruff: ignore[assert] - a write always has the file
            gone = self._held(db, number, revision, stamp)
            db.execute("DELETE FROM memories WHERE id = ?", (number,))
            self.drop_copy()
        return gone

    def clear(self) -> int:
        """Delete every memory and return how many there were."""
        with self._open(write=True) as db:
            assert db is not None  # ruff: ignore[assert] - a write always has the file
            count = self._count(db)
            db.execute("DELETE FROM memories")
            self.drop_copy()
        return count

    # --- finding ----------------------------------------------------------------------------

    def count(self) -> int:
        """Return how many memories are kept."""
        with self._open(write=False) as db:
            return 0 if db is None else self._count(db)

    def get(self, number: int) -> Memory | None:
        """Return memory `number`, None when there is none."""
        with self._open(write=False) as db:
            found = [] if db is None else self._by_ids(db, [number])
            return found[0] if found else None

    def newest(self, limit: int = SEARCH_HITS, offset: int = 0) -> list[Memory]:
        """Return the memories changed most lately, newest first, `limit` of them from `offset`."""
        with self._open(write=False) as db:
            if db is None:
                return []
            rows = db.execute(_NEWEST, (limit, offset))
            return [self._memory(row) for row in rows]

    def search(self, query: str, limit: int = SEARCH_HITS, offset: int = 0) -> list[Memory]:
        """Return the memories that share a word with `query`, best first; the newest for none.

        A search reaches the `SEARCH_DEPTH` memories the index ranks highest for the words, so
        past that many (`offset` plus `limit`) it gives none, however many more share a word.
        """
        if not query.strip():
            return self.newest(limit, offset)
        with self._open(write=False) as db:
            if db is None:
                return []
            words = self._words(db, self._content_words(db, query))
            count = self._count(db)
            weights = [_weight(count, word.holders) for word in words]
            ranked = self._rank(db, _Ask(words, weights, SEARCH_DEPTH, lambda _w, _s: True))
            found = self._by_ids(db, list(ranked))
            found.sort(key=lambda memory: (-ranked[memory.id][0], -memory.changed, -memory.id))
            return found[offset : offset + limit]

    def recall(
        self,
        words: str,
        limit: int = RECALL_ITEMS,
        chars: int = RECALL_CHARS,
        *,
        include_outside: bool = True,
        until: float = math.inf,
    ) -> list[Memory]:
        """Return the few memories that clearly bear on `words`, and note they were used today.

        None when no memory shares enough with them (`RECALL_SHARE`): a request about something
        else gets nothing. Among equals, the memory used most lately and most often comes first.
        The work is bounded: the start of `words` is read (`RECALL_READ`) and its longest words
        looked up (`RECALL_WORDS`), and a memory must still share three in ten of all of them.
        What comes back is what one reading of the file found and ranked. With outside recall
        disabled, outside-derived rows are neither returned nor marked as used.

        `until`, by `time.monotonic`, is when the request goes on without them: the file is not
        waited for any longer, and no use is noted after it.
        """
        words = words[:RECALL_READ]
        if not words.strip():
            return []
        wait = min(LOCK_WAIT_S, max(0.0, until - time.monotonic()))
        with self._open(write=False, wait=wait) as db:
            if db is None:
                return []
            said = self._content_words(db, words)
            asked = self._words(
                db, sorted(said, key=lambda word: (-len(word), word))[:RECALL_WORDS]
            )
            count = self._count(db)
            weights = [_weight(count, word.holders) for word in asked]
            least = RECALL_SHARE * _weight(count, 1)
            covers = RECALL_COVER * len(said)
            ranked = self._rank(
                db,
                _Ask(
                    asked,
                    weights,
                    RECALL_CANDIDATES,
                    lambda weight, shared: weight >= least and shared >= covers,
                ),
            )
            found = self._by_ids(
                db,
                [
                    number
                    for number, (weight, shared) in ranked.items()
                    if weight >= least and shared >= covers
                ],
            )
        if not include_outside:
            found = [memory for memory in found if not memory.outside]
        found.sort(key=lambda memory: (-ranked[memory.id][0], -self._strength(memory), -memory.id))
        given: list[Memory] = []
        for memory in found[:limit]:
            if sum(len(kept.text) for kept in given) + len(memory.text) > chars:
                break
            given.append(memory)
        today = _day(self._clock())
        if all(today in memory.recalled for memory in given):
            return given  # nothing to note (or nothing found): no write, no lock
        try:
            # The request does not wait for the other process just to note a day.
            with self._open(write=True, wait=0.0) as db:
                assert db is not None  # ruff: ignore[assert] - a write always has the file
                self._note(db, given, today, until)
        except StoreError:  # busy or late: what was found still stands, its day goes unnoted
            log.info("a recalled memory's day could not be noted", exc_info=True)
        return given

    def _note(
        self, db: sqlite3.Connection, ranked: Sequence[Memory], today: str, until: float
    ) -> None:
        """Note `today` as a day of use on each of `ranked` that is still the memory ranked.

        One corrected or forgotten since it was read is passed over: the words it has now are
        not the ones the request recalled.

        Raises:
            StoreError: it is later than `until`, so nothing is noted.
        """
        now = {memory.id: memory for memory in self._by_ids(db, [m.id for m in ranked])}
        for memory in ranked:
            kept = now.get(memory.id)
            if kept is None or kept.stamp != memory.stamp:
                continue
            days = sorted({*kept.recalled, today})[-HISTORY:]
            db.execute("UPDATE memories SET recalled = ? WHERE id = ?", (" ".join(days), memory.id))
        if time.monotonic() >= until:
            msg = "the request went on without its memories"
            raise StoreError(msg)

    def unused(self, days: int) -> list[Memory]:
        """Return the memories neither saved, corrected nor recalled in `days`, oldest use first."""
        before = self._clock() - days * _DAY_S
        with self._open(write=False) as db:
            if db is None:
                return []
            rows = db.execute(_BEFORE, (before,))
            stale = [memory for memory in map(self._memory, rows) if memory.used < before]
        return sorted(stale, key=lambda memory: (memory.used, memory.id))
