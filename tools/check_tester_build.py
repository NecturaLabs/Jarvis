#!/usr/bin/env python3
"""Verify the Jarvis tester wheel contains ZERO owner-only modules, deps, or commands (ADR 0060).

Fails hard if any owner-only module (voice, audio, Spotify, desktop/PC, webchat server, setup,
etc.), owner-only heavy dependency, or owner CLI command reaches the tester wheel, or if the
unpacked wheel cannot import and run its tester CLI cleanly in isolation.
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

import build_tester

FORBIDDEN_PREFIXES: Final = (
    "jarvis/webchat/",
    "jarvis/voice/",
    "jarvis/audio/",
    "jarvis/spotify/",
    "jarvis/sing/",
    "jarvis/cloning/",
    "jarvis/media/",
    "jarvis/pc/",
    "jarvis/cli/",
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
        "jarvis/recording.py",
        "jarvis/rvc.py",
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
        "numpy",
        "onnxruntime",
        "piper-tts",
        "praat-parselmouth",
        "pykakasi",
        "textual-image",
        "wsproto",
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
    "wake",
    "speed",
    "language",
    "say",
    "profile",
    "unload",
    "pause",
    "resume",
    "hush",
)
REQUIRED_COMMANDS: Final = ("chat", "ask", "login", "logout", "trust", "usage", "status", "doctor")


def inspect_wheel(wheel_path: Path) -> list[str]:
    """Audit archive contents and metadata of `wheel_path`; return list of failure strings."""
    errors: list[str] = []
    with zipfile.ZipFile(wheel_path) as zf:
        names = zf.namelist()
        errors.extend(
            f"forbidden owner module in tester wheel: {name}"
            for name in names
            if name.startswith(FORBIDDEN_PREFIXES) or name in FORBIDDEN_MODULES
        )
        meta_names = [n for n in names if n.endswith(".dist-info/METADATA")]
        if len(meta_names) != 1:
            errors.append(f"expected 1 METADATA file, found {len(meta_names)}")
        else:
            meta = zf.read(meta_names[0]).decode("utf-8")
            for line in meta.splitlines():
                if line.startswith("Requires-Dist:"):
                    dep = line.split(":", 1)[1].strip().split("==")[0].split(">=")[0].lower()
                    if dep in FORBIDDEN_DEPS:
                        errors.append(f"forbidden owner dependency in tester wheel: {dep}")
        ep_names = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
        if len(ep_names) != 1:
            errors.append("missing entry_points.txt")
        else:
            ep = zf.read(ep_names[0]).decode("utf-8")
            if "jarvis = jarvis.tester.dispatch:main" not in ep:
                errors.append("entry_points.txt does not point jarvis at jarvis.tester.dispatch")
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
    env["HOME"] = str(env_home)
    env["USERPROFILE"] = str(env_home)
    clean_path = (
        "import sys\n"
        f"sys.path = [{str(extracted)!r}, *(p for p in sys.path "
        "if p and 'src' not in p.replace('\\\\', '/').split('/'))]\n"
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
    """Extract `wheel_path` and verify isolated imports, CLI help, and owner-module absence."""
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="jarvis-tester-check-") as raw_tmp:
        tmp = Path(raw_tmp)
        extracted = tmp / "site"
        home = tmp / "home"
        home.mkdir()
        with zipfile.ZipFile(wheel_path) as zf:
            zf.extractall(extracted)

        probe = (
            "import importlib, json\n"
            "from jarvis.tester import build_info, dispatch\n"
            "assert build_info.TESTER_BUILD is True\n"
            "blocked = []\n"
            "for mod in ('jarvis.webchat', 'jarvis.spotify', 'jarvis.pc', 'jarvis.audio', "
            "'jarvis.cli', 'jarvis.app'):\n"
            "    try:\n"
            "        importlib.import_module(mod)\n"
            "        blocked.append(mod)\n"
            "    except ModuleNotFoundError:\n"
            "        pass\n"
            "print(json.dumps({'blocked': blocked, "
            "'help': dispatch.build_parser().format_help()}))\n"
        )
        res = _run_isolated(extracted, probe, home)
        if res.returncode != 0:
            errors.append(f"isolated import failed: {res.stderr.strip() or res.stdout.strip()}")
            return errors
        info = json.loads(res.stdout)
        if info["blocked"]:
            errors.append(f"owner modules were importable in tester wheel: {info['blocked']}")
        help_text: str = info["help"]
        errors.extend(
            f"required tester command missing from help: {req}"
            for req in REQUIRED_COMMANDS
            if f"    {req}" not in help_text
        )
        errors.extend(
            f"forbidden owner command appeared in tester help: {forbidden}"
            for forbidden in FORBIDDEN_COMMANDS
            if f"    {forbidden} " in help_text
        )

        cli_check = (
            "from jarvis.tester.dispatch import main; "
            "assert main(['status', '--agent']) == 0; "
            "assert main(['tools', '--agent']) == 0; "
            "assert main(['trust', '--agent']) == 0"
        )
        res2 = _run_isolated(extracted, cli_check, home)
        if res2.returncode != 0:
            errors.append(f"isolated CLI smoke test failed: {res2.stderr.strip()}")
    return errors


def check(wheel_path: Path | None = None) -> list[str]:
    """Run static and runtime isolation checks, building a temp wheel when `wheel_path` is None."""
    if wheel_path is not None:
        return [*inspect_wheel(wheel_path), *verify_runtime(wheel_path)]
    with tempfile.TemporaryDirectory(prefix="jarvis-tester-build-") as raw_tmp:
        built = build_tester.build_wheel(Path(raw_tmp))
        return [*inspect_wheel(built), *verify_runtime(built)]


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for CI isolation checks."""
    parser = argparse.ArgumentParser(description="Verify the Jarvis tester wheel isolation.")
    parser.add_argument("--wheel", type=Path, default=None, help="existing tester wheel to check")
    args = parser.parse_args(argv)
    errors = check(args.wheel)
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1
    print("check_tester_build: OK (no owner modules, deps, or commands in tester wheel)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
