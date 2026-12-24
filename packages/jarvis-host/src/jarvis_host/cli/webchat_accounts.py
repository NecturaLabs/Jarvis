"""`jarvisctl webchat allow` to `reset-usage`: who may enter Jarvis Web, and how much each may use.

The program behind `jarvisctl` does the same (`host-rs/ctl/src/webchat.rs`).
"""

from __future__ import annotations

import os
import sys
import time
from typing import TYPE_CHECKING

from jarvis import cliout, config, contract
from jarvis_host.webchat.auth import AuthStore
from jarvis_host.webchat.usage import TIERS, UsageStore

if TYPE_CHECKING:
    import argparse
    from pathlib import Path

_SAID: dict[str, str] = contract.jarvisctl()["webchat"]


class RefusedError(Exception):
    """What was asked for cannot be done, and why."""


def cmd_accounts(args: argparse.Namespace) -> int:
    """Do what is asked for to the accounts of the site in `args.state_dir`."""
    if args.webchat_action == "reset-usage" and not (args.all or args.account):
        print(_SAID["reset_whom"], file=sys.stderr)
        return 2
    os.umask(0o077)
    try:
        _change(AuthStore(args.state_dir / "access.sqlite3"), args)
    except (RefusedError, config.ConfigError) as exc:
        print(_SAID["wrong"].format(why=exc), file=sys.stderr)
        return 2
    return 0


def _change(store: AuthStore, args: argparse.Namespace) -> None:
    match args.webchat_action:
        case "allow" | "revoke" as action:
            _permit(store, args, permitted=action == "allow")
        case "tier":
            _set_tier(args.state_dir, store, args.tier, args.account)
        case "usage":
            usage = args.state_dir / "usage.sqlite3"
            print_usage(store, UsageStore(usage, config.load().testers, store.is_owner))
        case _:
            _reset(store, args)


def _permit(store: AuthStore, args: argparse.Namespace, *, permitted: bool) -> None:
    update = store.allow if "@" in args.account else store.allow_discord
    try:
        update(args.account, permitted=permitted, owner=permitted and args.owner)
    except ValueError:
        raise RefusedError(_SAID["no_account"]) from None
    print(_SAID["approved" if permitted else "revoked"])


def _reset(store: AuthStore, args: argparse.Namespace) -> None:
    profiles = (
        {profile for _, accounts in store.accounts() for profile in accounts}
        if args.all
        else set(_profiles(store, args.account))
    )
    usage = UsageStore(args.state_dir / "usage.sqlite3")
    usage.reset_many(profiles, "all", actor="server command")
    said = _SAID["reset_one" if len(profiles) == 1 else "reset"]
    print(said.format(count=len(profiles)))


def _profiles(store: AuthStore, account: str) -> list[str]:
    """Find every signed-in profile linked to one approved account.

    Raises:
        RefusedError: it is no account, or nobody signed in with it.
    """
    try:
        profiles = store.profiles_of(account)
    except ValueError:
        raise RefusedError(_SAID["no_account"]) from None
    if not profiles:
        raise RefusedError(_SAID["nobody"])
    return profiles


def _set_tier(state_dir: Path, store: AuthStore, tier: str, account: str) -> None:
    """Give every profile of one approved person a tier, as the owner's change (ADR 0061).

    Raises:
        RefusedError: there is no such tier or account.
    """
    if tier not in TIERS:
        msg = f"Use one of {', '.join(TIERS)}."
        raise RefusedError(msg)
    profiles = _profiles(store, account)
    usage = UsageStore(state_dir / "usage.sqlite3", config.load().testers, store.is_owner)
    for profile in profiles:
        usage.set_tier(profile, tier, actor="server command")
    print(_SAID["tier"].format(tier=tier))


def print_usage(store: AuthStore, usage: UsageStore, now: float | None = None) -> None:
    """Print each account's tier and use, then the share of prompt tokens Strata had cached."""
    clock = time.time() if now is None else now
    for person, profiles in store.accounts():
        for profile in profiles:
            used = usage.usage(profile)
            windows = ((_SAID["five_hours"], used.five), (_SAID["week"], used.week))
            parts = [
                f"{name} {window.used:,}" + (f"/{window.limit:,}" if window.limit else "")
                for name, window in windows
            ]
            label = cliout.printable(str(person["label"] or person["id"]))
            paused = _SAID["paused"] if used.paused else ""
            said = _SAID["account"]
            print(said.format(label=label, tier=used.tier, paused=paused, windows=", ".join(parts)))
    cached = usage.cache_share(clock - 86_400)
    share = _SAID["cache_none"]
    if cached is not None:
        share = _SAID["cache_share"].format(share=f"{cached:.0%}")
    print(_SAID["cache"].format(share=share))
