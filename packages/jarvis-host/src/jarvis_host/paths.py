"""Owner host path helpers and one-time idempotent migration from `jarvis/` to `jarvis-host/`."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis import paths

if TYPE_CHECKING:
    from pathlib import Path

# User-CLI-only files that belong in `~/.local/state/jarvis/` rather than `jarvis-host/`.
USER_STATE_FILES = frozenset(
    {
        "tester-auth.json",
        "trusted-folders.json",
        "tui-history",
        "sessions",
    }
)


def activate() -> None:
    """Switch the active `jarvis.paths` namespace to `jarvis-host` for this host process."""
    paths.select_app(paths.HOST_APP)


def legacy_config_dir() -> Path:
    """Return the pre-split owner config folder (`$XDG_CONFIG_HOME/jarvis`)."""
    return paths.xdg_config_home() / paths.USER_APP


def legacy_state_dir() -> Path:
    """Return the pre-split owner state folder (`$XDG_STATE_HOME/jarvis`)."""
    return paths.xdg_state_home() / paths.USER_APP


def legacy_cache_dir() -> Path:
    """Return the pre-split owner cache folder (`$XDG_CACHE_HOME/jarvis`)."""
    return paths.xdg_cache_home() / paths.USER_APP


def host_config_dir() -> Path:
    """Return the host config folder (`$XDG_CONFIG_HOME/jarvis-host`)."""
    return paths.xdg_config_home() / paths.HOST_APP


def host_state_dir() -> Path:
    """Return the host state folder (`$XDG_STATE_HOME/jarvis-host`)."""
    return paths.xdg_state_home() / paths.HOST_APP


def host_cache_dir() -> Path:
    """Return the host cache folder (`$XDG_CACHE_HOME/jarvis-host`)."""
    return paths.xdg_cache_home() / paths.HOST_APP


@dataclass(frozen=True, slots=True)
class MigrationReport:
    """Summary of what `migrate_paths` copied or skipped."""

    copied: tuple[str, ...]
    skipped: tuple[str, ...]
    dry_run: bool = False


def _copy_entry(src: Path, dst: Path, *, dry_run: bool) -> bool:
    """Copy a file or directory tree from `src` to `dst` if `dst` does not already exist."""
    if dst.exists() or dst.is_symlink():
        return False
    if dry_run:
        return True
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir() and not src.is_symlink():
        shutil.copytree(src, dst, symlinks=True)
    elif src.is_file() and not src.is_symlink():
        shutil.copy2(src, dst)
    else:
        return False
    return True


def migrate_paths(*, dry_run: bool = False) -> MigrationReport:
    """Idempotently copy legacy owner host config/state/cache from `jarvis/` to `jarvis-host/`.

    Never overwrites existing files in `jarvis-host/` and never deletes the legacy files, so the
    owner can verify services before cleaning up. User CLI files (`tester-auth.json`,
    `trusted-folders.json`, `tui-history`, `sessions`) are left in `jarvis/`.
    """
    copied: list[str] = []
    skipped: list[str] = []
    pairs = (
        ("config", legacy_config_dir(), host_config_dir(), frozenset[str]()),
        ("state", legacy_state_dir(), host_state_dir(), USER_STATE_FILES),
        ("cache", legacy_cache_dir(), host_cache_dir(), frozenset[str]()),
    )
    for label, src_root, dst_root, exclude in pairs:
        if not src_root.is_dir():
            continue
        for entry in sorted(src_root.iterdir(), key=lambda p: p.name):
            if entry.name in exclude or entry.is_symlink():
                skipped.append(f"{label}/{entry.name}")
                continue
            dst = dst_root / entry.name
            if _copy_entry(entry, dst, dry_run=dry_run):
                copied.append(f"{label}/{entry.name}")
            else:
                skipped.append(f"{label}/{entry.name}")
    return MigrationReport(copied=tuple(copied), skipped=tuple(skipped), dry_run=dry_run)
