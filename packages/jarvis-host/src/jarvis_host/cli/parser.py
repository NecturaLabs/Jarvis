"""The `jarvisctl` command line: the commands, their help and their arguments."""

import argparse
import math
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import __version__, cliout, contract
from jarvis.bounds import DEFAULT_LOG_RECORDS, MAX_SPEECH_SPEED, MIN_SPEECH_SPEED
from jarvis.longterm import arguments as memory_arguments
from jarvis_host.choices import MODES, TOOL_SWITCHES, TRAIT_SEPARATOR, WAKE_SUFFIX

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import timedelta


def _app_names(value: str) -> list[str]:
    """Return the app names of a comma-separated `--apps` value.

    Raises:
        argparse.ArgumentTypeError: a name is empty.
    """
    names = [name.strip() for name in value.split(",")]
    if not all(names):
        msg = "name at least one app and no empty names (to hear all PC audio use --all-output)"
        raise argparse.ArgumentTypeError(msg)
    return names


def _wake_names(value: str) -> list[str]:
    """Return the model names of a comma-separated `--words` value.

    Raises:
        argparse.ArgumentTypeError: a name is empty.
    """
    names = [name.strip().removesuffix(WAKE_SUFFIX) for name in value.split(",")]
    if not all(names):
        msg = "name at least one wake word model and no empty names"
        raise argparse.ArgumentTypeError(msg)
    return names


