"""`jarvisctl webchat`: what it says, changes and leaves is what Python did.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`. All
accounts are made up.
"""

from __future__ import annotations

import contextlib
import ctypes
import functools
import hashlib
import itertools
import json
import os
import random
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from contextlib import closing
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest
from ctl_cases import (
    NAMED,
    ask_program,
    environment,
    keep_file,
    pytestmark,
    same_refusal,
    state,
)
from front_program import needs_program
from front_sides import OWNER, TESTER, both, get, stand_ins
from recorded_answers import recorded

from jarvis import contract
from jarvis_host.cli import start
from jarvis_host.webchat import auth, filterswitch
from jarvis_host.webchat.auth import AuthStore, Identity
from jarvis_host.webchat.usage import TIERS, Spent, UsageStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from recorded_answers import Recorded

__all__ = ["environment", "pytestmark", "recorded", "state"]

YEAR_S = 365 * 86_400.0
USUAL = 0o022  # what a file may be open to unless the command says otherwise
SAID: dict[str, str] = contract.jarvisctl()["webchat"]
EMAILS = [f"{name}@example.org" for name in ("ada", "ben", "cleo", "dov")] + ["kelvin@example.net"]
DISCORD = ["1000", "2000", "0300", "77"]
NAMES = ["Ada", "דנה", "Ünïcode ß", "", "ZOE", "zoe", "a\u2028b", "{tier}", "١٢"]
# What is typed for an account: right, in other letters, or no account at all.
ODD = [
    "",
    " ",
    "@",
    "a@b",
    " ada@example.org\t",
    "ADA@Example.ORG",
    "\u212aelvin@example.net",
    "\u0130da@example.org",
    "ada@example.org ",
    "ada\u0430@example.org",
    "ad\u0430@example.org",
    " 1000",
    "1000\n",
    "\u0661\u0662",
    "\uff11\uff10\uff10\uff10",
    "300",
    "1" * 33,
    "nobody",
    "nobody@example.org",
    f"{'a' * 250}@example.org",
    "x@y@example.org",
    "x'; DROP TABLE email_access; --@example.org",
]
# What a release before each of these columns and tables had.
LATER = [
    *((table, column) for table, column, _ in contract.accounts()["access"]["columns"]),
    ("session_cookie", ""),
    ("session_browser", ""),
]
LATER_USAGE = [(table, column) for table, column, _ in contract.accounts()["usage"]["columns"]]


class Left(NamedTuple):
    """What a command says and leaves."""

    code: int
    out: str
    err: str
    files: dict[str, object]


def _words(action: str, folder: Path | str, *words: str) -> list[str]:
    return ["webchat", action, "--state-dir", str(folder), *words]


def _of_people(errors: str) -> str:
    """Leave out Python's usage, which names options that `jarvisctl webchat` does not take."""
    return re.sub(r"\Ausage: .*?(?=^jarvisctl)", "", errors, flags=re.DOTALL | re.MULTILINE)


def _near(value: object, now: float) -> object:
    """A time differs between two runs: how long ago it is does not."""
    if not isinstance(value, int | float) or abs(value - now) > 2 * YEAR_S:
        return value
    ago = round((now - value) / 100) * 100
    return f"{ago} s ago" if ago else "now"


def _rows(file: Path) -> object:
    """All that a database holds, its tables too."""
    with closing(sqlite3.connect(file)) as db:
        try:
            made = db.execute("SELECT type, name FROM sqlite_master ORDER BY 1, 2").fetchall()
        except sqlite3.DatabaseError:
            return file.read_bytes()
        tables = [name for kind, name in made if kind == "table"]
        return (made, {table: _table(db, table) for table in tables}, _mode(db))


def _mode(db: sqlite3.Connection) -> object:
    return db.execute("PRAGMA journal_mode").fetchone()


def _table(db: sqlite3.Connection, table: str) -> object:
    now = time.time()
    columns = db.execute(f"PRAGMA table_info({table})").fetchall()
    rows = db.execute(f"SELECT * FROM {table}").fetchall()  # ruff: ignore[suspicious-sql-string-construction] - a table of this test
    return (columns, [[_near(value, now) for value in row] for row in rows])


