"""Security review of the sandbox (#116, ADR 0043): what a caller or a stored text may still do.

Each test goes through `Agent.handle` (the gate) or the real file boundary, not a call to one
operation, because the review found gaps the earlier tests walked around.
"""

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from scripted_model import ScriptedModel, call, say
from test_agent import Clock, Counter

from jarvis import paths, profiles
from jarvis.agent import Agent, Hooks
from jarvis.audit import AuditLog
from jarvis.config import Config, ToolsConfig
from jarvis.operations import Operation, Registry
from jarvis.policy import Origin
from jarvis.secretfile import ensure_api_key
from jarvis_host.app import (
    channel_limits,
    channel_registry,
    files_boundary,
    no_action_operation,
    strata_key_file,
    system_prompt,
)
from jarvis_host.skills import values_for

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def sandbox() -> Iterator[None]:
    """Run the test in the sandbox, as a service restarted after a switch does."""
    ensure_api_key(strata_key_file())
    profiles.switch(paths.SANDBOX, source="test")
    profiles.start_process()
    yield
    paths.select_profile(paths.LIVE)


def _agent_over(
    script: list[dict[str, Any]],
    *ops: Operation,
    granted: bool = False,
    audit: AuditLog | None = None,
) -> Agent:
    return Agent(
        ScriptedModel(script),
        Registry([*ops, no_action_operation()]),
        "system",
        audit or AuditLog(None),
        {},
        clock=Clock(),
        audio_authorized=lambda _at: granted,
    )


def _hear(agent: Agent) -> None:
    agent.handle("do it", Hooks(), origin=Origin.PC_AUDIO)


# --- blocking 1: the sandbox reads no host file, and private text does not leave in a search ---


@pytest.mark.parametrize("granted", [False, True])
def test_in_the_sandbox_pc_audio_cannot_use_a_read_only_operation_that_is_not_contained(
    sandbox: None, granted: bool
) -> None:
    del sandbox
    counter, audit = Counter(), AuditLog(None)
    agent = _agent_over(
        [call("read_file", {"q": "~/notes.txt"}), say("No.")],
        counter.op("read_file", side_effect=False),
        granted=granted,
        audit=audit,
    )

    _hear(agent)

    assert counter.runs == []
    assert [e["reason"] for e in audit.events if e["event"] == "tool_denied"] == [
        "not available to PC audio in the sandbox"
    ]


@pytest.mark.parametrize("granted", [False, True])
def test_in_the_sandbox_a_grant_does_not_open_the_pc_to_pc_audio(
    sandbox: None, granted: bool
) -> None:
    del sandbox
    counter = Counter()
    agent = _agent_over(
        [call("open_app", {"q": "terminal"}), say("No.")],
        counter.op("open_app"),
        granted=granted,
    )

    _hear(agent)

    assert counter.runs == []


def test_in_live_a_grant_still_lets_pc_audio_act() -> None:
    counter = Counter()
    agent = _agent_over(
        [call("open_app", {"q": "terminal"}), say("Done.")], counter.op("open_app"), granted=True
    )

    _hear(agent)

    assert counter.runs == [{"op": "open_app", "q": "terminal"}]


@pytest.mark.parametrize("granted", [False, True])
def test_in_the_sandbox_pc_audio_reads_the_pcs_stats_and_volume_but_never_sets_it(
    sandbox: None, granted: bool
) -> None:
    """Read-only looks at the PC are the sandbox's to give (the owner, 2026-12-03)."""
    del sandbox
    counter, audit = Counter(), AuditLog(None)
    agent = _agent_over(
        [
            call("pc_stats", {}),
            call("pc_volume", {}, "c2"),
            call("pc_volume", {"percent": 80}, "c3"),
            say("Done."),
        ],
        counter.op("pc_stats", side_effect=False),
        replace(
            counter.op("pc_volume"),
            parameters={"type": "object", "properties": {"percent": {"type": "integer"}}},
        ),
        granted=granted,
        audit=audit,
    )

    _hear(agent)

    assert counter.runs == [{"op": "pc_stats"}, {"op": "pc_volume"}]
    assert [e["reason"] for e in audit.events if e["event"] == "tool_rejected"] == [
        "volume, heard in PC audio"
    ]


def test_in_the_sandbox_pc_audio_still_runs_a_contained_read(sandbox: None) -> None:
    del sandbox
    counter = Counter()
    agent = _agent_over(
        [call("web_search", {"q": "tide times"}), say("Noted.")],
        counter.op("web_search", side_effect=False, contained=True),
    )

    _hear(agent)

    assert counter.runs == [{"op": "web_search", "q": "tide times"}]


