"""`jarvisctl -p` in Rust answers a request as Python does (`ask_sides.py`).

Needs the built programs: `JARVIS_CTL_PROGRAM`, `JARVIS_ENGINE_PROGRAM` and `JARVIS_TOOLS_PROGRAM`.
"""

import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from ask_sides import (
    HANGS_UP,
    KEY,
    LEFT,
    Asks,
    Done,
    Side,
    built,
    calls,
    says,
    serving,
    settings_of,
    unlike,
)
from ctl_cases import environment

from jarvis import contract

if TYPE_CHECKING:
    from ask_sides import Model

__all__ = ["environment"]
pytestmark = pytest.mark.skipif(not built(), reason="needs the built programs")

OMARCHY = json.loads((contract.FOLDER / "skills.json").read_text("utf-8"))["omarchy"]
OLD_S = 40 * 86_400


def asks_elsewhere(side: Side) -> None:
    """Have the model server be one on another computer, as the settings call it."""
    settings = side.root / "config/jarvis-host/config.toml"
    first, rest = settings.read_text(encoding="utf-8").split('/v1"\n', 1)
    url = first.partition('base_url = "')[2]
    remote = f'[strata]\nmode = "remote"\nurl = "{url}"\nallow_plain_http = true\n'
    settings.write_text(rest + remote, encoding="utf-8")
    key = side.state / "strata-remote.json"
    key.write_text(json.dumps({"key": KEY, "url": f"{url}/v1"}), encoding="utf-8")
    key.chmod(0o600)


def keeps_old_files(side: Side) -> None:
    """Fill the state folder with files of both ages, and links."""
    state = side.state
    names = [
        "chat-archive/one.json",
        "chat-pictures/a.png",
        "recordings/a.wav",
        "wake-clips/b.wav",
        "chat-history",
        "chat-conversation.json",
        "chat-conversation.json.bad-1",
        "conversation.json",
        "conversation.json.damaged",
        "transcripts/one.jsonl",
        "transcripts/pictures/a.png",
        "sandbox/transcripts/two.jsonl",
        "acp-sessions/jarvis-0123456789ab.json",
        "acp-sessions/jarvis-0123456789ab.conversation.json",
        "acp-sessions/forgotten",
        "notes.json.bad-1",
        "persona.json.bad-1",
    ]
    for name in names:
        for age, end in ((OLD_S, ""), (0, "-new")):
            path = state / name
            path = path.with_name(f"{path.name}{end}" if "jarvis-" not in name else path.name)
            path = (
                path
                if not end or "jarvis-" not in name
                else path.with_name("jarvis-ba" + path.name[9:])
            )
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
            when = time.time() - age
            os.utime(path, (when, when))
    elsewhere = side.root / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "own.wav").write_text("", encoding="utf-8")
    os.utime(elsewhere / "own.wav", (1, 1))
    (state / "recordings" / "link.wav").symlink_to(elsewhere / "own.wav")


def is_coding(side: Side) -> None:
    """Have the user's requests be in coding mode."""
    mode = side.state / "mode.json"
    mode.write_text('{"version": 1, "mode": "coding"}', encoding="utf-8")
    mode.chmod(0o600)


def serves_a_giant(side: Side) -> None:
    """Have the server here serve a model that no computer has the memory for."""
    model = side.root / "giant.gguf"
    with model.open("wb") as out:
        out.truncate(1 << 43)
    run = {"exe": "component:strata-engine", "args": ["--native", str(model)]}
    (side.root / "run.json").write_text(json.dumps(run), encoding="utf-8")
    with (side.root / "config/jarvis-host/config.toml").open("a", encoding="utf-8") as settings:
        settings.write(f'[strata]\nrun_config = "{side.root}/run.json"\n')


