"""Builds Jarvis from its config: model, operations, prompt, audit log and agent."""

import logging
import os
import re
import shutil
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol

from jarvis import (
    __version__,
    contract,
    offers,
    operationdata,
    paths,
)
from jarvis.contract import PROMPT, REPLIES
from jarvis.limits import Limits, part_chars
from jarvis.noaction import MAX_REPEATS as MAX_REPEATS  # ruff: ignore[useless-import-alias] - re-export
from jarvis.noaction import MAX_REPLY_CHARS as MAX_REPLY_CHARS  # ruff: ignore[useless-import-alias] - re-export
from jarvis.noaction import no_action_operation as no_action_operation  # ruff: ignore[useless-import-alias] - re-export
from jarvis.operations import (
    REMEMBERED_ORIGINS,
    Operation,
    OperationError,
    Registry,
    Result,
    current_request,
)
from jarvis.paths import spotify_token_file
from jarvis.paths import strata_key_file as strata_key_file  # ruff: ignore[useless-import-alias] - re-export
from jarvis.pictures import PictureCache
from jarvis.ratelimit import ActionRate
from jarvis.todos import TodoList
from jarvis.todos import operation as todo_operation
from jarvis.toolgroups import USE_TOOLS
from jarvis_host import modes as mode_state
from jarvis_host import (
    plugins,
    profileops,
    services,
    skills,
)
from jarvis_host.about import about_ops
from jarvis_host.media import download, watch
from jarvis_host.notes import notes_store
from jarvis_host.owner import owner_details
from jarvis_host.pc.apps import app_ops, page_ops
from jarvis_host.pc.coding_shell import coding_shell
from jarvis_host.pc.files import MAX_CONTENT, Boundary, file_ops
from jarvis_host.pc.hearing import HearingOps, Listening, PcAudioAuthority
from jarvis_host.pc.media import media_ops
from jarvis_host.pc.power import power_ops
from jarvis_host.pc.processes import process_ops
from jarvis_host.pc.screenshot import save_folder, screenshot_ops
from jarvis_host.pc.shell import shell_ops
from jarvis_host.pc.stats import StatsOps
from jarvis_host.pc.volume import volume_ops
from jarvis_host.pc.windows import window_ops
from jarvis_host.pc.workspace import (
    files_in_use,
    workspace_in_use,
    workspace_path,
    workspace_problem,
)
from jarvis_host.persona import persona_store
from jarvis_host.personaprompt import (
    HEARD_ALOUD,
    PICTURES_SEEN,
    PICTURES_UNSEEN,
    PRINTED,
    abilities_sentence,
    channel_prompt_fill,
    identity_line,
    persona_block,
)
from jarvis_host.router import toolbox_section, use_tools_operation
from jarvis_host.rustartifacts import artifact_operations
from jarvis_host.rustcalc import calculator
from jarvis_host.rustguides import Prompt, guides_for
from jarvis_host.rustmemory import memory_ops
from jarvis_host.rustsessions import transcript_search
from jarvis_host.schedule import schedule_ops
from jarvis_host.services import StrataSetupError, read_run_config, reads_pictures
from jarvis_host.sing.engines import sing_ops
from jarvis_host.spotify.rustspotify import spotify_ops
from jarvis_host.voices import with_voice
from jarvis_host.voicesetup import pc_audio_heard, switched_off
from jarvis_host.web import browser, browserops, preview
from jarvis_host.web.online import web_ops

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

    from jarvis.config import Config, FormatConfig
    from jarvis_host.notes import NotesStore
    from jarvis_host.owner import OwnerDetails
    from jarvis_host.pc.watch import ScreenWatch
    from jarvis_host.persona import PersonaStore
    from jarvis_host.recording import OutputRecorder
    from jarvis_host.rustmemory import MemoryOps
    from jarvis_host.rustsessions import SessionSearch
    from jarvis_host.spotify.ops import SpotifyOps
    from jarvis_host.voices import VoiceControl
    from jarvis_host.web.found import Found
    from jarvis_host.web.ops import WebOps


log = logging.getLogger(__name__)

CHARS_PER_REPLY_TOKEN: int = operationdata.INDEX["answer"][
    "token_characters_most"
]  # generous: the token cap, not this, keeps a reply to length
WORDS_PER_TOKEN = 0.5  # a cautious count of English words a reply token holds

type Channel = Literal["voice", "chat"]