def test_the_sandbox_reads_no_file_of_the_owners_with_the_real_file_tools(
    sandbox: None,
) -> None:
    del sandbox
    secret = Path.home() / "Documents" / "diary.txt"
    secret.parent.mkdir(parents=True)
    secret.write_text("the owner's private diary", encoding="utf-8")
    config = Config()
    registry = channel_registry(config, [], channel_limits(config, "chat"), "chat")
    for who in (None, Origin.PC_AUDIO):
        model = ScriptedModel(
            [
                call("read_file", {"path": str(secret)}),
                call("list_dir", {"path": str(secret.parent)}, "c2"),
                call("write_file", {"path": str(secret.parent / "x.txt"), "content": "x"}, "c3"),
                say("Done."),
            ]
        )
        agent = Agent(
            model,
            registry,
            "system",
            AuditLog(None),
            {},
            clock=Clock(),
            audio_authorized=lambda _at: True,
        )
        if who is None:
            agent.handle("read it", Hooks())
        else:
            agent.handle("read it", Hooks(), origin=who)
        answers = [str(m["content"]) for m in model.seen[-1] if m["role"] == "tool"]
        assert answers
        assert not any("private diary" in a for a in answers)
    assert not (secret.parent / "x.txt").exists()


def test_the_sandbox_file_boundary_holds_no_folder_of_the_owner_but_its_own_workspace(
    sandbox: None,
) -> None:
    """The sandbox has a workspace of its own, never live's (the owner, 2026-12-03)."""
    del sandbox
    config = Config()
    boundary = files_boundary(config)
    own = Path.home() / "Documents" / "Jarvis-sandbox"

    assert Path.home() not in boundary.read_roots
    assert boundary.workspace == own
    assert own.is_dir()
    assert boundary.write_roots == (own,)
    assert boundary.workspace != Path(config.files.workspace).expanduser()


def test_the_sandbox_workspace_is_its_own_whatever_its_config_says(sandbox: None) -> None:
    del sandbox
    config = Config(files={"workspace": "~/Documents/Jarvis", "write_roots": ["~"]})

    boundary = files_boundary(config)

    assert boundary.workspace == Path.home() / "Documents" / "Jarvis-sandbox"
    assert boundary.write_roots == (boundary.workspace,)


def test_the_sandbox_prompt_names_only_the_folders_the_sandbox_can_use(sandbox: None) -> None:
    """The model is told the sandbox's folders, not live's that the file tools refuse there."""
    del sandbox
    config = Config()

    values = values_for(config, part_chars=4000)
    prompt = system_prompt(config)

    assert "Jarvis-sandbox" in values["write_folders"]
    assert "`~/Documents`" not in values["write_folders"]
    assert "`~/`" not in values["read_folders"]
    assert "Jarvis-sandbox" in values["workspace_rule"]
    assert "your workspace, ~/Documents/Jarvis-sandbox" in prompt
    assert "~/Documents/Jarvis " not in prompt
    assert "~/Documents/Jarvis (" not in prompt


@pytest.mark.usefixtures("with_tools")
def test_the_owner_writes_and_reads_a_file_in_the_sandbox_workspace(sandbox: None) -> None:
    del sandbox
    config = Config(tools=ToolsConfig(gate="python"))  # Rust's refuses without its program
    registry = channel_registry(config, [], channel_limits(config, "chat"), "chat")
    model = ScriptedModel(
        [
            call("write_file", {"path": "plan.md", "content": "sandbox plan"}),
            call("read_file", {"path": "plan.md"}, "c2"),
            say("Done."),
        ]
    )
    agent = Agent(model, registry, "system", AuditLog(None), {}, clock=Clock())

    agent.handle("write it then read it", Hooks())

    own = Path.home() / "Documents" / "Jarvis-sandbox"
    assert (own / "plan.md").read_text(encoding="utf-8") == "sandbox plan\n"
    assert not (Path.home() / "Documents" / "Jarvis" / "plan.md").exists()
    answers = [str(m["content"]) for m in model.seen[-1] if m["role"] == "tool"]
    assert any("sandbox plan" in a for a in answers)


def test_in_live_the_file_boundary_is_as_configured() -> None:
    boundary = files_boundary(Config())

    assert boundary.read_roots[0] == Path("/")  # the whole PC, the shipped default
    assert boundary.workspace is not None


def _searches(counter: Counter, *, contained: bool = False) -> Operation:
    """Return a stand-in web search: a look-up whose query leaves the PC."""
    return replace(counter.op("web_search", side_effect=False, contained=contained), sends_out=True)


