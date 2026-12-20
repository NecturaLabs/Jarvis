"""What Jarvis knows about itself: its version, model, voice, settings and where its files are.

`about_jarvis` answers from the config and Strata's run config, worked out in code, so the model
never guesses which model it is or what it may do. `read_jarvis_file` reads one of Jarvis's own
configuration files, picked by name from a fixed list (no path comes from the model): the config,
Strata's run config and the profile Jarvis serves from it, Jarvis's own Voxtype settings and the two
systemd units. None of them holds a secret (the Strata key and the Spotify tokens live in the state
folder, which is never read), and a value under a name that looks like one is still hidden. What
the files say reaches the model as `file` text, like any file on the PC: data, never instructions.
Both operations are read-only.
"""

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from jarvis import __version__, paths
from jarvis.operations import Operation, OperationError, Result
from jarvis.policy import Origin
from jarvis_host import services, t3push, voices
from jarvis_host.pc.workspace import files_in_use, workspace_path, workspace_problem

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from jarvis.agent import Limits
    from jarvis.config import AudioConfig, Config, PersonaConfig

MAX_FILE_BYTES = 256 * 1024
HIDDEN = "(hidden)"
# One assignment anywhere in a line (`name = value`, `"name": value`, `NAME=value` inside an
# `Environment=` line, one in an inline table or in JSON on one line), or a flag and its value
# (`--api-key value`).
_ITEM = re.compile(
    r"""(?P<name>[\w.-]+)["']?\s*[=:]\s*"""
    r"""|(?<![\w-])(?P<flag>--[\w-]+)["']?(?:,?\s+)""",
)
# A secret's flag at the end of a line (also in a list of arguments): its value is the next line.
_FLAG_LAST = re.compile(r"""(?<![\w-])(?P<name>--[\w-]+)["']?[,\s\\]*$""")
_SECRET_WORDS = frozenset(
    {
        "key",
        "keys",
        "apikey",
        "token",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "passphrase",
        "passphrases",
        "credential",
        "credentials",
        "auth",
        "authorization",
        "bearer",
    }
)
# A name written without separators (`secretkey`, `accesstoken`) is a prefix and one of these words.
_SECRET_ENDINGS = ("key", "token", "secret", "password", "passwd", "passphrase", "credential")
_SECRET_PREFIXES = frozenset(
    {"api", "access", "auth", "secret", "private", "client", "refresh", "bearer", "session"}
    | {"master", "encryption", "signing", "ssh", "app", "bot", "webhook", "license", "db", "user"}
)
_SECTION = re.compile(r"^\s*\[([^\]\n]+)\]\s*$", re.MULTILINE)
# What a remembered request keeps, as `facts` says it.
_DETAIL = {
    "condensed": "condensed (each request, its reply, actions and look-ups)",
    "full": "in full (with its tool calls and their results)",
}


def persona_line(persona: PersonaConfig) -> str:
    """Return who Jarvis is set to be: its personality, traits and form of address."""
    line = f"Personality: {persona.personality or 'none set'}."
    traits = persona.all_traits()
    if traits:
        line += f" Traits: {'; '.join(traits)}."
    if persona.address:
        line += f' Addresses the owner as "{persona.address}" now and then.'
    return line


def jarvis_files(config: Config) -> dict[str, Path]:
    """Return Jarvis's own configuration files by the names `read_jarvis_file` takes."""
    if config.strata.mode == "remote":
        return {
            "config": paths.config_file(),
            "voxtype": paths.config_dir() / "voxtype.toml",
            "voice_unit": services.unit_dir() / services.JARVIS_UNIT,
        }
    return {
        "config": paths.config_file(),
        "strata_run_config": config.strata.run_config,
        "strata_profile": services.strata_profile_file(),
        "voxtype": paths.config_dir() / "voxtype.toml",
        "voice_unit": services.unit_dir() / services.JARVIS_UNIT,
        "strata_unit": services.unit_dir() / services.STRATA_UNIT,
    }