def _stay_quiet(_args: dict[str, Any]) -> Result:
    """End the request in silence, unless outside text came into it (memory aside) before it acted.

    A page or thread that asks for silence would otherwise hide the answer the owner asked for.
    Outside text remembered from earlier turns does not count, or the owner could not ask for quiet
    after any search; nor does it once the request has acted (a window closed after the window
    list was read), since its result is what the owner notices and silence hides no answer.

    Raises:
        OperationError: outside text came into this request before any action.
    """
    request = current_request()
    if request is not None and not request.acted and request.outside - REMEMBERED_ORIGINS:
        raise OperationError(REPLIES["calls"]["quiet_outside"])
    return Result(REPLIES["calls"]["quiet"], quiet=True)


def quiet_operation() -> Operation:
    """Return the choice to say nothing at all, for an owner who wants Jarvis to be quiet."""
    return Operation.of(
        "stay_quiet",
        _stay_quiet,
    )


def think_operation(limits: Limits) -> Operation | None:
    """Return the model's way to think harder for the rest of a request, if it may.

    It is offered only when the limits let the effort rise (`thinking_max` above `thinking`).
    The agent raises the effort; the next request starts again at the configured one.
    """
    efforts = [level.effort for level in limits.raised]
    if not efforts:
        return None
    return Operation.of(
        "think_harder",
        lambda args: Result("Thinking harder.", effort=str(args["effort"])),
        {"efforts": efforts},
    )


def switch_operation(config: Config, *, coding: bool) -> Operation:
    """Return the model's way to move a request to the other mode: coding, or back to normal.

    The model decides what counts as programming work; the agent then makes the switch and has
    the request answered again in the new mode. It changes what the PC runs: it is an action.
    """
    remote = config.strata.mode == "remote"
    title = "" if coding else services.model_title(mode_state.effective(config, "coding"))
    return Operation.of(
        "switch_model",
        lambda args: Result(f"Switching to {args['mode']} mode.", mode=str(args["mode"])),
        {
            "to": "normal" if coding else "coding",
            "starts": not coding,
            "ends": coding,
            "moves_off": False,
            "usual": "usual settings" if remote else "usual model",
            "title": f"{title}, " if title else "",
            "chat": False,
            "remote": remote,
        },
    )


class Forgets(Protocol):
    """What keeps a conversation that can be forgotten."""

    def forget_after_request(self) -> None:
        """Forget the conversation once the request is answered."""
        ...


class Forgetter:
    """`forget_conversation`, for an agent made after its operations (`attach`)."""

    def __init__(self) -> None:
        """Forget nothing until an agent is attached."""
        super().__init__()
        self._agent: Forgets | None = None

    def attach(self, agent: Forgets) -> None:
        """Forget `agent`'s conversation when asked."""
        self._agent = agent

    def _run(self, _args: dict[str, Any]) -> Result:
        request = current_request()
        if request is None or not request.may_act_for_owner or request.scheduled:
            msg = contract.MEMORY_TOOLS["conversation"]["refused"]
            raise OperationError(msg)
        if self._agent is None:
            msg = "There is no conversation to clear here."
            raise OperationError(msg)
        self._agent.forget_after_request()
        return Result(contract.MEMORY_TOOLS["conversation"]["forgotten"])

    def operation(self) -> Operation:
        """Return `forget_conversation`."""
        return Operation.of(
            "forget_conversation",
            self._run,
        )


def _served_model(config: Config) -> str:
    """Return which model Strata serves, from its run config, as the prompt says it."""
    if config.strata.mode == "remote":
        return PROMPT["model"]["remote"]
    try:
        name = read_run_config(config).name
    except StrataSetupError:
        name = ""
    return PROMPT["model"]["named" if name else "local"].format(name=name)


def fill_template(template: str, fill: Mapping[str, str]) -> str:
    """Return `template` with each `{key}` of `fill` replaced, in one pass over the template only.

    Filled text is never read again, so braces in a persona, a skill or a plugin's description
    stay as written, and a `{key}` not in `fill` (an example's `{artist}`) is left alone.
    """
    if not fill:
        return template
    keys = "|".join(re.escape(key) for key in fill)
    return re.sub(r"\{(" + keys + r")\}", lambda found: fill[found.group(1)], template)


_OFFERED = re.compile(r"^- \[\[(?P<tools>[a-z_,]+)\]\] ")


