"""What a short-lived process loads before it does any work, measured in a fresh interpreter."""

import json
import os
import subprocess
import sys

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
    env = {name: value for name, value in os.environ.items() if name != "JARVIS_AGENT"}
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
