"""Plugins in the Claude Code marketplace format: Jarvis reads their skills and nothing else.

A marketplace is a Git repository with `.claude-plugin/marketplace.json` naming its plugins and
where each lives (a folder in the same repository, a GitHub repository or an https address). A
plugin's `skills/<name>/SKILL.md` files are the only part Jarvis uses. Its hooks, commands, agents,
MCP servers, scripts and settings are never read and never run (docs/adr/0027).

The repositories live in Jarvis's own folder, `<data_dir>/plugins/`: `marketplaces/<host--owner--
repo>/` for each marketplace and `sources/<...>/` for a plugin that lives in another repository.
Jarvis never reads any other agent's plugins or settings. `pluginsync.py` fetches and updates them;
this module only reads what is there, once per process like the owner's skills, so the prompt and
`read_skill` agree. Each skill is `plugin:skill`; a name that plugins of two enabled marketplaces
share is read from neither, since `always_on` and `hide` name a skill without its marketplace. A
skill named under `always_on` for a channel has its text in that channel's instructions on every
request; the others are listed and read when needed. Plugin text is the owner's choice of
third-party instructions: it guides the model and never widens what an operation may do, since
every boundary is in code before an operation runs.

Only regular files and folders of the owner's are read, opened without following a link, within
the size limits below. `jarvisctl doctor` says what was left out and why.
"""

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast
from urllib.parse import urlsplit

from jarvis import config, contract, paths
from jarvis_host.skills import (
    FILE_SAID,
    Skill,
    cut_at_word,
    shown_name,
    third_party,
    tool_names,
)

if TYPE_CHECKING:
    from collections.abc import Generator