def _files(folder: Path) -> dict[str, object]:
    found: dict[str, object] = {}
    for path in [folder, *sorted(folder.rglob("*"))] if folder.exists() else []:
        if path.name.endswith(("-shm", "-wal")):
            continue
        held: object = "no file"
        if path.is_file():
            held = _rows(path) if path.suffix == ".sqlite3" else path.read_bytes()
        found[str(path.relative_to(folder))] = (stat.S_IMODE(path.lstat().st_mode), held)
    return found


class Two:
    """Runs a command through each side, each on its own copy of the same folder."""

    def __init__(
        self,
        root: Path,
        environment: Path,
        capsys: pytest.CaptureFixture[str],
        recorded: Recorded,
    ) -> None:
        self.recorded = recorded
        self.start = root / "start"
        self.environment = environment
        self.capsys = capsys
        self.work = root / "work"
        self.earlier = itertools.count()

    def copied(self) -> None:
        # Python's command is one long process here, and knows a file it made ready by its number.
        # Some file systems give the number of a deleted file to the next one, so none is deleted.
        if self.work.exists():
            self.work.rename(self.work.with_name(f"earlier-{next(self.earlier)}"))
        if self.start.exists():
            shutil.copytree(self.start, self.work, symlinks=True)

    def python(self, words: list[str]) -> Left:
        self.copied()
        self.capsys.readouterr()
        os.umask(USUAL)
        try:
            code = start.main(words)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - the interpreter says so, and ends with 1
            code = 1
        os.umask(USUAL)  # the command narrowed that of this process
        said = self.capsys.readouterr()
        return Left(code, said.out, _of_people(said.err), _files(self.work))

    def rust(self, words: list[str]) -> Left:
        self.copied()
        os.umask(USUAL)
        done = ask_program(self.environment, *words)
        assert done.returncode != 7, (words, "left to Python")
        return Left(done.returncode, done.stdout, done.stderr, _files(self.work))

    def same(self, words: list[str]) -> Left:
        left = self.rust(words)
        self.recorded.same(left, lambda: self.python(words))
        return left