def offered_lines(template: str, offered: frozenset[str] | None) -> str:
    """Return `template` without the bullets that name a tool `offered` lacks.

    A bullet that starts `- [[tool,other]] ` is kept, without its mark, only when every tool it
    names is offered; its indented lines go with it. With `offered` None every bullet is kept.
    """
    out: list[str] = []
    dropping = False
    for line in template.split("\n"):
        if line.startswith("  ") and dropping:
            continue
        dropping = False
        if found := _OFFERED.match(line):
            tools = found.group("tools").split(",")
            if offered is not None and not all(tool in offered for tool in tools):
                dropping = True
                continue
            out.append("- " + line[found.end() :])
            continue
        out.append(line)
    return "\n".join(out)


def abilities(registry: Registry | None) -> str:
    """Return the sentence that says what the model can do, from the tools `registry` offers."""
    return abilities_sentence(None if registry is None else registry.names())


def _coding_channel(channel: Channel, registry: Registry | None) -> str:
    """Return coding mode's line for the voice: small edits here, building work in `jarvis`."""
    del registry
    return PROMPT["coding_by_voice"] if channel == "voice" else ""


def system_prompt(
    config: Config,
    channel: Channel = "voice",
    *,
    coding: bool = False,
    registry: Registry | None = None,
    via: str | None = None,
) -> str:
    """Render the shipped prompt for a channel with the owner's persona, skills and addendum.

    Voice asks for short spoken replies; chat for Markdown within its reply budget and format.
    """
    prompts = files("jarvis").joinpath("prompts")
    core = prompts.joinpath("core.md").read_text(encoding="utf-8")
    style = prompts.joinpath(f"{channel}.md").read_text(encoding="utf-8")
    words = int(round(config.chat.reply_tokens * WORDS_PER_TOKEN, -1))
    format_text = fill_template(
        prompts.joinpath(f"chat-{config.chat.response_format}.md")
        .read_text(encoding="utf-8")
        .rstrip("\n"),
        {"words": str(words)},
    )
    coding_text = prompts.joinpath("coding.md").read_text(encoding="utf-8") if coding else ""
    guides = guides_for(config)
    offered = None if registry is None else frozenset(registry.names())
    reads = offered is None or "read_skill" in offered
    fill = {
        **channel_prompt_fill(shared_channels=config.channels.shared, offered=offered),
        "toolbox": toolbox_section(registry)
        if registry is not None and registry.get(USE_TOOLS) is not None
        else "",
        "skills": guides.section(Prompt(channel, coding=coding, offered=offered, reads=reads)),
        "identity": identity_line(config.persona),
        "persona": persona_block(config.persona),
        "name": config.persona.name,
        "version": __version__,
        "context": str(channel_limits(config, channel).context_tokens),
        "model": _served_model(config),
        "words": str(words),
        "numbers": _number_rule(channel_format(config, channel).thousands_separator),
        "format": format_text,
        "pc_audio": _pc_audio_rule(config, channel),
        "abilities": abilities(registry),
        "pictures_seen": PICTURES_SEEN if reads_pictures(config) else PICTURES_UNSEEN,
        "hearing": PRINTED if via == "ask" else HEARD_ALOUD,
        "front_end": PROMPT["front_end"].get(via, PROMPT["front_end"]["other"]),
        "coding_channel": _coding_channel(channel, registry),
        "where": PROMPT["where"][channel],
        "workspace": _workspace_rule(config),
        "part_chars": str(write_part_chars(channel_limits(config, channel))),
    }
    text = core + "\n" + style + coding_text
    text = fill_template(offered_lines(text, offered), fill)
    text += guides.loaded().text("coding" if coding else channel)  # coding work has its own
    said = PROMPT["profile"]
    where = said["desktop"].format(profile=paths.profile())
    mode = said["mode"].format(mode="coding" if coding else "normal")
    text += said["said"].format(where=where, mode=mode)
    if addendum := config.persona.addendum.strip():
        text += PROMPT["addendum"]["own"].format(text=addendum)
    if coding and (addendum := config.coding.prompt.strip()):
        text += PROMPT["addendum"]["coding"].format(text=addendum)
    return text


# A read page's title line, within the channel's tool_text_chars.
PAGE_HEADROOM: Final[int] = contract.WEB["answers"]["headroom"]


