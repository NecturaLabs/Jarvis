"""The sandbox's own memory and session transcripts (ADR 0043, #116 follow-up).

The sandbox keeps its memory, notes and session transcripts in its own state folder and reads
nothing of live's. Live reads past sessions from both profiles, each marked with the
environment it came from, as outside text; `forget` and the days kept cover both from live and
only the sandbox's from the sandbox.
"""

import json
import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from kept_tools import NotesStore, TranscriptSearch, kept_program
from scripted_model import ScriptedModel, call, say

from jarvis import paths, profiles
from jarvis.agent import Hooks
from jarvis.config import AgentConfig, Config, PrivacyConfig, ToolsConfig
from jarvis.longterm.store import MemoryStore
from jarvis.operations import request_scope
from jarvis.policy import Origin
from jarvis.secretfile import ensure_api_key
from jarvis.transcript import (
    SUFFIX,
    Transcript,
    forget_all,
    index_note,
)
from jarvis_host import privacy
from jarvis_host.app import build, strata_key_file

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

__all__ = ["kept_program"]  # it works beside every test here
pytestmark = pytest.mark.usefixtures("host_namespace")  # as `jarvisctl` and the program have it

PYTHON = AgentConfig(engine="python")  # the engine is no part of what these tests are about
GATE = ToolsConfig(gate="python")  # without its program the gate in Rust refuses every call
LIVE_SESSION = "20261130-090000-aaaaaa"
BOX_SESSION = "20261201-100000-bbbbbb"
LIVE_WORDS = "my door code is 4417 in live"
BOX_WORDS = "the caller wants a pizza with anchovies"


@pytest.fixture
def sandbox() -> Iterator[None]:
    """Run the test in the sandbox, as a service restarted after a switch does."""
    ensure_api_key(strata_key_file())
    profiles.switch(paths.SANDBOX, source="test")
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


def _run(
    script: list[dict[str, Any]],
    *,
    via: str = "ask",
    origin: Origin = Origin.OWNER_SPEECH,
    scheduled: bool = False,
) -> ScriptedModel:
    """Build the real app for this environment and run one request with `script` as the model."""
    if not strata_key_file().exists():
        ensure_api_key(strata_key_file())
    jarvis = build(Config(agent=PYTHON, tools=GATE), via=via)
    model = ScriptedModel(script)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(jarvis.agent, "_model", model)
        jarvis.agent.handle("what do you remember?", Hooks(), origin=origin, scheduled=scheduled)
    return model


def _tool_text(model: ScriptedModel) -> str:
    return "\n".join(str(m["content"]) for m in model.seen[-1] if m["role"] == "tool")


def _prompt(model: ScriptedModel) -> str:
    return str(model.seen[0][0]["content"])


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


@pytest.mark.parametrize("via", ["ask", "voice"])
def test_the_sandbox_reads_nothing_of_lives_memory_notes_or_transcripts(
    sandbox: None, via: str
) -> None:
    del sandbox
    paths.select_profile(paths.LIVE)  # live's own files are written while live runs
    MemoryStore(paths.memory_file()).save("The owner's cat is called Tabitha.")
    NotesStore(paths.notes_file()).save(["Buy tabitha-brand cat food."])
    _seed_both()
    paths.select_profile(paths.SANDBOX)

    model = _run(
        [
            call("memory_search", {"query": "cat"}),
            call("search_transcripts", {"query": "door"}, "c2"),
            say("Nothing."),
        ],
        via=via,
    )

    seen = json.dumps(model.seen, ensure_ascii=False)
    for live_only in ("Tabitha", "tabitha-brand", "4417", "door code"):
        assert live_only not in seen


