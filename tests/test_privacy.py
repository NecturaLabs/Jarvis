"""Who can read what Jarvis keeps: the places that must be private, and the doctor's check."""

import json
import logging
import os
import re
import stat
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatch
from pathlib import Path

import pytest

from jarvis import config, contract, paths
from jarvis.audit import GENERATIONS, AuditLog
from jarvis.config import PrivacyConfig
from jarvis_host import privacy


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def kept() -> dict[str, Path]:
    """Jarvis's folders and files as an older version left them: open to everyone."""
    folder, state = paths.config_dir(), paths.state_dir()
    folder.mkdir(parents=True)
    state.mkdir(parents=True)
    places = {
        "config folder": folder,
        "state folder": state,
        "config": folder / "config.toml",
        "profile": folder / "strata-profile.json",
        "voxtype": folder / "voxtype.toml",
        "log": paths.strata_log_file(),
    }
    for name, place in places.items():
        if name.endswith("folder"):
            place.chmod(0o755)
        else:
            place.write_text("x\n", encoding="utf-8")
            place.chmod(0o644)
    return places


def test_everything_an_older_version_left_open_is_found(kept: dict[str, Path]) -> None:
    assert privacy.open_to_others() == [
        kept["config folder"],
        kept["state folder"],
        kept["config"],
        kept["profile"],
        kept["voxtype"],
        kept["log"],
    ]


def test_private_places_are_not_listed(kept: dict[str, Path]) -> None:
    for place in kept.values():
        place.chmod(0o700 if place.is_dir() else 0o600)

    assert privacy.open_to_others() == []


def test_group_access_alone_is_found(kept: dict[str, Path]) -> None:
    for place in kept.values():
        place.chmod(0o700 if place.is_dir() else 0o600)
    kept["config"].chmod(0o640)

    assert privacy.open_to_others() == [kept["config"]]


@pytest.mark.usefixtures("kept")
def test_the_owners_own_skills_and_other_folders_in_the_config_folder_are_left_out() -> None:
    skills = paths.config_dir() / "skills"
    skills.mkdir()
    skills.chmod(0o755)
    (skills / "mine.md").write_text("x\n", encoding="utf-8")
    (skills / "mine.md").chmod(0o644)

    assert skills not in privacy.open_to_others()
    assert skills / "mine.md" not in privacy.open_to_others()


@pytest.mark.usefixtures("kept")
def test_a_link_in_the_config_folder_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.write_text("x\n", encoding="utf-8")
    outside.chmod(0o644)
    (paths.config_dir() / "linked.toml").symlink_to(outside)

    privacy.narrow()

    assert _mode(outside) == 0o644


def test_narrowing_takes_group_and_others_off_and_keeps_the_owners_access(
    kept: dict[str, Path],
) -> None:
    kept["config"].chmod(0o664)
    kept["profile"].chmod(0o755)

    narrowed = privacy.narrow()

    assert set(narrowed) == set(kept.values())
    assert _mode(kept["config"]) == 0o600
    assert _mode(kept["profile"]) == 0o700
    assert _mode(kept["config folder"]) == 0o700
    assert _mode(kept["state folder"]) == 0o700
    assert _mode(kept["log"]) == 0o600
    assert privacy.narrow() == []


def test_nothing_is_made_when_nothing_is_there() -> None:
    assert privacy.open_to_others() == []
    assert privacy.narrow() == []
    assert not paths.config_dir().exists()
    assert privacy.doctor_check()[0]


def test_the_doctor_check_names_what_is_open_and_the_command_that_fixes_it(
    kept: dict[str, Path],
) -> None:
    ok, what, fix = privacy.doctor_check()

    assert not ok
    for place in kept.values():
        assert str(place) in what
        assert str(place) in fix
    assert "0644" in what
    assert "0755" in what
    assert fix.startswith("chmod go-rwx ")
    assert all(_mode(place) in {0o644, 0o755} for place in kept.values())  # it only reads


def test_the_doctor_check_quotes_a_path_with_spaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "my config"))
    paths.config_dir().mkdir(parents=True)
    paths.config_dir().chmod(0o755)

    _ok, _what, fix = privacy.doctor_check()

    assert f"'{paths.config_dir()}'" in fix


def test_the_doctor_check_passes_for_what_a_save_writes() -> None:
    config.save(config.Config())

    assert privacy.doctor_check() == (
        True,
        "config folder, state folder and model log are private",
        "",
    )


