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
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final

import httpx
import pytest

from jarvis.audit import AuditLog
from jarvis.config import (
    AudioConfig,
    Config,
    ModelConfig,
    PersonaConfig,
    PrivacyConfig,
    ToolsConfig,
    save,
)
from jarvis.longterm.store import MemoryStore, StoreError
from jarvis.model import StrataModel
from jarvis.transcript import COLD_SUFFIX, PICTURES, SUFFIX, Transcript
from jarvis_host.notes import NotesStore
from jarvis_host.spotify.auth import TokenStore
from jarvis_host.webchat import __main__ as entry
from jarvis_host.webchat import engine, engine_tools, memories, sandbox
from jarvis_host.webchat.auth import AuthStore
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.coldstore import COLD_AFTER_S, freeze_quiet_sessions
from jarvis_host.webchat.preview import persona_prompt
from jarvis_host.webchat.profile import (
    SpotifyLink,
    change,
    preferences,
    settings_path,
    spotify_path,
)
from jarvis_host.webchat.runs import state_folder, transcript_folder
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.speech import Speech, forget_unsent, speech_folder, wav_bytes
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.webprefs import change as change_page
from jarvis_host.webchat.webprefs import read as read_page
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable

SESSION: Final = "20261201-101500-abc123"
CHAT: Final = "0" * 32
REPLY: Final = "Hello again"
SPOKEN: Final = Speech(Config())
REFUSED: Final = (OSError, WorkspaceError, StoreError, sqlite3.Error)
QUIET: Final = time.time() - COLD_AFTER_S * 2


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
    change_page(root, {"theme": "dark"})
    state = state_folder(root)
    MemoryStore(state / "memory.sqlite").save(f"The boat of {name} is green")
    NotesStore(state / "notes.json", person="user").save([f"Call me {name}"])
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


def _clip(root: Path) -> Path:
    """Return the one spoken reply a profile has."""
    (clip,) = (speech_folder(root) / SESSION).iterdir()
    return clip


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
        chats.recent()
    with pytest.raises(sqlite3.Error):
        chats.delete(CHAT)
    place.untouched()


def test_a_link_to_no_file_makes_none(place: Place) -> None:
    place.link("chat.sqlite3", "made.sqlite3")
    with pytest.raises(sqlite3.Error):
        Chats(place.mine / "chat.sqlite3").recent()
    place.untouched()


@pytest.mark.parametrize("beside", ["-wal", "-shm", "-journal"])
def test_a_link_beside_the_chats_is_not_followed(place: Place, beside: str) -> None:
    place.link(f"chat.sqlite3{beside}", "web-preferences.json")
    chats = Chats(place.mine / "chat.sqlite3")
    _refused(lambda: chats.rename(CHAT, "Renamed"))
    _refused(chats.recent)
    place.untouched()


def test_the_chats_are_not_read_from_what_is_no_file(place: Place) -> None:
    place.link("chat.sqlite3")
    (place.mine / "chat.sqlite3").unlink()
    os.mkfifo(place.mine / "chat.sqlite3")
    with pytest.raises(sqlite3.Error):
        Chats(place.mine / "chat.sqlite3").recent()


def test_another_program_waits_for_the_same_chats(place: Place) -> None:
    """The server and what opens the file by another path hold each other's locks."""
    other = place.profiles.parent / "elsewhere"
    other.symlink_to(place.mine)
    chats = Chats(other / "chat.sqlite3")
    assert [chat["title"] for chat in chats.recent()] == ["mine's chat"]
    begin = "import sqlite3,sys;sqlite3.connect(sys.argv[1],timeout=0).execute('BEGIN IMMEDIATE')"
    file = str(place.mine / "chat.sqlite3")
    with contextlib.closing(sqlite3.connect(file)) as db:
        db.execute("BEGIN IMMEDIATE")
        chats.recent()  # another opening of the file here must not let the lock go
        done = subprocess.run(
            [sys.executable, "-c", begin, file], capture_output=True, text=True, check=False
        )
    assert "database is locked" in done.stderr


# --- memories and instructions --------------------------------------------------------------


