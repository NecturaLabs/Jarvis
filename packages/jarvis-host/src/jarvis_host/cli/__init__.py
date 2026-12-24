"""Command-line entry point for `jarvisctl`.

The package's other names are imported from their modules on first use, so `jarvisctl --version`
and `--help` load no command (`cli.start`).
"""

from importlib import import_module
from typing import TYPE_CHECKING

from jarvis_host.cli.start import main as main

if TYPE_CHECKING:
    from jarvis_host.cli.common import AZURE_PYTHON as AZURE_PYTHON
    from jarvis_host.cli.common import VAD_MODEL as VAD_MODEL
    from jarvis_host.cli.common import WAKE_DIR as WAKE_DIR
    from jarvis_host.cli.common import wake_files as wake_files
    from jarvis_host.cli.doctor import FETCH_MODELS as FETCH_MODELS
    from jarvis_host.cli.doctor import doctor_report as doctor_report
    from jarvis_host.cli.doctor import launch_for_plugins as launch_for_plugins
    from jarvis_host.cli.doctor import launch_for_update as launch_for_update
    from jarvis_host.cli.doctor import persona_notes as persona_notes
    from jarvis_host.cli.entry import COMMANDS as COMMANDS
    from jarvis_host.cli.parser import COMMAND_GROUPS as COMMAND_GROUPS
    from jarvis_host.cli.parser import build_parser as build_parser
    from jarvis_host.cli.run import START_PHASES as START_PHASES
    from jarvis_host.cli.run import WAKE_NAME as WAKE_NAME
    from jarvis_host.cli.run import cmd_run as cmd_run
    from jarvis_host.cli.run import livekit_wake as livekit_wake
    from jarvis_host.cli.run import voice_service_lock as voice_service_lock
    from jarvis_host.cli.run import wake_word as wake_word
    from jarvis_host.cli.status import switch_model as switch_model
    from jarvis_host.cli.units import SYSTEMCTL_S as SYSTEMCTL_S
    from jarvis_host.cli.units import StrataUnits as StrataUnits
    from jarvis_host.hostprogram import finish_update as finish_update
    from jarvis_host.logsetup import QUIET_LIBRARIES as QUIET_LIBRARIES
    from jarvis_host.logsetup import setup_logging as setup_logging
else:
    _HOMES = {
        "AZURE_PYTHON": "jarvis_host.cli.common",
        "COMMANDS": "jarvis_host.cli.entry",
        "COMMAND_GROUPS": "jarvis_host.cli.parser",
        "FETCH_MODELS": "jarvis_host.cli.doctor",
        "QUIET_LIBRARIES": "jarvis_host.logsetup",
        "START_PHASES": "jarvis_host.cli.run",
        "SYSTEMCTL_S": "jarvis_host.cli.units",
        "StrataUnits": "jarvis_host.cli.units",
        "VAD_MODEL": "jarvis_host.cli.common",
        "WAKE_DIR": "jarvis_host.cli.common",
        "WAKE_NAME": "jarvis_host.cli.run",
        "build_parser": "jarvis_host.cli.parser",
        "cmd_run": "jarvis_host.cli.run",
        "doctor_report": "jarvis_host.cli.doctor",
        "finish_update": "jarvis_host.hostprogram",
        "launch_for_plugins": "jarvis_host.cli.doctor",
        "launch_for_update": "jarvis_host.cli.doctor",
        "livekit_wake": "jarvis_host.cli.run",
        "persona_notes": "jarvis_host.cli.doctor",
        "setup_logging": "jarvis_host.logsetup",
        "switch_model": "jarvis_host.cli.status",
        "voice_service_lock": "jarvis_host.cli.run",
        "wake_files": "jarvis_host.cli.common",
        "wake_word": "jarvis_host.cli.run",
    }

    def __getattr__(name: str) -> object:
        if home := _HOMES.get(name):
            return getattr(import_module(home), name)
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