# --- how long it is kept ----------------------------------------------------------------------

DAY = 86400.0
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


def _age(path: Path, days: float) -> None:
    """Make `path` look last written `days` before `NOW`."""
    then = (NOW - timedelta(days=days)).timestamp()
    os.utime(path, (then, then))


def _file(path: Path, days: float, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _age(path, days)
    return path


def _archived(name: str, days: float) -> None:
    """A chat conversation archive file last written `days` before `NOW`."""
    _file(paths.chat_archive_dir() / f"{name}.json", days, json.dumps({"name": name}))


def _kept_state() -> dict[str, Path]:
    """One old and one recent copy of everything that expires, and what never does."""
    acp = paths.acp_sessions_dir()
    state = paths.state_dir()
    made = {
        "old session": _file(acp / "jarvis-0123456789ab.json", 40),
        "old session memory": _file(acp / "jarvis-0123456789ab.chat.memory.json", 40),
        "new session": _file(acp / "jarvis-ba9876543210.json", 10),
        "old conversation": _file(paths.conversation_file(), 40),
        "old chat conversation": _file(paths.chat_conversation_file(), 40),
        "old history": _file(paths.chat_history_file(), 40),
        "old picture": _file(paths.chat_pictures_dir() / "a.png", 40),
        "new picture": _file(paths.chat_pictures_dir() / "b.png", 10),
        "old recording": _file(paths.recordings_dir() / "output-1.wav", 40),
        "new recording": _file(paths.recordings_dir() / "output-2.wav", 10),
        "notes": _file(paths.notes_file(), 400),
        "memory": _file(paths.memory_file(), 400),
        "schedule": _file(paths.schedule_file(), 400),
        "persona": _file(paths.persona_file(), 400),
        "token": _file(paths.spotify_token_file(), 400),
        "key": _file(state / "strata.env", 400),
    }
    _archived("old chat", 40)
    _archived("new chat", 10)
    return made


def _chats() -> list[str]:
    folder = paths.chat_archive_dir()
    if not folder.exists():
        return []
    return sorted(p.stem for p in folder.glob("*.json"))


def test_what_is_older_than_the_days_kept_is_deleted_and_the_rest_stays() -> None:
    made = _kept_state()

    gone = privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW)

    # A chat, a session's two files, two conversation files, the history, a picture, a recording.
    assert gone == 8
    for name, path in made.items():
        assert path.exists() is not name.startswith("old"), name
    assert _chats() == ["new chat"]


def test_notes_reminders_the_persona_and_logins_are_never_expired() -> None:
    made = _kept_state()

    privacy.expire_kept(PrivacyConfig(keep_days=1), now=NOW)

    for name in ("notes", "memory", "schedule", "persona", "token", "key"):
        assert made[name].exists(), name


def test_no_days_kept_keeps_everything() -> None:
    made = _kept_state()

    assert privacy.expire_kept(PrivacyConfig(keep_days=0), now=NOW) == 0

    assert all(path.exists() for path in made.values())
    assert _chats() == ["new chat", "old chat"]


def test_a_file_goes_once_it_is_a_second_older_than_the_days_kept() -> None:
    history = _file(paths.chat_history_file(), 30)  # exactly 30 days old at NOW

    assert privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW) == 0
    assert history.exists()
    assert privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW + timedelta(seconds=1)) == 1
    assert not history.exists()


def test_the_audit_log_loses_its_old_events_with_the_rest() -> None:
    clock = [NOW - timedelta(days=40)]
    writer = AuditLog(paths.audit_file(), max_bytes=1, clock=lambda: clock[0])
    writer.record("request", text="old")
    clock[0] = NOW - timedelta(days=5)
    writer.record("request", text="recent")

    privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW)

    kept = [
        json.loads(line)["text"]
        for log in sorted(paths.state_dir().glob("audit.jsonl*"))
        for line in log.read_text(encoding="ascii").splitlines()
    ]
    assert kept == ["recent"]


def test_nothing_is_made_by_expiring_when_nothing_is_kept() -> None:
    assert privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW) == 0

    assert not paths.state_dir().exists()


