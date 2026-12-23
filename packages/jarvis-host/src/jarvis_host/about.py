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
import string
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis import __version__, contract, paths
from jarvis.operations import Operation, OperationError, Result
from jarvis.policy import Origin
from jarvis.redact import redact
from jarvis_host import services, t3push, voices
from jarvis_host.pc.workspace import files_in_use, workspace_path, workspace_problem

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from jarvis.agent import Limits
    from jarvis.config import AudioConfig, Config, PersonaConfig

_FACTS: Final = contract.ABOUT
MAX_FILE_BYTES: Final[int] = _FACTS["file_bytes"]
HIDDEN: Final[str] = _FACTS["hidden"]
# One assignment anywhere in a line (`name = value`, `"name": value`, `NAME=value` inside an
# `Environment=` line, one in an inline table or in JSON on one line), or a flag and its value
# (`--api-key value`).
_ITEM = re.compile(
    r"""(?P<name>[\w.-]+)["']?\s*[=:]\s*"""
    r"""|(?<![\w-])(?P<flag>--[\w-]+)["']?(?:,?\s+)""",
)
# A secret's flag at the end of a line (also in a list of arguments): its value is the next line.
_FLAG_LAST = re.compile(r"""(?<![\w-])(?P<name>--[\w-]+)["']?[,\s\\]*$""")
_NAMES: Final[dict[str, list[str]]] = _FACTS["secret_names"]
_SECRET_WORDS = frozenset(_NAMES["words"])
# A name written as one word (`secretkey`, `accesstoken`) is a beginning and one of these.
_SECRET_ENDINGS = tuple(_NAMES["endings"])
_SECRET_BEGINNINGS = frozenset(_NAMES["beginnings"])
_SECTION = re.compile(r"^\s*\[([^\]\n]+)\]\s*$", re.MULTILINE)
# A heading as it may stand in a line, with a comment after it: `[name]` or `[[name]]`.
_HEADING = re.compile(r"\s*\[\[?([^\[\]]+)\]\]?\s*(?:#.*)?")
_NAME = re.compile(r"[\w.-]+")
_QUOTE = re.compile(r"[\"']")
_PLAIN = re.compile(r"[^\s,}\]\"']*")


def _say(name: str, /, **about: object) -> str:
    words: str = _FACTS["said"][name]
    return words.format(**about)


def _of_file(name: str, /, **about: object) -> str:
    words: str = _FACTS["read"][name]
    return words.format(**about)


def persona_line(persona: PersonaConfig) -> str:
    """Return who Jarvis is set to be: its personality, traits and form of address."""
    line = _say("personality", personality=persona.personality or _say("no_personality"))
    traits = persona.all_traits()
    if traits:
        line += _say("traits", traits="; ".join(traits))
    if persona.address:
        line += _say("address", address=persona.address)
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
    for full in words:
        # `password2` is one more password. A `key1` alone is one of the keyboard's.
        bare = full.rstrip(string.digits)
        word = (full if full == name and bare.casefold() == "key" else bare).casefold()
        if word in _SECRET_WORDS:
            return True
        for ending in _SECRET_ENDINGS:
            if word.endswith(ending) and word[: -len(ending)] in _SECRET_BEGINNINGS:
                return True
    return False


@dataclass(frozen=True, slots=True)
class _Open:
    """What a hidden value leaves open at the end of a line: it goes on in the next one."""

    triple: str = ""  # the quotes that close a long string
    depth: int = 0  # brackets not yet closed
    joined: bool = False  # the line ended in a backslash
    awaited: bool = False  # the value did not begin yet

    def __bool__(self) -> bool:
        return bool(self.triple or self.depth or self.joined or self.awaited)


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


def _around(text: str, start: int, at: int) -> tuple[int, int]:
    """Return where the quoted string ends that `start` is in, or 0 when it is in none.

    It is looked for from `at` on. The second number is where to look on from for a later `start`,
    so that a long line is read once.
    """
    while quote := _QUOTE.search(text, at, start):
        end = _quote_end(text, quote.start())
        if end > start:
            return end - (text[end - 1] == quote.group()), quote.start()
        at = end
    return 0, max(at, start)


