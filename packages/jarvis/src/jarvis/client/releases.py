"""Lifetime of site releases used by running CLI and ACP sessions."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis.client.creds import lease

if TYPE_CHECKING:
    from jarvis.launch import Installation


def prune(site: Installation) -> None:
    """Remove only our own inactive releases with no open session leases."""
    if not hasattr(site, "pin"):
        return  # Older stable launchers cannot signal which release is still in use.
    current = site.current()
    for directory in site.root.glob("r-*"):
        if (
            directory.name in {site.active, current}
            or not re.fullmatch(r"r-[0-9a-f]{16}", directory.name)
            or directory.is_symlink()
            or directory.is_junction()
            or not (directory / "managed").is_file()
        ):
            continue
        with contextlib.suppress(OSError):
            for marker in directory.glob("session-*"):
                os.close(lease(marker))
            shutil.rmtree(directory)


def _link_or_copy(source: str | Path, target: str | Path) -> str:
    try:
        os.link(source, target)
    except OSError:
        return str(shutil.copy2(source, target))
    return str(target)


def reuse(site: Installation, requirements: list[str], dest: Path) -> bool:
    """Link unchanged dependencies into the new release for old and new launchers."""
    if tuple(requirements) == site.requirements:
        return True
    if not site.active:
        return False
    source = site.root / site.active
    manifest = json.loads((source / "jarvis/_site.json").read_bytes())
    if manifest["requires"] != requirements:
        return False
    for entry in source.iterdir():
        if entry.name in {
            "jarvis",
            "bin",
            "Scripts",
            "ready",
            "managed",
            "__pycache__",
        } or entry.name.startswith(("jarvis-", "session-")):
            continue
        if entry.is_dir():
            shutil.copytree(entry, dest / entry.name, copy_function=_link_or_copy)
        else:
            _link_or_copy(entry, dest / entry.name)
    return True


def package_command(folder: Path) -> tuple[list[str], dict[str, str]]:
    """Choose the package installer outside the project directory."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "PIP_", "PYTHON"))}
    binary = shutil.which("uv")
    if binary and (
        not Path(binary).is_absolute()
        or (
            Path(binary).resolve().is_relative_to(folder)
            and Path(binary).parent != Path.home() / ".local/bin"
        )
    ):
        binary = None
    command = (
        [binary, "--no-config", "pip", "install", "--python", sys.executable, "--no-build"]
        if binary
        else [sys.executable, "-I", "-m", "pip", "--isolated", "install", "--only-binary=:all:"]
    )
    return command, env