# What `jarvisctl help` lists, by group, with each command's one-line summary.
COMMAND_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Everyday",
        (
            ("status", "show what Jarvis is doing and whether the model is loaded"),
            ("pause", "let go of the microphone and free the model until resume"),
            ("resume", "listen again after pause"),
            ("hush", "stop Jarvis speaking now"),
            ("acp", "connect a coding app over ACP"),
            ("model", "show the model in use, or switch mode: normal or coding"),
            ("profile", "show the profile, or switch between live and sandbox"),
        ),
    ),
    (
        "Running Jarvis",
        (
            ("start", "start Jarvis: the voice service and its model server"),
            ("stop", "stop Jarvis and free the model"),
            ("restart", "restart Jarvis after a config change"),
            ("logs", "follow the live service log"),
            ("archive", "export saved transcripts and recordings to a private ZIP"),
            ("memory", "list, search, correct or forget what long-term memory keeps"),
            ("forget", "delete all Jarvis kept about you: logs, chats, notes"),
            ("unload", "free the model's memory now"),
            ("doctor", "check every part without loading the model"),
            ("update", "check for updates, apply them, or manage automatic updates"),
            ("uninstall", "stop and remove Jarvis; your config, data and models stay"),
        ),
    ),
    (
        "Settings",
        (
            ("wake", "show or switch the wake word model (livekit or azure)"),
            ("tools", "list the tools, or switch one on or off"),
            ("speed", "show or set how fast Jarvis speaks (1.0 is normal)"),
            ("voice", "list the voices Jarvis can speak with, or switch to one"),
            ("language", "list the languages heard and spoken, or add or remove one"),
            ("pc-audio", "let Jarvis take requests from PC audio (Discord by default)"),
            ("plugins", "list, install, uninstall, update and review skill plugins"),
        ),
    ),
    (
        "First-time setup",
        (
            ("setup", "write the config, the Strata profile and the user units"),
            ("spotify-login", "connect host Jarvis to your Spotify account"),
            ("migrate-paths", "copy legacy jarvis/ host config and state into jarvis-host/"),
        ),
    ),
    (
        "Webchat & gateway",
        (("webchat", "serve Jarvis Web or manage accounts and tiers"),),
    ),
    (
        "Other",
        (
            ("help", "show this list"),
            ("run", "run the voice loop in this terminal (jarvis.service runs it)"),
            ("speech-test", "record your own voice and score how well it is heard"),
            ("say", "speak text into a WAV file, with the time of each word"),
            ("speech", "serve the speech models (jarvis-speech.service runs it)"),
        ),
    ),
)
# Every command of `jarvisctl`, by name (`jarvis_host.cli.entry.COMMANDS` runs them).
COMMAND_NAMES = frozenset(
    name for _group, commands in COMMAND_GROUPS for name, _summary in commands
)
_NAME_WIDTH = 15
HELP_WIDTH = 80
# What a command's own help adds to its one-line summary.
_DETAILS = {
    "memory": memory_arguments.DETAILS,
    "logs": (
        "Shows local timestamps, service tags and severity. Press Ctrl+C to leave. "
        "Routine successful model checks are hidden. With --files, or any option below, it reads "
        "the JSON log files in ~/.local/state/jarvis-host/logs/ instead (kept for a week by "
        "default): the newest records, oldest first. --request ID shows all that every program "
        "did for one request. With --agent, one line of JSON holds the records."
    ),
    "acp": (
        "The editor exchanges JSON messages over stdio. Each request takes one JSON "
        "message a line; never run it by hand. Each session is a chat conversation of its own "
        "with the one Jarvis agent, answered in text. In T3 Code: Settings, Providers, Add "
        "provider, Local ACP command, with this program and the argument acp. The app lists "
        "Jarvis's two modes as models, each by its model's name and what it is for, with a "
        "thinking effort to choose."
    ),
    "restart": (
        "Restarts the voice service. A stopped model server is started; a running one is "
        "restarted only when its settings changed since it started, so the model stays loaded "
        "otherwise."
    ),
    "wake": "With no argument and no option, shows the settings and the wake word files.",
    "model": (
        "With no argument, shows the mode Jarvis is in, each mode's model and whether it is "
        "loaded. Coding mode gives programming work more room and, when setup was given a "
        "coding run config, its own model: the model server then restarts, so only one model "
        "is in memory at a time."
    ),
    "tools": (
        "With no argument, lists every tool and its setting. A tool that is off is not offered "
        "to the model at all. The voice service restarts to take a change; an open chat takes "
        "it the next time it opens."
    ),
    "speech-test": (
        "record shows one card at a time and saves what you say, through Jarvis's own "
        "microphone and voice detection, with the words you confirm or type. score "
        "transcribes the set again with the current speech-to-text settings, and compare says "
        "whether two saved scores differ beyond chance. The set stays in its folder, "
        "readable by you only."
    ),
    "plugins": (
        "With no argument, lists the marketplaces set under [plugins] in the config and what "
        "each holds. `install` enables a plugin (downloading its marketplace first), `uninstall` "
        "disables it, and `update` moves what is enabled to the newest commit of its "
        "repository that has waited out the cooldown set in the config since Jarvis first saw "
        "it; `review` shows the skill text such a waiting commit changes and `review --accept` "
        "takes it at the next update. Nothing is downloaded while no plugin is enabled. Jarvis "
        "uses only a plugin's skills; its hooks, commands, agents, MCP servers and scripts are "
        "never run."
    ),
    "uninstall": (
        "Stops and disables Jarvis's user units and removes their files, the Python environment "
        "the installer made and its jarvisctl command link, as the install record lists them (an "
        "older install without one: the names Jarvis installs under). It prints all of it first "
        "and asks you to type yes. The source checkout, the workspace, Strata and Voxtype are "
        "never touched."
    ),
    "language": (
        "With no argument, lists the languages Jarvis hears, each checked against the "
        "speech-to-text model, and the ones it speaks. add and remove change "
        "the languages it hears; one the model cannot hear is refused, with the reason. The voice "
        "service restarts to take a change."
    ),
    "pc-audio": (
        "With no argument and no option, shows the settings. --apps and --all-output change "
        "which audio is heard without turning listening on or off. --authority stays as set "
        "until changed, by this command or by asking Jarvis; changing the apps turns it off."
    ),
}


