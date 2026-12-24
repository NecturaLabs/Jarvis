"""Bring a config file written by an older release up to the schema this release reads.

Each step takes the file's raw table at one `schema_version` to the next, in order, so a file
from any past release loads. `config.load` applies them in memory; `pending` says whether the
file on disk still needs them, and the next save writes the result (`config.save` keeps the old
file beside it first). A file newer than this release is refused: an older Jarvis cannot know
what a later one changed.

The rule for a release that changes the config: add a step here, raise nothing else by hand
(`SCHEMA_VERSION` follows the steps), and add a fixture file for the version it leaves behind
(`tests/fixtures/config/`), which must keep loading. A key that is only taken out is dropped by
its step with a note; one taken out without a step lives in `RETIRED` for one release.
"""

import logging
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass, field
from typing import cast

from jarvis import contract

log = logging.getLogger(__name__)


def _note(name: str, /, **filled: str) -> str:
    """Return what a step says it did, in the words Rust uses, too."""
    words: str = contract.settings()["words"][name]
    return words.format(**filled)


type Table = MutableMapping[str, object]
type Step = Callable[[Table], list[str]]


def _section(raw: Table, name: str) -> Table | None:
    """Return the table `name`, made when missing; None when the file has another value there."""
    table = raw.setdefault(name, {})
    return cast("Table", table) if isinstance(table, MutableMapping) else None


def _keep_consent_bypass(raw: Table) -> list[str]:
    """Take a file from 1 to 2: keep the consent bypass a file relied on as the old default.

    Asking before acting became the default; a file without the key keeps acting without asking,
    so an update changes nothing on a running install (ADR 0033).
    """
    boundaries = _section(raw, "boundaries")
    if boundaries is None or "bypass_consent" in boundaries:
        return []
    boundaries["bypass_consent"] = True
    return [_note("consent_kept")]


_ASKING_KEYS = {
    "boundaries": ("bypass_consent", "bypass_floor"),
    "audio": (
        "confirm_window_s",
        "confirm_key_s",
        "pc_audio_grant_s",
        "confirm_blocks_on_pc_speech",
    ),
}
_ASKING_CLASSES = frozenset({"confirm", "strong"})


def _drop_asking(raw: Table) -> list[str]:
    """Take a file from 2 to 3: nothing asks before acting any more (ADR 0041).

    The settings of the question and the confirm key go, and a tool the owner set to ask first
    (`confirm`) or to wait for the key (`strong`) goes back to on, its shipped class: what it
    asked about now just runs. A tool set to `deny` stays off.
    """
    notes: list[str] = []
    for section, keys in _ASKING_KEYS.items():
        table = raw.get(section)
        if not isinstance(table, MutableMapping):
            continue
        for key in keys:
            if key in table:
                del cast("Table", table)[key]
                notes.append(_note("asking_dropped", key=f"{section}.{key}"))
    boundaries = raw.get("boundaries")
    classes = (
        cast("Table", boundaries).get("classes") if isinstance(boundaries, MutableMapping) else None
    )
    if isinstance(classes, MutableMapping):
        table = cast("Table", classes)
        asking = [
            name for name, cls in table.items() if isinstance(cls, str) and cls in _ASKING_CLASSES
        ]
        notes.extend(
            _note("class_dropped", name=name, **{"class": str(table.pop(name))}) for name in asking
        )
    return notes


def _acknowledge(raw: Table) -> list[str]:
    """Take a file from 3 to 4: `audio.acknowledge` replaces `audio.heard_cue` (#119).

    A file that turned the cues off keeps them off ("off"); one that left them on gets the new
    default, spoken lines. An `acknowledge` the file already sets is kept.
    """
    audio = raw.get("audio")
    if not isinstance(audio, MutableMapping) or "heard_cue" not in audio:
        return []
    table = cast("Table", audio)
    if table.pop("heard_cue") is False and "acknowledge" not in table:
        table["acknowledge"] = "off"
        return [_note("cue_off")]
    return [_note("cue_dropped")]


