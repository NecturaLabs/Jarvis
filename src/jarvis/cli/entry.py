"""Command-line entry point for `jarvis`."""

import io
import json
import logging
import os
import random
import sys
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, cast

from jarvis import (
    archivezip,
    cliout,
    config,
    control,
    modes,
    paths,
    pluginsync,
    privacy,
    update,
    voices,
)
from jarvis.app import SetupError, build
from jarvis.cli.common import VAD_MODEL, load_config
from jarvis.cli.doctor import DoctorReport, cmd_doctor, doctor_report, launch_for_update
from jarvis.cli.frontends import chat_window_lock, cmd_acp, cmd_ask, cmd_chat
from jarvis.cli.lifecycle import cmd_logs, cmd_restart, cmd_start, cmd_stop
from jarvis.cli.parser import build_parser, cmd_help
from jarvis.cli.run import Transcriber, cmd_run, transcribers, voice_service_lock
from jarvis.cli.settings import (
    CONSENT_SAID,
    all_tool_settings,
    cmd_consent,
    cmd_pc_audio,
    cmd_speed,
    cmd_tools,
    cmd_voice,
    cmd_wake,
)
from jarvis.cli.setup import cmd_setup, cmd_spotify_login
from jarvis.cli.status import (
    cmd_confirm,
    cmd_hush,
    cmd_model,
    cmd_overview,
    cmd_pause,
    cmd_resume,
    cmd_status,
    cmd_unload,
)
from jarvis.cli.units import RUNNING, unit_state
from jarvis.files import write_atomic
from jarvis.services import JARVIS_UNIT, STRATA_UNIT

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Sequence

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.audit import AuditLog
    from jarvis.toolswitch import ToolSetting

log = logging.getLogger(__name__)


def _update_plugins(cfg: config.Config, audit: AuditLog) -> None:
    """Bring the plugins up to date as part of `jarvis update --apply`."""
    pluginsync.update_all(cfg, launch_for_update, audit)


LISTEN_WAIT_S = 8.0  # how long a speech-test card waits for speech to start


def _listening() -> bool:
    """Whether a running Jarvis may hold the microphone: it runs, and has not said it is paused."""
    status = control.send("status", timeout=1.0)
    return status is not None and status.get("paused") is not True


def _listener(
    cfg: config.Config,
) -> tuple[Callable[[], NDArray[np.int16] | None], Callable[[], None]]:
    """Return a capture of one request as Jarvis takes it after the wake word, and its stop."""
    from jarvis.audio import MIC_STALL_S, Microphone, Vad  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
    from jarvis.voice import capture_utterance  # ruff: ignore[import-outside-top-level] - imports jarvis.audio

    mic = Microphone(cfg.audio.source, stall_s=MIC_STALL_S)
    vad = Vad(cfg.data_dir / VAD_MODEL)
    settings = cfg.audio.model_copy(
        update={"no_speech_timeout_s": max(cfg.audio.no_speech_timeout_s, LISTEN_WAIT_S)}
    )
    mic.start()

    def listen() -> NDArray[np.int16] | None:
        mic.drain()
        print("  listening…")
        return capture_utterance(mic.frames(), vad, settings).samples

    return listen, mic.stop


