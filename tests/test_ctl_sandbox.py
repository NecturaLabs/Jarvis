"""`jarvisctl` in the sandbox, from the Rust program: it answers there as Python does.

Live and the sandbox hold different things here, so an answer from the wrong folder is seen.
"""

from __future__ import annotations

import io
import json
import socket
from datetime import datetime
from typing import TYPE_CHECKING

import pytest
from ctl_cases import (
    STATUS,
    ask_program,
    environment,
    forget_typing,
    keep_file,
    pytestmark,
    same_answer,
    state,
    tree_of,
    units,
    voice_service,
)

from jarvis import contract, paths
from jarvis.longterm.store import MemoryStore
from jarvis_host.cli import data, start

if TYPE_CHECKING:
    from pathlib import Path

    from ctl_cases import Units

__all__ = ["environment", "pytestmark", "state", "units"]

NOW = datetime.now().astimezone()
LINE = {"level": "INFO", "logger": "jarvis.a", "ts": NOW.isoformat(timespec="milliseconds")}
DAY = str(NOW.date())


@pytest.fixture
def sandbox(state: Path) -> Path:
    """Choose the sandbox, and return its state folder. Every value in it is another than live's."""
    with socket.create_server(("127.0.0.1", 0)) as once:
        port = once.getsockname()[1]  # no one listens there any more
    for config, folder, speed, name in (
        (paths.live_config_dir(), state, "0.9", "live"),
        (paths.sandbox_config_dir(), paths.sandbox_state_dir(), "1.3", "sandbox"),
    ):
        keep_file(
            config / "config.toml",
            f"[strata]\nport = {port}\n[audio]\nspeech_speed = {speed}\nlisten_to_pc = true\n",
        )
        keep_file(folder / "strata.env", "STRATA_API_KEY=a-key\n")
        keep_file(folder / "logs" / DAY / "run-1.jsonl", json.dumps(LINE | {"msg": name}) + "\n")
        keep_file(folder / "transcripts" / "one.jsonl", name)
    keep_file(state / "profile", "sandbox\n")
    keep_file(
        state / "spotify-token.json",
        json.dumps(
            dict.fromkeys(("access_token", "refresh_token"), "made up")
            | dict.fromkeys(("authorized_at", "expires_at"), NOW.timestamp())
        ),
    )
    return paths.sandbox_state_dir()


@pytest.mark.usefixtures("sandbox")
@pytest.mark.parametrize(
    ("words", "told"),
    [
        ([], "Spotify"),
        (["status"], "profile: sandbox"),
        (["status", "--json"], '"profile": "sandbox"'),
        (["status", "--agent"], '"profile": "sandbox"'),
        (["speed"], "1.3"),
        (["speed", "--agent"], "1.3"),
        (["pc-audio"], "pc audio"),
        (["pc-audio", "--agent"], "pc audio"),
        (["wake"], "wake word"),
        (["wake", "--agent"], "wake word"),
        (["logs", "--files"], "sandbox"),
        (["logs", "--files", "--agent"], "sandbox"),
        (["pause"], "not running"),
    ],
)
def test_a_command_answers_from_the_sandbox(
    environment: Path,
    units: Units,
    capsys: pytest.CaptureFixture[str],
    words: list[str],
    told: str,
) -> None:
    units("inactive", "inactive")

    assert told in same_answer(environment, capsys, *words).stdout


@pytest.mark.parametrize("agent", [[], ["--agent"]])
def test_the_sandbox_has_memories_of_its_own(
    environment: Path, sandbox: Path, capsys: pytest.CaptureFixture[str], agent: list[str]
) -> None:
    live = MemoryStore(paths.live_state_dir() / "memory.sqlite")
    live.save("The live key is under the mat.")
    own = MemoryStore(sandbox / "memory.sqlite")
    own.save("The sandbox key is in the shed.")

    listed = same_answer(environment, capsys, "memory", *agent)
    gone = ask_program(environment, "memory", "forget", "1", "--yes", *agent)

    assert "shed" in listed.stdout
    assert "mat" not in listed.stdout
    assert gone.returncode == 0
    assert (len(live.newest()), own.newest()) == (1, [])
    assert "memory" in (sandbox / "audit.jsonl").read_text(encoding="utf-8")
    assert not (paths.live_state_dir() / "audit.jsonl").exists()


