"""What a short-lived process loads before it does any work, measured in a fresh interpreter."""

import json
import os
import subprocess
import sys

import pytest

from jarvis_host import cli
from jarvis_host.cli import parser

# Numbers, inference, audio devices and the speech engines: none is needed to answer a web message.
SPEECH = (
    "numpy",
    "onnxruntime",
    "sounddevice",
    "livekit",
    "piper",
    "parselmouth",
    "jarvis_host.audio",
    "jarvis_host.voice",
    "jarvis_host.kokoro",
    "jarvis_host.bluetts",
    "jarvis_host.pockettts",
    "jarvis_host.rvc",
    "jarvis_host.phonemes",
    "jarvis_host.speechtest",
)


def _loaded(code: str, names: tuple[str, ...]) -> list[str]:
    """Run `code` in a new interpreter; return which of `names`, or what is under one, it loaded."""
    probe = (
        f"{code}\n"
        "import json, sys\n"
        "names = json.loads(sys.argv[1])\n"
        "found = sorted(m for m in sys.modules "
        "if any(m == n or m.startswith(n + '.') for n in names))\n"
        "print(json.dumps(found), file=sys.__stderr__)\n"
    )
    env = {name: value for name, value in os.environ.items() if name != "JARVIS_AGENT_FORMAT"}
    env |= {"PIPEWIRE_REMOTE": "/nonexistent", "PULSE_SERVER": "unix:/nonexistent"}
    done = subprocess.run(
        [sys.executable, "-I", "-c", probe, json.dumps(names)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
        env=env,
    )
    return json.loads(done.stderr.splitlines()[-1])


def test_a_web_message_loads_no_speech_or_number_libraries() -> None:
    assert _loaded("import jarvis_host.webchat.worker", (*SPEECH, "jarvis_host.cli")) == []


# What `jarvisctl` needs only once it runs a command: the commands, the services and tools they
# act on, the web chat server, and the config with its libraries.
COMMAND_ONLY = (
    *SPEECH,
    "jarvis_host.webchat",
    "jarvis_host.app",
    "jarvis_host.cli.entry",
    "jarvis.config",
    "jarvis.agent",
    "pydantic",
    "httpx",
)


@pytest.mark.parametrize("option", ["--version", "--help"])
def test_jarvisctl_version_and_help_load_no_command(option: str) -> None:
    code = (
        "from jarvis_host.cli import main\n"
        "try:\n"
        f"    main([{option!r}])\n"
        "except SystemExit as stop:\n"
        "    assert stop.code == 0"
    )

    assert _loaded(code, COMMAND_ONLY) == []


def test_the_parser_names_every_command_that_runs() -> None:
    assert set(cli.COMMANDS) == parser.COMMAND_NAMES
