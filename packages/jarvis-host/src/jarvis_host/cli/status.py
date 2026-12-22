"""What Jarvis is doing now, and the commands that steer the running service."""

import contextlib
import json
import sys
from typing import TYPE_CHECKING

from jarvis import config, paths, profiles
from jarvis.audit import AuditLog
from jarvis_host import control, modes, ramguard, services
from jarvis_host.app import voice_busy, with_remote_metadata
from jarvis_host.cli import performance
from jarvis_host.cli.common import load_config, probe_fields, probe_strata, strata_client
from jarvis_host.cli.doctor import spotify_login
from jarvis_host.cli.lifecycle import cmd_logs, load_bar
from jarvis_host.cli.settings import pc_audio_summary
from jarvis_host.cli.units import StrataUnits, unit_state
from jarvis_host.services import JARVIS_UNIT, STRATA_UNIT

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable


def _switcher(cfg: config.Config, source: str) -> modes.Switcher:
    """Return the switch of modes for a command or a window, audited as coming from `source`."""
    audit = AuditLog(paths.audit_file(), tags={"via": source}, privacy=cfg.privacy)
    return modes.Switcher(
        cfg, StrataUnits(), strata_client, audit, busy=voice_busy, ram_reason=ramguard.switch_reason
    )


def model_report(cfg: config.Config) -> list[str]:
    """Return what `jarvisctl model` and the chat's /model show: the mode and each mode's model."""
    state = modes.read_state()
    if cfg.strata.mode == "remote":
        probe = probe_strata(cfg)
        served = with_remote_metadata(cfg, probe)
        return [
            f"mode: {state.mode}",
            probe.report(cfg.model.model),
            f"context: {served.strata.context:,} tokens in either mode",
            "Use model normal or model coding to change client settings without changing Strata.",
        ]
    if cfg.strata.mode == "backend":
        return [probe_strata(cfg).report(services.model_name(cfg), "Strata backend")]
    running = unit_state(STRATA_UNIT) == "active"
    loaded = (strata_client(cfg).status() if running else None) or "server not running"
    lines = [f"mode: {state.mode} (model {loaded})"]
    for mode in modes.MODES:
        served = modes.effective(cfg, mode)
        mark = "*" if mode == state.mode else " "
        name = services.model_title(served) or services.model_name(served)
        shown = f"{name}, {served.strata.context:,} tokens of context"
        lines.extend((f"{mark} {mode}: {shown}", f"    {modes.PURPOSE[mode]}"))
    if not modes.own_model(cfg):
        lines.append(
            "coding mode has no model of its own (strata.coding_run_config is unset): it "
            "changes the limits, the context and the prompt"
        )
    after = cfg.coding.back_after_s
    if state.mode == "coding" and after:
        lines.append(f"back to normal after {after / 60:.0f} minutes unused")
    lines.append("switch with: model normal | model coding")
    return lines


def _no_switch(to: str) -> str:
    """Return why mode `to` is not switched to, "" when it may be."""
    if to not in modes.MODES:
        return f"No mode {to}: it is normal or coding."
    if paths.profile() == paths.SANDBOX:  # the server is live's too, and never switched here
        return "The sandbox shares the model server and never switches its mode."
    return ""


def switch_model(  # ruff: ignore[too-many-parameters] - the switch and how the caller shows it
    cfg: config.Config,
    to: str,
    say: Callable[[str], None],
    source: str,
    *,
    only_if: Callable[[], bool] = lambda: True,
    waiting: Callable[[modes.Mode], contextlib.AbstractContextManager[object]] = (
        lambda _to: contextlib.nullcontext()
    ),
) -> str:
    """Switch to mode `to` for the owner if `only_if` still allows it under the mode lock.

    `waiting` is held while the model loads (the terminal's progress line).
    """
    if refusal := _no_switch(to):
        return refusal
    wanted: modes.Mode = "coding" if to == "coding" else "normal"
    done = _switcher(cfg, source).switch(
        wanted,
        "owner",
        say,
        only_if=only_if,
        waiting=waiting,
    )
    if done.error:
        return done.error
    if done.stopped:
        return ""  # the request was stopped before the switch
    name = modes.model_name(cfg, done.mode)
    if cfg.strata.mode == "remote":
        return (
            f"Now in {done.mode} mode on this client."
            if done.changed
            else (f"Already in {done.mode} mode on this client. The remote model stays the same.")
        )
    if not done.changed:
        return f"Already in {done.mode} mode ({name})."
    took = (
        f", loaded in {done.seconds:.0f} s"
        if done.loaded
        else ", still loading"
        if done.loading
        else ", model server restarted"
        if done.restarted
        else ""
    )
    return f"Now in {done.mode} mode: {name}{took}."


def cmd_model(args: argparse.Namespace) -> int:
    """Show the mode and the models, or switch between normal and coding mode."""
    cfg = load_config()
    if args.mode is None:
        print("\n".join(model_report(cfg)))
        return 0
    line = switch_model(cfg, args.mode, print, "cli", waiting=load_bar)
    print(line)
    return 0 if line.startswith(("Now in", "Already in")) else 1


# How a model server that cannot be reached is named to the owner.
_MODEL_SHOWN = {
    "unreachable": "server unreachable",
    "missing": "file missing (is its drive mounted?)",
}


