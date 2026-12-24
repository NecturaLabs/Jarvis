"""The sandbox's own memory and session transcripts (ADR 0043, #116 follow-up).

The sandbox keeps its memory, notes and session transcripts in its own state folder and reads
nothing of live's. Live reads past sessions from both profiles, each marked with the
environment it came from, as outside text; `forget` and the days kept cover both from live and
only the sandbox's from the sandbox. What a request finds of them in each profile is tested in
`host-rs/agent/tests/sandbox.rs`.
"""

import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from kept_tools import TranscriptSearch, kept_program
from profile_chosen import choose
from strata_key import make_key

from jarvis import paths, profiles
from jarvis.config import PrivacyConfig
from jarvis.operations import request_scope
from jarvis.policy import Origin
from jarvis.transcript import (
    SUFFIX,
    Transcript,
    index_note,
)
from jarvis_host import privacy

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

__all__ = ["kept_program"]  # it works beside every test here
pytestmark = pytest.mark.usefixtures("host_namespace")  # as `jarvisctl` and the program have it

LIVE_SESSION = "20261130-090000-aaaaaa"
BOX_SESSION = "20261201-100000-bbbbbb"
LIVE_WORDS = "my door code is 4417 in live"
BOX_WORDS = "the caller wants a pizza with anchovies"


@pytest.fixture
def sandbox() -> Iterator[None]:
    """Run the test in the sandbox, as a service restarted after a switch does."""
    make_key()
    choose(paths.SANDBOX)
    profiles.start_process()
    yield
    paths.select_profile(paths.LIVE)


def _keep(folder: Path, session: str, words: str, *, channel: str = "chat") -> None:
    kept = Transcript(folder, channel)
    kept.user(session, words, origin="owner_speech", words=words)
    kept.reply(session, f"Noted: {words}.", seconds=1.0)


def _seed_both() -> None:
    """Keep one session in live's transcripts and one in the sandbox's, before anything runs."""
    _keep(paths.live_state_dir() / "transcripts", LIVE_SESSION, LIVE_WORDS)
    _keep(paths.sandbox_state_dir() / "transcripts", BOX_SESSION, BOX_WORDS)


# --- 1. the sandbox's memory and transcripts are its own --------------------------------------


def test_the_sandbox_keeps_every_store_it_writes_in_its_own_state_folder(sandbox: None) -> None:
    del sandbox
    own = paths.sandbox_state_dir()
    stores = [
        paths.memory_file(),
        paths.notes_file(),
        paths.persona_file(),
        paths.schedule_file(),
        paths.conversation_file(),
        paths.shared_turns_file(),
        paths.chat_conversation_file(),
        paths.transcripts_dir(),
    ]

    assert paths.transcripts_dir() == own / "transcripts"
    assert all(store.parent == own for store in stores)
    assert not paths.transcripts_dir().is_relative_to(paths.live_state_dir() / "transcripts")


# --- 3. reading past sessions: live reads both, each marked -----------------------------------


@pytest.mark.usefixtures("with_tools")
def test_a_sandbox_session_in_live_is_outside_text_that_cannot_steer_a_tool() -> None:
    """Origin.TRANSCRIPT is private and outside text at once: the same as live's own sessions."""
    _seed_both()
    search = TranscriptSearch(
        paths.transcripts_dir(),
        label=paths.LIVE,
        others=((paths.SANDBOX, paths.sandbox_state_dir() / "transcripts"),),
    )

    with request_scope(foreign=False, words="what was said about anchovies"):
        result = search.operation().run({"query": "anchovies"})

    assert "anchovies" in result.text
    assert result.origin is Origin.TRANSCRIPT


def test_the_search_helpers_take_the_other_environments_folders_as_labelled_extras(
    tmp_path: Path,
) -> None:
    own, other = tmp_path / "own", tmp_path / "other"
    _keep(own, LIVE_SESSION, "alpha bravo")
    _keep(other, BOX_SESSION, "alpha charlie")

    plain = index_note(own, skip="").text
    both = index_note(own, skip="", others=(("sandbox", other),)).text

    assert "charlie" not in plain
    assert "charlie" in both
    assert "(sandbox)" in both


# --- forgetting and the days kept -------------------------------------------------------------


def _expired(folder: Path, session: str) -> Path:
    _keep(folder, session, "old words")
    path = folder / f"{session}{SUFFIX}"
    old = (datetime.now(UTC) - timedelta(days=400)).timestamp()
    os.utime(path, (old, old))
    return path


def _both_transcripts() -> tuple[Path, Path]:
    return paths.live_state_dir() / "transcripts", paths.sandbox_state_dir() / "transcripts"


def test_the_days_kept_expire_the_sandboxs_transcripts_when_run_in_live() -> None:
    live, box = _both_transcripts()
    old_live, old_box = _expired(live, LIVE_SESSION), _expired(box, BOX_SESSION)

    privacy.expire_kept(PrivacyConfig(keep_days=30))

    assert not old_live.exists()
    assert not old_box.exists()


def test_the_days_kept_expire_only_the_sandboxs_transcripts_when_run_in_the_sandbox(
    sandbox: None,
) -> None:
    del sandbox
    live, box = _both_transcripts()
    old_live, old_box = _expired(live, LIVE_SESSION), _expired(box, BOX_SESSION)

    privacy.expire_kept(PrivacyConfig(keep_days=30))

    assert not old_box.exists()
    assert old_live.exists()