def _value_end(text: str, at: int, held: _Open, *, to_end: bool) -> tuple[int, _Open]:
    """Return where the value that starts at `at` ends, and what it leaves open.

    A value is a quoted string, a long string, a list or table (over as many lines as it takes),
    or plain text: up to a space, comma or closing bracket, or with `to_end` to the line's end.
    With `to_end` words that follow a quoted string belong to it too, but no comment does.
    With `held` the value goes on from a line before, and `at` is 0.
    """
    if held.joined:
        return len(text), _Open(joined=text.rstrip().endswith("\\"))
    if held.awaited:
        at = len(text) - len(text.lstrip())
        if at == len(text):
            return at, held
        held, to_end = _Open(), True
    if not held and text.startswith(('"""', "'''"), at):
        held, at = _Open(triple=text[at : at + 3]), at + 3
    begins = text[at : at + 1]
    if held or begins in {"{", "["}:
        return _open_end(text, at, held)
    if begins in {'"', "'"}:
        end = _quote_end(text, at)
        after = text[end:].strip()
        if not to_end or not after or after[0] in "#,;)}]":
            return end, _Open()
    else:
        stop = _PLAIN.match(text, at)
        end = len(text) if to_end or stop is None else stop.end()
        if end < len(text):
            return end, _Open()
    return len(text), _Open(joined=text.rstrip().endswith("\\"))


def _open_end(text: str, at: int, held: _Open) -> tuple[int, _Open]:
    """Return where a long string, a list or a table ends that goes on at `at`, as `_value_end`."""
    if held.triple:
        close = text.find(held.triple, at)
        return (len(text), held) if close < 0 else (close + 3, _Open())
    end, depth = at, held.depth
    while end < len(text):
        char = text[end]
        if char in {'"', "'"}:
            end = _quote_end(text, end)
            continue
        if char == "#" and not _NAME.match(text[end - 1 : end]):
            break  # a comment, whose brackets close nothing
        depth += (char in "{[") - (char in "}]")
        end += 1
        if char in "}]" and depth <= 0:
            return end, _Open()
    return len(text), _Open(depth=depth)


def _hide_line(line: str, *, every: bool = False) -> tuple[str, _Open]:
    """Return the line with every secret's value hidden, and what is still open at its end.

    With `every` each value is one: it stands under a heading that says so.
    """
    kept: list[str] = []
    at = quotes = 0
    for item in _ITEM.finditer(line):
        name = item.group("name") or item.group("flag")
        if item.start() < at or not (every or _secret_name(name)):
            continue
        if item.end() >= len(line):
            quoted = line[item.end("name") :][:1] in {'"', "'"}
            if item.group("name") and quoted and line.rstrip().endswith(":"):
                return "".join([*kept, line[at:], HIDDEN]), _Open(awaited=True)
            continue
        if item.group("flag") and (
            line[item.end() : item.end() + 2] == "--" or line[item.end() :].strip() == "\\"
        ):
            continue  # a flag with no value of its own on this line (`_FLAG_LAST` takes the next)
        # A value that starts the line may hold spaces: it is hidden to the line's end.
        first = not item.group("flag") and not line[: item.start()].strip("\"' \t")
        end, held = _value_end(line, item.end(), _Open(), to_end=first)
        # In a string (`"NAME=two words"`) the value goes on to the string's end. That of a flag is
        # one word of a command, unless it has quotes of its own.
        if not held and (item.group("name") or line[item.end()] in "\\\"'"):
            closed, quotes = _around(line, item.start(), quotes)
            end = max(end, closed)
            if end == len(line):
                held = _Open(joined=line.rstrip().endswith("\\"))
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
    below = False  # the heading's name is a secret's, and so is all below it
    for line in text.split("\n"):
        rest = line
        if not held and (heading := _HEADING.fullmatch(line)):
            below = any(_secret_name(name) for name in _NAME.findall(heading.group(1)))
        if held:
            end, held = _value_end(line, 0, held, to_end=True)
            rest = line[end:]
            if not rest.strip():
                continue
        if after_flag and rest.strip():
            shown = rest[: len(rest) - len(rest.lstrip())] + HIDDEN
        else:
            shown, held = _hide_line(rest, every=below)
        flag = _FLAG_LAST.search(line)
        after_flag = flag is not None and _secret_name(flag.group("name")) and not held
        lines.append(shown)
    return "\n".join(lines)


def shown(text: str) -> str:
    """Return `text` without the values that are secrets by their name or by their look."""
    return HIDDEN.join(redact(part) for part in hide_secrets(text).split(HIDDEN))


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


def _yes(value: object) -> str:
    return _say("on" if value else "off")


def _seconds(value: float) -> str:
    return _say("second" if value == 1 else "seconds", count=f"{value:g}")


def _voice_line(config: Config) -> str:
    """Return the voice by its plain name ("Heart", or as it is set when the catalogue lacks it)."""
    found = voices.find(
        config.audio.voice, config.audio.rvc, config.audio.bluetts, config.audio.pockettts
    )
    speed = config.audio.speech_speed
    return _say(
        "voice",
        voice=found.name if found is not None else config.audio.voice,
        speed=_say("speed_normal") if speed == 1 else _say("speed", speed=f"{speed:g}"),
    )