@pytest.mark.parametrize(
    "asks",
    [
        Asks(("-p", "Good evening."), [says("Good evening to you.")]),
        Asks(("--print", "Sum this up:"), [says("Short.")], piped=b"  a long\r\ntext \n"),
        Asks(("-p",), [says("Hello.")], piped="caf\u00e9 \u05e9".encode()),
        Asks(("-p", "  "), []),
        Asks(("-p", "What do I hear?"), [b"broken"]),
        Asks(("-p", "Hello."), [says("Hello.")], settings="[privacy]\ntranscripts = false\n"),
        Asks(("-p", "Hello."), [says("Hello.")], settings='[privacy]\naudit_text = "digest"\n'),
        Asks(("-p", "Hello."), [says("Hello.")], loaded="unloaded"),
        Asks(("-p", "Hello."), [says("Hello.")], loaded="loading"),
        Asks(
            ("-p", "Which song is on?"),
            [calls(("spotify_now_playing", {})), says("Nothing is on.")],
        ),
        Asks(("-p", "Which song is on?"), [calls(("no_such_tool", {})), says("I can't tell.")]),
        Asks(
            ("-p", "What is 17 times 23?"),
            [calls(("think_harder", {})), says("391.")],
        ),
        Asks(("-p", "Never mind."), [calls(("no_action", {}))]),
        Asks(("-p", "Hello."), [calls(("reply", {"text": "Hello to you."}))]),
        Asks(("-p", "Hello."), [says("")] * 6),
        Asks(("-p", "Hello."), [says("Hello.")], before=keeps_old_files),
        Asks(
            ("-p", "Hello."),
            [says("Hello.")],
            settings="[privacy]\nkeep_days = 0\n",
            before=keeps_old_files,
        ),
        Asks(("-p", "Hello."), [], settings='[boundaries.classes]\nno_such = "deny"\n'),
        Asks(("-p", "Hello."), [], before=lambda side: (side.state / "strata.env").unlink()),
        Asks(("-p", "Hello."), [says("Hello.")], before=is_coding),
        Asks(("-p", "Hello."), [], before=serves_a_giant, loaded="unloaded"),
        Asks(("-p", "Hello."), [says("Hello.")], before=asks_elsewhere),
        Asks(("-p", "Hello."), [HANGS_UP] * 9, before=asks_elsewhere),
        Asks(("-p", "Hello."), [HANGS_UP] * 9),
        Asks(("-p", "Play it."), [calls(("no_such_tool", {})), *[HANGS_UP] * 9]),
        Asks(
            ("-p", "Play some jazz."),
            [
                calls(("spotify_play", {"query": "jazz"}), ("spotify_now_playing", {})),
                says("You are not signed in to Spotify."),
            ],
            settings='[spotify]\nclient_id = "0123456789abcdef0123456789abcdef"\n',
        ),
    ],
    ids=[
        "words",
        "both",
        "piped",
        "nothing",
        "refused",
        "no-transcripts",
        "digest",
        "unloaded",
        "loading",
        "now-playing",
        "no-such-tool",
        "think-harder",
        "no-action",
        "reply",
        "empty",
        "old-files",
        "all-kept",
        "wrong-class",
        "no-key",
        "coding",
        "no-room",
        "elsewhere",
        "lost-elsewhere",
        "lost-server",
        "lost-after-a-step",
        "spotify-without-a-login",
    ],
)
def test_what_a_request_leaves(asks: Asks, environment: Path, tmp_path: Path) -> None:
    python, rust = asks.both(tmp_path, environment)

    assert bool(python.asked) == bool(asks.answers)  # else both may have refused before that
    assert not unlike(rust.all(), python.all())
    for one in (python, rust):
        assert not unlike(*LEFT.of_this_test(one.all()))


def test_omarchys_guides_are_told_of_where_there_are_any(environment: Path, tmp_path: Path) -> None:
    """What a request leaves is kept without them, as not every computer has them."""
    asked = _rust(tmp_path, environment, Asks(("-p", "Hello."), [says("Hello.")])).asked[0]

    there = any(Path(OMARCHY["root"]).glob("*/SKILL.md"))
    offered = any(tool["function"]["name"] == "os_skill" for tool in asked["tools"])
    told = "\n- Omarchy's guides: " in asked["messages"][0]["content"]
    assert (offered, told) == (there, there)


def _waits(model: Model) -> bytes:
    """Answer nothing until the test is over.

    Returns:
        A fault, which nobody hears.
    """
    model.goes_on.wait(20)
    return b"late"