def _private_then_search(origin: Origin, *, contained_read: bool) -> tuple[Counter, Agent]:
    counter = Counter()
    read = counter.op("read_file", side_effect=False, origin=origin, text="Alice Smith 123-45-6789")
    if contained_read:
        read = replace(read, contained=True)
    agent = _agent_over(
        [
            call("read_file", {"q": "x"}),
            call("web_search", {"q": "Alice Smith 123-45-6789 reviews"}, "c2"),
            say("Done."),
        ],
        read,
        _searches(counter, contained=True),
    )
    return counter, agent


@pytest.mark.parametrize("origin", [Origin.FILE, Origin.SHELL, Origin.TRANSCRIPT])
def test_in_the_sandbox_private_text_does_not_go_into_a_search(
    sandbox: None, origin: Origin
) -> None:
    del sandbox
    counter, agent = _private_then_search(origin, contained_read=True)

    _hear(agent)

    assert [r["op"] for r in counter.runs] == ["read_file"]


def test_in_live_ungranted_pc_audio_does_not_send_private_text_into_a_search() -> None:
    counter = Counter()
    agent = _agent_over(
        [
            call("read_file", {"q": "x"}),
            call("web_search", {"q": "Alice Smith 123-45-6789 reviews"}, "c2"),
            say("Done."),
        ],
        counter.op("read_file", side_effect=False, origin=Origin.FILE, text="Alice Smith 123"),
        _searches(counter),
    )

    _hear(agent)

    assert [r["op"] for r in counter.runs] == ["read_file"]


def test_the_owner_may_still_search_after_reading_their_own_file_in_live() -> None:
    counter = Counter()
    agent = _agent_over(
        [
            call("read_file", {"q": "x"}),
            call("web_search", {"q": "Alice Smith reviews"}, "c2"),
            say("Done."),
        ],
        counter.op("read_file", side_effect=False, origin=Origin.FILE, text="Alice Smith 123"),
        _searches(counter),
    )

    agent.handle("look her up", Hooks())

    assert [r["op"] for r in counter.runs] == ["read_file", "web_search"]


# --- Jarvis knows where it runs without a tool (the owner, 2026-12-03) --------------------------


def test_the_prompt_says_the_profile_and_the_mode(sandbox: None) -> None:
    del sandbox
    assert "You run in the sandbox profile, in normal mode" in system_prompt(Config())
    assert "in coding mode" in system_prompt(Config(), "chat", coding=True)


def test_in_live_the_prompt_says_live() -> None:
    assert "You run in the live profile, in normal mode" in system_prompt(Config())


# --- Spotify playback in the sandbox, never its volume (the owner, 2026-12-03) ----------------


@pytest.mark.parametrize("granted", [False, True])
def test_in_the_sandbox_pc_audio_plays_queues_and_controls_spotify(
    sandbox: None, granted: bool
) -> None:
    del sandbox
    counter = Counter()
    names = ("spotify_play", "spotify_queue", "spotify_pause", "spotify_next")
    script = [call(name, {"q": name}, f"c{i}") for i, name in enumerate(names)]
    agent = _agent_over(
        [*script, say("Done.")], *(counter.op(name) for name in names), granted=granted
    )

    _hear(agent)

    assert [run["op"] for run in counter.runs] == list(names)


@pytest.mark.parametrize("who", [None, Origin.PC_AUDIO])
def test_in_the_sandbox_no_one_sets_spotifys_volume(sandbox: None, who: Origin | None) -> None:
    del sandbox
    counter, audit = Counter(), AuditLog(None)
    agent = _agent_over(
        [call("spotify_set_volume", {"q": "90"}), say("No.")],
        counter.op("spotify_set_volume"),
        granted=True,
        audit=audit,
    )

    if who is None:
        agent.handle("turn spotify up", Hooks())
    else:
        agent.handle("turn spotify up", Hooks(), origin=who)

    assert counter.runs == []


def test_in_the_sandbox_pc_audio_cannot_change_the_owners_library(sandbox: None) -> None:
    del sandbox
    counter = Counter()
    agent = _agent_over(
        [call("spotify_like", {"q": "this"}), say("No.")], counter.op("spotify_like")
    )

    _hear(agent)

    assert counter.runs == []


def test_the_sandbox_shares_lives_spotify_sign_in(sandbox: None) -> None:
    del sandbox
    assert paths.spotify_token_file() == paths.live_state_dir() / "spotify-token.json"
