"""What a process loads, and what loading it does, measured in a fresh interpreter."""

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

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


# What this test process set for itself, which a process that starts on its own does not have.
SET_HERE = {"JARVIS_AGENT_FORMAT", "ORT_DISABLE_TELEMETRY"}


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
    env = {name: value for name, value in os.environ.items() if name not in SET_HERE}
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


# One whole web message, answered by a scripted model.
WEB_MESSAGE = """
import json
import httpx
from jarvis.config import ModelConfig
from jarvis.model import StrataModel
from jarvis_host.webchat import worker

asked = []

def respond(request):
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"data": [{"id": "m", "status": {"value": "loaded"}}]})
    asked.append(json.loads(request.content))
    choice = {"index": 0, "delta": {"content": "Hi."}, "finish_reason": "stop"}
    chunk = json.dumps({"choices": [choice]})
    return httpx.Response(200, content=f"data: {chunk}\\n\\ndata: [DONE]\\n\\n")

model = StrataModel(
    ModelConfig(base_url="http://127.0.0.1:9999/v1", model="m"),
    "key",
    transport=httpx.MockTransport(respond),
)
assert worker.answer(model, [], "Hello.", lambda _text: None) == "Hi."
assert "web_read" in {tool["function"]["name"] for tool in asked[0]["tools"]}
"""


def test_a_web_message_loads_no_speech_or_number_libraries() -> None:
    assert _loaded(WEB_MESSAGE, (*SPEECH, "jarvis_host.cli")) == []


def test_the_inference_library_sends_and_keeps_no_telemetry(tmp_path: Path) -> None:
    # Microsoft's ONNX Runtime writes a device ID and a queue of events to upload as it loads.
    code = (
        "import os\n"
        f"os.environ['HOME'] = os.environ['XDG_CACHE_HOME'] = {str(tmp_path)!r}\n"
        "import jarvis_host.audio.vad"
    )

    assert _loaded(code, ("onnxruntime.capi",)) != []
    assert [str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*")] == []


# ONNX Runtime itself, and the libraries that load it.
INFERENCE = {"onnxruntime", "livekit", "piper"}


def _imports(path: Path) -> set[str]:
    """Return the top-level packages a file imports, wherever in it."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name.partition(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module.partition(".")[0])
    return found


def _places(text: str, package: str) -> list[int]:
    """Return where `text` imports `package`."""
    return [m.start() for m in re.finditer(rf"^\s*(?:import|from) {package}\b", text, re.MULTILINE)]


def test_whatever_loads_the_inference_library_turns_its_telemetry_off_first() -> None:
    # The host package does it for all its modules. A tool imports it before them.
    root = Path(__file__).resolve().parent.parent
    loads = [
        path
        for path in [*root.glob("tools/**/*.py"), *root.glob("packages/*/src/**/*.py")]
        if not INFERENCE.isdisjoint(_imports(path))
    ]
    outside = [path for path in loads if "jarvis_host" not in path.parts]
    assert len(loads) > len(outside)
    for path in outside:
        text = path.read_text(encoding="utf-8")
        off = text.find('os.environ["ORT_DISABLE_TELEMETRY"] = "1"')
        first = min(at for name in INFERENCE for at in _places(text, name))
        assert 0 <= off < first, path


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


def test_the_tests_themselves_send_no_telemetry() -> None:
    root = Path(__file__).resolve().parent
    code = f"import sys; sys.path.insert(0, {str(root)!r}); import conftest, os; "
    code += "assert os.environ['ORT_DISABLE_TELEMETRY'] == '1'"

    assert _loaded(code, ("onnxruntime", "jarvis_host")) == []
