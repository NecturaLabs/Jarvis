"""A web profile holds only its own files: a link its sandbox left leads the server nowhere.

The worker can write most of the folder `profiles/<account>/`, and this server, which runs outside
the sandbox, reads and changes the same folder. Whatever a worker that was taken over puts there,
the server must not read, make, change, rename or delete anything outside of it.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import pytest
from web_site import spotify_path

from jarvis.audit import AuditLog
from jarvis.config import (
    AudioConfig,
    Config,
    PersonaConfig,
    PrivacyConfig,
    save,
)
from jarvis.longterm.store import MemoryStore, StoreError
from jarvis.transcript import PICTURES, Transcript
from jarvis_host.notes import NotesStore
from jarvis_host.webchat.preview import persona_prompt
from jarvis_host.webchat.profile import settings_path
from jarvis_host.webchat.runs import state_folder, transcript_folder
from jarvis_host.webchat.speech import Speech, speech_folder, wav_bytes
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

SESSION: Final = "20261201-101500-abc123"
CHAT: Final = "0" * 32
REPLY: Final = "Hello again"
SPOKEN: Final = Speech(Config())
REFUSED: Final = (OSError, WorkspaceError, StoreError, sqlite3.Error)
QUIET: Final = time.time() - 60 * 24 * 3600


def _fill(root: Path, name: str) -> None:
    """Make a profile that has one of everything, each naming whose it is."""
    chats = Chats(root / "chat.sqlite3")
    chats.add(CHAT, f"{name}'s chat", "Hello", f"Hello {name}", 1, session=SESSION)
    save(
        Config(
            persona=PersonaConfig(name=name.title(), personality=f"Likes {name}."),
            audio=AudioConfig(voice="kokoro:af_heart"),
        ),
        settings_path(root),
    )
    (root / "web-preferences.json").write_text('{"theme": "dark"}')
    state = state_folder(root)
    MemoryStore(state / "memory.sqlite").save(f"The boat of {name} is green")
    NotesStore(state / "notes.json").save([f"Call me {name}"])
    spotify_path(root).write_text(f'{{"access_token": "{name}"}}')
    spotify_path(root).chmod(0o600)
    record = Transcript(transcript_folder(root), "web")
    record.user(SESSION, f"I am {name}", origin="owner_speech", words=f"I am {name}")
    (transcript_folder(root) / PICTURES).mkdir(exist_ok=True)
    (transcript_folder(root) / "deleted").mkdir()
    (state / "checks").mkdir()
    (state / "checks" / f"{SESSION}.json").write_text("{}")
    SPOKEN.keep_reply(root, SESSION, REPLY, wav_bytes(bytes(9600), 24_000))
    (speech_folder(root) / "pending").mkdir()
    (speech_folder(root) / "pending" / f"{'a' * 32}.wav").write_bytes(b"unsent")
    for item in root.rglob("*"):
        os.utime(item, (QUIET, QUIET))


def _seen(root: Path) -> dict[str, object]:
    """Return everything below a folder that a change of any kind would alter."""
    return {
        str(item.relative_to(root)): (
            item.lstat().st_ino,
            item.lstat().st_mode,
            item.lstat().st_mtime_ns,
            item.read_bytes() if item.is_file() and not item.is_symlink() else b"",
        )
        for item in sorted(root.rglob("*"))
    }


class Place:
    """Two accounts' folders, of which one had its files replaced by links to the other's."""

    def __init__(self, root: Path) -> None:
        self.profiles = root / "profiles"
        self.mine, self.theirs = self.profiles / "mine", self.profiles / "theirs"
        for profile in (self.mine, self.theirs):
            profile.mkdir(parents=True, mode=0o700)
            _fill(profile, profile.name)
        self.before = _seen(self.theirs)

    def link(self, part: str, to: str | None = None) -> None:
        """Put a link to the other account's file or folder where this account has its own."""
        at = self.mine / part
        if at.exists() or at.is_symlink():
            at.rename(self.profiles.parent / f"was-{at.name}")
        at.symlink_to(self.theirs / (to or part))

    def untouched(self) -> None:
        """Check that nothing behind a link was read into, changed, made or deleted."""
        assert _seen(self.theirs) == self.before


@pytest.fixture(name="place")
def _place(tmp_path: Path) -> Place:
    return Place(tmp_path)


def _refused(work: Callable[[], object]) -> object:
    """Do the work, which may fail in any of the ways its callers know, and return what it said."""
    try:
        return work()
    except REFUSED:
        return None


STATE: Final = ("state", "state/jarvis")


# --- the conversations ----------------------------------------------------------------------


def test_a_link_in_place_of_the_chats_is_refused(place: Place) -> None:
    place.link("chat.sqlite3")
    chats = Chats(place.mine / "chat.sqlite3")
    with pytest.raises(sqlite3.Error):
        chats.get(CHAT)
    with pytest.raises(sqlite3.Error):
        chats.rename(CHAT, "Renamed")
    place.untouched()