@pytest.mark.usefixtures("sandbox")
@pytest.mark.parametrize("profile", ["live", "sandbox"])
def test_a_service_in_the_other_profile_is_told_as_being_moved(
    environment: Path, capsys: pytest.CaptureFixture[str], profile: str
) -> None:
    with voice_service(json.dumps(STATUS | {"profile": profile}).encode() + b"\n"):
        told = json.loads(same_answer(environment, capsys, "status", "--json").stdout)

    moves = {"switching_to": "sandbox"} if profile == "live" else {}
    assert {name: told[name] for name in told if name == "switching_to"} == moves
    assert told["profile"] == profile


@pytest.mark.parametrize("command", contract.jarvisctl()["live_only"]["commands"])
@pytest.mark.parametrize("agent", [[], ["--agent"]])
def test_what_manages_the_model_server_is_refused_in_the_sandbox(
    environment: Path,
    sandbox: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    agent: list[str],
) -> None:
    before = tree_of(paths.live_state_dir())

    got = ask_program(environment, command, *agent)
    code = start.main([command, *agent])

    said = capsys.readouterr()
    assert (got.stdout, got.stderr, got.returncode) == (said.out, said.err, code)
    assert "run `jarvisctl profile live` first" in got.stdout + got.stderr
    assert (code, tree_of(paths.live_state_dir())) == (2, before)
    keep_file(sandbox.parent / "profile", "live\n")
    if command != "unload":
        live = ask_program(environment, command, *agent)
        assert "run `jarvisctl profile live` first" not in live.stdout + live.stderr
        # These are the program's own there. `model` shows the modes, `start` finds no systemd, and
        # `update` no checkout. The rest is Python's.
        assert live.returncode == {"model": 0, "setup": 0, "start": 1, "update": 1}.get(command, 7)


@pytest.mark.parametrize("words", [[], ["status"], ["unload"], ["logs", "--files"]])
@pytest.mark.parametrize("where", ["config", "state", "deep", "folder"])
def test_a_sandbox_that_holds_a_link_is_left(
    environment: Path, sandbox: Path, units: Units, words: list[str], where: str
) -> None:
    units("inactive", "inactive")
    link = {
        "config": paths.sandbox_config_dir() / "link",
        "state": sandbox / "link",
        "deep": sandbox / "logs" / DAY / "link",
        "folder": sandbox,
    }[where]
    if where == "folder":
        sandbox.rename(sandbox.parent.parent / "moved")
    link.symlink_to(paths.live_config_dir())

    done = ask_program(environment, *words)

    assert "the sandbox was left, and this runs in live: " in done.stderr
    assert done.returncode in {0, 1}
    assert (paths.live_state_dir() / "profile").read_text(encoding="utf-8") == "live\n"
    noted = (paths.live_state_dir() / "audit.jsonl").read_text(encoding="utf-8")
    event = json.loads(noted.splitlines()[-1])
    assert (event["event"], event["to"], event["source"]) == ("profile_switched", "live", "link")


@pytest.mark.parametrize("chosen", ["", "live", "other", "SANDBOX", "sandbox now"])
def test_any_other_word_is_live(
    environment: Path, sandbox: Path, capsys: pytest.CaptureFixture[str], chosen: str
) -> None:
    keep_file(sandbox.parent / "profile", chosen)

    assert "0.9" in same_answer(environment, capsys, "speed").stdout


@pytest.mark.parametrize("typed", ["forget everything\n", "no\n"])
def test_the_sandbox_forgets_its_own(
    environment: Path,
    sandbox: Path,
    units: Units,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    typed: str,
) -> None:
    units("inactive", "inactive")
    monkeypatch.setattr(data, "unit_state", lambda _unit: "inactive")
    live = paths.live_state_dir()
    before = {path: path.read_bytes() for path in live.rglob("*") if path.is_file()}

    got = forget_typing(environment, typed, "--everything")

    left = tree_of(live)
    for path, content in before.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    code = start.main(["forget", "--everything"])
    assert (got.stdout, got.stderr, got.returncode) == (capsys.readouterr().out, "", code)
    assert left == tree_of(live)
    if code == 0:
        assert "the sandbox's session transcripts" not in got.stdout
        assert not (sandbox / "transcripts").exists()
        assert "spotify-token.json" not in left  # both profiles have the one login
    assert left["transcripts/one.jsonl"] == "live"
    assert DAY in " ".join(name for name in left if name.startswith("logs/"))