def browser_ops(  # ruff: ignore[too-many-parameters] - what the browser is made from; all but three keyword-only
    config: Config,
    online: WebOps,
    channel: Channel,
    *,
    page_chars: int,
    shown: PictureCache | None = None,
    sessions: dict[str, browser.Browser] | None = None,
    coding: bool = False,
) -> browserops.BrowserOps | None:
    """Return the headless browser's operations, or None when the channel does not offer them.

    Modes share a lazy browser through `sessions`. Public pages go through `online`.
    Coding can also preview a local build.
    """
    section = config.chat if channel == "chat" else config.agent
    program = shutil.which(browser.PROGRAM) if section.browser else None
    if program is None:
        return None
    kept = {} if sessions is None else sessions
    if program not in kept:
        kept[program] = browser.Browser(
            program, paths.runtime_dir() / "browser", idle_close_s=config.browser.idle_close_s
        )
    online.browse = browser.PageBrowser(program, paths.runtime_dir() / "browser").read
    return browserops.BrowserOps(
        kept[program],
        online.admit,
        page_chars=page_chars,
        shown=shown,
        preview=preview_starter(config, program) if coding else None,
        why_not=online.why_not,
        addresses=online.addresses,
    )


def preview_starter(
    config: Config, program: str, home: Path | None = None
) -> Callable[[str], tuple[browser.Browser, str]]:
    """Return what starts a preview of the owner's own build at a path (ADR 0016)."""
    return lambda path: preview.open_preview(
        path,
        files_boundary(config, home),
        program,
        paths.runtime_dir() / "preview",
        idle_close_s=config.browser.idle_close_s,
    )


def files_boundary(config: Config, home: Path | None = None) -> Boundary:
    """Return where the file operations may read and write.

    Jarvis's own state and config folders are never in it, nor its plugins' folder: its settings,
    the owner's skills and the plugins' skills there steer Jarvis, so no request may rewrite them
    through a file operation.

    Jarvis's workspace is made here, mode 0700, if it is missing. One that exists but is not a
    folder of the owner's alone (a link, another user's, writable by others) is left as it is
    and not used; `jarvisctl doctor` says so.
    """
    base = home or Path.home()
    protected = (*paths.protected_dirs(), plugins.plugins_root(config.data_dir))
    files = files_in_use(config.files)  # the sandbox's: none of the owner's files (ADR 0043)
    problem = workspace_problem(workspace_path(files, base), create=True)
    if problem:
        log.warning(contract.jarvisctl()["shown"]["said"]["workspace_unused"])
    return Boundary.of(files, base, protected=protected, workspace=not problem)


def pc_operations(  # ruff: ignore[too-many-parameters] - what each channel shares with them
    config: Config,
    limits: Limits,
    home: Path | None = None,
    shown: PictureCache | None = None,
    watching: ScreenWatch | None = None,
    *,
    address: Callable[[dict[str, Any]], str] | None = None,
) -> list[Operation]:
    """Return the PC operations, from stats and the volume to windows, screenshots and the shell.

    The files are those within `[files]`, `open_app` opens only what `[apps]` lists, and
    `pc_shell` is there only when `[shell]` turns it on. A screenshot is shown through `shown`
    where the channel shows pictures (the chat). The screen watch operations are there only with
    `watching` (the voice service's), which also gives the window tools they share.

    Jarvis's own state (its tokens and keys) is never read or written, whatever the roots say.
    """
    boundary = files_boundary(config, home)
    windows = window_ops(config.tools) if watching is None else watching.windows
    processes = process_ops(config.tools) if watching is None else watching.processes
    return [
        *StatsOps(processes, unit=config.weather.temperature_unit).operations(),
        *volume_ops(config.tools).operations(),
        *media_ops(config.tools).operations(),
        *file_ops(
            config.tools,
            boundary,
            max_chars=limits.tool_text_chars,
            part_chars=write_part_chars(limits),
        ).operations(),
        *processes.operations(),
        *windows.operations(),
        *screenshot_ops(
            config.tools, windows, save_folder(home or Path.home(), os.environ), shown
        ).operations(),
        *([] if watching is None else watching.operations()),
        *app_ops(
            config.tools,
            config.apps.programs,
            installed=config.apps.installed,
        ).operations(),
        *([] if address is None else page_ops(config.tools, address).operations()),
        *power_ops(config.tools).operations(),
        *shell_ops(
            config.tools,
            config.shell,
            home or Path.home(),
            max_chars=limits.tool_text_chars,
            workspace=boundary.workspace,
        ).operations(),
    ]