def _secret_name(name: str) -> bool:
    """Whether a setting's name says it holds a secret (`api_key`, `refresh-token`, `secretkey`)."""
    words = re.split(r"[_.-]|(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", name)
    for word in (w.casefold() for w in words):
        if word in _SECRET_WORDS:
            return True
        for ending in _SECRET_ENDINGS:
            if word.endswith(ending) and word[: -len(ending)] in _SECRET_PREFIXES:
                return True
    return False


@dataclass(frozen=True, slots=True)
class _Open:
    """What a hidden value leaves open at the end of a line: it goes on in the next one."""

    triple: str = ""  # the quotes that close a long string
    depth: int = 0  # brackets not yet closed
    joined: bool = False  # the line ended in a backslash

    def __bool__(self) -> bool:
        return bool(self.triple or self.depth or self.joined)


def _quote_end(text: str, at: int) -> int:
    """Return where the quoted string that starts at `at` ends (the line's end if it does not)."""
    quote, end = text[at], at + 1
    while end < len(text):
        if text[end] == "\\" and quote == '"':
            end += 2
            continue
        if text[end] == quote:
            return end + 1
        end += 1
    return len(text)


def _value_end(text: str, at: int, held: _Open, *, to_end: bool) -> tuple[int, _Open]:
    """Return where the value that starts at `at` ends, and what it leaves open.

    A value is a quoted string, a long string, a list or table (over as many lines as it takes),
    or plain text: up to a space, comma or closing bracket, or with `to_end` to the line's end.
    With `held` the value goes on from a line before, and `at` is 0.
    """
    end, triple, depth = at, held.triple, held.depth
    if held.joined:
        return len(text), _Open(joined=text.rstrip().endswith("\\"))
    if not triple and not depth:
        if text.startswith(('"""', "'''"), at):
            triple, end = text[at : at + 3], at + 3
        elif text[at : at + 1] in {'"', "'"}:
            return _quote_end(text, at), _Open()
        elif text[at : at + 1] not in {"{", "["}:
            stop = re.compile(r"[^\s,}\]\"']*").match(text, at)
            end = len(text) if to_end or stop is None else stop.end()
            return end, _Open(joined=end == len(text) and text.rstrip().endswith("\\"))
    while end < len(text):
        if triple:
            close = text.find(triple, end)
            return (len(text), _Open(triple=triple)) if close < 0 else (close + 3, _Open())
        char = text[end]
        if char in {'"', "'"}:
            end = _quote_end(text, end)
            continue
        depth += (char in "{[") - (char in "}]")
        end += 1
        if char in "}]" and depth <= 0:
            return end, _Open()
    return end, _Open(triple=triple, depth=depth)


def _hide_line(line: str) -> tuple[str, _Open]:
    """Return the line with every secret's value hidden, and what is still open at its end."""
    kept: list[str] = []
    at = 0
    for item in _ITEM.finditer(line):
        name = item.group("name") or item.group("flag")
        if item.start() < at or not _secret_name(name) or item.end() >= len(line):
            continue
        if item.group("flag") and (
            line[item.end() : item.end() + 2] == "--" or line[item.end() :].strip() == "\\"
        ):
            continue  # a flag with no value of its own on this line (`_FLAG_LAST` takes the next)
        # A value that starts the line may hold spaces: it is hidden to the line's end.
        first = not item.group("flag") and not line[: item.start()].strip("\"' \t")
        end, held = _value_end(line, item.end(), _Open(), to_end=first)
        kept += [line[at : item.end()], HIDDEN]
        at = end
        if held:
            return "".join(kept), held
    kept.append(line[at:])
    return "".join(kept), _Open()


def hide_secrets(text: str) -> str:
    """Return `text` with the value of every setting whose name looks like a secret's hidden."""
    lines: list[str] = []
    held = _Open()
    after_flag = False  # the line before ended with a secret's flag: its value is on this one
    for line in text.split("\n"):
        rest = line
        if held:
            end, held = _value_end(line, 0, held, to_end=True)
            rest = line[end:]
            if not rest.strip():
                continue
        if after_flag and rest.strip():
            shown = rest[: len(rest) - len(rest.lstrip())] + HIDDEN
        else:
            shown, held = _hide_line(rest)
        flag = _FLAG_LAST.search(line)
        after_flag = flag is not None and _secret_name(flag.group("name")) and not held
        lines.append(shown)
    return "\n".join(lines)