def test_a_file_that_cannot_be_deleted_is_logged_and_the_rest_still_expire(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stuck = _file(paths.chat_pictures_dir() / "a.png", 40)
    other = _file(paths.chat_pictures_dir() / "b.png", 40)
    real = Path.unlink

    def refuse(self: Path, *, missing_ok: bool = False) -> None:
        if self == stuck:
            msg = "denied"
            raise PermissionError(msg)
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)

    with caplog.at_level(logging.WARNING):
        gone = privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW)

    assert gone == 1
    assert stuck.exists()
    assert not other.exists()
    assert "could not be deleted" in caplog.text
    assert stuck.name not in caplog.text


def test_a_link_in_a_kept_folder_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "mine.wav"
    outside.write_text("mine", encoding="utf-8")
    _age(outside, 400)
    folder = paths.recordings_dir()
    folder.mkdir(parents=True)
    (folder / "link.wav").symlink_to(outside)

    privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW)

    assert outside.exists()


def test_wake_clips_expire_with_the_other_kept_files() -> None:
    folder = paths.wake_clips_dir()
    old = [_file(folder / "wake-1.wav", 40), _file(folder / "wake-1.json", 40)]
    new = [_file(folder / "wake-2.wav", 10), _file(folder / "wake-2.json", 10)]

    assert privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW) == 2

    assert not any(path.exists() for path in old)
    assert all(path.exists() for path in new)


@pytest.mark.parametrize("kind", ["wake clips", "recordings", "transcript pictures"])
def test_a_kept_folder_that_is_a_link_is_left_alone(tmp_path: Path, kind: str) -> None:
    elsewhere = tmp_path / "elsewhere"
    victim = _file(elsewhere / ("pictures" if kind == "transcript pictures" else ".") / "a", 400)
    folder = {
        "wake clips": paths.wake_clips_dir(),
        "recordings": paths.recordings_dir(),
        "transcript pictures": paths.transcripts_dir(),
    }[kind]
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.symlink_to(elsewhere)

    assert privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW) == 0

    assert victim.exists()


# --- forgetting it all ------------------------------------------------------------------------


def _everything_kept() -> dict[str, Path]:
    """Everything `forget` deletes, and what it never touches."""
    state = paths.state_dir()
    audit = paths.audit_file()
    deleted = {
        "audit": _file(audit, 1),
        "older audit": _file(audit.with_name("audit.jsonl.3"), 1),
        "conversation": _file(paths.conversation_file(), 1),
        "conversation lock": _file(state / "conversation.json.lock", 1, ""),
        "chat conversation": _file(paths.chat_conversation_file(), 1),
        "archive": _file(paths.chat_archive_dir() / "x.json", 1),
        "session": _file(paths.acp_sessions_dir() / "jarvis-0123456789ab.json", 1),
        "history": _file(paths.chat_history_file(), 1),
        "picture": _file(paths.chat_pictures_dir() / "a.png", 1),
        "recording": _file(paths.recordings_dir() / "output-1.wav", 1),
        "notes": _file(paths.notes_file(), 1),
        "memory": _file(paths.memory_file(), 1),
        "memory journal": _file(state / "memory.sqlite-journal", 1),
        # What another program's journal mode would leave: a log can hold old pages.
        "memory log": _file(state / "memory.sqlite-wal", 1),
        "memory log index": _file(state / "memory.sqlite-shm", 1),
        "schedule": _file(paths.schedule_file(), 1),
        "persona": _file(paths.persona_file(), 1),
        "ledger": _file(state / "workspace-files.json", 1),
        "actions": _file(paths.actions_file(), 1),
        "authority": _file(paths.audio_authority_file(), 1),
        "pushed": _file(state / "t3-pushed.json", 1),
        "spotify": _file(paths.spotify_token_file(), 1),
    }
    kept = {
        "config": _file(paths.config_file(), 1),
        "key": _file(state / "strata.env", 1),
        "push key": _file(state / "t3-push.key", 1),
        "mode": _file(state / "mode.json", 1),
        "expert profile": _file(state / "strata-expert-profile-m.bin", 1),
    }
    return {**{f"deleted {name}": path for name, path in deleted.items()}, **kept}