@pytest.mark.usefixtures("with_tools")
def test_in_live_the_same_request_does_find_lives_memory_notes_and_sessions() -> None:
    """The control for the test above: it fails to find them in the sandbox for the right reason."""
    MemoryStore(paths.memory_file()).save("The owner's cat is called Tabitha.")
    NotesStore(paths.notes_file()).save(["Buy tabitha-brand cat food."])
    _seed_both()

    model = _run(
        [
            call("memory_search", {"query": "cat"}),
            call("search_transcripts", {"query": "door"}, "c2"),
            say("Found."),
        ],
    )

    seen = json.dumps(model.seen, ensure_ascii=False)
    for live_only in ("Tabitha", "tabitha-brand", "4417"):
        assert live_only in seen


@pytest.mark.usefixtures("with_tools")
def test_the_sandbox_search_finds_the_sandboxs_own_sessions_and_marks_nothing_of_live(
    sandbox: None,
) -> None:
    del sandbox
    _seed_both()

    model = _run([call("search_transcripts", {"query": "anchovies"}), say("Found.")])

    text = _tool_text(model)
    assert "anchovies" in text
    assert '<data origin="transcript">' in text


def test_the_sandbox_index_names_only_its_own_sessions(sandbox: None) -> None:
    del sandbox
    _seed_both()

    model = _run([say("Ok.")])

    prompt = _prompt(model)
    assert "anchovies" in prompt
    assert "door code" not in prompt


def test_the_sandbox_index_names_no_session_of_lives_even_with_none_of_its_own(
    sandbox: None,
) -> None:
    del sandbox
    paths.select_profile(paths.LIVE)
    _keep(paths.live_state_dir() / "transcripts", LIVE_SESSION, LIVE_WORDS)
    paths.select_profile(paths.SANDBOX)

    model = _run([say("Ok.")])

    assert "door code" not in _prompt(model)
    assert "Earlier sessions" not in _prompt(model)


# --- 2. sessions are written where their environment keeps them -------------------------------


def test_a_session_in_the_sandbox_is_written_only_to_the_sandboxs_transcripts(
    sandbox: None,
) -> None:
    del sandbox
    _run([say("Hello.")])

    own = list(paths.sandbox_state_dir().joinpath("transcripts").glob(f"*{SUFFIX}"))
    assert len(own) == 1
    assert not paths.live_state_dir().joinpath("transcripts").exists()


def test_a_session_in_live_is_written_only_to_lives_transcripts() -> None:
    _run([say("Hello.")])

    assert len(list(paths.live_state_dir().joinpath("transcripts").glob(f"*{SUFFIX}"))) == 1
    assert not paths.sandbox_state_dir().joinpath("transcripts").exists()


# --- 3. reading past sessions: live reads both, each marked -----------------------------------


@pytest.mark.usefixtures("with_tools")
def test_live_search_finds_both_environments_and_marks_where_each_came_from() -> None:
    _seed_both()

    model = _run([call("search_transcripts", {"query": "caller pizza"}), say("Found.")])

    text = _tool_text(model)
    assert "anchovies" in text
    assert "(sandbox)" in text
    assert '<data origin="transcript">' in text


@pytest.mark.usefixtures("with_tools")
def test_live_search_marks_its_own_hits_live_when_both_environments_answer() -> None:
    _keep(paths.live_state_dir() / "transcripts", LIVE_SESSION, "a pizza, live's own")
    _keep(paths.sandbox_state_dir() / "transcripts", BOX_SESSION, "a pizza, said in the sandbox")

    model = _run([call("search_transcripts", {"query": "pizza"}), say("Found.")])

    lines = [line for line in _tool_text(model).splitlines() if line.startswith("- ")]
    assert any("(live)" in line and "live's own" in line for line in lines)
    assert any("(sandbox)" in line and "said in the sandbox" in line for line in lines)


def test_live_index_lists_both_environments_marked() -> None:
    _seed_both()

    model = _run([say("Ok.")])

    prompt = _prompt(model)
    listed = prompt.rsplit("<data", 1)[-1].splitlines()
    assert any("door code" in line and "(live)" in line for line in listed)
    assert any("anchovies" in line and "(sandbox)" in line for line in listed)
    assert '<data origin="transcript">' in prompt


