#!/usr/bin/env python3
"""Verify the Jarvis user wheel (`jarvis`) contains ZERO host/owner-only modules, deps, or commands.

Fails hard if any owner-only module (`jarvis_host`, voice daemon, PC audio, Spotify OAuth host,
desktop/PC, webchat server, setup, legacy Textual chat), owner-only dependency, or host CLI command
reaches the `jarvis` wheel, or if the unpacked wheel cannot run cleanly in isolation.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Final

import build_user_wheel

FORBIDDEN_PREFIXES: Final = (
    "jarvis_host/",
    "jarvis/webchat/",
    "jarvis/voice/",
    "jarvis/audio/",
    "jarvis/spotify/",
    "jarvis/sing/",
    "jarvis/cloning/",
    "jarvis/media/",
    "jarvis/pc/",
    "jarvis/chat/",
)
FORBIDDEN_MODULES: Final = frozenset(
    {
        "jarvis/app.py",
        "jarvis/acp.py",
        "jarvis/acpstore.py",
        "jarvis/bluetts.py",
        "jarvis/control.py",
        "jarvis/echo.py",
        "jarvis/handoff.py",
        "jarvis/kokoro.py",
        "jarvis/osskills.py",
        "jarvis/pluginsync.py",
        "jarvis/pockettts.py",
        "jarvis/ramguard.py",
        "jarvis/recording.py",
        "jarvis/rvc.py",
        "jarvis/services.py",
        "jarvis/speechtest.py",
        "jarvis/t3push.py",
        "jarvis/update.py",
        "jarvis/voices.py",
        "jarvis/wakeclips.py",
    }
)
FORBIDDEN_DEPS: Final = frozenset(
    {
        "aioquic",
        "cryptography",
        "livekit-wakeword",
        "piper-tts",
        "praat-parselmouth",
        "pykakasi",
        "textual",
        "textual-image",
    }
)
FORBIDDEN_COMMANDS: Final = (
    "setup",
    "spotify-login",
    "speech-test",
    "pc-audio",
    "start",
    "stop",
    "restart",
    "voice",
    "speed",
    "language",
    "say",
    "profile",
    "unload",
    "pause",
    "resume",
    "hush",
    "webchat",
    "migrate-paths",
    "ask",
    "chat",
)
REQUIRED_COMMANDS: Final = (
    "login",
    "logout",
    "server",
    "usage",
    "status",
    "spotify",
    "listen",
    "wake",
    "trust",
    "model",
    "tools",
    "acp",
    "memory",
    "archive",
    "forget",
    "doctor",
    "update",
    "uninstall",
)


def inspect_wheel(wheel_path: Path) -> list[str]:
    """Audit archive contents and metadata of `wheel_path`; return list of failure strings."""
    errors: list[str] = []
    with zipfile.ZipFile(wheel_path) as zf:
        names = zf.namelist()
        errors.extend(
            f"forbidden host/owner module in user wheel: {name}"
            for name in names
            if name.startswith(FORBIDDEN_PREFIXES) or name in FORBIDDEN_MODULES
        )
        errors.extend(
            f"forbidden wake model weight in user wheel: {name}"
            for name in names
            if name.endswith(".onnx")
        )
        meta_names = [n for n in names if n.endswith(".dist-info/METADATA")]
        if len(meta_names) != 1:
            errors.append(f"expected 1 METADATA file, found {len(meta_names)}")
        else:
            meta = zf.read(meta_names[0]).decode("utf-8")
            for line in meta.splitlines():
                if line.startswith("Requires-Dist:"):
                    dep = (
                        line.split(":", 1)[1]
                        .strip()
                        .split("==")[0]
                        .split(">=")[0]
                        .split(";")[0]
                        .strip()
                        .lower()
                    )
                    if dep in FORBIDDEN_DEPS:
                        errors.append(f"forbidden host dependency in user wheel: {dep}")
        ep_names = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
        if len(ep_names) != 1:
            errors.append("missing entry_points.txt")
        else:
            ep = zf.read(ep_names[0]).decode("utf-8")
            if "jarvis = jarvis.cli:main" not in ep:
                errors.append("entry_points.txt does not point jarvis at jarvis.cli:main")
            if "jarvisctl" in ep:
                errors.append("entry_points.txt must not expose jarvisctl in the user wheel")
    return errors


def _run_isolated(extracted: Path, code: str, env_home: Path) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTHONPATH", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME"}
    }
    env["PYTHONPATH"] = str(extracted)
    env["XDG_CONFIG_HOME"] = str(env_home / "config")
    env["XDG_STATE_HOME"] = str(env_home / "state")
    env["XDG_DATA_HOME"] = str(env_home / "data")
    env["XDG_CACHE_HOME"] = str(env_home / "cache")
    env["HOME"] = str(env_home)
    env["USERPROFILE"] = str(env_home)
    env["PIPEWIRE_REMOTE"] = "/nonexistent"
    env["PULSE_SERVER"] = "unix:/nonexistent"
    clean_path = (
        "import sys\n"
        f"sys.path = [{str(extracted)!r}, *(p for p in sys.path "
        "if p and 'packages' not in p.replace('\\\\', '/').split('/'))]\n"
    )
    return subprocess.run(
        [sys.executable, "-c", clean_path + code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=False,
    )


def verify_runtime(wheel_path: Path) -> list[str]:
    """Extract `wheel_path` and verify isolated imports, CLI help, and host-module absence."""
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="jarvis-user-check-") as raw_tmp:
        tmp = Path(raw_tmp)
        extracted = tmp / "site"
        home = tmp / "home"
        home.mkdir()
        with zipfile.ZipFile(wheel_path) as zf:
            zf.extractall(extracted)

        probe = (
            "import importlib, json\n"
            "from jarvis import cli\n"
            "from jarvis.client import build_info\n"
            "assert build_info.TESTER_BUILD is True\n"
            "blocked = []\n"
            "for mod in ('jarvis_host', 'jarvis_host.webchat', 'jarvis_host.spotify', "
            "'jarvis_host.pc', 'jarvis_host.audio', 'jarvis_host.cli', 'jarvis_host.app', "
            "'jarvis.chat'):\n"
            "    try:\n"
            "        importlib.import_module(mod)\n"
            "        blocked.append(mod)\n"
            "    except ModuleNotFoundError:\n"
            "        pass\n"
            "print(json.dumps({'blocked': blocked, "
            "'help': cli.build_parser().format_help()}))\n"
        )
        res = _run_isolated(extracted, probe, home)
        if res.returncode != 0:
            errors.append(f"isolated import failed: {res.stderr.strip() or res.stdout.strip()}")
            return errors
        info = json.loads(res.stdout)
        if info["blocked"]:
            errors.append(f"host modules were importable in user wheel: {info['blocked']}")
        help_text: str = info["help"]
        errors.extend(
            f"required user command missing from help: {req}"
            for req in REQUIRED_COMMANDS
            if f"    {req}" not in help_text
        )
        errors.extend(
            f"forbidden host/removed command appeared in user help: {forbidden}"
            for forbidden in FORBIDDEN_COMMANDS
            if f"    {forbidden} " in help_text
        )

        cli_check = (
            "from jarvis.cli import main; "
            "assert main(['status', '--agent']) == 0; "
            "assert main(['tools', '--agent']) == 0; "
            "assert main(['trust', '--agent']) == 0; "
            "assert main(['server', '--agent']) == 0"
        )
        res2 = _run_isolated(extracted, cli_check, home)
        if res2.returncode != 0:
            errors.append(f"isolated CLI smoke test failed: {res2.stderr.strip()}")
    return errors


def check(wheel_path: Path | None = None) -> list[str]:
    """Run static and runtime isolation checks, building a temp wheel when `wheel_path` is None."""
    if wheel_path is not None:
        return [*inspect_wheel(wheel_path), *verify_runtime(wheel_path)]
    with tempfile.TemporaryDirectory(prefix="jarvis-user-build-") as raw_tmp:
        built = build_user_wheel.build_wheel(Path(raw_tmp))
        return [*inspect_wheel(built), *verify_runtime(built)]


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for CI isolation checks."""
    parser = argparse.ArgumentParser(description="Verify the Jarvis user wheel isolation.")
    parser.add_argument("--wheel", type=Path, default=None, help="existing user wheel to check")
    args = parser.parse_args(argv)
    errors = check(args.wheel)
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1
    print("check_user_package: OK (no host modules, deps, or commands in jarvis wheel)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