def test_forgetting_deletes_what_is_kept_about_the_owner_and_nothing_else(
    tmp_path: Path,
) -> None:
    made = _everything_kept()
    models = _file(tmp_path / "data" / "models" / "voice.onnx", 1)
    mine = _file(tmp_path / "home" / "Documents" / "Jarvis" / "note.txt", 1)

    deleted, failed = privacy.forget_everything()

    assert failed == []
    assert "the audit log" in deleted
    for name, path in made.items():
        assert path.exists() is not name.startswith("deleted"), name
    assert models.exists()
    assert mine.exists()
    for folder in (
        paths.chat_archive_dir(),
        paths.acp_sessions_dir(),
        paths.chat_pictures_dir(),
        paths.recordings_dir(),
    ):
        assert not folder.exists()


def test_forgetting_deletes_the_model_log_too() -> None:
    log = _file(paths.strata_log_file(), 1, "what it was asked\n")

    deleted, failed = privacy.forget_everything()

    assert (deleted, failed) == (["the model server's log"], [])
    assert not log.exists()


def test_wake_clips_are_listed_as_kept_and_forgotten_with_the_rest() -> None:
    clip = _file(paths.wake_clips_dir() / "wake-1.wav", 1)

    (only,) = privacy.present()

    assert (only.what, only.places) == ("wake clips", (paths.wake_clips_dir(),))
    assert privacy.forget_everything() == (["wake clips"], [])
    assert not clip.exists()
    assert not paths.wake_clips_dir().exists()


def test_forgetting_removes_a_link_and_never_follows_it(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "mine.txt").write_text("mine", encoding="utf-8")
    paths.chat_archive_dir().parent.mkdir(parents=True)
    paths.chat_archive_dir().symlink_to(outside)

    privacy.forget_everything()

    assert not paths.chat_archive_dir().is_symlink()
    assert (outside / "mine.txt").exists()


def test_what_lies_behind_a_linked_folder_is_not_deleted_and_said_so(tmp_path: Path) -> None:
    mine = _file(tmp_path / "elsewhere" / "transcripts" / "mine.txt", 1)
    paths.state_dir().mkdir(parents=True)
    paths.sandbox_state_dir().symlink_to(tmp_path / "elsewhere")

    deleted, failed = privacy.forget_everything()

    assert deleted == []
    assert failed == [f"the sandbox's session transcripts: {paths.sandbox_state_dir()} is a link"]
    assert mine.exists()


def test_a_kept_place_that_is_no_file_goes_too() -> None:
    paths.state_dir().mkdir(parents=True)
    os.mkfifo(paths.notes_file())

    deleted, _ = privacy.forget_everything()

    assert deleted == ["notes, reminders and the style you asked for"]
    assert privacy.present() == []


NAMED = re.compile(r"""state_dir\(\) / (?:f?"([^"/]+)"|([A-Z_]+))""")
SPLIT = {
    "FILE": "web-filters.json",
    "FOLDER": "songs",
    "SANDBOX": "sandbox",
    "STRATA_KEY": "strata.env",
}
BESIDE = re.compile(r"""with_(?:name|suffix)\((?:f"[^"]*?\{[\w.()]*\}|[\w.()]*name \+ )([^)]*)\)""")
# The ends of the files that the code writes beside another one of the state folder.
ENDS = {
    '.lock"': "each lock of a file that goes is listed",
    '".lock"': "as before",
    '.{n}"': "the older audit logs, all listed",
    ".{os.getpid(": "a key, renamed at once, and Jarvis Web, which has a folder of its own",
    'contract.MEMORY["backup"]': "the memory before the first change by its Rust store, listed",
    '.{rate}.opus"': "Jarvis Web",
    ".{uuid4(": "Jarvis Web",
    '{COLD_SUFFIX}"': "in the folder of the transcripts",
    '.part"': "a build of a program",
    '.new"': "a build of a program",
    '.before"': "a build of a program",
    '.v{version}.bak"': "the settings",
    '{suffix}{name}.toml"': "the settings",
}


def test_all_that_the_code_keeps_is_forgotten_or_said_to_stay() -> None:
    """A new file in the state folder belongs in one of the two lists of `contracts/kept.json`."""
    kept = contract.kept()
    listed = [*kept["stays"], *(place for kind in kept["goes"] for place in kind["places"])]
    root = Path(__file__).resolve().parent.parent / "packages"
    found = {
        re.sub(r"\{.*\}", "x", name) or SPLIT[constant]
        for file in root.glob("*/src/**/*.py")
        for name, constant in NAMED.findall(file.read_text(encoding="utf-8"))
    }

    assert len(found) > 40
    assert not [name for name in found if not any(fnmatch(name, one) for one in listed)]
    audit = [f"audit.jsonl.{n}" for n in range(1, GENERATIONS + 2)]
    assert ["audit.jsonl", *audit] == kept["goes"][0]["places"]