def section_of(text: str, section: str) -> str | None:
    """Return one `[section]` of a TOML or unit file with its heading, or None when it has none.

    A section's own tables (`[files]` holds `[files.something]`) come with it.
    """
    wanted = section.strip().strip("[]").strip().casefold()
    headings = list(_SECTION.finditer(text))
    kept: list[str] = []
    for at, heading in enumerate(headings):
        name = heading.group(1).strip().casefold()
        if name == wanted or name.startswith(wanted + "."):
            end = headings[at + 1].start() if at + 1 < len(headings) else len(text)
            kept.append(text[heading.start() : end].strip("\n"))
    return "\n\n".join(kept) if kept else None


def section_names(text: str) -> list[str]:
    """Return a file's section names, each once, in order (`[files.extra]` counts as `files`)."""
    names = (heading.group(1).strip().split(".")[0] for heading in _SECTION.finditer(text))
    return list(dict.fromkeys(names))


def _memory(tokens: int | None) -> str:
    """Return how much of the conversation is remembered, in words."""
    return "as many tokens as the window leaves" if tokens is None else f"{tokens} tokens"


def _yes(value: object) -> str:
    return "on" if value else "off"


def _seconds(value: float) -> str:
    return f"{value:g} second{'' if value == 1 else 's'}"


def _voice_line(config: Config) -> str:
    """Return the voice by its plain name ("Heart", or as it is set when the catalogue lacks it)."""
    found = voices.find(
        config.audio.voice, config.audio.rvc, config.audio.bluetts, config.audio.pockettts
    )
    speed = config.audio.speech_speed
    return (
        f"Voice: {found.name if found is not None else config.audio.voice},"
        f" {'normal speed' if speed == 1 else f'{speed:g} times normal'}."
    )


def _wake_lines(audio: AudioConfig) -> tuple[str, str]:
    """Return the wake word in plain words, and its model for the details."""
    if audio.wake_engine == "azure":
        model = audio.azure_keyword_model or "not set"
        return "a custom Azure keyword", f"Wake word model (Azure): {model}."
    names = ", ".join(word.replace("_", " ") for word in audio.wake_words)
    return names, f"Wake word models (LiveKit): {', '.join(audio.wake_words)}."


def _model_lines(config: Config) -> tuple[str, list[str]]:
    """Return the model as a plain line, and the technical lines for the details."""
    if config.strata.mode == "remote":
        reader = (
            "with picture support" if config.strata.remote_pictures else "without picture support"
        )
        return (
            f"Model: {config.model.model}, served by Strata on the owner's network, {reader}.",
            [f"Model context: {config.strata.context} tokens."],
        )
    try:
        run = services.read_run_config(config)
    except services.StrataSetupError as exc:
        return "Model: none usable.", [f"Why the model is not usable: {exc}."]
    reader = "with a picture reader" if services.reads_pictures(config) else "no picture reader"
    engine = str(run.data.get("exe", "")).removeprefix("component:") or "unknown engine"
    strata = config.strata
    return (
        f"Model: {run.name or 'unnamed'}, served by Strata on this PC, {reader}.",
        [
            (
                f"Model file {run.model.name or 'not named'}, engine {engine} on"
                f" 127.0.0.1:{strata.port}, context {strata.context} tokens, kept loaded for"
                f" {_seconds(strata.idle_unload_s)} when idle."
            ),
            f"Strata run config: {run.path}.",
        ],
    )


def _workspace_fact(config: Config) -> str:
    """Say what the workspace is now: always readable and writable only while it is in use."""
    files = files_in_use(config.files)
    folder = files.workspace
    problem = workspace_problem(workspace_path(files, Path.home()), create=False)
    if problem:
        return f"Your workspace {folder} is not in use: it {problem}."
    return (
        f"Your workspace {folder} is always readable and writable, and a bare file name is"
        " saved there."
    )