def _workspace_rule(config: Config) -> str:
    """Tell the model where its workspace folder is, unless that folder cannot be used.

    A sentence that begins with a space, to follow the line it ends.
    """
    files = files_in_use(config.files)
    if not workspace_in_use(files, Path.home()):
        return ""
    return PROMPT["workspace"]["desktop"].format(folder=files.workspace)


MISREAD_SEPARATORS = frozenset({" ", "'"})  # a voice reads "25 000" as "twenty-five zero zero zero"


def channel_format(config: Config, channel: Channel) -> FormatConfig:
    """Return how a channel writes numbers: as `[format]` sets it, kept speakable for the voice.

    A space or an apostrophe between digit groups is read aloud as separate numbers, so the
    voice writes none then; a comma is read right.
    """
    chosen = config.format
    if channel == "voice" and chosen.thousands_separator in MISREAD_SEPARATORS:
        return chosen.model_copy(update={"thousands_separator": ""})
    return chosen


def _number_rule(separator: str) -> str:
    """Say how to write a number of four or more digits, as `[format]` sets it."""
    said = PROMPT["numbers"]
    if not separator:
        return said["plain"]
    small, large = (f"{number:,}".replace(",", separator) for number in (1488, 25000))
    return said["grouped"].format(mark=said["marks"][separator], small=small, large=large)


def _pc_audio_rule(config: Config, channel: Channel) -> str:
    """Say truthfully what the voice model hears of the PC's own audio, as `audio` sets it.

    The chat never hears PC audio, so its prompt says nothing of it. A paragraph of its own.
    """
    audio = config.audio
    if channel == "chat":
        return ""
    if not audio.listen_to_pc:
        return PROMPT["pc_audio"]["off"]
    heard = pc_audio_heard(config)
    return PROMPT["pc_audio"]["on"].format(heard=heard, source=audio.pc_audio_source)


def voice_service_running() -> bool:
    """Whether `jarvisctl run` answers on its control socket."""
    from jarvis_host import control  # ruff: ignore[import-outside-top-level] - the socket client, kept out of programs that never ask

    return control.send("status", timeout=1.0) is not None


def write_part_chars(limits: Limits) -> int:
    """Return the character limit shared by the prompt and the `write_file` schema."""
    return min(part_chars(limits.reply_tokens), MAX_CONTENT)


def channel_limits(config: Config, channel: Channel) -> Limits:
    """Return the limits of a channel: the chat's own, or the voice service's.

    Both remember a reply that drew on outside text, as data, so a follow-up ("what was the
    second one?") has it (#44, 2026-11-25).
    How much of a request they keep is each section's `memory_detail`.
    """
    section = config.chat if channel == "chat" else config.agent
    return Limits.of(section, config.strata.context)


def _offer(
    config: Config,
    front: str | None,
    channel: Channel,
    limits: Limits,
    *,
    coding: bool,
) -> offers.Offer:
    """Return the tools that belong to `front` on `channel` under these settings.

    The other flags of a rule say that something is there: without it no tool is made at all.
    """
    flags = {
        "coding_shell": coding,
        "listen_to_pc": config.audio.listen_to_pc,
        "routed": limits.tools == "routed",
        "switches": switches_itself(config, channel),
        "transcripts": config.privacy.transcripts,
    }
    return offers.offer(front, channel, frozenset(flag for flag, on in flags.items() if not on))