def cmd_status(args: argparse.Namespace) -> int:
    """Print what the running Jarvis is doing, or the model state when it is not running."""
    cfg = load_config()
    if cfg.strata.mode != "local":
        return _split_status(cfg, as_json=args.json)
    reply = control.send("status")
    running = reply is not None
    shown: dict[str, object]
    if reply is not None and reply.get("ok"):
        shown = {key: value for key, value in reply.items() if key != "ok"}
    else:
        strata = strata_client(cfg)
        model = strata.status() or control.unreachable_model(strata)
        shown = {"state": "unavailable", "paused": False, "model": model}
        if reply is not None:
            shown["error"] = str(reply.get("error", "no answer"))
    shown["running"] = running
    shown |= profiles.status_fields(shown.get("profile"))
    if getattr(args, "performance", False):
        data = performance.snapshot(strata_client(cfg).local_metrics())
        shown["performance"] = data
        if not args.json:
            print("\n".join(performance.lines(data)))
    if args.json:  # a status bar reads the state from the JSON, whatever it is
        print(json.dumps(shown))
        return 0
    where = f"profile: {shown['profile']}"
    if "error" in shown:
        said = f"running but not answering ({shown['error']}), model: {shown['model']}"
        print(f"jarvis: {said}, {where}")
        return 1
    model = _MODEL_SHOWN.get(str(shown["model"]), shown["model"])
    if running:
        state = shown.get("state")
        print(
            f"jarvis: {state}, {where}"
            if state == "model loading"
            else f"jarvis: {state}, model: {model}, {where}"
        )
        return 0
    print(f"jarvis: not running, model: {model}, {where}")
    return 0 if shown["model"] not in _MODEL_SHOWN else 1


def _split_status(cfg: config.Config, *, as_json: bool) -> int:
    remote = cfg.strata.mode == "remote"
    reply = control.send("status") if remote else None
    unit = JARVIS_UNIT if remote else STRATA_UNIT
    running = unit_state(unit) in {"active", "activating"}
    if reply and reply.get("ok") and "model_reachable" in reply:
        shown = {key: value for key, value in reply.items() if key != "ok"}
    else:
        probe = probe_strata(cfg)
        name = cfg.model.model if remote else services.model_name(cfg)
        shown = probe_fields(probe, name)
        shown["state"] = str(reply.get("state", "unavailable")) if reply else "unavailable"
        shown["paused"] = bool(reply and reply.get("paused"))
    shown["running"] = running
    shown |= profiles.status_fields(shown.get("profile"))
    if as_json:
        print(json.dumps(shown))
        return 0
    label = "remote model server" if remote else "Strata backend"
    prefix = f"jarvis: {shown['state'] if running else 'not running'}, " if remote else ""
    detail = (
        f"reachable, {shown['model_name']} ({shown['model']}, {shown['model_latency_ms']} ms)"
        if shown["model_reachable"]
        else f"{shown['model_issue'] or 'unreachable'} ({shown['model_latency_ms']} ms)"
    )
    print(f"{prefix}{label} {detail}")
    return 0 if shown["model_reachable"] else 1


def _control(command: str, done: Callable[[dict[str, object]], str]) -> int:
    reply = control.send(command)
    if reply is None:
        print("jarvis: not running (start it with `jarvisctl start`)")
        return 1
    if not reply.get("ok"):
        print(f"jarvis: {reply.get('error', 'the command failed')}")
        return 1
    print(f"jarvis: {done(reply)}")
    return 0


def cmd_pause(_args: argparse.Namespace) -> int:
    """Let go of the microphone and free the model until `resume`."""
    return _control("pause", lambda r: "paused" if r.get("changed") else "already paused")


def cmd_resume(_args: argparse.Namespace) -> int:
    """Listen again after `pause`."""
    return _control("resume", lambda r: "listening again" if r.get("changed") else "was not paused")


def cmd_hush(_args: argparse.Namespace) -> int:
    """Stop Jarvis speaking now."""
    return _control("hush", lambda _r: "hushed")


def cmd_unload(_args: argparse.Namespace) -> int:
    """Free the model now."""
    cfg = load_config()
    if cfg.strata.mode == "remote":
        print("The remote model is managed on the backend. Run jarvisctl unload there.")
        return 1
    ok = strata_client(cfg).unload()
    print("model unloaded" if ok else "could not unload (busy or unreachable)")
    return 0 if ok else 1


# How a systemd unit's state is named to the owner.
_UNIT_SHOWN = {"active": "running", "inactive": "stopped", "activating": "starting"}


def cmd_overview(args: argparse.Namespace) -> int:
    """Show what is running and the model state, then follow the live log."""
    cfg = load_config()
    if cfg.strata.mode != "local":
        return _split_status(cfg, as_json=False)
    voice, server = unit_state(JARVIS_UNIT), unit_state(STRATA_UNIT)
    state = strata_client(cfg).status() if server == "active" else None
    shown = (_UNIT_SHOWN.get(unit, unit) for unit in (voice, server))
    print("jarvis: {}   model server: {}".format(*shown), end="")
    print(f"   model: {state}" if state else "")
    print(f"pc audio: {pc_audio_summary(cfg.audio)}")
    ok, login, fix = spotify_login(cfg)
    print(login if ok else f"{login}: run {fix}")
    print("All commands: jarvisctl help")
    if voice != "active":
        print("Jarvis is not running; start it with: jarvisctl start")
        return 0
    if not sys.stdout.isatty():
        return 0
    print("live log (Ctrl+C to leave; Jarvis keeps running):")
    return cmd_logs(args)
