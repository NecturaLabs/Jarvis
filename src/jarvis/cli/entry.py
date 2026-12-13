"""Command-line entry point for `jarvis`."""

import io
import json
import logging
import sys
import traceback
from typing import TYPE_CHECKING, cast

from jarvis import cliout, config, paths, pluginsync, profiles, update, voices
from jarvis.cli.data import cmd_archive, cmd_forget
from jarvis.cli.doctor import DoctorReport, cmd_doctor, doctor_report, launch_for_update
from jarvis.cli.frontends import cmd_acp, cmd_ask, cmd_chat
from jarvis.cli.lifecycle import cmd_logs, cmd_restart, cmd_start, cmd_stop
from jarvis.cli.parser import build_parser, cmd_help
from jarvis.cli.profile import cmd_profile
from jarvis.cli.run import cmd_run
from jarvis.cli.say import cmd_say
from jarvis.cli.settings import (
    all_tool_settings,
    cmd_language,
    cmd_pc_audio,
    cmd_speed,
    cmd_tools,
    cmd_voice,
    cmd_wake,
)
from jarvis.cli.setup import cmd_setup, cmd_spotify_login
from jarvis.cli.speech import cmd_speech_test
from jarvis.cli.status import (
    cmd_hush,
    cmd_model,
    cmd_overview,
    cmd_pause,
    cmd_resume,
    cmd_status,
    cmd_unload,
)
from jarvis.cli.uninstall import cmd_uninstall
from jarvis.longterm import cli as memory_cli
from jarvis.tester import build_info
from jarvis.tester.cli import cmd_login, cmd_logout, cmd_trust, cmd_usage

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Sequence

    from jarvis.audit import AuditLog
    from jarvis.toolswitch import ToolSetting

log = logging.getLogger(__name__)


def _update_plugins(cfg: config.Config, audit: AuditLog) -> None:
    """Bring the plugins up to date as part of `jarvis update --apply`."""
    pluginsync.update_all(cfg, launch_for_update, audit)


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "help": cmd_help,
    "start": cmd_start,
    "stop": cmd_stop,
    "restart": cmd_restart,
    "logs": cmd_logs,
    "archive": cmd_archive,
    "memory": memory_cli.command,
    "forget": cmd_forget,
    "setup": cmd_setup,
    "spotify-login": cmd_spotify_login,
    "ask": cmd_ask,
    "acp": cmd_acp,
    "chat": cmd_chat,
    "login": cmd_login,
    "logout": cmd_logout,
    "trust": cmd_trust,
    "usage": cmd_usage,
    "run": cmd_run,
    "doctor": cmd_doctor,
    "update": lambda args: update.command(args, launch_for_update, _update_plugins),
    "uninstall": cmd_uninstall,
    "status": cmd_status,
    "pause": cmd_pause,
    "resume": cmd_resume,
    "hush": cmd_hush,
    "unload": cmd_unload,
    "pc-audio": cmd_pc_audio,
    "tools": cmd_tools,
    "plugins": lambda args: pluginsync.command(args, launch_for_update),
    "speed": cmd_speed,
    "voice": cmd_voice,
    "wake": cmd_wake,
    "language": cmd_language,
    "model": cmd_model,
    "profile": cmd_profile,
    "speech-test": cmd_speech_test,
    "say": cmd_say,
}

# The commands that set up, start or change the model server, which the sandbox shares and never
# manages (ADR 0043): in the sandbox they say so and do nothing.
LIVE_ONLY = frozenset({"setup", "start", "update", "model", "unload"})


