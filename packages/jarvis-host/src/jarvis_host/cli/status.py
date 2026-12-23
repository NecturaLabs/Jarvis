"""What Jarvis is doing now, and the commands that steer the running service."""

import contextlib
import json
import sys
from typing import TYPE_CHECKING

from jarvis import config, contract, paths, profiles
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


# What `jarvisctl model` and the chat's /model show.
_MODEL: dict[str, str] = contract.jarvisctl()["model"]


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
    loaded = (strata_client(cfg).status() if running else None) or _MODEL["off"]
    lines = [_MODEL["mode"].format(mode=state.mode, state=loaded)]
    for mode in modes.MODES:
        served = modes.effective(cfg, mode)
        mark = "*" if mode == state.mode else " "
        name = services.model_title(served) or services.model_name(served)
        context = f"{served.strata.context:,}"
        lines += [
            _MODEL["one"].format(mark=mark, mode=mode, name=name, context=context),
            _MODEL["purpose"].format(purpose=modes.PURPOSE[mode]),
        ]
    if not modes.own_model(cfg):
        lines.append(_MODEL["no_own"])
    after = cfg.coding.back_after_s
    if state.mode == "coding" and after:
        lines.append(_MODEL["back"].format(minutes=f"{after / 60:.0f}"))
    lines.append(_MODEL["how"])
    return lines


def _no_switch(to: str) -> str:
    """Return why mode `to` is not switched to, "" when it may be."""
    if to not in modes.MODES:
        return services.said("switch_no_mode", to=to)
    if paths.profile() == paths.SANDBOX:  # the server is live's too, and never switched here
        return services.said("switch_sandbox")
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
        return services.said(
            "switch_now_remote" if done.changed else "switch_same_remote", mode=done.mode
        )
    if not done.changed:
        return services.said("switch_same", mode=done.mode, name=name)
    took = (
        services.said("switch_loaded", seconds=f"{done.seconds:.0f}")
        if done.loaded
        else services.said("switch_loading")
        if done.loading
        else services.said("switch_restarted")
        if done.restarted
        else ""
    )
    now = services.said("switch_now", mode=done.mode, name=name, took=took)
    return f"{now} {services.said('switch_off')}" if done.off else now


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
_MODEL_SHOWN: dict[str, str] = contract.jarvisctl()["no_model"]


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
    reply, line = control.send(command), control.SAID["line"]
    if reply is None:
        print(line.format(said=control.SAID["not_running"]))
        return 1
    if not reply.get("ok"):
        print(line.format(said=reply.get("error", control.SAID["failed"])))
        return 1
    print(line.format(said=control.SAID[done(reply)]))
    return 0


def cmd_pause(_args: argparse.Namespace) -> int:
    """Let go of the microphone and free the model until `resume`."""
    return _control("pause", lambda r: "pause" if r.get("changed") else "pause_same")


def cmd_resume(_args: argparse.Namespace) -> int:
    """Listen again after `pause`."""
    return _control("resume", lambda r: "resume" if r.get("changed") else "resume_same")


def cmd_hush(_args: argparse.Namespace) -> int:
    """Stop Jarvis speaking now."""
    return _control("hush", lambda _r: "hush")


_UNLOAD: dict[str, str] = contract.jarvisctl()["unload"]


def cmd_unload(_args: argparse.Namespace) -> int:
    """Free the model now."""
    cfg = load_config()
    if cfg.strata.mode == "remote":
        print(_UNLOAD["remote"])
        return 1
    ok = strata_client(cfg).unload()
    print(_UNLOAD["done" if ok else "failed"])
    return 0 if ok else 1


# How a systemd unit's state is named to the owner, and the lines of the overview.
_OVERVIEW: dict[str, dict[str, str]] = contract.jarvisctl()["overview"]


def cmd_overview(args: argparse.Namespace) -> int:
    """Show what is running and the model state, then follow the live log."""
    cfg = load_config()
    if cfg.strata.mode != "local":
        return _split_status(cfg, as_json=False)
    voice, server = unit_state(JARVIS_UNIT), unit_state(STRATA_UNIT)
    state = strata_client(cfg).status() if server == "active" else None
    units, said = _OVERVIEW["units"], _OVERVIEW["said"]
    shown = {"jarvis": units.get(voice, voice), "server": units.get(server, server)}
    model = said["model"].format(state=state) if state else ""
    print(said["services"].format(**shown) + model)
    print(said["pc_audio"].format(summary=pc_audio_summary(cfg.audio)))
    ok, login, fix = spotify_login(cfg)
    print(login if ok else said["to_mend"].format(login=login, fix=fix))
    print(said["help"])
    if voice != "active":
        print(said["not_running"])
        return 0
    if not sys.stdout.isatty():
        return 0
    print(said["log"])
    return cmd_logs(args)