@pytest.mark.usefixtures("with_tools")
def test_live_reads_a_sandbox_session_by_its_tag_and_says_it_is_the_sandboxs() -> None:
    _seed_both()

    model = _run([call("search_transcripts", {"session": "bbbbbb"}), say("Read.")])

    text = _tool_text(model)
    assert "anchovies" in text
    assert "Session [bbbbbb] (sandbox)" in text


@pytest.mark.usefixtures("with_tools")
def test_live_reads_its_own_session_by_tag_unmarked_by_the_sandbox() -> None:
    _seed_both()

    model = _run([call("search_transcripts", {"session": "aaaaaa"}), say("Read.")])

    text = _tool_text(model)
    assert "door code" in text
    assert "(sandbox)" not in text


@pytest.mark.usefixtures("with_tools")
def test_the_sandbox_cannot_read_a_live_session_by_its_tag(sandbox: None) -> None:
    del sandbox
    paths.select_profile(paths.LIVE)
    _seed_both()
    paths.select_profile(paths.SANDBOX)

    model = _run([call("search_transcripts", {"session": "aaaaaa"}), say("Nothing.")])

    text = _tool_text(model)
    assert "No earlier session has the tag [aaaaaa]" in text
    assert "door code" not in text


@pytest.mark.parametrize(
    ("origin", "scheduled"), [(Origin.PC_AUDIO, False), (Origin.OWNER_SPEECH, True)]
)
def test_only_the_owners_own_request_reads_sandbox_sessions_from_live(
    origin: Origin, scheduled: bool
) -> None:
    _seed_both()

    model = _run(
        [call("search_transcripts", {"query": "anchovies"}), say("No.")],
        origin=origin,
        scheduled=scheduled,
    )

    assert "wants a pizza" not in json.dumps(model.seen, ensure_ascii=False)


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


def test_in_live_the_places_forget_deletes_include_the_sandboxs_transcripts() -> None:
    _seed_both()
    live, box = _both_transcripts()

    places = {place for item in privacy.kept() for place in item.places}

    assert {live, box} <= places
    assert any("sandbox" in item.what and box in item.places for item in privacy.kept())


def test_in_the_sandbox_the_places_forget_deletes_are_only_the_sandboxs(sandbox: None) -> None:
    del sandbox
    live, box = _both_transcripts()

    places = {place for item in privacy.kept() for place in item.places}

    assert box in places
    assert live not in places
    assert paths.live_state_dir() not in places


def test_forgetting_everything_from_live_deletes_the_sandboxs_transcripts_too() -> None:
    _seed_both()
    live, box = _both_transcripts()

    deleted, failed = privacy.forget_everything()

    assert failed == []
    assert not live.exists()
    assert not box.exists()
    assert any("transcripts" in what for what in deleted)


def test_forgetting_everything_from_the_sandbox_leaves_lives_transcripts(sandbox: None) -> None:
    del sandbox
    paths.select_profile(paths.LIVE)
    _seed_both()
    paths.select_profile(paths.SANDBOX)
    live, box = _both_transcripts()

    privacy.forget_everything()

    assert not box.exists()
    assert (live / f"{LIVE_SESSION}{SUFFIX}").exists()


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


def test_the_chats_forget_all_deletes_both_environments_transcripts_from_live() -> None:
    _seed_both()
    forget: Callable[[], int] = privacy.forget_transcripts

    assert forget() == 2
    assert not list(_both_transcripts()[1].glob(f"*{SUFFIX}"))
    assert not list(_both_transcripts()[0].glob(f"*{SUFFIX}"))


def test_the_chats_forget_all_deletes_only_the_sandboxs_transcripts_in_the_sandbox(
    sandbox: None,
) -> None:
    del sandbox
    paths.select_profile(paths.LIVE)
    _seed_both()
    paths.select_profile(paths.SANDBOX)

    assert privacy.forget_transcripts() == 1
    assert list(_both_transcripts()[0].glob(f"*{SUFFIX}"))
    assert forget_all(_both_transcripts()[1]) == 0