@pytest.mark.parametrize("part", [*STATE, "state/jarvis/memory.sqlite"])
def test_memories_behind_a_link_are_not_listed_found_or_forgotten(place: Place, part: str) -> None:
    listed = memories.list_reply(place.theirs, "", ToolsConfig()).data["memories"]
    assert isinstance(listed, list)
    item = {"id": listed[0]["id"], "stamp": listed[0]["stamp"]}
    place.before = _seen(place.theirs)
    place.link(part)

    assert memories.list_reply(place.mine, "", ToolsConfig()).status == 500
    assert memories.forget_reply(place.mine, {"memories": [item]}, ToolsConfig()).status == 500
    found = _refused(
        lambda: memories.recalled(place.mine, "What colour is the green boat?", ToolsConfig())
    )
    assert "theirs" not in str(found)
    place.untouched()


@pytest.mark.parametrize("part", [*STATE, "state/jarvis/notes.json"])
def test_instructions_behind_a_link_are_not_listed_or_forgotten(place: Place, part: str) -> None:
    place.link(part)
    assert "theirs" not in str(memories.list_reply(place.mine, "", ToolsConfig()).data)
    memories.forget_notes_reply(place.mine, {"notes": [{"number": 1, "text": "Call me theirs"}]})
    place.untouched()


def test_what_was_forgotten_is_not_noted_through_a_link(place: Place) -> None:
    place.link("state/jarvis/audit.jsonl", "web-preferences.json")
    listed = memories.list_reply(place.mine, "", ToolsConfig()).data["memories"]
    assert isinstance(listed, list)
    item = {"id": listed[0]["id"], "stamp": listed[0]["stamp"]}
    assert memories.forget_reply(place.mine, {"memories": [item]}, ToolsConfig()).data[
        "forgotten"
    ] == [1]
    place.untouched()


# --- the Spotify login ----------------------------------------------------------------------


@pytest.mark.parametrize("part", [*STATE, "state/jarvis/spotify-token.json"])
def test_another_accounts_spotify_login_is_neither_used_nor_forgotten(
    place: Place, tmp_path: Path, part: str
) -> None:
    link = SpotifyLink("client", AuthStore(tmp_path / "access.sqlite3"))
    place.link(part)
    if part in STATE:
        assert not link.linked(place.mine)
    _refused(lambda: link.disconnect(place.mine))
    place.untouched()


@pytest.mark.parametrize("part", STATE)
def test_a_new_spotify_login_is_not_saved_through_a_link(
    place: Place, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, part: str
) -> None:
    link = SpotifyLink("client", AuthStore(tmp_path / "access.sqlite3"))

    def saved(_tools: object, client: str, file: Path, **_grant: object) -> None:
        TokenStore(client, file).forget()

    monkeypatch.setattr("jarvis_host.webchat.profile.save_callback", saved)
    place.link(part)
    _, state = link.begin(place.mine, "https://chat.example/callback", "session")
    with pytest.raises(OSError, match="link"):
        link.finish(
            place.mine,
            "https://chat.example/callback",
            "session",
            browser=state,
            state=state,
            code="code",
            may_link=lambda _profile: True,
        )
    place.untouched()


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


@pytest.mark.parametrize("part", [*STATE, "state/jarvis/logs"])
def test_old_logs_behind_a_link_are_not_deleted(place: Place, part: str) -> None:
    for profile in (place.mine, place.theirs):
        old = state_folder(profile) / "logs" / "2020-01-01"
        old.mkdir(parents=True)
        (old / "web.jsonl").write_text("{}\n")
    place.link(part)
    elsewhere = place.profiles.parent / "theirs"
    place.theirs.rename(elsewhere)  # not a profile itself, whose own old logs do go
    place.theirs = elsewhere
    (place.mine / part).unlink()
    (place.mine / part).symlink_to(elsewhere / part)
    place.before = _seen(place.theirs)
    entry.forget_worker_logs(place.profiles, 7)
    place.untouched()