def _live_only(command: str | None) -> bool:
    """Say that `command` runs in live only, when the sandbox was asked for it; return whether."""
    if command not in LIVE_ONLY or paths.profile() == paths.LIVE:
        return False
    print(
        f"jarvis: `{command}` manages the model server, which the sandbox only shares; "
        "run `jarvis profile live` first.",
        file=sys.stderr,
    )
    return True


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `jarvis` command and return its exit code."""
    words = sys.argv[1:] if argv is None else list(argv)
    if cliout.agent_mode(asked=any(word in AGENT_FLAGS for word in words)):
        return _agent_main(words)
    args = build_parser().parse_args(words)
    if left := profiles.start_process():
        print(f"jarvis: {left}", file=sys.stderr)
    if args.command is None:
        if build_info.TESTER_BUILD:
            return cmd_chat(args)
        return cmd_overview(args)
    if _live_only(args.command):
        return 2
    try:
        return COMMANDS[args.command](args)
    except TimeoutError as exc:  # the settings stayed locked by another save (`config.save`)
        print(f"jarvis: {exc}; try again in a moment", file=sys.stderr)
        return 1


AGENT_FLAGS = frozenset({"--agent", "--agent-format"})


def _agent_main(words: list[str]) -> int:
    """`main` for an agent: even a mistyped command line is answered in one line of JSON."""
    out, err = io.StringIO(), io.StringIO()
    args: argparse.Namespace | None = None
    code = 2
    with cliout.captured(out, err):
        try:
            args = build_parser().parse_args(words)
        except SystemExit as exc:  # --help, or arguments argparse refused
            code = exc.code if isinstance(exc.code, int) else 2
    if args is not None:
        if left := profiles.start_process():
            print(f"jarvis: {left}", file=sys.stderr)
        return answer_agent(args)
    command = next((word for word in words if word in COMMANDS), None)
    cliout.emit(
        {
            "command": command,
            "ok": code == 0,
            "exit": code,
            "output": _lines(out.getvalue()),
            "errors": _lines(err.getvalue()),
        }
    )
    return code


# Commands that wait on a person or follow a live stream: they have no one-line answer.
INTERACTIVE = frozenset(
    {"acp", "chat", "forget", "login", "logs", "run", "ask", "speech-test", "spotify-login"}
)


def _lines(text: str) -> list[str]:
    return [cliout.strip(line) for line in text.splitlines() if line.strip()]


def _agent_speed(_args: argparse.Namespace) -> dict[str, object]:
    default = config.AudioConfig.model_fields["speech_speed"].default
    return {"speech_speed": config.load().audio.speech_speed, "default": default}


def _agent_voice(_args: argparse.Namespace) -> dict[str, object]:
    audio = config.load().audio
    current = audio.voice
    default = config.AudioConfig.model_fields["voice"].default
    return {
        "voice": current,
        "voices": [
            {
                "id": v.choice,
                "accent": v.accent,
                "gender": v.gender,
                "grade": v.grade,
                "about": v.about,
                "current": v.setting == current,
                "default": v.setting == default,
            }
            for v in voices.catalogue(audio.rvc, audio.bluetts, audio.pockettts)
        ],
    }


def _tool_entry(s: ToolSetting) -> dict[str, object]:
    return {
        "name": s.name,
        "setting": s.label,
        "state": s.state.value,
        "shipped": s.shipped.value,
        "changed": s.state is not s.shipped,
        "description": s.description or s.summary,
    }


def _agent_tools(args: argparse.Namespace) -> dict[str, object]:
    rows = all_tool_settings(config.load())
    if args.name is not None:
        return {"tool": next((_tool_entry(s) for s in rows if s.name == args.name), None)}
    return {"tools": [_tool_entry(s) for s in rows]}


# Commands whose answer has fields of its own; any other command's answer carries its lines.
def _agent_plugins(args: argparse.Namespace) -> dict[str, object]:
    if args.action == "review":
        return {"reviews": args.plugin_reviews}
    return {"marketplaces": pluginsync.inventory(config.load(), launch_for_update)}


def _agent_archive(args: argparse.Namespace) -> dict[str, object]:
    return cast("dict[str, object]", args.archive_summary)


def _agent_profile(_args: argparse.Namespace) -> dict[str, object]:
    return profiles.status_fields() | {"chosen": profiles.chosen()}


def _agent_logs(args: argparse.Namespace) -> dict[str, object]:
    records = cast("list[dict[str, object]]", getattr(args, "log_records", []))
    return {"count": len(records), "records": records}


def _agent_language(args: argparse.Namespace) -> dict[str, object]:
    return cast("dict[str, object]", args.language_answer)


def _agent_say(args: argparse.Namespace) -> dict[str, object]:
    return cast("dict[str, object]", args.say_answer)


def _agent_uninstall(args: argparse.Namespace) -> dict[str, object]:
    return cast("dict[str, object]", getattr(args, "uninstall_answer", {}))


def _agent_logout(args: argparse.Namespace) -> dict[str, object]:
    return cast("dict[str, object]", getattr(args, "logout_answer", {}))


def _agent_trust(args: argparse.Namespace) -> dict[str, object]:
    return cast("dict[str, object]", getattr(args, "trust_answer", {}))


def _agent_usage(args: argparse.Namespace) -> dict[str, object]:
    return cast("dict[str, object]", getattr(args, "usage_answer", {}))


AGENT_FIELDS: dict[str, Callable[[argparse.Namespace], dict[str, object]]] = {
    "archive": _agent_archive,
    "profile": _agent_profile,
    "language": _agent_language,
    "logout": _agent_logout,
    "logs": _agent_logs,
    "memory": memory_cli.agent_fields,
    "plugins": _agent_plugins,
    "say": _agent_say,
    "speed": _agent_speed,
    "trust": _agent_trust,
    "usage": _agent_usage,
    "voice": _agent_voice,
    "tools": _agent_tools,
    "uninstall": _agent_uninstall,
}
# Commands whose own fields are given when they fail or are refused too: what an uninstall would
# remove is the answer an agent asks for before it gives `--yes`.
FIELDS_ON_FAILURE = frozenset({"uninstall"})


def answer_agent(args: argparse.Namespace) -> int:
    """Run the command and write its answer as one line of JSON (`jarvis.cliout`)."""
    name = args.command or "status"
    if name in INTERACTIVE and not (name == "logs" and getattr(args, "files", False)):
        said = f"{name} is interactive: run it in a terminal, without --agent"
        cliout.emit({"command": name, "ok": False, "exit": 2, "errors": [said]})
        return 2
    out, err = io.StringIO(), io.StringIO()
    answer: dict[str, object] = {"command": name}
    with cliout.captured(out, err):
        try:
            code = _run_for_agent(name, args, answer)
        except SystemExit as exc:  # a command that gives up the way argparse does
            code = exc.code if isinstance(exc.code, int) else 1
            if isinstance(exc.code, str):
                print(exc.code, file=sys.stderr)
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - the agent still gets its one line, and the traceback
            code = 1
            traceback.print_exc()
    answer |= {"ok": code == 0, "exit": code}
    printed, errors = _lines(out.getvalue()), _lines(err.getvalue())
    if name == "status" and printed:
        answer |= json.loads(printed[-1])
    elif name not in AGENT_FIELDS and name != "doctor":
        answer["output"] = printed
    if errors or (name not in AGENT_FIELDS and name not in {"doctor", "status"}):
        answer["errors"] = errors
    cliout.emit(answer)
    return code


def _run_for_agent(name: str, args: argparse.Namespace, answer: dict[str, object]) -> int:
    """Run command `name`, adding its own fields to `answer`; return its exit code."""
    if name == "doctor":
        report = doctor_report(args)
        answer |= _doctor_fields(report)
        return int(bool(report.failed))
    if name == "status":
        args.json = True
        return cmd_status(args)
    if _live_only(name):
        return 2
    code = COMMANDS[name](args)
    if name in AGENT_FIELDS and (code == 0 or name in FIELDS_ON_FAILURE):
        answer |= AGENT_FIELDS[name](args)
    return code


def _doctor_fields(report: DoctorReport) -> dict[str, object]:
    checks = [
        {"status": "ok" if ok else "fail", "what": what, "fix": "" if ok else fix}
        for ok, what, fix in report.checks
    ]
    checks += [{"status": "ok", "what": line, "fix": ""} for line in report.verified]
    notes = [cliout.strip(cliout.note(line))[len("note ") :] for line in report.notes]
    return {"checks": checks, "notes": notes, "summary": report.summary}
