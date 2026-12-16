"""On-demand packages for voice features."""

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

from jarvis import paths
from jarvis.client import build_info, gate
from jarvis.client.creds import lease
from jarvis.client.releases import package_command
from jarvis.voice_client.errors import VoiceClientError


def prepare(group: str) -> None:
    """Fetch optional packages only for a requested voice feature.

    Raises:
        VoiceClientError: local voice support could not be installed.
    """
    manifest = Path(__file__).with_name("packages.json")
    if not manifest.is_file():
        return  # The source checkout uses the workspace environment.
    try:
        pins = json.loads(manifest.read_bytes())[group]
        if install_voice_packages(pins):
            return
    except (OSError, ValueError, KeyError) as exc:
        raise VoiceClientError("Could not read voice requirements. Reinstall Jarvis.") from exc
    feature = "wake detection (ONNX Runtime)" if group == "wake" else "audio (sounddevice)"
    msg = f"Cannot install {feature}. Check uv, your connection and platform support."
    raise VoiceClientError(msg)


def install_voice_packages(pins: list[str]) -> bool:
    """Activate the requested voice wheels, cached by interpreter and locked versions."""
    if not build_info.TESTER_BUILD:
        return False
    key = hashlib.sha256(
        json.dumps([sys.implementation.cache_tag, sys.platform, sys.executable, pins]).encode()
    ).hexdigest()[:24]
    root = paths.cache_dir() / "voice-packages"
    dest = root / key
    try:
        return _activate_voice(root, dest, pins)
    except OSError, TimeoutError:
        return False


def _activate_voice(root: Path, dest: Path, pins: list[str]) -> bool:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(lease(root / f"{dest.name}.lock"), "wb"):
        if not dest.exists():
            command, env = package_command(Path.cwd())
            with tempfile.TemporaryDirectory(dir=root) as temp:
                target = Path(temp) / "packages"
                target.mkdir()
                args = [*command, "--target", str(target), *pins]
                offline = "--no-index" if command[0] == sys.executable else "--offline"
                if not gate.run_package_install([*args, offline], root, env) and (
                    os.environ.get("UV_OFFLINE") or not gate.run_package_install(args, root, env)
                ):
                    return False
                target.rename(dest)
    if str(dest) not in sys.path:
        sys.path.insert(0, str(dest))
    return True