def channel_registry(  # ruff: ignore[too-many-parameters] - what a channel offers; `coding` and `listening` are keyword-only; one local per collaborator
    config: Config,
    spotify: list[Operation],
    limits: Limits,
    channel: Channel,
    voice_running: Callable[[], bool] = lambda: True,
    *,
    coding: bool = False,
    listening: Listening | None = None,
    audio_authority: PcAudioAuthority | None = None,
    recording: OutputRecorder | None = None,
    voice_control: VoiceControl | None = None,
    forgetter: Forgetter | None = None,
    transcripts: SessionSearch | None = None,
    persona: PersonaStore | None = None,
    notes: NotesStore | None = None,
    memory: MemoryOps | None = None,
    owner: OwnerDetails | None = None,
    browsers: dict[str, browser.Browser] | None = None,
    found: Found | None = None,
    off: Collection[str] = (),
    watching: ScreenWatch | None = None,
    todos: TodoList | None = None,
    front: str | None = None,
) -> Registry:
    """Return the operations for a channel, sized to its limits.

    Which of them `front` has, and their order, is in `contracts/operations/` (`offers`); None is
    the channel as such. Apply `off` before computing groups and skill prerequisites. Both modes can
    share search results, browser sessions and the chat's todo list. A registry reset forgets
    search results.
    """
    offer = _offer(config, front, channel, limits, coding=coding)
    room = limits.tool_text_chars - PAGE_HEADROOM
    pages = room if channel == "chat" else min(config.research.page_chars, room)
    web = config.model_copy(
        update={"research": config.research.model_copy(update={"page_chars": pages})}
    )
    guides = guides_for(config)

    def read_skill(offered: frozenset[str] | None = None) -> list[Operation]:
        values = skills.values_for(config, part_chars=write_part_chars(limits))
        return guides.read_skill(limits.tool_text_chars, values, web=False, offered=offered)

    shown = chat_pictures() if channel == "chat" else None
    memory = memory or memory_ops(paths.memory_file(), config.tools)
    online = web_ops(
        web,
        shown,
        found,
        spoken=channel == "voice",
        deepens=True,  # a written look-up asks for a thorough look too: hours of reading
        owner=owner,
        memories=memory.like,
    )
    browsing = browser_ops(
        config,
        online,
        channel,
        page_chars=pages,
        shown=shown,
        sessions=browsers,
        coding=coding,
    )
    speech_voice = None if channel != "voice" or voice_control is None else voice_control.setting
    shell = (
        coding_shell(
            config.tools,
            config.coding.shell,
            files_boundary(config),
            max_chars=limits.tool_text_chars,
            author=config.persona.name,
        )
        if "run_command" in offer
        else None
    )
    ops = [
        *spotify,
        *online.operations(),
        *(browsing.operations() if browsing is not None else []),
        *pc_operations(config, limits, shown=shown, watching=watching, address=online.address),
        *calculator(config.tools, channel_format(config, channel)),
        *about_ops(
            config.tools,
            lambda: config if speech_voice is None else with_voice(config, speech_voice()),
            channel,
            limits,
            files_boundary(config),
            session_file=transcripts.current_file if transcripts is not None else lambda: None,
        ).operations(),
        profileops.operation(config.tools),
        *download.downloads(config.tools).operations(),
        *watch.watcher(
            config.tools,
            online.admit,
            files_boundary(config).readable,
            watch.transcriber(config.audio),
        ).operations(),
        *schedule_ops(
            config.tools,
            paths.schedule_file(),
            twelve_hour=config.clock.twelve_hour,
            voice_running=voice_running,
        ).operations(),
        *read_skill(),
        *guides.os_skill(limits.tool_text_chars, channel, coding=coding),
        *(
            HearingOps(
                listening,
                heard=pc_audio_heard(config),
                max_chars=lambda: limits.tool_text_chars,
            ).operations()
            if "pc_audio_listen" in offer
            else []
        ),
        *([] if audio_authority is None else [audio_authority.operation()]),
        quiet_operation(),
        *([] if recording is None else [recording.operation()]),
        *([] if voice_control is None else [voice_control.operation()]),
        (persona or persona_store(config.tools)).operation(),
        (notes or notes_store(config.tools, paths.notes_file())).operation(),
        *memory.operations(),
        (owner or owner_details(config.tools)).operation(),
        (forgetter or Forgetter()).operation(),
        *(
            [(transcripts or transcript_search(config.tools)).operation(room=room)]
            if "search_transcripts" in offer
            else []
        ),
        *([todo_operation(todos or TodoList())] if "todo_write" in offer else []),
        *(
            artifact_operations(
                config.tools, files_boundary(config).workspace, limits.tool_text_chars
            )
            if "artifact_create" in offer
            else []
        ),
        *(sing_ops(config, speech_voice).operations() if channel == "voice" else []),
        *(shell.operations() if shell is not None else []),
        *([think] if (think := think_operation(limits)) is not None else []),
        *([switch_operation(config, coding=coding)] if "switch_model" in offer else []),
        no_action_operation(
            limits.reply_tokens * CHARS_PER_REPLY_TOKEN, allow_repeat=channel == "voice"
        ),
    ]
    ops = [
        online.addresses.withheld(op)
        for op in offer.kept((op.name, op) for op in ops)
        if op.name not in off
    ]
    offered = frozenset(op.name for op in ops)
    online.browser_offered = "browser_open" in offered
    ops = [
        fitted
        for op in ops
        for fitted in (read_skill(offered) if op.name == "read_skill" else [op])
    ]
    if USE_TOOLS in offer:
        ops.append(use_tools_operation([group.name for group in Registry(ops).groups()]))
        ops = offer.kept((op.name, op) for op in ops)
    return Registry(
        ops,
        resets=(
            online.reset,
            *((browsing.reset,) if browsing is not None else ()),
            *((todos.clear,) if todos is not None else ()),
            *((shell.reset,) if shell is not None else ()),
        ),
        leaves=tuple(op.reset for op in (shell,) if op),
        heard=(online.addresses.heard,),
        gave=(online.addresses.gave,),
    )