def _rust(tmp_path: Path, environment: Path, asks: Asks) -> Done:
    return asks.ask("rs", tmp_path, environment)


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_signal_stops_the_request_and_ends_the_program_as_itself(
    environment: Path, tmp_path: Path, sent: signal.Signals
) -> None:
    done = _rust(tmp_path, environment, Asks(("-p", "Hello."), [_waits], stops=sent))

    assert (done.code, done.out, done.err) == (-sent, "", "")
    assert done.took < 5
    last = done.side.audit()[-1]
    assert isinstance(last, dict)
    assert (last["event"], last["text"], last["stopped"]) == ("reply", "", True)
    assert "stopped" in str(done.side.transcript()[-1])


def _takes_its_time(model: Model) -> dict[str, object]:
    model.goes_on.wait(20)
    return says("Hello.")


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGHUP])
def test_a_signal_that_it_is_started_to_ignore_stops_nothing(
    environment: Path, tmp_path: Path, sent: signal.Signals
) -> None:
    """`nohup` has a program ignore a closed terminal, and a script has its jobs ignore Ctrl+C."""
    side = Side("rs", tmp_path / "rs", environment)
    with serving([_takes_its_time]) as model:
        side.make(settings_of(), model.server_port, lambda _side: None)
        before = signal.signal(sent, signal.SIG_IGN)
        try:
            started = side.start("-p", "Hello.")
        finally:
            signal.signal(sent, before)
        with started:
            assert model.is_asked.wait(20)
            started.send_signal(sent)
            with pytest.raises(subprocess.TimeoutExpired):
                started.wait(0.3)
            model.goes_on.set()
            out, err = started.communicate(timeout=20)
    assert (out, err, started.returncode) == (b"Hello.\n", b"", 0)


def test_a_reader_that_left_is_told_by_the_exit_code(environment: Path, tmp_path: Path) -> None:
    side = Side("rs", tmp_path / "rs", environment)
    with serving([says("Hello.")]) as model:
        side.make(settings_of(), model.server_port, lambda _side: None)
        with side.start("-p", "Hello.") as started:
            assert started.stdout is not None
            assert started.stderr is not None
            started.stdout.close()
            assert started.wait(20) == 1
            assert started.stderr.read() == b""
    last = cast("dict[str, object]", side.audit()[-1])
    assert (last["event"], last["text"]) == ("reply", "Hello.")


def test_what_a_killed_request_left_is_in_nobody_s_way(environment: Path, tmp_path: Path) -> None:
    side = Side("rs", tmp_path / "rs", environment)
    with serving([_waits, says("Hello again.")]) as model:
        side.make(settings_of(), model.server_port, lambda _side: None)
        with side.start("-p", "Hello.") as killed:
            assert model.is_asked.wait(20)
            killed.kill()
        with side.start("-p", "Hello?") as started:
            out, err = started.communicate(timeout=20)
    assert (out, err, started.returncode) == (b"Hello again.\n", b"", 0)
    events = [cast("dict[str, object]", line)["event"] for line in side.audit()]
    assert events == ["request", "request", "model_call", "reply"]
    assert "Hello." not in json.dumps(model.asked[-1]["messages"][-1])


def test_the_log_has_no_words_of_the_request(environment: Path, tmp_path: Path) -> None:
    done = _rust(tmp_path, environment, Asks(("-p", "A quince."), [says("A medlar.")]))

    logs = list((done.side.state / "logs").rglob("*-print.jsonl"))
    text = "".join(log.read_text(encoding="utf-8") for log in logs)
    assert "model.call.ended" in text
    assert "quince" not in text
    assert "medlar" not in text


def test_an_agent_is_told_that_it_is_interactive(environment: Path, tmp_path: Path) -> None:
    done = _rust(tmp_path, environment, Asks(("-p", "Hello.", "--agent"), []))

    why = "-p is interactive: run it without --agent"
    answer = {"command": "print", "ok": False, "exit": 2, "errors": [why]}
    assert (json.loads(done.out), done.code) == (answer, 2)


def test_python_answers_where_it_is_chosen(environment: Path, tmp_path: Path) -> None:
    side = Side("rs", tmp_path / "rs", environment)
    side.make('[agent]\nengine = "python"\n', 9, lambda _side: None)
    with side.start("-p", "Hello.") as started:
        out, _ = started.communicate(timeout=20)
    assert started.returncode == 7
    assert out.endswith(b"-m jarvis_host.cli -p Hello.\n")
