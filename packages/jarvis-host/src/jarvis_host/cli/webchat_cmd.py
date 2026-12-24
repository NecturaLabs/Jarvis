"""`jarvisctl webchat` and `jarvisctl migrate-paths` host commands."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Final

from jarvis import cliout, config, contract
from jarvis_host import paths as host_paths
from jarvis_host.cli import doctor
from jarvis_host.services import said

if TYPE_CHECKING:
    import argparse

_SAID: dict[str, str] = contract.jarvisctl()["webchat"]
# How the script ends without its program, too: systemd does not start the server again then.
NO_PROGRAM: Final = 127


def cmd_migrate_paths(args: argparse.Namespace) -> int:
    """Idempotently copy legacy owner host config/state/cache from `jarvis/` to `jarvis-host/`."""
    dry_run = bool(getattr(args, "dry_run", False))
    report = host_paths.migrate_paths(dry_run=dry_run)
    args.migrate_answer = {
        "dry_run": report.dry_run,
        "copied": list(report.copied),
        "skipped": list(report.skipped),
        "host_config_dir": str(host_paths.host_config_dir()),
        "host_state_dir": str(host_paths.host_state_dir()),
        "host_cache_dir": str(host_paths.host_cache_dir()),
    }
    for item in report.copied:
        print(cliout.check(said("moves_would" if dry_run else "moves_copied", item=item), ok=True))
    if not report.copied:
        print(cliout.note(said("moves_nothing")))
    if report.skipped:
        print(cliout.note(said("moves_skipped", count=len(report.skipped))))
    return 0


def cmd_webchat(args: argparse.Namespace) -> int:
    """Do what `jarvisctl webchat` was asked for (`contracts/jarvisctl.json` lists it)."""
    match args.webchat_action:
        case "serve":
            return _serve(args)
        case "maintenance":
            return _maintenance(args)
        case "filter":
            return _filter(args)
        case _:
            from jarvis_host.cli.webchat_accounts import cmd_accounts  # ruff: ignore[import-outside-top-level] - the accounts' files, which no other command needs

            return cmd_accounts(args)


def _serve(args: argparse.Namespace) -> int:
    """Serve Jarvis Web with `jarvis-web`.

    Nothing serves in its place when it cannot be used: what is wrong and what mends it is said.
    """
    from jarvis_host.webchat import program  # ruff: ignore[import-outside-top-level] - as above

    try:
        path = program.program(config.load().webchat)
    except config.ConfigError as exc:
        print(_SAID["wrong"].format(why=exc), file=sys.stderr)
        return 2
    why, fix = program.problem(path), ""
    if why:
        fix = doctor.program_fix(path)
    else:
        try:
            return program.run(path, _serve_options(args))
        except OSError as exc:
            why = f"{path} cannot be started: {exc}"
    whole = _SAID["not_whole"].format(why=why, fix=fix).rstrip()
    print(_SAID["wrong"].format(why=whole), file=sys.stderr)
    return NO_PROGRAM


def _maintenance(args: argparse.Namespace) -> int:
    """Close Jarvis Web to everyone but its owners, open it again, or say which it is."""
    from jarvis_host.webchat import maintenance  # ruff: ignore[import-outside-top-level] - as above

    if not (args.state_dir / "access.sqlite3").is_file():
        print(_SAID["no_state"].format(folder=args.state_dir), file=sys.stderr)
        return 2
    if args.switch:
        maintenance.switch(args.state_dir, closed=args.switch == "on")
    closed = maintenance.on(args.state_dir)
    print(_SAID["closed" if closed else "open"])
    return 0


def _filter(args: argparse.Namespace) -> int:
    """Show the filters of what others may use the web for, or switch one (ADR 0079)."""
    from jarvis_host.webchat import filterswitch  # ruff: ignore[import-outside-top-level] - as above

    if args.name and not args.switch:
        print(_SAID["filter_how"], file=sys.stderr)
        return 2
    if args.name:
        try:
            filterswitch.switch(args.name, on=args.switch == "on")
        except (ValueError, OSError) as exc:
            print(_SAID["filter_wrong"].format(why=exc), file=sys.stderr)
            return 2
    for state in filterswitch.states():
        name = ("filter_on" if state.on else "filter_off") if state.has_switch else "filter_always"
        said = _SAID[name]
        print(_SAID["filter"].format(name=state.name, state=said, about=state.about))
    return 0


def _serve_options(args: argparse.Namespace) -> list[str]:
    argv = [f"--state-dir={args.state_dir}"]
    for key in (
        "port",
        "slots",
        "command_seconds",
        "discord",
        "google",
        "origin",
        "page",
        "workspaces",
        "fuse2fs",
        "agent_browser",
        "tls_cert",
        "tls_key",
    ):
        value = getattr(args, key)
        if value is not None:
            argv.append(f"--{key.replace('_', '-')}={value}")
    argv.extend("--" + flag for flag in ("local", "spotify", "https") if getattr(args, flag))
    return argv