def switches_itself(config: Config, channel: Channel) -> bool:
    """Whether the model may switch modes itself on this channel (`auto` in `[coding.*]`)."""
    return config.coding.chat.auto if channel == "chat" else config.coding.voice.auto


# Operations that `boundaries.classes` may name also while they are not offered: what they need is
# not installed here, a setting turns them off, or only the voice service or coding mode has them.
# With them come those that only Jarvis Web has, and one that an old config may still switch off.
SOMETIMES = offers.CLASSES
# Each way a channel's tools are offered: the voice, the chat, and the chat in coding mode.
CHANNEL_VIEWS: tuple[tuple[Channel, bool], ...] = (
    ("voice", False),
    ("chat", False),
    ("chat", True),
)


def channel_of(front: str | None) -> Channel:
    """Return the channel a front end uses; the voice service's own when it names none."""
    return "chat" if front is not None and offers.FRONTS.get(front) == "chat" else "voice"


def spotify_operations(config: Config) -> list[Operation]:
    """Return the Spotify operations, without reaching Spotify (for listing what there is)."""
    return _spotify_ops(config).operations() if config.spotify.client_id else []


def _spotify_ops(config: Config) -> SpotifyOps:
    return spotify_ops(config.spotify.client_id, spotify_token_file(), config.spotify, config.tools)


def chat_pictures() -> PictureCache:
    """Return where the chat keeps the pictures it shows (0600, the newest 50)."""
    return PictureCache(paths.chat_pictures_dir())


def action_rate(config: Config) -> ActionRate:
    """Return the cap on side-effecting actions, counted in one file every Jarvis process shares."""
    return ActionRate(
        paths.actions_file(),
        limit=config.boundaries.max_actions,
        window_s=config.boundaries.actions_window_s,
    )


def offered_registry(  # ruff: ignore[too-many-parameters] - what a mode offers; the rest is keyword-only
    config: Config,
    spotify: list[Operation],
    channel: Channel,
    *,
    coding: bool,
    via: str | None,
    can_switch: bool,
    voice_running: Callable[[], bool] = lambda: True,
    listening: Listening | None = None,
    audio_authority: PcAudioAuthority | None = None,
    recording: OutputRecorder | None = None,
    voice_control: VoiceControl | None = None,
    forgetter: Forgetter | None = None,
    transcripts: SessionSearch | None = None,
    persona: PersonaStore | None = None,
    notes: NotesStore | None = None,
    memory: MemoryOps | None = None,
    owner: OwnerDetails | None = None,
    browsers: dict[str, browser.Browser] | None = None,
    found: Found | None = None,
    watching: ScreenWatch | None = None,
    todos: TodoList | None = None,
) -> Registry:
    """Return the operations an agent offers in a mode, without what is switched off.

    `config` is the mode's own (`mode_state.effective`). A tool switched off is not offered at all:
    by `boundaries.classes`, by coding mode's `tools_off`, one the caller (`via`) has no use for
    (`offers`), and `switch_model` where the agent cannot switch.
    """
    off: set[str] = {
        *switched_off(config),
        *(config.coding.tools_off if coding else ()),
    }
    if not can_switch:
        off.add("switch_model")
    return channel_registry(
        config,
        spotify,
        channel_limits(config, channel),
        channel,
        voice_running=voice_running,
        coding=coding,
        listening=listening,
        audio_authority=audio_authority,
        recording=recording,
        voice_control=voice_control,
        forgetter=forgetter,
        transcripts=transcripts,
        persona=persona,
        notes=notes,
        memory=memory,
        owner=owner,
        browsers=browsers,
        found=found,
        watching=watching,
        todos=todos,
        front=via,
        off=off,  # a tool switched off is not offered at all, nor counted in the router's groups
    )
