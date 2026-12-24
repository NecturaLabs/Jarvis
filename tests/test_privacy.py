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

from jarvis import contract, paths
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


# --- how long it is kept ----------------------------------------------------------------------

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


# --- what may be kept --------------------------------------------------------------------------


NAMED = re.compile(r"""state_dir\(\) / (?:f?"([^"/]+)"|([A-Z_]+))""")
SPLIT = {
    "FILE": "web-filters.json",
    "FOLDER": "songs",
    "SANDBOX": "sandbox",
}
BESIDE = re.compile(r"""with_(?:name|suffix)\((?:f"[^"]*?\{[\w.()]*\}|[\w.()]*name \+ )([^)]*)\)""")
# The ends of the files that the code writes beside another one of the state folder.
ENDS = {
    '.lock"': "each lock of a file that goes is listed",
    '.{n}"': "the older audit logs, all listed",
    ".{os.getpid(": "a key, renamed at once, and Jarvis Web, which has a folder of its own",
    'contract.MEMORY["backup"]': "the memory before the first change by its Rust store, listed",
    '.{rate}.opus"': "Jarvis Web",
    ".{uuid4(": "Jarvis Web",
    '{COLD_SUFFIX}"': "in the folder of the transcripts",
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

    assert len(found) > 30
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

    assert {'.lock"', '.{n}"', '{COLD_SUFFIX}"'} <= ends  # it looks in the right places
    assert ends <= ENDS.keys()


def test_a_kept_file_that_is_not_there_is_no_failure(caplog: pytest.LogCaptureFixture) -> None:
    paths.state_dir().mkdir(parents=True)  # a state folder with no chat conversation in it

    with caplog.at_level(logging.WARNING):
        gone = privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW)

    assert gone == 0
    assert "could not be deleted" not in caplog.text


def test_session_transcripts_and_their_pictures_expire() -> None:
    folder = paths.transcripts_dir()
    old = _file(folder / "20261001-090000-aaaaaa.jsonl", 40)
    new = _file(folder / "20261130-090000-bbbbbb.jsonl", 1)
    picture = _file(folder / "pictures" / f"{'0' * 64}.png", 40)

    privacy.expire_kept(PrivacyConfig(keep_days=30), now=NOW)

    assert not old.exists()
    assert not picture.exists()
    assert new.exists()


# --- the copies set aside of a state file -----------------------------------------------------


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