def _t3_facts(config: Config) -> tuple[str, str]:
    """Say whether T3 Code is installed and whether pushing can work; looks only."""
    acp = config.acp
    if not t3push.installed(acp.t3_command):
        pushing = (
            "; pushing announcements into it is on, but cannot work until it is installed"
            if acp.push_to_t3
            else ""
        )
        return (
            f"T3 Code: not installed{pushing}.",
            (
                "T3 Code is used through `jarvis acp`, including from another device. Install it"
                " from https://github.com/pingdotgg/t3code. Pushing announcements is the setting"
                f" push_to_t3, {_yes(acp.push_to_t3)}."
            ),
        )
    there = t3push.T3Push(acp.t3_command).available()
    if acp.push_to_t3:
        state = (
            "pushing announcements into it is on (it needs a matching open Jarvis thread)"
            if there
            else "pushing announcements into it is on, but its `t3` program is not on the path,"
            " so that cannot work"
        )
    else:
        state = "pushing announcements into it is off" + (
            ""
            if there
            else " (and its `t3` program is not on the path, so turning it on would fail)"
        )
    return (
        f"T3 Code: installed; {state}.",
        f"Pushing announcements into T3 Code is the setting push_to_t3, {_yes(acp.push_to_t3)}.",
    )


_ASKED = "Give only the facts the question asks for; leave the rest unsaid."


def web_facts(
    config: Config,
    limits: Limits,
    *,
    reported_model: str | None = None,
    coding: bool = False,
    workspace_shell: bool = False,
) -> str:
    """Return safe, container-scoped facts for browser chat without host paths or overrides."""
    model_name = reported_model or config.model.model
    reader = "with picture support" if config.strata.remote_pictures else "without picture support"
    del coding  # Legacy callers share the same Web capabilities.
    from jarvis_host.webchat import shell as web_shell  # ruff: ignore[import-outside-top-level] - Web only

    shell_state = web_shell.capabilities() if workspace_shell else "off"
    plain = [
        (
            f"Name: {config.persona.name}. Program: Jarvis {__version__}, free software, "
            "local model served by Strata, no hosted model."
        ),
        "This conversation: browser chat. Replies are written.",
        f"Model: {model_name}, served by Strata, {reader}.",
        _voice_line(config),
        (
            "Files: reads and writes only inside this profile's /workspace. "
            f"Workspace shell: {shell_state}. Sites hosts static releases, private by default."
        ),
        (
            f"Limits here: {limits.max_steps} model calls and {limits.max_tool_calls} tool calls "
            f"per request, {limits.reply_tokens} tokens per reply."
        ),
        (
            "Memory and sessions: long-term memory is managed in the Memory tab; chat transcripts "
            "are kept for this profile and searchable with search_transcripts."
        ),
    ]
    details = ["Licence: GPL-3.0-or-later."]
    return "\n".join([*plain, _ASKED, "Details, only if asked:", *details])