def test_all_that_is_written_beside_a_kept_file_is_known() -> None:
    """A new kind of copy or lock is put into `contracts/kept.json` first, then into `ENDS`."""
    root = Path(__file__).resolve().parent.parent / "packages"
    ends = {
        end
        for file in root.glob("*/src/**/*.py")
        for end in BESIDE.findall(file.read_text(encoding="utf-8"))
    }

    assert {'.lock"', '.new"', '.part"'} <= ends  # it looks in the right places
    assert ends <= ENDS.keys()


def test_a_kind_that_cannot_be_deleted_is_reported_and_the_others_still_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = _everything_kept()

    def refuse(_path: object) -> None:
        msg = "busy"
        raise OSError(msg)

    monkeypatch.setattr(privacy.shutil, "rmtree", refuse)

    deleted, failed = privacy.forget_everything()

    assert len(failed) == 4  # the archive, the sessions, the pictures and the recordings
    assert all("busy" in line for line in failed)
    assert "the audit log" in deleted
    assert not made["deleted audit"].exists()
    assert made["deleted archive"].exists()


def test_nothing_is_listed_for_what_is_not_there() -> None:
    assert privacy.present() == []
    _file(paths.notes_file(), 1)

    (only,) = privacy.present()

    assert only.what == "notes, reminders and the style you asked for"
    assert only.places == (paths.notes_file(),)


def test_a_kept_file_that_is_not_there_is_no_failure(caplog: pytest.LogCaptureFixture) -> None:
    paths.state_dir().mkdir(parents=True)  # a state folder with no chat conversation in it

    with caplog.at_level(logging.WARNING):
        gone = privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW)

    assert gone == 0
    assert "could not be deleted" not in caplog.text


def test_session_transcripts_and_their_pictures_expire_and_are_forgotten_with_everything() -> None:
    folder = paths.transcripts_dir()
    old = _file(folder / "20261001-090000-aaaaaa.jsonl", 40)
    new = _file(folder / "20261130-090000-bbbbbb.jsonl", 1)
    picture = _file(folder / "pictures" / f"{'0' * 64}.png", 40)

    privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW)

    assert not old.exists()
    assert not picture.exists()
    assert new.exists()
    assert any(folder in k.places for k in privacy.kept())
    privacy.forget_everything()
    assert not new.exists()


# --- the copies set aside of a state file -----------------------------------------------------


def _state_files() -> tuple[Path, ...]:
    return (
        paths.conversation_file(),
        paths.chat_conversation_file(),
        paths.notes_file(),
        paths.schedule_file(),
        paths.persona_file(),
        paths.state_dir() / "workspace-files.json",
        paths.actions_file(),
        paths.audio_authority_file(),
        paths.state_dir() / "t3-pushed.json",
    )


def test_forgetting_lists_and_deletes_the_copies_set_aside_of_every_kept_file() -> None:
    names = [f"{path.name}.bad-20261101T000000Z-1" for path in _state_files()]
    names += ["conversation.json.unreadable-20261101T000000", "schedule.json.damaged"]
    copies = [_file(paths.state_dir() / name, 1) for name in names]

    listed = {place for item in privacy.present() for place in item.places}
    _, failed = privacy.forget_everything()

    assert set(copies) <= listed
    assert failed == []
    assert not [copy for copy in copies if copy.exists()]


def test_a_set_aside_conversation_expires_with_the_days_kept() -> None:
    state = paths.state_dir()
    old = [
        _file(state / "conversation.json.bad-20261101T000000Z", 40),
        _file(state / "conversation.json.unreadable-20261101T000000", 40),
        _file(state / "chat-conversation.json.bad-20261101T000000Z", 40),
    ]
    stay = [
        _file(state / "conversation.json.bad-20261220T000000Z", 10),
        _file(state / "notes.json.bad-20261101T000000Z", 40),  # notes are never expired
        _file(state / "schedule.json.damaged", 40),
        _file(state / "persona.json.bad-20261101T000000Z", 40),
    ]

    assert privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW) == 3

    assert not [path for path in old if path.exists()]
    assert all(path.exists() for path in stay)