@pytest.mark.parametrize(
    ("part", "ask", "status"),
    [
        ("config/jarvis/config.toml", "GET /api/profile", 409),
        ("config", "GET /api/profile", 409),
        ("chat.sqlite3", "GET /api/chats", 500),
        ("chat.sqlite3", "POST /api/chats/rename", 500),
    ],
)
def test_a_refused_file_is_told_to_the_page(
    tmp_path: Path, part: str, ask: str, status: int
) -> None:
    place = Place(tmp_path)
    mine = place.profiles / "local"  # whose it is where nobody signs in
    place.mine.rename(mine)
    place.mine = mine
    place.link(part)
    server = Server(0, Site("", tmp_path, ChatService(StrataModel(ModelConfig(), "k"))))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    method, _, path = ask.partition(" ")
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    server.site.terms().accept("local", TERMS_VERSION)
    body = {"chat": CHAT, "title": "New"} if method == "POST" else None
    try:
        reply = httpx.request(method, origin + path, headers={"Origin": origin}, json=body)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert reply.status_code == status, reply.text
    assert "error" in reply.json()
    assert str(tmp_path) not in reply.text
    place.untouched()


# --- transcripts ----------------------------------------------------------------------------

TRANSCRIPTS: Final = "state/jarvis/transcripts"


@pytest.mark.parametrize(
    "part",
    [*STATE, TRANSCRIPTS, f"{TRANSCRIPTS}/deleted", f"{TRANSCRIPTS}/{SESSION}{SUFFIX}"],
)
def test_deleting_a_chat_moves_no_other_accounts_transcript(place: Place, part: str) -> None:
    place.link(part)
    assert Chats(place.mine / "chat.sqlite3").delete(CHAT)
    place.untouched()


def test_deleting_a_chat_deletes_no_other_accounts_checks(place: Place) -> None:
    place.link("state/jarvis/checks")
    assert Chats(place.mine / "chat.sqlite3").delete(CHAT)
    place.untouched()


@pytest.mark.parametrize("part", [*STATE, TRANSCRIPTS])
def test_transcripts_of_no_chat_are_not_looked_for_behind_a_link(place: Place, part: str) -> None:
    chats = Chats(place.mine / "chat.sqlite3")
    chats.delete(CHAT)
    place.link(part)
    assert chats.archive_orphan_transcripts() == 0
    place.untouched()


@pytest.mark.parametrize("part", [*STATE, TRANSCRIPTS])
def test_earlier_sessions_behind_a_link_are_not_told(place: Place, part: str) -> None:
    place.link(part)
    assert "theirs" not in str(_refused(lambda: engine.earlier(place.mine, "")))
    place.untouched()


# --- recordings -----------------------------------------------------------------------------


# A stand-in for FFmpeg: it writes the file its last argument names, as FFmpeg writes its output.
_FAKE_FFMPEG = 'for a in "$@"; do last=$a; done; printf converted > "$last"'
SPEECH: Final = "state/jarvis/speech"


@pytest.mark.parametrize(
    "part",
    [
        *STATE,
        TRANSCRIPTS,
        SPEECH,
        f"{SPEECH}/{SESSION}",
        "clip",
        f"{TRANSCRIPTS}/{SESSION}{SUFFIX}",
    ],
)
def test_a_quiet_profile_with_a_link_compresses_nothing_behind_it(
    place: Place, stub_program: Callable[..., Path], part: str
) -> None:
    stub_program("ffmpeg", script=_FAKE_FFMPEG)
    for item in (*place.theirs.rglob("*"), place.theirs):
        os.utime(item)  # in use: only a link could lead to it
    place.before = _seen(place.theirs)
    place.link(f"{SPEECH}/{SESSION}/{_clip(place.mine).name}" if part == "clip" else part)
    freeze_quiet_sessions(place.profiles)
    place.untouched()