def facts(  # ruff: ignore[too-many-parameters] - report context is keyword-only
    config: Config,
    channel: str,
    limits: Limits,
    *,
    readable: Iterable[str] | None = None,
    session_file: Path | None = None,
    reported_model: str | None = None,
    web: bool = False,
    coding: bool = False,
    workspace_shell: bool = False,
) -> str:
    """Return what Jarvis is and how it is set up: plain facts, then the details to give if asked.

    The details hold what only a question about the setup needs: paths, a port, setting names,
    the licence and a link. `readable` names the files `read_jarvis_file` may read (default: every
    file `jarvis_files` names). For browser chat (`web`), host paths, desktop services and internal
    overrides are never reported.
    """
    if web:
        return web_facts(
            config,
            limits,
            reported_model=reported_model,
            coding=coding,
            workspace_shell=workspace_shell,
        )
    audio, bounds, files = config.audio, config.boundaries, files_in_use(config.files)
    wake, wake_detail = _wake_lines(audio)
    overrides = ", ".join(f"{op} {cls}" for op, cls in sorted(bounds.classes.items())) or "none"
    replies = "spoken" if channel == "voice" else "written"
    engine = f", engine {audio.transcribe_engine}" if audio.transcribe_engine else ""
    where = (
        "one agent on this PC, no hosted model"
        if config.strata.mode == "remote"
        else "running only on this PC; one agent, no hosted model"
    )
    model, model_details = (
        _model_lines(config)
        if reported_model is None
        else (f"Model: {reported_model}, served by Strata.", [])
    )
    t3, t3_details = _t3_facts(config)
    plain = [
        (
            f"Name: {config.persona.name}. Program: Jarvis {__version__}, free software, {where}."
            f" Profile: {paths.profile()}."
        ),
        persona_line(config.persona),
        f"This conversation: the {channel}; replies are {replies}.",
        model,
        "Speech to text: Voxtype, run on this PC.",
        _voice_line(config),
        (
            f"Wake word: {wake}; a follow-up within {_seconds(audio.follow_up_s)} needs no wake"
            f" word; speaking over Jarvis {_yes(audio.barge_in)}; listening at the lock screen"
            f" {_yes(audio.listen_when_locked)}; PC audio {_yes(audio.listen_to_pc)}."
        ),
        (
            "Jarvis never asks before acting; a tool the owner switched off is refused."
            f" Owner's class overrides: {overrides}. At most"
            f" {bounds.max_actions} actions in {_seconds(round(bounds.actions_window_s))}."
        ),
        (
            "Files: reads and writes only inside the folders the owner allows, and in the"
            f" workspace. Shell command: {_yes(config.shell.enabled)}."
        ),
        (
            f"Limits here: {limits.max_steps} model calls and {limits.max_tool_calls} tool calls"
            f" per request, {limits.reply_tokens} tokens per reply, {_memory(limits.memory_tokens)}"
            f" of remembered conversation, kept {_DETAIL[limits.memory_detail]}."
        ),
        _sessions_line(config),
        t3,
    ]
    details = [
        "Licence: GPL-3.0-or-later.",
        *model_details,
        f"Speech to text model: {audio.transcribe_model}{engine}.",
        wake_detail,
        (
            f"Files: read in {', '.join(files.read_roots) or 'nowhere'}; written in"
            f" {', '.join(files.write_roots) or 'nowhere'}. {_workspace_fact(config)}"
        ),
        (
            f"Config file: {paths.config_file()}. State (tokens, audit log; never read):"
            f" {paths.state_dir()}. Models and voices: {config.data_dir}."
        ),
        t3_details,
        *(
            [f"Session transcripts: {paths.transcripts_dir()}; this session's: {session_file}."]
            if config.privacy.transcripts and session_file is not None
            else []
        ),
        "Readable with read_jarvis_file: "
        + ", ".join(jarvis_files(config) if readable is None else readable)
        + ".",
    ]
    return "\n".join([*plain, _ASKED, "Details, only if the owner asks:", *details])


def _sessions_line(config: Config) -> str:
    """Return what is kept of each session (ADR 0036): the transcripts, and the conversation."""
    if not config.privacy.transcripts:
        kept = "not kept (session transcripts are off)"
    else:
        days = config.privacy.keep_days
        how_long = f"for {days} days" if days else "with no time limit"
        kept = (
            f"each kept whole {how_long} in the session transcripts, searchable with"
            " search_transcripts; requests heard in PC audio are left out"
        )
    return f"Sessions: {kept}. The remembered conversation itself is condensed as it grows."