def _compare_scores(scores: list[Path]) -> int:
    """Print whether two saved scores differ beyond chance; return the exit code."""
    from jarvis import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis.audio

    if len(scores) != 2:  # ruff: ignore[magic-value-comparison] - a pair
        print("jarvis: compare takes two score files saved by `score --out`", file=sys.stderr)
        return 2
    try:
        first, second = (json.loads(path.read_text(encoding="utf-8")) for path in scores)
        print(speechtest.compare(first, second))
    except (OSError, ValueError) as exc:  # ScoreError is a ValueError
        print(f"jarvis: a score could not be read: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_speech_test(args: argparse.Namespace) -> int:
    """Record a private set of your requests, score speech-to-text on it, or compare two scores."""
    from jarvis import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis.audio
    from jarvis.audio import AudioError  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    if args.action == "compare":
        return _compare_scores(args.scores)
    cfg = load_config()
    folder = args.dir or cfg.data_dir / "speech-test"
    audio = cfg.audio.model_copy(
        update={
            key: value
            for key, value in (
                ("transcribe_engine", args.engine),
                ("transcribe_model", args.model),
                ("vocabulary_hint", False if args.no_hint else None),
            )
            if value is not None
        }
    )
    cfg = cfg.model_copy(update={"audio": audio})
    try:
        jarvis = build(cfg, via="speech-test")
    except SetupError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2
    if jarvis.ops is not None:
        jarvis.ops.refresh()  # your artists, for the cards and the hint
    if args.action == "record" and _listening():
        print("jarvis: Jarvis is listening; `jarvis pause` it first, then record", file=sys.stderr)
        return 1
    heard_with = f"{audio.transcribe_engine or 'default'} {audio.transcribe_model}".strip()
    artists = jarvis.ops.artist_names() if jarvis.ops is not None else []
    if args.action == "record" and not artists:
        print("No artists from Spotify, so every card is an open request.")
    try:
        # ValueError: a --model path TOML can't hold
        request, _answer = transcribers(cfg, jarvis.hint, "voxtype-speech-test.toml")
        if args.action == "record":
            return _record_set(cfg, folder, request, args, (artists, heard_with))
        print(f"Scoring {folder} with {heard_with} …")
        results = speechtest.score(folder, request, print)
    except (AudioError, speechtest.FolderError, OSError, ValueError) as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 1
    print(speechtest.report(results))
    if args.out is not None:
        write_atomic(args.out, json.dumps(results, ensure_ascii=False, indent=1) + "\n", 0o600)
        print(f"Saved each request's result to {args.out}.")
    return 0


def _record_set(
    cfg: config.Config,
    folder: Path,
    request: Transcriber,
    args: argparse.Namespace,
    about: tuple[list[str], str],
) -> int:
    """Record `args.count` cards into `folder`; return the exit code.

    `about` holds the owner's artists, for the cards, and the transcriber that hears first.
    """
    artists, heard_with = about
    from jarvis import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis.audio

    rng = random.Random()  # ruff: ignore[suspicious-non-cryptographic-random-usage] - card order
    to_say = speechtest.cards(artists, args.count, rng)
    print(f"Recording into {folder}. Say each card in your own words, as you would to Jarvis,")
    print("without the wake word.")
    listen, stop = _listener(cfg)
    try:
        saved = speechtest.record(
            folder,
            to_say,
            listen,
            request,
            ask=input,
            show=print,
            music=args.music,
            heard_with=heard_with,
        )
    finally:
        stop()
    print(f"Saved {saved} requests; `jarvis speech-test score` scores the set.")
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    """Export the local archive without starting any service."""
    debug_dir = os.environ.get("JARVIS_DEBUG_AUDIO_DIR")
    inputs = args.input_recordings
    if inputs is None and debug_dir and Path(debug_dir).is_dir():
        inputs = Path(debug_dir)
    try:
        saved = archivezip.export(paths.state_dir(), args.destination, input_recordings=inputs)
    except FileExistsError:
        print(f"jarvis: {args.destination} already exists", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"jarvis: could not export the archive: {exc}", file=sys.stderr)
        return 1
    args.archive_summary = {"path": str(args.destination), **asdict(saved)}
    print(
        cliout.note(
            f"Saved {saved.transcripts} transcripts, {saved.user_recordings} microphone WAVs and "
            f"{saved.jarvis_recordings} Jarvis WAVs to {args.destination}"
        )
    )
    return 0


def cmd_forget(_args: argparse.Namespace) -> int:
    """Delete everything Jarvis kept about the owner, once the owner typed the confirmation.

    Refused while anything of Jarvis could write it again: the voice service or a `jarvis run`
    (the voice-service lock), a chat window (its lock), a request any process is answering (a
    `jarvis ask`, a `jarvis acp` request, a chat or voice one: the mode-answering lock) and the
    model server (its unit, which holds the log). A `jarvis acp` that is open but idle holds
    nothing Jarvis can see, so the refusal cannot cover it: close it in T3 Code first. The locks
    are held while it deletes, so none of these can start meanwhile.
    """
    chat = chat_window_lock()
    if chat is None:
        print("jarvis: close the chat window first; it keeps its conversation.", file=sys.stderr)
        return 2
    try:
        voice = voice_service_lock()
    except OSError as exc:
        os.close(chat)
        print(f"jarvis: cannot check whether Jarvis runs: {exc}", file=sys.stderr)
        return 2
    try:
        if (why := _forget_blocked(voice_held=voice is None)) is not None:
            print(f"jarvis: {why}", file=sys.stderr)
            return 2
        return _forget_everything()
    finally:
        os.close(chat)
        if voice is not None:
            os.close(voice)


def _forget_blocked(*, voice_held: bool) -> str | None:
    """Return why nothing may be forgotten now (something of Jarvis runs), or None."""
    stop = "stop Jarvis first (`jarvis stop`, and close any `jarvis ask` or `jarvis acp`)"
    if voice_held or unit_state(JARVIS_UNIT) in RUNNING:
        return f"{stop}; the voice service would write it all again."
    if unit_state(STRATA_UNIT) in RUNNING:
        return f"{stop}; the model server is writing its log."
    with modes.nobody_answering() as free:
        if not free:
            return f"{stop}; a request is being answered."
    return None


def _forget_everything() -> int:
    """Say what `jarvis forget --everything` deletes, ask for the confirmation and delete it."""
    found = privacy.present()
    if not found:
        print("Nothing is kept: there is nothing to forget.")
        return 0
    print("This deletes, for good:")
    for item in found:
        print(f"  - {item.what}")
    print(
        "Your config, the model and voice files and Strata's key stay, as do the files Jarvis made "
        "for you and any copy you exported."
    )
    try:
        typed = input(f'Type "{privacy.FORGET_PHRASE}" to go on: ')
    except EOFError:
        typed = ""
    if typed.strip().lower() != privacy.FORGET_PHRASE:
        print("Nothing was deleted.")
        return 1
    deleted, failed = privacy.forget_everything()
    for what in deleted:
        print(cliout.check(f"deleted {what}", ok=True))
    for what in failed:
        print(cliout.check(f"could not delete {what}", "delete it by hand", ok=False))
    return 1 if failed else 0


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "help": cmd_help,
    "start": cmd_start,
    "stop": cmd_stop,
    "restart": cmd_restart,
    "logs": cmd_logs,
    "archive": cmd_archive,
    "forget": cmd_forget,
    "setup": cmd_setup,
    "spotify-login": cmd_spotify_login,
    "ask": cmd_ask,
    "acp": cmd_acp,
    "chat": cmd_chat,
    "run": cmd_run,
    "doctor": cmd_doctor,
    "update": lambda args: update.command(args, launch_for_update, _update_plugins),
    "status": cmd_status,
    "pause": cmd_pause,
    "resume": cmd_resume,
    "hush": cmd_hush,
    "confirm": cmd_confirm,
    "unload": cmd_unload,
    "pc-audio": cmd_pc_audio,
    "consent": cmd_consent,
    "tools": cmd_tools,
    "plugins": lambda args: pluginsync.command(args, launch_for_update),
    "speed": cmd_speed,
    "voice": cmd_voice,
    "wake": cmd_wake,
    "model": cmd_model,
    "speech-test": cmd_speech_test,
}


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `jarvis` command and return its exit code."""
    words = sys.argv[1:] if argv is None else list(argv)
    if cliout.agent_mode(asked=any(word in AGENT_FLAGS for word in words)):
        return _agent_main(words)
    args = build_parser().parse_args(words)
    if args.command is None:
        return cmd_overview(args)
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
    {"acp", "chat", "forget", "logs", "run", "ask", "speech-test", "spotify-login"}
)


def _lines(text: str) -> list[str]:
    return [cliout.strip(line) for line in text.splitlines() if line.strip()]


def _agent_speed(_args: argparse.Namespace) -> dict[str, object]:
    return {"speech_speed": config.load().audio.speech_speed}


def _agent_voice(_args: argparse.Namespace) -> dict[str, object]:
    audio = config.load().audio
    current = audio.voice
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
            }
            for v in voices.catalogue(audio.rvc)
        ],
    }


def _agent_consent(_args: argparse.Namespace) -> dict[str, object]:
    bypass = config.load().boundaries.bypass_consent
    return {"consent": "bypassed" if bypass else "asks", "said": CONSENT_SAID[bypass]}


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


AGENT_FIELDS: dict[str, Callable[[argparse.Namespace], dict[str, object]]] = {
    "archive": _agent_archive,
    "plugins": _agent_plugins,
    "speed": _agent_speed,
    "voice": _agent_voice,
    "consent": _agent_consent,
    "tools": _agent_tools,
}


def answer_agent(args: argparse.Namespace) -> int:
    """Run the command and write its answer as one line of JSON (`jarvis.cliout`)."""
    name = args.command or "status"
    if name in INTERACTIVE:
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
        except Exception:  # ruff: ignore[blind-except] - the agent still gets its one line, and the traceback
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
    code = COMMANDS[name](args)
    if code == 0 and name in AGENT_FIELDS:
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