def _commands_help() -> str:
    """Return the grouped list of commands `jarvisctl help` ends with."""
    lines = ["commands:"]
    for group, commands in COMMAND_GROUPS:
        lines.append(f"  {group}")
        lines.extend(f"    {name:{_NAME_WIDTH}} {summary}" for name, summary in commands)
        lines.append("")
    lines.extend(
        (
            "Run `jarvisctl <command> --help` for a command's options.",
            'Run `jarvisctl -p "..."` for a direct one-shot request on local Strata.',
            "Running `jarvisctl` alone shows host status and follows the live log.",
        )
    )
    return "\n".join(lines)


def _description(name: str, summary: str) -> str:
    """Return a command's own help text: its summary as a sentence, then any details."""
    text = summary[:1].upper() + summary[1:] + "."
    return f"{text} {_DETAILS[name]}" if name in _DETAILS else text


class _Formatter(argparse.HelpFormatter):
    """Help at most `HELP_WIDTH` columns wide, narrower on a narrow terminal."""

    def __init__(self, prog: str) -> None:
        width = min(HELP_WIDTH, shutil.get_terminal_size().columns)
        super().__init__(prog, width=width, max_help_position=30)


class _ListFormatter(argparse.RawDescriptionHelpFormatter, _Formatter):
    """The top-level help: the grouped list of commands keeps its own layout."""


def _setup_role_arguments(setup: argparse.ArgumentParser) -> None:
    role = setup.add_mutually_exclusive_group()
    role.add_argument(
        "--remote", metavar="URL", help="use Strata on your own machine on the network"
    )
    role.add_argument("--backend", action="store_true", help="set up only the Strata model service")
    role.add_argument(
        "--local", action="store_true", help="serve Strata and run the voice service here"
    )
    setup.add_argument("--listen", metavar="IP", help="backend bind address (default: 127.0.0.1)")
    setup.add_argument(
        "--ssh-target", metavar="[USER@]HOST", help="SSH destination for the printed client command"
    )
    setup.add_argument(
        "--tls-ca",
        type=Path,
        metavar="PEM",
        help="remote HTTPS CA or self-signed server certificate",
    )
    setup.add_argument(
        "--allow-plain-http",
        action="store_true",
        help="allow cleartext HTTP to a private IP address",
    )


def _setup_command_args(setup: argparse.ArgumentParser) -> None:
    _setup_role_arguments(setup)
    setup.add_argument(
        "--spotify-client-id", default=None, metavar="ID", help="your Spotify app's client ID"
    )
    setup.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        metavar="PATH",
        help="where wake, VAD and voice models live",
    )
    setup.add_argument(
        "--strata-home",
        type=Path,
        default=None,
        metavar="PATH",
        help="Strata's data folder (STRATA_DATA_DIR)",
    )
    setup.add_argument(
        "--strata-components-parent",
        type=Path,
        default=None,
        metavar="PATH",
        help="the folder holding Strata's components (its XDG_DATA_HOME)",
    )
    setup.add_argument(
        "--run-config",
        type=Path,
        default=None,
        metavar="PATH",
        help="Strata's run config for the model (strata-<model>.json from `strata launch`)",
    )
    setup.add_argument(
        "--coding-run-config",
        type=Path,
        default=None,
        metavar="PATH",
        help="Strata's run config for coding mode's own model (an empty value unsets it)",
    )
    setup.add_argument(
        "--name", default=None, metavar="NAME", help="what the assistant calls itself (persona)"
    )
    setup.add_argument(
        "--personality",
        default=None,
        metavar="TEXT",
        help='what it is, in one line (persona; the prompt opens "You are <name>, <TEXT>.")',
    )
    setup.add_argument(
        "--traits",
        default=None,
        metavar="TRAITS",
        help=f"how it comes across, up to 8 traits separated by {TRAIT_SEPARATOR!r} (persona)",
    )
    setup.add_argument(
        "--address",
        default=None,
        metavar="WORD",
        help="how it addresses you now and then, such as sir (persona; empty for none)",
    )
    setup.add_argument(
        "--mic",
        default=None,
        metavar="NODE",
        help="PipeWire source node name (empty: the default source)",
    )
    setup.add_argument("--enable", action="store_true", help="enable and start the user units")