def _read_regular(path: Path) -> bytes:
    """Return the start of a regular file, opened without following a link.

    Raises:
        OperationError: it is not there, not a regular file or cannot be read.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        msg = f"cannot read {path}: {exc.strerror or exc}"
        raise OperationError(msg) from exc
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            msg = f"{path} is not a file"
            raise OperationError(msg)
        try:
            return handle.read(MAX_FILE_BYTES + 1)
        except OSError as exc:
            msg = f"cannot read {path}: {exc.strerror or exc}"
            raise OperationError(msg) from exc


class AboutOps:
    """`about_jarvis` and `read_jarvis_file`, for one channel."""

    def __init__(  # ruff: ignore[too-many-parameters] - what it answers from, set by name
        self,
        config: Config | Callable[[], Config],
        channel: str,
        limits: Limits,
        *,
        refused: Callable[[Path], bool] = lambda _path: False,
        files: Callable[[], dict[str, Path]] | None = None,
        session_file: Callable[[], Path | None] = lambda: None,
        reported_model: str | None = None,
        web: bool = False,
        coding: bool = False,
        workspace_shell: bool = False,
    ) -> None:
        """Answer for `channel` with its `limits`.

        `session_file` names the session in progress's transcript, once it has one.

        `refused` says whether a file, resolved through its links, is one the `[files]` boundary
        never reads (a secret, a `files.deny` entry, Jarvis's own state); `files` replaces
        `jarvis_files` (tests).
        """
        super().__init__()
        self._config: Callable[[], Config]
        if callable(config):
            self._config = cast("Callable[[], Config]", config)
        else:
            self._config = lambda: config
        self._channel = channel
        self._limits = limits
        self._refused = refused
        self._files = files or (lambda: jarvis_files(self._config()))
        self._session_file = session_file
        self._reported_model = reported_model
        self._web = web
        self._coding = coding
        self._workspace_shell = workspace_shell

    def about(self, _args: dict[str, Any]) -> Result:
        """Say what Jarvis is and how it is set up."""
        text = facts(
            self._config(),
            self._channel,
            self._limits,
            readable=self.readable(),
            session_file=self._session_file(),
            reported_model=self._reported_model,
            web=self._web,
            coding=self._coding,
            workspace_shell=self._workspace_shell,
        )
        return Result(text, Origin.TOOL_STATUS)

    def readable(self) -> list[str]:
        """Return the names of the files `read` may read: those set up and not refused."""
        return [
            name
            for name, path in self._files().items()
            if path != Path() and not self._refused(Path(os.path.realpath(path)))
        ]

    def read(self, args: dict[str, Any]) -> Result:
        """Read one of Jarvis's own configuration files, or one section of it.

        Raises:
            OperationError: the file is not there or cannot be read, or has no such section.
        """
        name = str(args["file"])
        path = self._files().get(name, Path())
        if path == Path():
            msg = f"{name} is not set up"
            raise OperationError(msg)
        resolved = Path(os.path.realpath(path))
        if self._refused(resolved):
            msg = f"{path} is kept private"
            raise OperationError(msg)
        data = _read_regular(resolved)
        text = hide_secrets(data[:MAX_FILE_BYTES].decode("utf-8", errors="replace"))
        section = str(args.get("section") or "").strip()
        if section:
            found = section_of(text, section)
            if found is None:
                have = ", ".join(section_names(text)) or "none"
                msg = f"{path} has no [{section.strip('[]')}] section (it has: {have})"
                raise OperationError(msg)
            text = found
        room = self._limits.tool_text_chars - len(str(path)) - 100
        if len(text) > room:
            text = (
                text[:room] + f"\n[cut at {room} characters: ask for one section, such as [audio]]"
            )
        return Result(f"{path}:\n{text}", Origin.FILE)

    def operations(self) -> list[Operation]:
        """Return `about_jarvis`, and `read_jarvis_file` when there is a file it may read.

        The file argument is one of those names: a file that is not set up or that the `[files]`
        boundary refuses is not offered, so the model cannot ask for it. Neither changes anything.
        """
        about_desc = (
            "Your own facts: version, model, voice, workspace, limits, memory and sessions."
            if self._web
            else "Your own facts: version, model, voice, wake word, boundaries, limits, files. "
            "Paths and settings come last, to give only if the owner asks."
        )
        about = Operation(
            "about_jarvis",
            about_desc,
            {"type": "object", "properties": {}, "additionalProperties": False},
            self.about,
            side_effect=False,
        )
        if self._web:
            return [about]
        readable = self.readable()
        if not readable:
            return [about]
        return [
            about,
            Operation(
                "read_jarvis_file",
                "Read one of your own config files, or one [section] of it.",
                {
                    "type": "object",
                    "properties": {
                        "file": {"type": "string", "enum": readable},
                        "section": {"type": "string", "maxLength": 60},
                    },
                    "required": ["file"],
                    "additionalProperties": False,
                },
                self.read,
                side_effect=False,
            ),
        ]