PLUGINS_DIR = "plugins"
MARKETPLACE_FILE = (".claude-plugin", "marketplace.json")
SKILL_FILE = "SKILL.md"
# The files the loader reads for a skill, as a Git path filter and as a test of one path: every
# `skills/<name>/SKILL.md` of a repository, at its top or inside a plugin's folder.
SKILL_PATHSPEC = f":(glob)**/skills/*/{SKILL_FILE}"
_SKILL_PATH = re.compile(rf"(?:.*/)?skills/[^/]+/{re.escape(SKILL_FILE)}")
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_RELATIVE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_FRONT = re.compile(r"\A---\n(?P<head>.*?)\n---[ \t]*(?:\n(?P<body>.*))?\Z", re.DOTALL)
_KEY = re.compile(r"^(?P<key>[A-Za-z][A-Za-z0-9_-]*):[ \t]*(?P<value>.*)$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_BLOCK = re.compile(r"[>|][+-]?")

_LIMITS: Final[dict[str, int]] = contract.SKILLS["limits"]["plugins"]
_SAID: Final[dict[str, str]] = contract.SKILLS["said"]["plugins"]
MAX_JSON_BYTES: Final = _LIMITS["marketplace_bytes"]  # a marketplace file
MAX_ENTRIES: Final = _LIMITS["entries"]  # plugins read from one marketplace
MAX_SKILL_BYTES: Final = _LIMITS["bytes"]  # one SKILL.md, read whole as one tool result
MAX_SKILLS_PER_PLUGIN: Final = _LIMITS["of_one"]
MAX_PLUGIN_SKILLS: Final = _LIMITS["count"]  # all plugins together
MAX_DESCRIPTION_CHARS: Final = _LIMITS["description"]  # one skill's line in the prompt
# Of a description read, before it is cut for the prompt.
MAX_DESCRIPTION_SOURCE: Final = _LIMITS["description_read"]
MAX_DESCRIPTIONS_CHARS: Final = _LIMITS["descriptions"]  # all plugin skills' lines together
MAX_ALWAYS_ON_BYTES: Final = _LIMITS["always_on_bytes"]  # one always-on skill's body
# One channel's always-on bodies together.
MAX_ALWAYS_ON_TOTAL_BYTES: Final = _LIMITS["always_on_total_bytes"]
MAX_NOTES = 20  # the most problems `jarvisctl doctor` names
MAX_DIR_NAME: Final = _LIMITS["folder_name"]
DIGEST_CHARS: Final = _LIMITS["digest"]
MIN_QUOTED = 2  # the two quotes of an empty value
# What a plugin may hold that Jarvis never uses; `jarvisctl plugins list` says which are there.
IGNORED = (
    "hooks",
    "commands",
    "agents",
    "scripts",
    "output-styles",
    ".mcp.json",
    "mcp.json",
    ".lsp.json",
    "settings.json",
)
CHANNELS = ("chat", "voice", "coding")  # coding: the chat and T3 Code in coding mode


class MarketplaceError(ValueError):
    """A marketplace file Jarvis cannot use."""


@dataclass(frozen=True, slots=True)
class Source:
    """Where a plugin lives: a Git address to clone, or a folder of its marketplace."""

    url: str = ""
    path: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Entry:
    """One plugin a marketplace lists."""

    name: str
    description: str
    source: Source


@dataclass(frozen=True, slots=True)
class Marketplace:
    """A marketplace file read: its name, its usable plugins and why any entry was refused."""

    name: str
    entries: tuple[Entry, ...]
    refused: tuple[str, ...] = ()

    def entry(self, name: str) -> Entry | None:
        """Return the plugin called `name`, if the marketplace lists it."""
        return next((entry for entry in self.entries if entry.name == name), None)


def is_skill_file(path: str) -> bool:
    """Return whether the repository path `path` is a file whose text becomes a plugin skill."""
    return _SKILL_PATH.fullmatch(path) is not None


def tidy(text: str, limit: int) -> str:
    """Return `text` on one line, without control characters, cut to `limit` characters."""
    one = " ".join(_CONTROL.sub(" ", text).split())
    return one if len(one) <= limit else one[: limit - 1].rstrip() + "…"


def dir_name(url: str) -> str:
    """Return the folder name for a Git address: readable, and never the same for two addresses.

    It is the host and path made safe as one path component, then a short digest of the address
    (host in lower case), so `a/b--c` and `a--b/c` do not share a folder.
    """
    parts = urlsplit(url)
    full = f"{(parts.hostname or '').lower()}{parts.path}"
    flat = re.sub(r"[^A-Za-z0-9._-]+", "-", full.strip("/")).strip(".-") or "source"
    digest = hashlib.sha256(full.encode()).hexdigest()[:DIGEST_CHARS]
    return f"{flat[: MAX_DIR_NAME - DIGEST_CHARS - 1]}-{digest}"


def address(spec: str) -> str:
    """Return the https address of a marketplace or plugin source given as `owner/repo` or a URL.

    One that is neither (see `config.marketplace_url`) raises `ValueError`.
    """
    return config.marketplace_url(spec).removesuffix("/")


def marketplace_parts(spec: str) -> tuple[str, str]:
    """Return a marketplace's folder under the plugins folder, as path components."""
    return ("marketplaces", dir_name(address(spec)))


def plugin_parts(spec: str, source: Source) -> tuple[str, ...]:
    """Return a plugin's folder under the plugins folder, as path components."""
    if source.url:
        return ("sources", dir_name(source.url))
    return (*marketplace_parts(spec), *source.path)


def plugins_root(data_dir: Path) -> Path:
    """Return the folder Jarvis keeps its plugins in."""
    return data_dir / PLUGINS_DIR


@contextmanager
def descend(start: int, *parts: str) -> Generator[int]:
    """Open the folder `parts` below the open folder `start` and yield its descriptor.

    No link is followed, and each folder must be the owner's and writable by nobody else. A part
    that is missing raises `FileNotFoundError`; one that is a link, not a folder or not the
    owner's, `ValueError`. `start` stays open.
    """
    fd = start
    owned = False
    try:
        for part in parts:
            following = _open_dir(fd, part)
            if owned:
                os.close(fd)
            fd, owned = following, True
        yield fd
    finally:
        if owned:
            os.close(fd)


@contextmanager
def open_tree(root: Path, *parts: str) -> Generator[int]:
    """Open the plugins folder `root` and the folder `parts` below it, as `descend` does.

    A link higher up than `root` is followed, as for the owner's config folder; `root` itself
    is held to the same rules as the folders below it.
    """
    start = _open_dir(None, root)
    try:
        with descend(start, *parts) as fd:
            yield fd
    finally:
        os.close(start)


def _yours_alone(info: os.stat_result) -> bool:
    """Return whether a folder or file is the owner's and writable by nobody else."""
    return info.st_uid == os.getuid() and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _open_dir(parent: int | None, name: str | Path) -> int:
    """Open one folder without following a link.

    Raises:
        FileNotFoundError: it is not there.
        ValueError: it is a link, is not a folder, is not yours alone or cannot be opened.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(name, flags, dir_fd=parent)
    except FileNotFoundError:
        raise
    except OSError as error:
        if error.errno == errno.ELOOP:
            msg = _SAID["folder_link"].format(name=name)
        elif error.errno == errno.ENOTDIR:
            msg = _SAID["folder_kind"].format(name=name)
        else:
            msg = _SAID["folder_unopened"].format(name=name, why=error.strerror)
        raise ValueError(msg) from error
    if not _yours_alone(os.fstat(fd)):
        os.close(fd)
        raise ValueError(_SAID["folder_shared"].format(name=name))
    return fd


def read_file(folder: int, name: str, limit: int) -> str:
    """Return a file's text, read without following a link.

    Raises:
        FileNotFoundError: it is not there.
        ValueError: it is not a regular file of the owner's, is writable by others, is bigger
            than `limit` bytes or is not UTF-8 text.
    """
    try:
        fd = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC,
            dir_fd=folder,
        )
    except FileNotFoundError:
        raise
    except OSError as error:
        msg = FILE_SAID["link" if error.errno == errno.ELOOP else "unreadable"]
        raise ValueError(msg) from error
    too_large = FILE_SAID["large"].format(limit=limit)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(FILE_SAID["kind"])
        if not _yours_alone(info):
            raise ValueError(_SAID["shared"])
        if info.st_size > limit:
            raise ValueError(too_large)
        data = os.read(fd, limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise ValueError(too_large)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(FILE_SAID["text"]) from error


def _source(raw: object) -> Source:
    """Return where a plugin entry says the plugin lives.

    Raises:
        ValueError: the source is of a kind Jarvis does not use, or is not safe.
        TypeError: it is neither text nor an object.
    """
    if isinstance(raw, str):
        if raw != "." and not raw.startswith("./"):
            raise ValueError(_SAID["source_folder"])
        parts = tuple(part for part in raw.split("/")[1:] if part)
        if not all(_RELATIVE.fullmatch(part) and part not in {".", ".."} for part in parts):
            raise ValueError(_SAID["source_plain"])
        return Source(path=parts)
    if not isinstance(raw, dict):
        raise TypeError(_SAID["source_kind"])
    fields = cast("dict[str, Any]", raw)
    if "ref" in fields or "sha" in fields:
        raise ValueError(_SAID["source_pinned"])
    kind = fields.get("source")
    if kind == "github" and isinstance(fields.get("repo"), str):
        if not re.fullmatch(config.GITHUB_REPO.pattern, str(fields["repo"])):
            raise ValueError(_SAID["source_github"])
        return Source(url=address(str(fields["repo"])))
    if kind == "url" and isinstance(fields.get("url"), str):
        return Source(url=address(str(fields["url"])))
    raise ValueError(_SAID["source_other"])


def parse_marketplace(text: str) -> Marketplace:
    """Return the marketplace a `marketplace.json` describes.

    Raises:
        MarketplaceError: the file is not a marketplace Jarvis can use. A plugin entry that is not
            usable is listed in `refused` instead.
    """
    try:
        raw = cast("object", json.loads(text))
    except (ValueError, RecursionError) as error:  # the second: nested as deep as no reader goes
        raise MarketplaceError(_SAID["json"]) from error
    if not isinstance(raw, dict):
        raise MarketplaceError(_SAID["object"])
    top = cast("dict[str, Any]", raw)
    name = top.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise MarketplaceError(_SAID["name"])
    listed = top.get("plugins")
    if not isinstance(listed, list):
        raise MarketplaceError(_SAID["list"])
    entries: list[Entry] = []
    refused: list[str] = []
    for item in cast("list[object]", listed)[:MAX_ENTRIES]:
        fields = cast("dict[str, Any]", item) if isinstance(item, dict) else {}
        called = fields.get("name")
        if not isinstance(called, str) or not NAME.fullmatch(called):
            refused.append(_SAID["entry_name"])
            continue
        if any(entry.name == called for entry in entries):
            refused.append(f"{called}: {_SAID['entry_twice']}")
            continue
        try:
            source = _source(fields.get("source"))
        except (TypeError, ValueError) as error:
            refused.append(f"{called}: {error}")
            continue
        described = fields.get("description")
        entries.append(
            Entry(called, tidy(described, 200) if isinstance(described, str) else "", source)
        )
    if len(cast("list[object]", listed)) > MAX_ENTRIES:
        refused.append(_SAID["entries"].format(limit=MAX_ENTRIES))
    return Marketplace(name, tuple(entries), tuple(refused))


def _marketplace_in(folder: int) -> Marketplace:
    """Return the marketplace in the open folder.

    Raises:
        MarketplaceError: the file cannot be used.
    """
    try:
        with descend(folder, MARKETPLACE_FILE[0]) as inner:
            return parse_marketplace(read_file(inner, MARKETPLACE_FILE[1], MAX_JSON_BYTES))
    except MarketplaceError:
        raise
    except ValueError as error:
        raise MarketplaceError(str(error)) from error


def read_marketplace_at(root: Path, *parts: str) -> Marketplace:
    """Return the marketplace in the folder `parts` below `root`.

    Raises:
        MarketplaceError: the file cannot be used. A missing folder or file is the
            `FileNotFoundError` it raises.
    """
    try:
        with open_tree(root, *parts) as folder:
            return _marketplace_in(folder)
    except MarketplaceError:
        raise
    except ValueError as error:
        raise MarketplaceError(str(error)) from error


def read_marketplace(root: Path, spec: str) -> Marketplace:
    """Return the marketplace downloaded for `spec` under the plugins folder `root`.

    One that is not downloaded raises `FileNotFoundError`; a file that cannot be used,
    `MarketplaceError`.
    """
    return read_marketplace_at(root, *marketplace_parts(spec))


def ignored_parts(root: Path, parts: tuple[str, ...]) -> list[str]:
    """Return the parts of a plugin Jarvis never uses that it holds (`IGNORED`)."""
    try:
        with open_tree(root, *parts) as folder:
            held = set(os.listdir(folder))  # ruff: ignore[os-listdir] - a folder opened without a link
    except OSError, ValueError:
        return []
    return [name for name in IGNORED if name in held]


def front_matter(text: str) -> tuple[dict[str, str], str] | None:
    """Return a skill file's front matter keys and its body, or None without a front matter.

    Reads what skills use: `key: value` lines, and a value given as a `>` or `|` block.
    """
    parts = _FRONT.match(text.removeprefix("﻿").replace("\r\n", "\n"))
    if parts is None:
        return None
    keys: dict[str, str] = {}
    lines = parts["head"].split("\n")
    index = 0
    while index < len(lines):
        found = _KEY.match(lines[index])
        index += 1
        if found is None:
            continue
        value = found["value"].strip()
        block: list[str] = []
        while index < len(lines) and (not lines[index].strip() or lines[index][0] in " \t"):
            block.append(lines[index].strip())
            index += 1
        if _BLOCK.fullmatch(value):
            value = ("\n" if value.startswith("|") else " ").join(block).strip()
        elif len(value) >= MIN_QUOTED and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        keys[found["key"]] = value
    return keys, parts["body"] or ""


@dataclass(frozen=True, slots=True)
class Loaded:
    """The plugin skills read, why anything was left out, and what each channel has always on."""

    skills: tuple[Skill, ...] = ()
    notes: tuple[str, ...] = ()
    sections: tuple[tuple[str, str], ...] = ()  # (skill, its text for the prompt) of each on
    active: tuple[tuple[str, tuple[str, ...]], ...] = ()  # each channel's always-on skills

    def always_on(self, channel: str) -> tuple[str, ...]:
        """Return the skills whose whole text is in `channel`'s instructions."""
        return next((ids for name, ids in self.active if name == channel), ())

    def text(self, channel: str) -> str:
        """Return what `channel`'s instructions gain: each always-on skill, headed by its name."""
        shown = dict(self.sections)
        return "".join(f"\n{shown[name]}" for name in self.always_on(channel))


def _skills_of(base: int, plugin: str) -> tuple[list[Skill], list[str]]:
    """Return the skills the open plugin folder holds and why any was left out."""
    found: list[Skill] = []
    try:
        with descend(base, "skills") as folder:
            names = sorted(os.listdir(folder))  # ruff: ignore[os-listdir] - opened without a link
            names = [name for name in names if not _plain_file(folder, name)]  # a README
            reasons = {
                name: _skill_into(folder, name, plugin, found)
                for name in names[:MAX_SKILLS_PER_PLUGIN]
            }
    except FileNotFoundError:
        return found, [f"{plugin}: {_SAID['no_folder']}"]
    except ValueError as error:
        return found, [f"{plugin}: {error}"]
    notes = [
        f"{plugin}:{shown_name(tidy(name, 40))}: {why}" for name, why in reasons.items() if why
    ]
    if len(names) > MAX_SKILLS_PER_PLUGIN:
        notes.append(f"{plugin}: {_SAID['of_one'].format(limit=MAX_SKILLS_PER_PLUGIN)}")
    return found, notes


def _plain_file(folder: int, name: str) -> bool:
    """Return whether `name` in the skills folder is a plain file, which is never a skill."""
    try:
        return stat.S_ISREG(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode)
    except OSError:
        return False  # left to _skill_into, which says why


def _skill_into(skills_fd: int, name: str, plugin: str, found: list[Skill]) -> str:
    """Add one skill folder's skill to `found`, or return why it was left out."""
    if not NAME.fullmatch(name):
        return _SAID["skill_name"]
    try:
        with descend(skills_fd, name) as folder:
            text = read_file(folder, SKILL_FILE, MAX_SKILL_BYTES)
    except FileNotFoundError:
        return _SAID["no_file"]
    except ValueError as error:
        return str(error)
    head = front_matter(text)
    description = head[0].get("description", "").strip() if head else ""
    if head is None or not description:
        return _SAID["front"]
    body = _CONTROL.sub("", head[1]).strip()
    if not body:
        return _SAID["no_body"]
    shown = cut_at_word(tidy(description, MAX_DESCRIPTION_SOURCE), MAX_DESCRIPTION_CHARS)
    needs = tool_names(head[0].get("requires", ""))
    found.append(Skill(f"{plugin}:{name}", shown, body + "\n", plugin=True, requires=needs))
    return ""


@dataclass(frozen=True, slots=True)
class _Market:
    """A downloaded marketplace: the setting that names it, what it lists, its open folder."""

    spec: str
    read: Marketplace
    folder: int


def _markets(
    settings: config.PluginsConfig, root: Path, notes: list[str], stack: ExitStack
) -> dict[str, _Market]:
    """Return each downloaded marketplace by its name, its folder held open on `stack`.

    Holding the folder open means a plugin's skills are read from the very copy its marketplace
    file was, even if an update replaces the folder meanwhile.
    """
    market: dict[str, _Market] = {}
    for spec in settings.marketplaces:
        try:
            folder = stack.enter_context(open_tree(root, *marketplace_parts(spec)))
            read = _marketplace_in(folder)
        except FileNotFoundError:
            notes.append(_SAID["marketplace_missing"].format(spec=spec))
        except ValueError as error:  # a marketplace that cannot be used is one such error
            notes.append(f"marketplace {spec}: {error}")
        else:
            if read.name in market:
                notes.append(_SAID["marketplace_taken"].format(spec=spec, name=read.name))
            else:
                market[read.name] = _Market(spec, read, folder)
            notes.extend(
                _SAID["marketplace_left_out"].format(name=read.name, why=why)
                for why in read.refused
            )
    return market


def _plugin_skills(
    root: Path, market: _Market, entry: Entry, stack: ExitStack
) -> tuple[list[Skill], list[str]]:
    """Return a plugin's skills, read from its own open folder, and the problems."""
    try:
        if entry.source.url:
            base = stack.enter_context(open_tree(root, "sources", dir_name(entry.source.url)))
        else:
            base = stack.enter_context(descend(market.folder, *entry.source.path))
    except FileNotFoundError:
        return [], [f"{entry.name}: {_SAID['missing']}"]
    except ValueError as error:
        return [], [f"{entry.name}: {error}"]
    return _skills_of(base, entry.name)


def recover_folders(root: Path) -> None:
    """Put back a plugin folder lost between the two renames of an update's swap.

    The old copy is kept beside as `.<name>.old` until the next update; when the folder it was
    swapped for is missing, it is renamed back, so a restart with no network still has it. The
    caller holds the plugins lock.
    """
    for kind in ("marketplaces", "sources"):
        base = root / kind
        if base.is_symlink() or not base.is_dir():
            continue
        for old in base.iterdir():
            name = old.name.removeprefix(".").removesuffix(".old")
            if old.name == f".{name}.old" and old.is_dir() and not old.is_symlink():
                with contextlib.suppress(OSError):
                    if not os.path.lexists(base / name):
                        old.rename(base / name)


def recover(data_dir: Path) -> None:
    """Run `recover_folders`, unless an update is running (it would be mid-swap)."""
    lock = paths.state_dir() / "plugins.lock"
    with contextlib.suppress(OSError):
        lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            recover_folders(plugins_root(data_dir))
        finally:
            os.close(fd)


def load(settings: config.PluginsConfig, data_dir: Path) -> Loaded:
    """Return the skills of every enabled plugin downloaded under `data_dir`, and the problems.

    A plugin is read from folders opened once, so an update that lands meanwhile cannot mix its
    old and new files.
    """
    root = plugins_root(data_dir)
    if settings.enabled:
        recover(data_dir)
    notes: list[str] = []
    gathered: list[tuple[str, Skill]] = []  # each skill with the marketplace it came from
    with ExitStack() as stack:
        market = _markets(settings, root, notes, stack) if settings.enabled else {}
        for ref in settings.enabled:
            name, _, called = ref.partition("@")
            if called not in market:
                notes.append(f"{ref}: {_SAID['not_added']}")
                continue
            entry = market[called].read.entry(name)
            if entry is None:
                why = _SAID["not_listed"].format(marketplace=called, name=name)
                notes.append(f"{ref}: {why}")
                continue
            got, why = _plugin_skills(root, market[called], entry, stack)
            notes.extend(why)
            gathered.extend((called, skill) for skill in got)
    found = _unshared(gathered, notes)
    return _arranged(settings, _within_limits(settings, found, notes), notes)


def _unshared(gathered: list[tuple[str, Skill]], notes: list[str]) -> list[Skill]:
    """Return the skills whose name only one marketplace's plugin has, noting the others.

    A skill is named `plugin:skill`, and `always_on` and `hide` name it so, with no marketplace:
    the same name in two enabled marketplaces would take the approval given to the other. Neither
    is read, so the owner enables the one meant.
    """
    sources: dict[str, set[str]] = {}
    for called, skill in gathered:
        sources.setdefault(skill.name, set()).add(called)
    for name, called in sources.items():
        if len(called) > 1:
            both = " and ".join(sorted(called))
            notes.append(_SAID["shared_name"].format(name=name, marketplaces=both))
    return [skill for _, skill in gathered if len(sources[skill.name]) == 1]


def _within_limits(
    settings: config.PluginsConfig, skills: list[Skill], notes: list[str]
) -> tuple[Skill, ...]:
    """Return the skills that fit the count and description limits, noting the rest."""
    found: list[Skill] = []
    room = MAX_DESCRIPTIONS_CHARS
    for skill in skills:
        if len(found) >= MAX_PLUGIN_SKILLS:
            notes.append(_SAID["count"].format(limit=MAX_PLUGIN_SKILLS))
            break
        hidden = skill.name in settings.hide
        if not hidden and len(skill.description) > room:
            why = _SAID["descriptions"].format(limit=MAX_DESCRIPTIONS_CHARS)
            notes.append(f"{skill.name}: {why}")
            continue
        found.append(skill)
        room -= 0 if hidden else len(skill.description)
    return tuple(found)


def _arranged(settings: config.PluginsConfig, found: tuple[Skill, ...], notes: list[str]) -> Loaded:
    """Decide each channel's always-on skills, within the size limits."""
    by_name = {skill.name: skill for skill in found}
    notes.extend(_SAID["hide"].format(name=name) for name in settings.hide if name not in by_name)
    sections: dict[str, str] = {}
    active: list[tuple[str, tuple[str, ...]]] = []
    for channel in CHANNELS:
        total = 0
        on: list[str] = []
        for name in cast("list[str]", getattr(settings.always_on, channel)):
            skill = by_name.get(name)
            if skill is None:
                notes.append(_SAID["always_on"].format(channel=channel, name=name))
                continue
            size = len(skill.body.encode())
            if size > MAX_ALWAYS_ON_BYTES:
                why = _SAID["too_long"]
                notes.append(
                    why.format(name=name, channel=channel, size=size, limit=MAX_ALWAYS_ON_BYTES)
                )
            elif total + size > MAX_ALWAYS_ON_TOTAL_BYTES:
                why = _SAID["too_much"]
                notes.append(
                    why.format(name=name, channel=channel, limit=MAX_ALWAYS_ON_TOTAL_BYTES)
                )
            else:
                total += size
                on.append(name)
                argument = settings.always_on_args.get(name, "")
                sections[name] = third_party(skill, argument)
        active.append((channel, tuple(on)))
    listed = tuple(skill for skill in found if skill.name not in settings.hide)
    return Loaded(listed, tuple(notes), tuple(sections.items()), tuple(active))


@cache
def _loaded_at(data_dir: str, settings: str) -> Loaded:
    return load(config.PluginsConfig.model_validate_json(settings), Path(data_dir))


def loaded(settings: config.PluginsConfig, data_dir: Path) -> Loaded:
    """Return `load`'s answer, read once per process and settings.

    Every prompt and `read_skill` of one process then agree; a new download counts from the next
    start of the voice service or chat window.
    """
    return _loaded_at(str(data_dir), settings.model_dump_json())


def doctor_notes(settings: config.PluginsConfig, data_dir: Path) -> list[str]:
    """Return `jarvisctl doctor`'s notes on the plugin skills: how many, and what was left out."""
    now = load(settings, data_dir)
    notes = [f"note plugin skills: {len(now.skills)} read from {plugins_root(data_dir)}"]
    if not now.skills:
        notes = []
    shown = [f"note plugin: {line}" for line in now.notes[:MAX_NOTES]]
    if len(now.notes) > MAX_NOTES:
        shown.append(
            f"note {len(now.notes) - MAX_NOTES} more plugin problems left out of this list"
        )
    return [*notes, *shown]