@pytest.fixture
def two(
    environment: Path,
    state: Path,
    capsys: pytest.CaptureFixture[str],
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> Two:
    del state  # every command stays in this test's own folders
    drawn = itertools.count()  # each site gets the same cookies in every run
    monkeypatch.setattr(auth.secrets, "token_urlsafe", lambda _size: f"cookie-{next(drawn):04}")
    return Two(environment.parents[1], environment, capsys, recorded)


def _who(email: str, provider: str, name: str = "") -> Identity:
    """Return who a provider says signs in with an email."""
    number = str(sum(map(ord, email)) + 5000)
    principal = f"google:{number}" if provider == "google" else number
    return Identity(principal, name, email=email)


def _kept(token: str) -> str:
    """Return what a site keeps of a session's cookie."""
    return hashlib.sha256(token.encode()).hexdigest()


def _site(folder: Path, dice: random.Random) -> None:
    """Make the accounts of a site: approved, signed in, linked, revoked, with tiers and use."""
    if dice.random() < 0.05:
        return  # nothing was ever made
    store = AuthStore(folder / "access.sqlite3")
    store.prepare()
    for account in (*EMAILS, *DISCORD):
        if dice.random() < 0.6:
            allow = store.allow if "@" in account else store.allow_discord
            allow(account, permitted=True, owner=dice.random() < 0.2)
    profiles = {"profile-of-nobody"} | {_signed_in(store, dice) for _ in range(dice.randrange(7))}
    if dice.random() < 0.3:
        store.allow(dice.choice(EMAILS), permitted=False)
    if dice.random() < 0.8:
        _use(UsageStore(folder / "usage.sqlite3"), sorted(profiles - {""}), dice)
    if dice.random() < 0.3:
        (folder / "maintenance").touch(mode=0o600)
    for file, later in (("access", LATER), ("usage", LATER_USAGE)):
        path = folder / f"{file}.sqlite3"
        if path.exists():
            _older(path, dice.sample(later, dice.choice([0, 0, 1, len(later)])))
    mode = dice.choice([0o600, 0o600, 0o644])
    for file in folder.iterdir():
        file.chmod(mode)


def _signed_in(store: AuthStore, dice: random.Random) -> str:
    """Have someone sign in, maybe with another provider too; return their profile, if any."""
    email, name = dice.choice(EMAILS), dice.choice(NAMES)
    by_discord = Identity(dice.choice(DISCORD), name, email=email)
    user = dice.choice([by_discord, _who(email, "google", name)])
    token = store.grant(user) or ""
    known = store.session(token)
    if known is None:
        return ""
    if dice.random() < 0.5:
        provider = "google" if known.provider == "discord" else "discord"
        store.link(_kept(token), _who(dice.choice(EMAILS), provider, dice.choice(NAMES)))
    return known.profile


def _use(usage: UsageStore, profiles: list[str], dice: random.Random) -> None:
    usage.prepare()
    for profile in profiles:
        if dice.random() < 0.6:
            usage.set_tier(profile, dice.choice(TIERS), actor="owner on Jarvis web")
        if dice.random() < 0.3:
            usage.pause(profile, paused=True, actor="owner on Jarvis web")
        for _ in range(dice.randrange(3)):
            past = time.time() - dice.choice([600, 7200, 20_000, 200_000, 900_000])
            prompt = dice.choice([0, 1, 10, 400, 12_345, 9_999_999])
            spent = Spent(prompt, dice.choice([0, 7, 1_000_000]), dice.randint(0, prompt))
            then = UsageStore(usage.file, clock=lambda past=past: past)
            then.record(profile, spent)
            then.record_transfer(profile, dice.choice(["upload", "download"]), 1 + prompt)


def _older(file: Path, lacks: list[tuple[str, str]]) -> None:
    """Make a file as an earlier release had it: without some of its columns and tables."""
    with closing(sqlite3.connect(file)) as db, db:
        views = ("approved_profile", "approved_email") if file.stem == "access" else ()
        for view in views:
            db.execute(f"DROP VIEW {view}")
        for table, column in lacks:
            db.execute(
                f"ALTER TABLE {table} DROP COLUMN {column}" if column else f"DROP TABLE {table}"
            )


def _asked(folder: Path, dice: random.Random) -> list[str]:
    account = dice.choice([*EMAILS, *DISCORD, *EMAILS, *DISCORD, *ODD])
    action = dice.choice(["allow", "allow", "revoke", "revoke", "tier", "tier", "usage", "usage",
                          "reset-usage", "reset-usage", "maintenance"])  # fmt: skip
    after = {
        "allow": [account, *dice.choice([[], ["--owner"]])],
        "revoke": [account],
        "tier": [dice.choice(TIERS), account],
        "usage": [],
        "reset-usage": dice.choice([[account], ["--all"], [], [account, "--all"]]),
        "maintenance": dice.choice([[], ["on"], ["off"]]),
    }[action]
    place = dice.choice([str(folder), f"{folder}/", f"{folder}//./"])
    where = dice.choice([["--state-dir", place], [f"--state-dir={place}"]])
    return ["webchat", action, *(where + after if dice.random() < 0.7 else after + where)]


@pytest.fixture
def one_moment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have everybody sign in at one time: a site lists people by the second they were last seen."""
    at = int(time.time())
    monkeypatch.setattr("jarvis_host.webchat.auth._now", lambda: at)


@pytest.mark.usefixtures("one_moment")
@pytest.mark.parametrize("seed", range(12))
def test_a_command_does_to_a_site_what_python_does(two: Two, seed: int) -> None:
    dice = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - the same sites every time
    two.start.mkdir(mode=0o700)
    _site(two.start, dice)
    for _ in range(5):
        left = two.same(_asked(two.work, dice))
        if left.code == 0 and two.work.exists() and dice.random() < 0.5:
            shutil.rmtree(two.start)
            shutil.copytree(two.work, two.start)


@pytest.mark.usefixtures("one_moment")
def test_each_action_answers_a_site_with_an_owner_and_a_tester(two: Two) -> None:
    two.start.mkdir(mode=0o700)
    store = AuthStore(two.start / "access.sqlite3")
    store.allow("ada@example.org", permitted=True, owner=True)
    store.allow("ben@example.org", permitted=True)
    for email, name in (("ada@example.org", "Ada"), ("ben@example.org", "דן")):
        assert store.grant(_who(email, "google", name))
    seen = [
        two.same(_words(action, two.work, *more))
        for action, more in (
            ("usage", ()),
            ("tier", ("T3", "BEN@example.org")),
            ("reset-usage", ("ben@example.org",)),
            ("reset-usage", ("--all",)),
            ("revoke", ("ben@example.org",)),
            ("maintenance", ("on",)),
        )
    ]
    assert [left.code for left in seen] == [0] * 6
    assert "דן (T1): 5 h 0/1,000,000, week 0/12,000,000\n" in seen[0].out
    assert seen[1].out == "Tier T3 set.\n"
    assert [left.out for left in seen[2:4]] == [
        "Usage reset for 1 account.\n",
        "Usage reset for 2 accounts.\n",
    ]


def test_a_name_is_printed_as_plain_text(two: Two) -> None:
    two.start.mkdir(mode=0o700)
    store = AuthStore(two.start / "access.sqlite3")
    store.allow("ada@example.org", permitted=True)
    assert store.grant(_who("ada@example.org", "google", "A\x1b[2Kb\x07 \u202eדנה\u2066"))
    left = two.same(_words("usage", two.work))
    assert left.out.startswith("A\ufffd[2Kb\ufffd \ufffdדנה\ufffd (T1): ")


def test_a_new_site_is_made_private(two: Two) -> None:
    folder = two.work / "a new" / "site"
    left = two.same(_words("allow", folder, "ada@example.org", "--owner"))
    assert (left.code, left.out) == (0, SAID["approved"] + "\n")
    modes = {name: mode for name, (mode, _) in left.files.items()}  # ty: ignore[not-iterable]
    assert modes == {".": 0o700, "a new": 0o700, "a new/site": 0o700,
                     "a new/site/access.sqlite3": 0o600}  # fmt: skip
    # What names nobody makes nothing.
    for action, words in (("revoke", ["nobody"]), ("tier", ["T1", "nobody"])):
        assert two.same(_words(action, two.work / "none", *words)).files == {}


def test_an_owner_stays_in_unless_the_command_says_revoke(two: Two) -> None:
    two.start.mkdir(mode=0o700)
    store = AuthStore(two.start / "access.sqlite3")
    store.allow("ada@example.org", permitted=True, owner=True)
    token = store.grant(_who("ada@example.org", "google", "Ada")) or ""
    assert store.link(_kept(token), Identity("1000", "ada", email="ben@example.org"))
    store.allow_discord("1000", permitted=True)
    harmless = [
        ("allow", ["ada@example.org"]),
        ("allow", ["1000"]),
        ("tier", ["T1", "ada@example.org"]),
        ("reset-usage", ["--all"]),
        ("maintenance", ["on"]),
        ("revoke", ["1000"]),  # their other sign-in, which made them no owner
        ("revoke", ["ben@example.org"]),
        ("revoke", ["cleo@example.org"]),
    ]
    profile = ""
    for action, words in harmless:
        assert two.same(_words(action, two.work, *words)).code == 0
        after = AuthStore(two.work / "access.sqlite3")
        new = after.grant(_who("ada@example.org", "google", "Ada"))
        assert new, (action, words)
        known = after.session(new)
        assert known is not None
        assert known.owner, (action, words)
        profile = known.profile
    assert two.same(_words("revoke", two.work, "ada@example.org")).code == 0
    # The approval is gone; the other one, of a tester, still lets them in.
    assert not AuthStore(two.work / "access.sqlite3").is_owner(profile)


@pytest.mark.parametrize("account", ["ada@example.org", "1000"])
def test_an_owner_who_is_approved_again_stays_one(two: Two, account: str) -> None:
    two.start.mkdir(mode=0o700)
    store = AuthStore(two.start / "access.sqlite3")
    allow = store.allow if "@" in account else store.allow_discord
    allow(account, permitted=True, owner=True)
    assert two.same(_words("allow", two.work, account)).code == 0
    assert [one["owner"] for one in AuthStore(two.work / "access.sqlite3").list_access()] == [True]


@pytest.mark.parametrize("words", [["on"], ["off"], []])
def test_maintenance_asks_for_a_site(two: Two, words: list[str]) -> None:
    left = two.same(_words("maintenance", two.work, *words))
    assert (left.code, left.err) == (2, SAID["no_state"].format(folder=two.work) + "\n")
    two.start.mkdir()
    (two.start / "access.sqlite3").mkdir()
    assert two.same(_words("maintenance", two.work, *words)).code == 2


@pytest.mark.parametrize("target", ["gone/else", "maintenance"])
def test_a_mark_that_leads_nowhere_keeps_a_site_closed(two: Two, target: str) -> None:
    two.start.mkdir()
    AuthStore(two.start / "access.sqlite3").prepare()
    (two.start / "maintenance").symlink_to(target)
    for words in ([], ["on"]):
        assert two.same(_words("maintenance", two.work, *words)).out == SAID["closed"] + "\n"
    assert two.same(_words("maintenance", two.work, "off")).out == SAID["open"] + "\n"
    assert not (two.work / "maintenance").is_symlink()


def test_the_command_reads_a_folder_as_python_does(
    two: Two, monkeypatch: pytest.MonkeyPatch
) -> None:
    two.start.mkdir()
    AuthStore(two.start / "access.sqlite3").prepare()
    two.same(_words("maintenance", two.work))
    monkeypatch.chdir(two.work.parent)
    for place in ("work", "./work/", "work/.", "start/../work", ".", "", "./.", "no//where/"):
        two.same(["webchat", "maintenance", "--state-dir", place])


FILTERS: list[tuple[object, list[str]]] = [
    (None, []),
    (None, ["violence", "off"]),
    (None, ["violence", "on"]),
    (None, ["minors", "off"]),
    (None, ["minors", "on"]),
    (None, ["violence"]),
    (None, ["Violence", "off"]),
    (None, ["it's \u05d0", "on"]),
    (None, ["", "off"]),
    ({"violence": False, "minors": False}, []),
    ({"kept": [1.0, "é"], "violence": False}, ["violence", "on"]),
    ({"violence": 0}, []),
    ({"violence": None, "z": 1}, ["violence", "off"]),
    ([1], []),
    (b"{", ["violence", "off"]),
    (b"\xff", []),
]


@pytest.mark.parametrize(("chosen", "words"), FILTERS)
def test_the_filters_are_shown_and_switched_as_python_does(
    two: Two, chosen: object, words: list[str]
) -> None:
    file = filterswitch.file()

    def begin() -> None:
        file.unlink(missing_ok=True)
        if chosen is not None:
            keep_file(file, chosen if isinstance(chosen, bytes) else json.dumps(chosen))

    def now() -> object:
        return (stat.S_IMODE(file.stat().st_mode), file.read_bytes()) if file.exists() else None

    def answer(side: Callable[[list[str]], Left]) -> tuple[Left, object]:
        begin()
        return side(["webchat", "filter", *words]), now()

    left, _ = answer(two.rust)
    two.recorded.same((left, now()), lambda: answer(two.python))
    # The one about minors holds whatever the file or the command says (owner's rule).
    assert "minors" not in filterswitch.off()
    if left.code == 0:
        assert "minors: always on" in left.out


@pytest.mark.parametrize(
    "words",
    [
        *(["--agent", *_words(action, "x", *more)] for action, more in (
            ("usage", []), ("allow", ["1"]), ("revoke", ["1"]), ("tier", ["T1", "1"]),
            ("maintenance", ["on"]), ("reset-usage", ["--all"]),
        )),
        ["webchat", "--agent", "filter"],
        ["webchat", "--agent-format", "usage", "--state-dir=x"],
    ],
)  # fmt: skip
def test_an_agent_is_told_to_ask_for_a_terminal(
    two: Two, words: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    left = two.same(words)
    assert left.code == 2
    assert "interactive" in left.out
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize(
    "words",
    [
        ["webchat"],
        ["webchat", "usage"],
        ["webchat", "usage", "--state-dir"],
        ["webchat", "usage", "--state-dir", "x", "more"],
        ["webchat", "--state-dir", "x", "usage"],
        ["webchat", "allow", "--state-dir", "x"],
        ["webchat", "allow", "--state-dir", "x", "1", "2"],
        ["webchat", "tier", "--state-dir", "x", "T4", "1"],
        ["webchat", "tier", "--state-dir", "x", "T1"],
        ["webchat", "maintenance", "--state-dir", "x", "maybe"],
        ["webchat", "filter", "violence", "of"],
        ["webchat", "nothing"],
    ],
)
def test_a_line_that_is_not_right_is_refused(
    state: Path, environment: Path, recorded: Recorded, words: list[str]
) -> None:
    del state
    assert same_refusal(environment, recorded, *words).returncode == 2


def _served_by_python(environment: Path, *after: str) -> bool:
    """Whether Python gets the options, each in full, for Jarvis Web's own parser."""
    options = ("--state", "a b", "--port", "80", "--local")
    done = ask_program(environment, "webchat", *after, "serve", *options)
    words = "-m jarvis_host.cli webchat serve --state-dir=a b --port=80 --local\n"
    return done.returncode == 7 and done.stdout.endswith(words)


def test_python_serves_beside_a_program_of_other_sources(state: Path, environment: Path) -> None:
    del state
    (environment.parent / "contracts").unlink()  # so nobody can say that the program is of them
    assert _served_by_python(environment)
    assert ask_program(environment, "webchat", "usage", "--state-dir", "x").returncode == 127


def test_python_serves_when_the_settings_say_so(state: Path, environment: Path) -> None:
    del state
    from jarvis import paths  # ruff: ignore[import-outside-top-level] - after the fixtures

    keep_file(paths.config_file(), '[webchat]\nstart = "python"\n')
    assert _served_by_python(environment)
    assert _served_by_python(environment, "--")  # as the line may have it, too


def test_settings_that_are_refused_are_told(environment: Path, two: Two) -> None:
    config = two.work.parent / "none"  # no file of the site is made before that is known
    from jarvis import paths  # ruff: ignore[import-outside-top-level] - after the fixtures

    file = keep_file(paths.config_file(), "schema_version = 99999\n[testers]\nwarn_at = 7\n")
    for action, words in (("usage", []), ("tier", ["T1", "1"])):
        assert ask_program(environment, *_words(action, config, *words)).returncode == 2
    assert not config.exists()
    file.write_text("[testers.t1]\nfive_hours = 1234567\n[testers.t2]\nweek = 5\n")
    two.start.mkdir()
    store = AuthStore(two.start / "access.sqlite3")
    store.allow("ada@example.org", permitted=True)
    store.grant(_who("ada@example.org", "google", "Ada"))
    assert "5 h 0/1,234,567, week 0\n" in two.same(_words("usage", two.work)).out


@pytest.mark.parametrize("which", ["access", "usage"])
@pytest.mark.parametrize("damage", ["text", "cut", "folder", "link", "tables"])
def test_a_damaged_file_is_told_and_left_as_it_is(two: Two, which: str, damage: str) -> None:
    two.start.mkdir()
    store = AuthStore(two.start / "access.sqlite3")
    store.allow("ada@example.org", permitted=True)
    store.grant(_who("ada@example.org", "google", "Ada"))
    UsageStore(two.start / "usage.sqlite3").prepare()
    file = two.start / f"{which}.sqlite3"
    whole = file.read_bytes()
    file.unlink()
    if damage == "text":
        file.write_bytes(b"no database, but longer than its head would be. " * 9)
    elif damage == "cut":
        file.write_bytes(whole[:5000] + b"\xff" * 9000)
    elif damage == "folder":
        file.mkdir()
    elif damage == "link":
        file.symlink_to(two.start / "gone" / "else")
    else:
        with closing(sqlite3.connect(file)) as db:
            db.execute(f"CREATE TABLE {'email_account' if which == 'access' else 'call'} (odd)")
    words = _words("tier", two.work, "T1", "ada@example.org")
    other = two.rust(words)
    two.recorded.same(other.code, lambda: two.python(words).code)
    assert other.code == 1
    assert (other.out, other.err.count("\n")) == ("", 1)
    told = SAID["failed"].partition("{why}")[0].format(file=two.work / f"{which}.sqlite3")
    assert other.err.startswith(told)
    if damage in {"text", "cut"}:
        assert (two.work / f"{which}.sqlite3").read_bytes() == file.read_bytes()


def _run(environment: Path, words: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [NAMED, "command", environment, *words],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_a_command_waits_for_a_server_that_writes_and_says_when_it_was_too_long(
    environment: Path, tmp_path: Path
) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    store.allow("ada@example.org", permitted=True)
    for held_s, code in ((0.7, 0), (8.0, 1)):
        with closing(sqlite3.connect(store.file, isolation_level=None)) as server:
            server.execute("BEGIN IMMEDIATE")
            command = _run(environment, _words("revoke", tmp_path, "ada@example.org"))
            with contextlib.suppress(subprocess.TimeoutExpired):
                command.wait(held_s)
            assert (command.poll() is None) == (code == 0)
            server.execute("COMMIT")
        out, err = command.communicate(timeout=10)
        assert command.returncode == code
        assert (SAID["revoked"] in out, "locked" in err) == (code == 0, code == 1)
        store.allow("ada@example.org", permitted=True)


def test_changes_beside_a_server_that_writes_are_all_kept(
    environment: Path, tmp_path: Path
) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    store.allow("ada@example.org", permitted=True)
    token = store.grant(_who("ada@example.org", "google", "Ada")) or ""
    profile = getattr(store.session(token), "profile", "")
    usage = UsageStore(tmp_path / "usage.sqlite3")
    over, counted = threading.Event(), []

    def serve() -> None:
        while not over.is_set():
            usage.record(profile, Spent(10, 1, 0))
            store.touch_activity(profile, "Sent a message")
            counted.append(1)

    server = threading.Thread(target=serve)
    server.start()
    try:
        for at in range(12):
            tier = TIERS[at % 4]
            for words in (["tier", tier, "ada@example.org"], ["allow", f"{at}@example.org"]):
                done = ask_program(
                    environment, "webchat", words[0], *words[1:], f"--state-dir={tmp_path}"
                )
                assert done.returncode == 0, done.stderr
    finally:
        over.set()
        server.join(10)
    assert len(usage.calls(limit=100_000)) == len(counted) > 0
    assert usage.usage(profile).tier == "T3"
    assert len([one for one in usage.changes() if one["action"] == "tier"]) == 12
    assert len(store.list_access()) == 13


@pytest.mark.timeout(120)
@pytest.mark.parametrize("action", ["allow", "revoke", "tier", "reset-usage"])
def test_a_kill_at_any_step_leaves_the_old_site_or_the_new(two: Two, action: str) -> None:
    two.start.mkdir()
    store = AuthStore(two.start / "access.sqlite3")
    usage = UsageStore(two.start / "usage.sqlite3")
    for email, owner in (("ada@example.org", True), ("ben@example.org", False)):
        store.allow(email, permitted=True, owner=owner)
        token = store.grant(_who(email, "google", email)) or ""
        profile = getattr(store.session(token), "profile", "")
        usage.record(profile, Spent(10, 1, 0))
    _older(store.file, [("session_cookie", "")])
    more = {"tier": ["T2", "ben@example.org"], "reset-usage": ["--all"]}
    words = _words(action, two.work, *more.get(action, ["ben@example.org"]))
    whole = two.rust(words).files
    ways, at = set(), 0
    while True:
        at += 1
        two.copied()
        is_over = _killed_at(at, [NAMED, "command", str(two.environment), *words])
        after = AuthStore(two.work / "access.sqlite3")
        assert any(person["owner"] for person in after.list_access())  # the owner is never lost
        rows = _of_accounts(two.work)
        ways.add(repr(rows))
        # The same command again brings it to its end.
        assert ask_program(two.environment, *words).returncode == 0
        if action not in {"reset-usage", "tier"}:  # those are noted once more
            assert _files(two.work) == whole
        if is_over:
            break
    assert at > 8
    assert len(ways) <= 2, "a part of the change was left"


# The system calls that change something on a disk (x86-64).
CHANGES = {
    "pwrite64": 18,
    "fdatasync": 75,
    "ftruncate": 77,
    "mkdir": 83,
    "unlink": 87,
    "fchmodat": 268,
}
TRACE_ME, GO_TO_CALL, SET_OPTIONS, CALL_INFO, ENTERS = 0, 24, 0x4200, 0x420E, 1
TELL_CALLS = 1  # apart from the traps of the program itself


def _killed_at(at: int, command: list[str]) -> bool:
    """Kill a command just before its change number `at`; return whether it ended before that."""
    trace = ctypes.CDLL(None, use_errno=True).ptrace
    trace.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
    begins = functools.partial(trace, TRACE_ME, 0, None, None)
    child = subprocess.Popen(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        preexec_fn=begins,  # ruff: ignore[subprocess-popen-preexec-fn] - one call, and no other thread
    )
    info = ctypes.create_string_buffer(88)
    seen = 0
    while True:
        _, status = os.waitpid(child.pid, 0)
        if os.WIFEXITED(status) or os.WIFSIGNALED(status):
            child.returncode = os.waitstatus_to_exitcode(status)
            return child.returncode == 0
        trace(SET_OPTIONS, child.pid, None, TELL_CALLS)
        trace(CALL_INFO, child.pid, len(info), info)
        number = int.from_bytes(info.raw[24:32], "little")
        seen += info.raw[0] == ENTERS and number in CHANGES.values()
        if seen == at:
            child.kill()
        else:
            trace(GO_TO_CALL, child.pid, None, None)


def _of_accounts(folder: Path) -> object:
    """What a change is about, without the tables that are made on the way."""
    with closing(sqlite3.connect(folder / "access.sqlite3")) as db:
        access = [
            db.execute(f"SELECT {what} ORDER BY 1").fetchall()
            for what in (
                "email, permitted, owner FROM email_access",
                "principal FROM email_session",
            )
        ]
    with closing(sqlite3.connect(folder / "usage.sqlite3")) as db:
        used = db.execute("SELECT profile, tier, five_used FROM account ORDER BY 1").fetchall()
        changes = db.execute("SELECT actor, profile, action, detail FROM change").fetchall()
    return (access, used, changes)


@needs_program
def test_a_server_that_runs_goes_by_each_change_at_its_next_request(
    environment: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(folder: Path, action: str, *words: str) -> None:
        done = ask_program(environment, *_words(action, folder, *words))
        assert done.returncode == 0, done.stderr

    with stand_ins(monkeypatch), both(tmp_path) as (rust, _python):
        root = rust.site.root

        def answers(path: str, who: str) -> bytes:
            return rust.send(get(path, who)(rust)).split(b" ", 2)[1]

        def used() -> dict[str, dict[str, Any]]:
            page = rust.send(get("/api/accounts", "owner")(rust))
            body = json.loads(page.split(b"\r\n\r\n", 1)[1])
            return {account["profile"]: account["usage"] for account in body["accounts"]}

        assert (answers("/api/usage", "owner"), answers("/api/usage", "tester")) == (b"200", b"200")
        run(root, "maintenance", "on")
        assert (answers("/api/usage", "owner"), answers("/api/usage", "tester")) == (b"200", b"503")
        run(root, "maintenance", "off")
        assert answers("/api/usage", "tester") == b"200"
        tester = rust.kept["tester profile"]
        assert used()[tester]["five_hours"]["used"] != 0
        run(root, "tier", "T3", TESTER)
        run(root, "reset-usage", TESTER)
        assert used()[tester]["tier"] == "T3"
        assert used()[tester]["five_hours"]["used"] == 0
        run(root, "revoke", TESTER)
        assert (answers("/api/usage", "tester"), answers("/api/usage", "owner")) == (b"401", b"200")
        run(root, "allow", TESTER)
        assert answers("/api/usage", "tester") == b"401"  # the session of before stays over
        run(root, "revoke", OWNER)
        assert answers("/api/usage", "owner") == b"401"
