"""Jarvis's own folder (`files.workspace`): making it and checking it.

The folder is the owner's and Jarvis's meeting place: everything Jarvis makes without a path
goes there (ADR 0025). Writing there is safe only while the folder is really the owner's alone,
so it is made mode 0700 and, when it already exists, used only if it is a real folder (not a
link) owned by this user that no one else can write to. A folder the owner made is never
changed to fit: it is reported, not repaired.
"""

import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import paths
from jarvis.filedefaults import OMARCHY_SHARE

if TYPE_CHECKING:
    from jarvis.config import FilesConfig

FOLDER_MODE = 0o700
# The sandbox's own workspace (ADR 0043, amended): beside live's, never inside it, and never taken
# from the sandbox's config, so nothing there can point it at the owner's files.
SANDBOX_WORKSPACE = "~/Documents/Jarvis-sandbox"
_OTHERS_WRITE = stat.S_IWGRP | stat.S_IWOTH


def sandbox_files(config: FilesConfig) -> FilesConfig:
    """Return `config` as the sandbox may use it: none of the owner's files (ADR 0043).

    Omarchy's own documents to read and the sandbox's own workspace (`SANDBOX_WORKSPACE`) to read
    and write, whatever the config says; no other folder to write; no hidden file opened.
    """
    update = {
        "read_roots": [OMARCHY_SHARE],
        "write_roots": [],
        "hidden_allow": [],
        "workspace": SANDBOX_WORKSPACE,
    }
    return config.model_copy(update=update)


def files_in_use(config: FilesConfig) -> FilesConfig:
    """Return the files settings of the profile Jarvis runs in: the sandbox's there."""
    return sandbox_files(config) if paths.profile() == paths.SANDBOX else config


def workspace_path(config: FilesConfig, home: Path) -> Path:
    """Return the workspace as written in the config, with `~` made home but no link followed."""
    text = config.workspace
    return Path(str(home) + text[1:]) if text.startswith("~") else Path(text)


def workspace_problem(path: Path, *, create: bool) -> str:
    """Return why the folder at `path` cannot be the workspace, or "" when it can.

    With `create`, a missing folder is made, mode 0700 (its missing parents get the usual mode).
    A folder that exists is never changed. `path` is as the config writes it: a link at the
    folder's own name is refused, though a link higher up (`~/Documents` on another disk) is not.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return _made(path) if create else _parents(path)
    except OSError as exc:
        return f"cannot be read ({exc.strerror or exc})"
    return folder_problem(info) or _parents(path)


def workspace_in_use(config: FilesConfig, home: Path) -> bool:
    """Whether the workspace is a folder Jarvis may use now (a missing one is made on use)."""
    return not workspace_problem(workspace_path(config, home), create=False)


def file_ops_wording(
    workspace: Path | None,
    read_roots: tuple[Path, ...],
    write_roots: tuple[Path, ...],
    label: str,
    default_list_note: str,
) -> tuple[str, str, str, str]:
    """Return `(path_desc, list_desc, list_note, search_desc)` for `FileOps`."""
    if workspace is not None and read_roots == (workspace,) and write_roots == (workspace,):
        list_desc = (
            f"List a folder in the workspace ({label}), with sizes and dates. Never guess a path: "
            "list the folder first."
        )
        list_note = (
            f"Use {label} or a relative path inside it (never ~/). Narrow a big folder with "
            "pattern, and list a subfolder rather than guess a path."
        )
        return (
            f"In {label}: use {label} for the root or a relative path like notes.md (never ~/)",
            list_desc,
            list_note,
            f"Folder in {label} to search, such as {label}",
        )
    default_list_desc = (
        "List a folder on the owner's PC, with sizes and dates. Never guess a path: list the "
        "likely folder first."
    )
    return (
        "Starts with ~/",
        default_list_desc,
        default_list_note,
        "Folder to search, such as ~/Projects",
    )


def _parents(path: Path) -> str:
    """Return why a folder above `path` lets someone else move or replace the workspace, or "".

    A folder that group or others may write to (without the sticky bit, which keeps others from
    renaming what is not theirs), or one that belongs to another user who is not root, can have
    the workspace renamed away and another put in its place. A group-writable folder is refused
    even when you are the group's only member (a private group, umask 002): Jarvis cannot tell.
    Missing folders are skipped: they are made by this user. Links are followed first.
    """
    for folder in Path(os.path.realpath(path)).parents:
        try:
            info = os.lstat(folder)
        except OSError:
            continue
        if info.st_uid not in {0, os.geteuid()}:
            return (
                f"has a folder above it, {folder}, that belongs to another user, who could "
                "move the workspace away and put another in its place"
            )
        if info.st_mode & _OTHERS_WRITE and not info.st_mode & stat.S_ISVTX:
            return (
                f"has a folder above it, {folder}, that group or other users can write to, so "
                "they could move the workspace away and put another in its place. Fix it with "
                f"`chmod go-w {folder}` (this holds for a group of only you too, which Jarvis "
                "cannot tell from a shared one)"
            )
    return ""


def _made(path: Path) -> str:
    """Make the folder, mode 0700 (the umask may only narrow it), and judge what was made."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.mkdir(mode=FOLDER_MODE, exist_ok=True)
        return folder_problem(os.lstat(path)) or _parents(path)
    except OSError as exc:
        return f"cannot be made ({exc.strerror or exc})"


def folder_problem(info: os.stat_result) -> str:
    """Return why a folder that exists, as `info` describes it, is not the owner's alone."""
    if stat.S_ISLNK(info.st_mode):
        return "is a link; point files.workspace at the folder itself"
    if not stat.S_ISDIR(info.st_mode):
        return "is not a folder"
    if info.st_uid != os.geteuid():
        return "belongs to another user"
    if info.st_mode & _OTHERS_WRITE:
        return "can be written by other users (remove group and other write with chmod go-w)"
    return ""