# STEPS[n] takes a file at schema_version n + 1 to n + 2.
STEPS: tuple[Step, ...] = (_keep_consent_bypass, _drop_asking, _acknowledge)
SCHEMA_VERSION = len(STEPS) + 1
FIRST_VERSION = 1  # every release wrote schema_version; a file without it was written by hand

# Keys this release no longer has, taken out without a step: section to keys. A file holding one
# still loads, with a warning, until the next schema step drops it for good.
RETIRED: dict[str, tuple[str, ...]] = {
    "model": ("max_tokens",),  # now reply_tokens
    "chat": (  # of the old chat window; the terminal client reads its own file
        "resume",
        "verbosity",
        "toolbar",
        "project_line",
        "time_format",
        "while_working",
        "reply_text",
        "ask_timeout_s",
        "history_size",
        "archive_keep",
    ),
    "acp": ("push_to_t3", "t3_command", "t3_provider"),  # `jarvisctl acp` is gone (ADR 0088)
    "agent": ("program", "engine", "engine_program"),  # `jarvis-tools` works out every request
    # Requests queue instead of the first, the speech process is always used, and PC audio is the
    # terminal client's.
    "audio": (
        "pc_audio_cooldown_s",
        "speech_process",
        "listen_to_pc",
        "pc_audio_apps",
        "pc_audio_name",
        "pc_audio_recall_s",
    ),
    "spotify": ("playlist_changes_by_others",),
    # `jarvis-tools` does it, whatever they say.
    "tools": (
        "calculate",
        "documents",
        "about",
        "guides",
        "artifacts",
        "schedule",
        "memory",
        "media",
        "pc",
        "commands",
        "processes",
        "desktop",
        "web",
        "web_answers",
        "switching",
        "gate",
    ),
    "webchat": ("engine", "engine_accounts", "server", "start"),  # Rust serves and answers everyone
}


# Sections that are not read here, and stay in the file: the terminal client's, in a file from
# before the host had a folder of its own, and the one that is gone (`RETIRED` names its keys).
NOT_READ = ("client", "pc_audio", "acp")


_WARNED: set[str] = set()


class MigrationError(ValueError):
    """The file's schema version is not one this release can read."""


@dataclass(slots=True)
class Migration:
    """What `migrate` did to one raw table."""

    found: int
    notes: list[str] = field(default_factory=list[str])


def file_version(raw: Table) -> int:
    """Return the schema version a raw table says it has.

    Raises:
        MigrationError: the value is not a whole number this release can read.
    """
    version = raw.get("schema_version", SCHEMA_VERSION)  # by hand: as this release reads it
    if isinstance(version, bool) or not isinstance(version, int) or version < FIRST_VERSION:
        msg = f"schema_version {version!r} is not a version number"
        raise MigrationError(msg)
    if version > SCHEMA_VERSION:
        newer = contract.TEXTS["settings"]["newer"]
        msg = newer.format(version=version, newest=SCHEMA_VERSION)
        raise MigrationError(msg)
    return version


def migrate(raw: Table) -> Migration:
    """Bring `raw` (a parsed config file) to `SCHEMA_VERSION` in place.

    A schema version that is unknown or newer than this release raises `MigrationError`
    (`file_version`).
    """
    found = file_version(raw)
    done = Migration(found)
    for step in STEPS[found - FIRST_VERSION :]:
        done.notes.extend(step(raw))
    raw["schema_version"] = SCHEMA_VERSION
    done.notes.extend(_drop_retired(raw))
    for section in NOT_READ:
        raw.pop(section, None)
    return done


def _drop_retired(raw: Table) -> list[str]:
    dropped: list[str] = []
    for section, keys in RETIRED.items():
        table = raw.get(section)
        if not isinstance(table, MutableMapping):
            continue
        for key in keys:
            if key in table:
                del cast("Table", table)[key]
                dropped.append(_note("retired", key=f"{section}.{key}"))
    for note in dropped:
        if note not in _WARNED:  # every load reads the file: say it once a process
            _WARNED.add(note)
            log.warning("config: %s", note)
    return dropped