def test_a_guessed_name_leads_the_compressor_nowhere(
    place: Place, stub_program: Callable[..., Path]
) -> None:
    stub_program("ffmpeg", script=_FAKE_FFMPEG)
    stem, clips = _clip(place.mine).stem, f"{SPEECH}/{SESSION}"
    place.link(f"{clips}/.{stem}.{os.getpid()}.opus.tmp", "web-preferences.json")
    place.link(f"{clips}/.{stem}.{os.getpid()}.wav.tmp", "web-preferences.json")
    os.utime(transcript_folder(place.theirs) / f"{SESSION}{SUFFIX}")
    place.before = _seen(place.theirs)

    freeze_quiet_sessions(place.profiles)
    assert (place.mine / clips / f"{stem}.24000.opus").read_bytes() == b"converted"
    place.untouched()
    assert SPOKEN.kept_reply(place.mine, SESSION, REPLY) == b"converted"
    place.untouched()


@pytest.mark.parametrize("part", [*STATE, SPEECH, f"{SPEECH}/{SESSION}"])
def test_a_recording_behind_a_link_is_not_restored_or_played(
    place: Place, stub_program: Callable[..., Path], part: str
) -> None:
    stub_program("ffmpeg", script=_FAKE_FFMPEG)
    clip = _clip(place.theirs)
    clip.rename(clip.with_name(f"{clip.stem}.24000.opus"))
    place.before = _seen(place.theirs)
    place.link(part)
    assert SPOKEN.kept_reply(place.mine, SESSION, REPLY) is None
    place.untouched()


@pytest.mark.parametrize("part", [*STATE, SPEECH, f"{SPEECH}/pending"])
def test_unsent_recordings_behind_a_link_stay(place: Place, part: str) -> None:
    for item in (speech_folder(place.theirs) / "pending").iterdir():
        os.utime(item)
    place.before = _seen(place.theirs)
    place.link(part)
    forget_unsent(place.profiles)
    place.untouched()


@pytest.mark.parametrize("part", [*STATE, TRANSCRIPTS])
def test_a_spoken_reply_is_not_named_in_another_accounts_transcript(
    place: Place, part: str
) -> None:
    place.link(part)
    SPOKEN.keep_reply(place.mine, SESSION, "Hello", wav_bytes(bytes(9600), 24_000))
    place.untouched()


# --- settings -------------------------------------------------------------------------------


@pytest.mark.parametrize("part", ["config", "config/jarvis", "config/jarvis/config.toml"])
def test_settings_behind_a_link_are_neither_shown_nor_changed(place: Place, part: str) -> None:
    place.link(part)
    with pytest.raises(OSError, match="link"):
        preferences(place.mine)
    with pytest.raises(OSError, match="link"):
        change(place.mine, {"personality": "Short."})
    with pytest.raises(WorkspaceError):
        engine.settings_of(place.mine)
    assert "theirs" not in persona_prompt(place.mine)
    place.untouched()


def test_the_lock_of_the_settings_is_no_link(place: Place) -> None:
    place.link("config/jarvis/.config.toml.lock", "made.lock")
    with pytest.raises(OSError, match="link"):
        change(place.mine, {"personality": "Short."})
    place.untouched()


def test_how_the_page_looks_is_not_read_or_saved_through_a_link(place: Place) -> None:
    place.link("web-preferences.json")
    assert read_page(place.mine) == {}
    change_page(place.mine, {"theme": "light"})
    assert read_page(place.mine) == {"theme": "light"}
    place.untouched()


@pytest.mark.parametrize("part", ["config", "state", "state/jarvis"])
def test_a_linked_folder_marks_no_other_accounts_files(place: Place, part: str) -> None:
    place.link(part)
    marked = _refused(lambda: engine_tools.fingerprint(place.mine, {}))
    (place.theirs / "config/jarvis/config.toml").write_text("schema_version = 1\n")
    (place.theirs / "state/jarvis/notes.json").write_text("{}")
    assert _refused(lambda: engine_tools.fingerprint(place.mine, {})) == marked


# --- a normal profile, and what its sandbox may write ---------------------------------------