def _wake_lines(audio: AudioConfig) -> tuple[str, str]:
    """Return the wake word in plain words, and its model for the details."""
    if audio.wake_engine == "azure":
        model = audio.azure_keyword_model or _say("not_set")
        return _say("wake_azure"), _say("wake_azure_model", model=model)
    names = ", ".join(word.replace("_", " ") for word in audio.wake_words)
    return names, _say("wake_models", models=", ".join(audio.wake_words))


def _speech_model(audio: AudioConfig) -> list[str]:
    if audio.speech_server:
        return []
    engine = audio.transcribe_engine
    named = _say("speech_engine", engine=engine) if engine else ""
    return [_say("speech_model", model=audio.transcribe_model, engine=named)]


def _model_lines(config: Config) -> tuple[str, list[str]]:
    """Return the model as a plain line, and the technical lines for the details."""
    strata = config.strata
    if strata.mode == "remote":
        pictures = _say("pictures_remote" if strata.remote_pictures else "no_pictures_remote")
        return (
            _say("model_remote", model=config.model.model, pictures=pictures),
            [_say("context_remote", context=strata.context)],
        )
    try:
        run = services.read_run_config(config)
    except services.StrataSetupError as exc:
        return _say("model_none"), [_say("model_why", why=exc)]
    pictures = _say("pictures_local" if services.reads_pictures(config) else "no_pictures_local")
    return (
        _say("model_local", model=run.name or _say("unnamed"), pictures=pictures),
        [
            _say(
                "model_file",
                file=run.model.name or _say("not_named"),
                engine=str(run.data.get("exe", "")).removeprefix("component:")
                or _say("unknown_engine"),
                port=strata.port,
                context=strata.context,
                idle=_seconds(strata.idle_unload_s),
            ),
            _say("run_config", path=run.path),
        ],
    )


def _workspace_fact(config: Config) -> str:
    """Say what the workspace is now: always readable and writable only while it is in use."""
    files = files_in_use(config.files)
    folder = files.workspace
    problem = workspace_problem(workspace_path(files, Path.home()), create=False)
    if problem:
        return _say("workspace_no", folder=folder, problem=problem)
    return _say("workspace", folder=folder)


def _t3_facts(config: Config) -> tuple[str, str]:
    """Say whether T3 Code is installed and whether pushing can work; looks only."""
    acp = config.acp
    pushing = _yes(acp.push_to_t3)
    if not t3push.installed(acp.t3_command):
        cannot = _say("t3_none_pushing") if acp.push_to_t3 else ""
        return _say("t3_none", pushing=cannot), _say("t3_none_detail", pushing=pushing)
    there = t3push.T3Push(acp.t3_command).available()
    if acp.push_to_t3:
        state = "t3_pushing" if there else "t3_cannot"
    else:
        state = "t3_not_pushing" if there else "t3_would_fail"
    return _say("t3", state=_say(state)), _say("t3_detail", pushing=pushing)


def web_facts(config: Config, limits: Limits) -> str:
    """Return the only facts about itself Jarvis shares with a signed-in web user.

    Settings, Diagnostics shows the same and no more: which model answers, who made it and what
    software serves it are left out here, so Jarvis cannot give them away.
    """
    return _say("web", name=config.persona.name, version=__version__, context=limits.context_tokens)