def _speech_test_args(test: argparse.ArgumentParser) -> None:
    test.add_argument("action", choices=("record", "score", "compare"), help="what to do")
    test.add_argument(
        "scores",
        nargs="*",
        type=Path,
        metavar="SCORE",
        help="compare: two files saved by score",
    )
    test.add_argument(
        "--dir",
        type=Path,
        default=None,
        metavar="PATH",
        help="the set's folder (default: speech-test in the data folder)",
    )
    test.add_argument(
        "--count", type=_positive, default=40, metavar="N", help="record: how many cards (40)"
    )
    test.add_argument(
        "--music", action="store_true", help="record: mark these as said with music playing"
    )
    test.add_argument(
        "--out",
        type=Path,
        default=None,
        metavar="FILE",
        help="score: save each request's result",
    )
    test.add_argument(
        "--engine",
        default=None,
        metavar="NAME",
        help="score: another Voxtype engine; give its model too (a .gguf file for parakeet, "
        "cohere or gguf)",
    )
    test.add_argument("--model", default=None, metavar="NAME", help="score: another model")
    test.add_argument("--no-hint", action="store_true", help="score: without the vocabulary hint")


def _webchat_options(webchat: argparse.ArgumentParser) -> None:
    sub = webchat.add_subparsers(
        dest="webchat_action", help="manage Jarvis Web", required=True, metavar="<action>"
    )
    serve = sub.add_parser("serve", help="run the webchat and gateway server", color=False)
    serve.add_argument("--state-dir", type=Path, required=True, help="webchat state folder")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--local", action="store_true", help="single-user loopback preview")
    serve.add_argument("--discord", type=Path, help="private Discord credentials JSON")
    serve.add_argument("--google", type=Path, help="private Google OAuth credentials JSON")
    serve.add_argument("--origin", help="backend origin for OAuth callbacks")
    serve.add_argument("--page", help="origin of the separately hosted page")
    serve.add_argument("--workspaces", type=Path, help="directory for per-profile workspace images")
    serve.add_argument("--fuse2fs", type=Path, help="path to the fuse2fs driver")
    serve.add_argument("--agent-browser", type=Path, help="path to agent-browser binary")
    serve.add_argument("--spotify", action="store_true", help="offer profile-local Spotify linking")
    serve.add_argument("--slots", type=int, default=1)
    serve.add_argument("--command-seconds", type=int, default=300)
    serve.add_argument("--https", action="store_true")
    serve.add_argument("--tls-cert", type=Path)
    serve.add_argument("--tls-key", type=Path)

    allow = sub.add_parser("allow", help="approve a Google email or Discord ID", color=False)
    allow.add_argument("--state-dir", type=Path, required=True)
    allow.add_argument("account", help="Google email address or numeric Discord ID")
    allow.add_argument("--owner", action="store_true", help="mark account as owner (T0)")

    revoke = sub.add_parser("revoke", help="revoke a Google email or Discord ID", color=False)
    revoke.add_argument("--state-dir", type=Path, required=True)
    revoke.add_argument("account", help="Google email address or numeric Discord ID")

    tier = sub.add_parser("tier", help="set an account's usage tier (T0..T3)", color=False)
    tier.add_argument("--state-dir", type=Path, required=True)
    tier.add_argument("tier", choices=tuple(contract.CHOICES["usage_tier"]))
    tier.add_argument("account", help="Google email address or numeric Discord ID")

    usage = sub.add_parser("usage", help="show usage and cache hit rate", color=False)
    usage.add_argument("--state-dir", type=Path, required=True)

    closed = sub.add_parser(
        "maintenance", help="turn everyone but the owner away for now, or say if so", color=False
    )
    closed.add_argument("--state-dir", type=Path, required=True)
    closed.add_argument("switch", nargs="?", choices=("on", "off"))

    reset = sub.add_parser("reset-usage", help="clear usage for one account or --all", color=False)
    reset.add_argument("--state-dir", type=Path, required=True)
    reset.add_argument("account", nargs="?", help="Google email or Discord ID")
    reset.add_argument("--all", action="store_true", help="reset every approved account")


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser for the `jarvisctl` host command."""
    parser = argparse.ArgumentParser(
        prog="jarvisctl",
        usage="jarvisctl [-p PROMPT | <command> [options]]",
        description="Jarvis host controller for Omarchy (voice daemon, local Strata, webchat).",
        epilog=_commands_help(),
        formatter_class=_ListFormatter,
        suggest_on_error=True,
        color=False,
    )
    parser.add_argument(
        "--version", action="version", version=f"jarvisctl {__version__}", help="show the version"
    )
    parser.add_argument(
        "-p",
        "--print",
        dest="print_prompt",
        nargs="?",
        const="",
        default=None,
        metavar="TEXT",
        help="send one direct request to local Strata and print the reply (supports piped stdin)",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>", help=argparse.SUPPRESS)
    made = {
        name: sub.add_parser(
            name,
            help=summary,
            description=_description(name, summary),
            formatter_class=_Formatter,
            color=False,
        )
        for _group, commands in COMMAND_GROUPS
        for name, summary in commands
    }
    for each in (parser, *made.values()):  # before or after the command, as an agent writes it
        each.add_argument(
            "--agent",
            "--agent-format",
            dest="agent",
            action="store_true",
            default=argparse.SUPPRESS,
            help=f"answer in one line of JSON for an agent (or set {cliout.AGENT_ENV}=1)",
        )

    if "setup" in made:
        _setup_command_args(made["setup"])

    _setup_options(made)
    _data_options(made)

    made["model"].add_argument(
        "mode", nargs="?", choices=MODES, metavar="MODE", help="normal or coding"
    )
    if "spotify-login" in made:
        made["spotify-login"].add_argument(
            "--no-browser",
            action="store_true",
            help="print the login link to open yourself instead of opening a browser; it still "
            "waits for the login",
        )
    if "speech-test" in made:
        _speech_test_args(made["speech-test"])
    _webchat_options(made["webchat"])
    if "migrate-paths" in made:
        made["migrate-paths"].add_argument(
            "--dry-run", action="store_true", help="show what would be copied without writing"
        )

    if "acp" in made:
        made["acp"].add_argument(
            "--coding",
            action="store_true",
            help="a new session starts in coding mode (coding prompt, limits and tools, and the "
            "coding model when it has one of its own) rather than the normal mode",
        )
    made["status"].add_argument(
        "--performance", action="store_true", help="include local Strata timings and memory use"
    )
    made["status"].add_argument(
        "--json", action="store_true", help="print one JSON object (for a status bar)"
    )
    if "wake" in made:
        wake = made["wake"]
        wake.add_argument(
            "engine", nargs="?", choices=["livekit", "azure"], help="the wake word engine to use"
        )
        wake.add_argument("--model", metavar="FILE", help="the Azure custom keyword .table file")
        wake.add_argument(
            "--words",
            type=_wake_names,
            metavar="NAME,...",
            help=(
                "LiveKit wake word models to listen for, by file name without .onnx, "
                "e.g. hey_jarvis,yo_jarvis"
            ),
        )
    _settings_options(made)
    tool = made["tools"]
    tool.add_argument("name", nargs="?", help="the tool, as `jarvisctl tools` lists it")
    tool.add_argument(
        "setting",
        nargs="?",
        choices=[*TOOL_SWITCHES, "default"],
        help="on: runs; off: not offered; default: as Jarvis ships it",
    )
    if "plugins" in made:
        _plugins_options(made["plugins"])
    _uninstall_options(made["uninstall"], made.get("language"))
    memory_arguments.add_arguments(made["memory"])
    if "pc-audio" in made:
        _pc_audio_options(made["pc-audio"])
    return parser


def _plugins_options(plugins: argparse.ArgumentParser) -> None:
    plugins.add_argument(
        "action",
        nargs="?",
        choices=["list", "install", "uninstall", "update", "review"],
        default="list",
        help="what to do",
    )
    plugins.add_argument(
        "target",
        nargs="?",
        metavar="PLUGIN@MARKETPLACE",
        help="install and uninstall: the plugin; review: the repository, as `update` names it",
    )
    plugins.add_argument(
        "--accept",
        metavar="COMMIT",
        help="review: take the waiting commit, given by its first 12 or more characters as "
        "review shows them, at the next update without waiting out the cooldown",
    )


def _uninstall_options(
    uninstall: argparse.ArgumentParser, language: argparse.ArgumentParser | None
) -> None:
    """Add the options of `uninstall` and `language`."""
    if language is not None:
        language.add_argument(
            "action",
            nargs="?",
            choices=["list", "add", "remove"],
            default="list",
            help="what to do",
        )
        language.add_argument(
            "code", nargs="?", help="add and remove: the language's code, such as es"
        )
    uninstall.add_argument("--yes", action="store_true", help="go on without asking")
    uninstall.add_argument(
        "--remove-config", action="store_true", help="also remove your config (~/.config/jarvis)"
    )
    uninstall.add_argument(
        "--remove-data",
        action="store_true",
        help="also remove the state: memory, transcripts, the audit log and keys",
    )
    uninstall.add_argument(
        "--remove-models", action="store_true", help="also remove the model and voice files"
    )


def _pc_audio_options(pc: argparse.ArgumentParser) -> None:
    pc.add_argument("state", nargs="?", choices=["on", "off"], help="turn listening on or off")
    pc.add_argument(
        "--authority",
        choices=["on", "off"],
        help="on: people heard in PC audio may use Jarvis's tools under the owner's usual rules "
        "until turned off (serious actions are still refused); off: they may change nothing",
    )
    which = pc.add_mutually_exclusive_group()
    which.add_argument(
        "--apps",
        type=_app_names,
        metavar="A,B",
        help="apps to listen to, comma-separated, by process or app name (--apps discord,firefox)",
    )
    which.add_argument(
        "--all-output",
        action="store_true",
        help="listen to all PC audio, not only named apps (anything playing can speak to Jarvis)",
    )


def _settings_options(made: Mapping[str, argparse.ArgumentParser]) -> None:
    if "profile" in made:
        made["profile"].add_argument(
            "name",
            nargs="?",
            choices=["live", "sandbox"],
            help="the profile to switch to; without it, show the one in use",
        )
    if "speed" in made:
        made["speed"].add_argument(
            "value",
            nargs="?",
            type=_speech_speed,
            help=f"{SPEEDS}; 1 is the voice's own pace",
        )
    if "say" in made:
        say = made["say"]
        say.add_argument("text", nargs="?", help="the text to say (or --text-file)")
        say.add_argument(
            "--text-file", metavar="FILE", help="read the text from this file; - for standard input"
        )
        say.add_argument(
            "--wav", required=True, metavar="FILE", help="the WAV file to write (mono, 24 kHz)"
        )
        say.add_argument(
            "--timings", metavar="FILE", help="the JSON file for each word's and sentence's time"
        )
        say.add_argument("--voice", help="a Kokoro voice or blend; default: the speaking voice")
        say.add_argument(
            "--speed", type=_speech_speed, help=f"{SPEEDS}; default: audio.speech_speed"
        )
        say.add_argument("--force", action="store_true", help="replace files that exist")
    if "voice" in made:
        made["voice"].add_argument(
            "name",
            nargs="?",
            help="voice name from `jarvisctl voice`; female or male for the default of each",
        )


def _data_options(made: Mapping[str, argparse.ArgumentParser]) -> None:
    """Add the options of `archive` and `forget`, which copy or delete the data, and of `logs`."""
    if "logs" in made:
        _logs_options(made)
    archive = made["archive"]
    archive.add_argument("destination", type=Path, metavar="ZIP", help="new ZIP file to write")
    archive.add_argument(
        "--input-recordings", type=Path, metavar="DIR", help="include existing microphone WAVs"
    )
    made["forget"].add_argument(
        "--everything",
        action="store_true",
        required=True,
        help="delete what Jarvis kept about you, leaving the config and the model files",
    )


def _span(text: str) -> timedelta:
    from jarvis import logread  # ruff: ignore[import-outside-top-level] - loads pydantic, which `--help` never needs

    try:
        return logread.parse_since(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _logs_options(made: Mapping[str, argparse.ArgumentParser]) -> None:
    """Add the options of `logs`: reading the JSON log files instead of following the journal."""
    logs = made["logs"]
    logs.usage = "jarvisctl logs [options]"  # the options would wrap the usage past its one line
    logs.add_argument(
        "--files", action="store_true", help="read the JSON log files instead of the journal"
    )
    logs.add_argument(
        "--follow", action="store_true", help="go on with each new record, until Ctrl+C"
    )
    logs.add_argument(
        "--since", type=_span, metavar="SPAN", help="only the last SPAN: 30m, 2h or 1d"
    )
    logs.add_argument(
        "--level",
        type=str.lower,
        choices=("debug", "info", "warning", "error", "critical"),
        help="only records at this level or worse",
    )
    logs.add_argument(
        "--request", metavar="ID", help="only one request: its ID or how the ID begins"
    )
    logs.add_argument("--account", metavar="ID", help="only one account of Jarvis Web, by its ID")
    logs.add_argument(
        "--program", metavar="NAME", help="only one program: run, web, web-worker, jarvis-tools..."
    )
    logs.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help=f"at most the newest N records (default {DEFAULT_LOG_RECORDS})",
    )


def _setup_options(made: Mapping[str, argparse.ArgumentParser]) -> None:
    if "setup" in made:
        setup = made["setup"]
        setup.add_argument("--has-run-config", action="store_true", help=argparse.SUPPRESS)
        setup.add_argument("--from-installer", action="store_true", help=argparse.SUPPRESS)
        setup.add_argument(
            "--update-branch", metavar="NAME", help="release branch for jarvisctl update"
        )
        setup.add_argument(
            "--strata-vram-reserve-mib",
            type=int,
            metavar="MIB",
            help="VRAM to leave free for other programs",
        )

    made["doctor"].add_argument(
        "--no-service", action="store_true", help="check the installation without a running service"
    )
    made["doctor"].add_argument(
        "--essential", action="store_true", help="report Spotify login problems as notes"
    )
    made["doctor"].usage = "jarvisctl doctor [options]"  # every option named, it takes two lines
    made["doctor"].add_argument(
        "--quick",
        action="store_true",
        help="leave out what only adds notes and takes seconds: hashing the model files and "
        "looking for updates",
    )
    made["doctor"].add_argument(
        "--wait", action="store_true", help="wait for the model server to start"
    )
    update_args = made["update"]
    change = update_args.add_mutually_exclusive_group()
    change.add_argument("--apply", action="store_true", help="install the available update")
    change.add_argument("--auto", choices=("on", "off"), help="enable or disable the daily timer")
    update_args.add_argument(
        "--quiet", action="store_true", help="print only failures and updates applied"
    )


def cmd_help(_args: argparse.Namespace) -> int:
    """Print the list of commands, as `jarvisctl --help` does."""
    build_parser().print_help()
    return 0


SPEEDS = f"{MIN_SPEECH_SPEED:g} to {MAX_SPEECH_SPEED:g}"


def _speech_speed(text: str) -> float:
    """Return a speaking speed from the command line.

    Raises:
        ArgumentTypeError: it is no number in the range, and says what it takes.
    """
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not MIN_SPEECH_SPEED <= value <= MAX_SPEECH_SPEED:  # NaN fails it too
        msg = f"a speed from {MIN_SPEECH_SPEED:g} to {MAX_SPEECH_SPEED:g}, such as 1.25"
        raise argparse.ArgumentTypeError(msg)
    return value


def _positive(text: str) -> int:
    """Parse a count of at least one.

    Raises:
        ArgumentTypeError: `text` is not a whole number of at least 1.
    """
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        msg = f"not a count of at least 1: {text!r}"
        raise argparse.ArgumentTypeError(msg)
    return value
