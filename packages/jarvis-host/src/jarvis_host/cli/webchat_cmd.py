"""`jarvisctl webchat` and `jarvisctl migrate-paths` host commands."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from jarvis import cliout, contract
from jarvis_host import paths as host_paths

if TYPE_CHECKING:
    import argparse

_SAID: dict[str, str] = contract.jarvisctl()["webchat"]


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
    verb = "would copy" if dry_run else "copied"
    if report.copied:
        for item in report.copied:
            print(cliout.check(f"{verb} {item}", ok=True))
    else:
        print(cliout.note("Nothing to migrate; jarvis-host paths are already populated."))
    if report.skipped:
        print(cliout.note(f"skipped {len(report.skipped)} existing or user-CLI entry/entries"))
    return 0


def cmd_webchat(args: argparse.Namespace) -> int:
    """Do what `jarvisctl webchat` was asked for (`contracts/jarvisctl.json` lists it)."""
    from jarvis_host.webchat import __main__ as webchat_main  # ruff: ignore[import-outside-top-level] - webchat loads TLS/HTTP3 stack only when invoked

    action: str = args.webchat_action
    if action in {"maintenance", "filter"}:
        return _maintenance(args) if action == "maintenance" else _filter(args)
    argv: list[str] = ["--state-dir", str(args.state_dir)]
    if action == "serve":
        _serve_options(args, argv)
    elif action in {"allow", "revoke"}:
        argv.extend([f"--{action}-google" if "@" in args.account else f"--{action}", args.account])
        if action == "allow" and args.owner:
            argv.append("--owner")
    elif action == "tier":
        argv.extend(["--tier", args.tier, args.account])
    elif action == "usage":
        argv.append("--usage")
    elif action == "reset-usage":
        if not _reset_options(args, argv):
            return 2
    else:
        print(f"jarvisctl webchat: unknown action {action!r}", file=sys.stderr)
        return 2

    old_argv = sys.argv
    try:
        sys.argv = ["jarvisctl webchat", *argv]
        webchat_main.main()
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    finally:
        sys.argv = old_argv
    return 0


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


def _reset_options(args: argparse.Namespace, argv: list[str]) -> bool:
    if args.all:
        argv.append("--reset-all-usage")
    elif args.account:
        argv.extend(["--reset-usage", args.account])
    else:
        print(_SAID["reset_whom"], file=sys.stderr)
        return False
    return True


def _serve_options(args: argparse.Namespace, argv: list[str]) -> None:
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
            argv.extend(["--" + key.replace("_", "-"), str(value)])
    argv.extend("--" + flag for flag in ("local", "spotify", "https") if getattr(args, flag))
