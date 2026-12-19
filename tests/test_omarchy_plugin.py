"""The Omarchy plugin (omarchy-plugin/nectura.jarvis): its logic, and what it shares with Jarvis.

The plugin's JavaScript is tested under node (`tests/omarchy_plugin/model.test.js`). The rest
keeps the plugin in step with Jarvis: the states, limits and speeds it repeats, the strings it
shows, and the rule that it renders nothing it reads as rich text.
"""

import json
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from jarvis import config
from jarvis_host import announce, control
from jarvis_host.cli import parser

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "omarchy-plugin" / "nectura.jarvis"
PANEL = (PLUGIN / "Panel.qml").read_text(encoding="utf-8")
MODEL = (PLUGIN / "Model.js").read_text(encoding="utf-8")
STRINGS: dict[str, object] = json.loads((PLUGIN / "i18n" / "en.json").read_text(encoding="utf-8"))


def _js_value(name: str) -> str:
    found = re.search(rf"^var {name} = (.+?)(?:\s*//.*)?$", MODEL, re.MULTILINE)
    assert found, f"Model.js has no var {name}"
    return found.group(1)


def test_the_plugins_javascript_passes_its_tests(host_program: Callable[..., Path]) -> None:
    node = host_program("node")  # the plugin's logic is JavaScript, run here as QML runs it
    result = subprocess.run(
        [str(node), str(ROOT / "tests" / "omarchy_plugin" / "model.test.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_the_plugin_knows_every_state_jarvis_reports() -> None:
    states = json.loads(_js_value("STATES"))

    assert states == list(control.STATES)


def test_the_plugin_reads_no_more_than_jarvis_sends() -> None:
    assert _js_value("MAX_LINE") == "64 * 1024"
    assert control.MAX_STREAM_LINE == 64 * 1024
    assert int(_js_value("MAX_TEXT")) == announce.MAX_TEXT
    assert set(json.loads(_js_value("KINDS"))) == set(announce.KINDS)


def test_the_plugin_offers_the_speeds_jarvis_takes() -> None:
    assert _js_value("MIN_SPEED") == repr(config.MIN_SPEECH_SPEED)
    assert _js_value("MAX_SPEED") == repr(config.MAX_SPEECH_SPEED)


def test_the_plugin_follows_the_socket_jarvis_serves() -> None:
    assert '"/jarvis-host/control.sock"' in PANEL
    assert control.socket_path().relative_to(control.socket_path().parent.parent) == Path(
        "jarvis-host/control.sock"
    )
    assert 'command: "subscribe", status: true' in MODEL
    assert control.SUBSCRIBE == "subscribe"


def test_the_manifest_names_the_plugin_as_its_folder_and_panel_do() -> None:
    manifest = json.loads((PLUGIN / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["id"] == PLUGIN.name
    assert f'moduleName: "{PLUGIN.name}"' in PANEL
    assert f'ipcTarget: "{PLUGIN.name}"' in PANEL
    assert manifest["entryPoints"]["barWidget"] == "Panel.qml"


def test_every_string_the_plugin_shows_is_in_its_catalog_and_none_is_unused() -> None:
    asked = set(re.findall(r'strings\.tn?\("([^"]+)"', PANEL))
    asked |= set(re.findall(r'\b(?:key|word): "([^"]+)"', MODEL))
    asked |= set(re.findall(r'\b(?:key|word): "([^"]+)"', PANEL))
    quoted = set(re.findall(r'"([a-z]+(?:\.[a-zA-Z]+)?)"', PANEL + MODEL))

    assert asked - STRINGS.keys() == set()
    assert {key for key in STRINGS if key not in quoted} == set()


def test_every_text_the_plugin_draws_is_plain_text() -> None:
    # A Text left as AutoText would render markup an announcement carries, and load what it names.
    blocks = re.findall(r"\b(?:component \w+: )?Text \{(.*?)\n\s*\}", PANEL, re.DOTALL)

    assert blocks
    for block in blocks:
        assert "textFormat: Text.PlainText" in block.split("\n\n")[0], block[:200]


def test_the_panel_can_turn_on_listening_to_pc_audio_without_restarting() -> None:
    # The owner, 2026-12-10: PC audio has its switch in Setup, also when it was never on.
    command = re.search(r'jarvis\("pcAudio", (\[[^]]+\])\)', PANEL)
    assert command
    assert parser.build_parser().parse_args(json.loads(command.group(1))).state == "on"
    setup = PANEL[PANEL.index('strings.t("section.setup")') :]
    assert "onPressed: root.toggleMute(modelData.input)" in setup  # the whole row
    assert "visible: root.laidOut" in setup[setup.index("id: muteRow") :][:500]


def test_the_panel_runs_the_quick_checks_every_minute_out_of_the_way() -> None:
    # The owner, 2026-12-10: the checks run every minute in the background.
    command = 'command: ["nice", "-n", "19", "jarvisctl", "--agent", "doctor", "--quick"]'
    assert command in PANEL
    timer = re.search(r"Timer \{([^}]*)onTriggered: root\.checkQuietly\(\)", PANEL)
    assert timer
    assert "interval: 60000" in timer.group(1)
    assert "running: true" in timer.group(1)  # with the panel closed too
    quiet = PANEL[PANEL.index("function checkQuietly") : PANEL.index("id: quietWatchdog")]
    assert "Store.isLeader(root)" in quiet  # one bar of several
    assert "checking: true" not in quiet  # the last result stays on show
    assert "read !== null" in quiet  # also when a check is ended before it answers
    assert parser.build_parser().parse_args(["doctor", "--quick"]).quick


pytestmark = pytest.mark.usefixtures("host_namespace")