def test_a_profile_without_links_works_as_before(
    place: Place, stub_program: Callable[..., Path]
) -> None:
    stub_program("ffmpeg", script=_FAKE_FFMPEG)
    root, stem = place.mine, _clip(place.mine).stem
    chats = Chats(root / "chat.sqlite3")
    assert [chat["title"] for chat in chats.recent()] == ["mine's chat"]
    assert preferences(root)["name"] == "Mine"
    change(root, {"personality": "Short."})
    assert preferences(root)["personality"] == "Short."
    assert engine.settings_of(root).persona.personality == "Short."
    listed = memories.list_reply(root, "", ToolsConfig()).data
    assert "The boat of mine is green" in str(listed)
    assert "Call me mine" in str(listed)
    assert "mine" in engine.earlier(root, "")
    assert freeze_quiet_sessions(place.profiles) == 2
    assert _clip(root).name == f"{stem}.24000.opus"
    assert _clip(root).stat().st_mode & 0o777 == 0o600
    assert SPOKEN.kept_reply(root, SESSION, REPLY) == b"converted"
    assert _clip(root).name == f"{stem}.wav"
    assert chats.delete(CHAT)
    kept = transcript_folder(root) / "deleted" / f"{SESSION}{COLD_SUFFIX}"
    assert kept.is_file()
    assert not (state_folder(root) / "checks" / f"{SESSION}.json").exists()


def test_a_profile_that_is_new_gets_its_folders(tmp_path: Path) -> None:
    root = tmp_path / "profiles" / "new"
    assert Chats(root / "chat.sqlite3").recent() == []
    assert (root / "chat.sqlite3").stat().st_mode & 0o077 == 0
    assert preferences(root)["name"] == "Jarvis"
    assert memories.list_reply(root, "", ToolsConfig()).data["count"] == 0
    change(root, {"personality": "Short."})
    assert preferences(root)["personality"] == "Short."


def test_a_worker_is_shown_only_what_it_needs_of_its_profile(
    place: Place, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "view", tuple)
    command = sandbox.worker_command(place.mine, place.profiles.parent / "workspace")
    shown = {
        command[at + 2]: Path(command[at + 1])
        for at, word in enumerate(command)
        if word == "--bind" and command[at + 2].startswith("/profile")
    }
    assert shown == {
        f"/profile/{part}": place.mine / part
        for part in (
            "home",
            "config",
            "config/jarvis",
            "state",
            "state/jarvis",
            "state/jarvis/checks",
            "state/jarvis/transcripts",
            "state/jarvis/transcripts/pictures",
            "data",
        )
    }


@pytest.mark.parametrize("part", ["home", "config", "config/jarvis", *STATE, TRANSCRIPTS])
def test_a_worker_is_not_started_on_a_linked_folder(
    place: Place, monkeypatch: pytest.MonkeyPatch, part: str
) -> None:
    monkeypatch.setattr(sandbox, "view", tuple)
    (place.theirs / "home").mkdir(exist_ok=True)
    place.link(part)
    with pytest.raises(WorkspaceError):
        sandbox.worker_command(place.mine, place.profiles.parent / "workspace")


@pytest.mark.local
def test_a_worker_cannot_replace_a_folder_the_server_works_in(place: Place) -> None:
    workspace = place.profiles.parent / "workspace"
    workspace.mkdir()
    command = sandbox.worker_command(place.mine, workspace)
    start = command.index("--", command.index("/usr/bin/bwrap") - 1) + 1
    script = """
import os, pathlib
profile = pathlib.Path("/profile")
print(sorted(item.name for item in profile.iterdir()))
for part in ("state", "state/jarvis", "state/jarvis/transcripts", "config/jarvis"):
    try:
        (profile / part).rename((profile / part).with_name("moved"))
    except OSError as error:
        print(part, error.strerror)
(profile / "state/jarvis/transcripts/new.txt").write_text("kept")
(profile / "state/jarvis/transcripts/new.txt").rename(profile / "state/jarvis/transcripts/n")
"""
    end = command.index("-m")
    done = subprocess.run(
        [*command[start:end], "-c", script], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[0] == "['config', 'data', 'home', 'state']"
    assert [line.rpartition(" ")[2] for line in lines[1:]] == ["busy"] * 4
    assert (transcript_folder(place.mine) / "n").read_text() == "kept"