def test_a_link_to_no_file_makes_none(place: Place) -> None:
    place.link("chat.sqlite3", "made.sqlite3")
    with pytest.raises(sqlite3.Error):
        Chats(place.mine / "chat.sqlite3").get(CHAT)
    place.untouched()


@pytest.mark.parametrize("beside", ["-wal", "-shm", "-journal"])
def test_a_link_beside_the_chats_is_not_followed(place: Place, beside: str) -> None:
    place.link(f"chat.sqlite3{beside}", "web-preferences.json")
    chats = Chats(place.mine / "chat.sqlite3")
    _refused(lambda: chats.rename(CHAT, "Renamed"))
    _refused(lambda: chats.get(CHAT))
    place.untouched()


def test_the_chats_are_not_read_from_what_is_no_file(place: Place) -> None:
    place.link("chat.sqlite3")
    (place.mine / "chat.sqlite3").unlink()
    os.mkfifo(place.mine / "chat.sqlite3")
    with pytest.raises(sqlite3.Error):
        Chats(place.mine / "chat.sqlite3").get(CHAT)


def test_another_program_waits_for_the_same_chats(place: Place) -> None:
    """The server and what opens the file by another path hold each other's locks."""
    other = place.profiles.parent / "elsewhere"
    other.symlink_to(place.mine)
    chats = Chats(other / "chat.sqlite3")
    assert (chats.get(CHAT) or ("",))[0] == "mine's chat"
    begin = "import sqlite3,sys;sqlite3.connect(sys.argv[1],timeout=0).execute('BEGIN IMMEDIATE')"
    file = str(place.mine / "chat.sqlite3")
    with contextlib.closing(sqlite3.connect(file)) as db:
        db.execute("BEGIN IMMEDIATE")
        chats.get(CHAT)  # another opening of the file here must not let the lock go
        done = subprocess.run(
            [sys.executable, "-c", begin, file], capture_output=True, text=True, check=False
        )
    assert "database is locked" in done.stderr


def test_another_log_in_place_of_an_older_audit_log_is_not_copied(place: Place) -> None:
    now = datetime.now(UTC)
    lines = [
        json.dumps({"ts": when.isoformat(), "event": "request", "text": "theirs alone"})
        for when in (now - timedelta(days=900), now)
    ]
    (state_folder(place.theirs) / "audit.jsonl").write_text("\n".join(lines) + "\n")
    place.before = _seen(place.theirs)
    place.link("state/jarvis/audit.jsonl.1", "state/jarvis/audit.jsonl")

    log = AuditLog(
        state_folder(place.mine) / "audit.jsonl", max_bytes=1, privacy=PrivacyConfig(keep_days=30)
    )
    for _ in range(3):
        log.record("request")
    log.expire()

    kept = [item for item in place.mine.rglob("audit*") if not item.is_symlink()]
    assert kept
    assert not any(b"theirs alone" in item.read_bytes() for item in kept)
    place.untouched()


# --- transcripts ----------------------------------------------------------------------------

TRANSCRIPTS: Final = "state/jarvis/transcripts"


@pytest.mark.parametrize("part", [*STATE, TRANSCRIPTS])
def test_transcripts_of_no_chat_are_not_looked_for_behind_a_link(place: Place, part: str) -> None:
    chats = Chats(place.mine / "chat.sqlite3")
    with contextlib.closing(sqlite3.connect(chats.file)) as db, db:
        db.execute("DELETE FROM chat")
    place.link(part)
    assert chats.archive_orphan_transcripts() == 0
    place.untouched()


# --- recordings -----------------------------------------------------------------------------


SPEECH: Final = "state/jarvis/speech"


@pytest.mark.parametrize("part", [*STATE, TRANSCRIPTS])
def test_a_spoken_reply_is_not_named_in_another_accounts_transcript(
    place: Place, part: str
) -> None:
    place.link(part)
    SPOKEN.keep_reply(place.mine, SESSION, "Hello", wav_bytes(bytes(9600), 24_000))
    place.untouched()


@pytest.mark.parametrize("part", [*STATE, SPEECH, f"{SPEECH}/pending", f"{SPEECH}/{SESSION}"])
def test_a_sent_recording_is_not_taken_from_or_moved_to_another_account(
    place: Place, part: str
) -> None:
    place.link(part)
    SPOKEN.keep_heard(place.mine, SESSION, "a" * 32)
    place.untouched()


# --- settings -------------------------------------------------------------------------------


@pytest.mark.parametrize("part", ["config", "config/jarvis", "config/jarvis/config.toml"])
def test_settings_behind_a_link_shape_no_reply(place: Place, part: str) -> None:
    assert "Likes mine." in persona_prompt(place.mine)
    place.link(part)
    assert "theirs" not in persona_prompt(place.mine)
    place.untouched()