def facts(  # ruff: ignore[too-many-parameters] - report context is keyword-only
    config: Config,
    channel: str,
    limits: Limits,
    *,
    readable: Iterable[str] | None = None,
    session_file: Path | None = None,
    reported_model: str | None = None,
) -> str:
    """Return what Jarvis is and how it is set up: plain facts, then the details to give if asked.

    The details hold what only a question about the setup needs: paths, a port, setting names,
    the licence and a link. `readable` names the files `read_jarvis_file` may read (default: every
    file `jarvis_files` names). Never for a browser chat, which gets `web_facts`.
    """
    audio, bounds, files = config.audio, config.boundaries, files_in_use(config.files)
    wake, wake_detail = _wake_lines(audio)
    overrides = ", ".join(f"{op} {cls}" for op, cls in sorted(bounds.classes.items()))
    model, model_details = (
        _model_lines(config)
        if reported_model is None
        else (_say("model_reported", model=reported_model), [])
    )
    t3, t3_details = _t3_facts(config)
    memory = limits.memory_tokens
    plain = [
        _say(
            "program",
            name=config.persona.name,
            version=__version__,
            where=_say("where_remote" if config.strata.mode == "remote" else "where_local"),
            profile=paths.profile(),
        ),
        persona_line(config.persona),
        _say(
            "conversation",
            channel=channel,
            replies=_say("spoken" if channel == "voice" else "written"),
        ),
        model,
        _say("speech_server" if audio.speech_server else "speech_here"),
        _voice_line(config),
        _say(
            "wake",
            wake=wake,
            follow_up=_seconds(audio.follow_up_s),
            barge_in=_yes(audio.barge_in),
            locked=_yes(audio.listen_when_locked),
            pc_audio=_yes(audio.listen_to_pc),
        ),
        _say(
            "boundaries",
            overrides=overrides or _say("none"),
            most=bounds.max_actions,
            window=_seconds(round(bounds.actions_window_s)),
        ),
        _say("files_plain", shell=_yes(config.shell.enabled)),
        _say(
            "limits",
            steps=limits.max_steps,
            calls=limits.max_tool_calls,
            reply=limits.reply_tokens,
            memory=_say("memory_window") if memory is None else _say("memory", tokens=memory),
            detail=_say(f"memory_{limits.memory_detail}"),
        ),
        _sessions_line(config),
        t3,
    ]
    kept = session_file is not None and config.privacy.transcripts
    details = [
        _say("licence"),
        *model_details,
        *_speech_model(audio),
        wake_detail,
        _say(
            "files",
            read=", ".join(files.read_roots) or _say("nowhere"),
            written=", ".join(files.write_roots) or _say("nowhere"),
            workspace=_workspace_fact(config),
        ),
        _say("places", config=paths.config_file(), state=paths.state_dir(), data=config.data_dir),
        t3_details,
        *([_say("transcripts", folder=paths.transcripts_dir(), file=session_file)] if kept else []),
        _say("readable", names=", ".join(jarvis_files(config) if readable is None else readable)),
    ]
    return "\n".join([*plain, _say("asked"), _say("details"), *details])


def _sessions_line(config: Config) -> str:
    """Return what is kept of each session (ADR 0036): the transcripts, and the conversation."""
    if not config.privacy.transcripts:
        kept = _say("sessions_off")
    else:
        days = config.privacy.keep_days
        how_long = _say("sessions_days", days=days) if days else _say("sessions_always")
        kept = _say("sessions_kept", how_long=how_long)
    return _say("sessions", kept=kept)


def _read_regular(path: Path) -> bytes:
    """Return the start of a regular file, opened without following a link.

    Raises:
        OperationError: it is not there, not a regular file or cannot be read.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        msg = _of_file("unread", path=path, why=exc.strerror or exc)
        raise OperationError(msg) from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        msg = _of_file("no_file", path=path)
        raise OperationError(msg)
    with os.fdopen(fd, "rb") as handle:
        try:
            return handle.read(MAX_FILE_BYTES + 1)
        except OSError as exc:
            msg = _of_file("unread", path=path, why=exc.strerror or exc)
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
        # Nobody in Jarvis Web reads one, also if a call came that was never offered.
        self._files = dict[str, Path] if web else files or (lambda: jarvis_files(self._config()))
        self._session_file = session_file
        self._reported_model = reported_model
        self._web = web

    def about(self, _args: dict[str, Any]) -> Result:
        """Say what Jarvis is and how it is set up."""
        if self._web:
            return Result(web_facts(self._config(), self._limits), Origin.TOOL_STATUS)
        text = facts(
            self._config(),
            self._channel,
            self._limits,
            readable=self.readable(),
            session_file=self._session_file(),
            reported_model=self._reported_model,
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
            msg = _of_file("not_set_up", name=name)
            raise OperationError(msg)
        resolved = Path(os.path.realpath(path))
        if self._refused(resolved):
            msg = _of_file("private", path=path)
            raise OperationError(msg)
        data = _read_regular(resolved)
        text = shown(data[:MAX_FILE_BYTES].decode("utf-8", errors="replace"))
        section = str(args.get("section") or "").strip()
        if section:
            found = section_of(text, section)
            if found is None:
                have = ", ".join(section_names(text)) or _say("none")
                msg = _of_file("no_section", path=path, section=section.strip("[]"), have=have)
                raise OperationError(msg, origin=Origin.FILE)  # the names are the file's words
            text = found
        room = max(self._limits.tool_text_chars - len(str(path)) - _FACTS["beside_file"], 0)
        if len(text) > room:
            text = text[:room] + _of_file("cut", room=room)
        return Result(_of_file("file", path=path, text=text), Origin.FILE)

    def operations(self) -> list[Operation]:
        """Return `about_jarvis`, and `read_jarvis_file` when there is a file it may read.

        The file argument is one of those names: a file that is not set up or that the `[files]`
        boundary refuses is not offered, so the model cannot ask for it. Neither changes anything.
        """
        about_desc = (
            "Your name, version and context window, as Diagnostics gives them."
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
