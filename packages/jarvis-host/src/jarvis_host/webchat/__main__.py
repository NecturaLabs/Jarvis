"""Serve Jarvis Chat or manage its tester allowlist."""

import argparse
import contextlib
import logging
import os
import signal
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from jarvis import config, logfiles
from jarvis.logline import event, ms_since
from jarvis_host import enginelink, hostprogram, services, stratalog
from jarvis_host.app import strata_model, switched_off
from jarvis_host.logsetup import log_start, setup_logging
from jarvis_host.settingscheck import compare_in_background
from jarvis_host.webchat import front
from jarvis_host.webchat.auth import AuthError, AuthStore, DiscordAuth, GoogleAuth, OAuthProvider
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.coldstore import start_sweeper
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.gateway_research import ResearchGateway
from jarvis_host.webchat.images import sweep
from jarvis_host.webchat.profile import SpotifyLink
from jarvis_host.webchat.profilefiles import held
from jarvis_host.webchat.sandbox import Limits, Sandbox, speech_wanted
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.services import ServiceMonitor
from jarvis_host.webchat.speech import Speech, forget_unsent
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.transport import TlsHttp3Server, ensure_self_signed_cert
from jarvis_host.webchat.usage import TIERS, UsageStore
from jarvis_host.webchat.videos import VideoHost
from jarvis_host.webchat.workspaces import Workspaces

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import ToolsConfig
    from jarvis.config_webchat import WebchatConfig

LOG = logging.getLogger(__name__)
MAX_PORT = 65535
MAX_SLOTS = 8
MAX_COMMAND_S = 3600  # the longest one command may be allowed to run (the worker checks it too)
type Listener = Server | TlsHttp3Server | front.FrontServer

DRAIN_S = 20.0  # how long a restart waits for running requests to be set aside


def _origin(value: str) -> str:
    parts = urlsplit(value)
    canonical = value == f"{parts.scheme}://{parts.netloc.lower()}"
    secure = parts.scheme == "https" or (parts.scheme == "http" and parts.hostname == "127.0.0.1")
    if not canonical or not secure or not parts.hostname or "@" in parts.netloc:
        msg = "Use a canonical HTTPS site origin or an HTTP origin on 127.0.0.1."
        raise argparse.ArgumentTypeError(msg)
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--state-dir", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--local", action="store_true", help="single-user loopback preview")
    mode.add_argument("--allow", metavar="DISCORD_ID", help="allow a Discord user ID")
    mode.add_argument("--revoke", metavar="DISCORD_ID", help="revoke a Discord user ID")
    mode.add_argument("--allow-google", metavar="EMAIL", help="allow a Google email address")
    mode.add_argument("--revoke-google", metavar="EMAIL", help="revoke a Google email address")
    mode.add_argument(
        "--tier",
        nargs=2,
        metavar=("TIER", "ACCOUNT"),
        help="give an approved Google email or Discord ID a usage tier (T0 to T3)",
    )
    mode.add_argument(
        "--usage", action="store_true", help="print each account's use and the cache hit rate"
    )
    mode.add_argument(
        "--reset-usage", metavar="ACCOUNT", help="clear usage for a Google email or Discord ID"
    )
    mode.add_argument(
        "--reset-all-usage", action="store_true", help="clear usage for every approved account"
    )
    parser.add_argument("--discord", type=Path, help="private Discord credentials JSON")
    parser.add_argument("--google", type=Path, help="private Google OAuth credentials JSON")
    parser.add_argument("--origin", type=_origin, help="backend origin for OAuth callbacks")
    parser.add_argument(
        "--page", type=_origin, help="origin of the separately hosted page (e.g. on Netlify)"
    )
    parser.add_argument("--owner", action="store_true", help="mark an approved account as owner")
    parser.add_argument(
        "--workspaces", type=Path, help="directory for per-profile workspace images"
    )
    parser.add_argument("--fuse2fs", type=Path, help="path to the signed FUSE filesystem driver")
    parser.add_argument(
        "--agent-browser",
        type=Path,
        help="path to the agent-browser binary to bind into profile sandboxes",
    )
    parser.add_argument(
        "--spotify", action="store_true", help="offer profile-local Spotify linking"
    )
    parser.add_argument("--slots", type=int, default=1)
    parser.add_argument(
        "--command-seconds",
        type=int,
        default=300,
        help="seconds one workspace shell command may run (1 to 3600; default 300)",
    )
    parser.add_argument(
        "--https",
        action="store_true",
        help="serve HTTPS with HTTP/3, HTTP/2 and HTTP/1.1 using a self-signed certificate",
    )
    parser.add_argument("--tls-cert", type=Path, help="PEM certificate chain for HTTPS/HTTP3")
    parser.add_argument("--tls-key", type=Path, help="PEM private key for HTTPS/HTTP3")
    return parser


def main() -> None:
    """Bind the loopback server or change which accounts can enter."""
    parser = _parser()
    args = parser.parse_args()
    if not 1 <= args.port <= MAX_PORT or not 1 <= args.slots <= MAX_SLOTS:
        parser.error(f"Use port 1 to {MAX_PORT} and 1 to {MAX_SLOTS} inference slots.")
    if not 1 <= args.command_seconds <= MAX_COMMAND_S:
        parser.error(f"Use 1 to {MAX_COMMAND_S} seconds for a command.")
    changes = (
        (args.allow, False, True),
        (args.revoke, False, False),
        (args.allow_google, True, True),
        (args.revoke_google, True, False),
    )
    change = next((entry for entry in changes if entry[0] is not None), None)
    providers = bool(args.discord or args.google)
    resetting = args.reset_usage is not None or args.reset_all_usage
    if providers == (
        args.local or change is not None or bool(args.tier) or args.usage or resetting
    ):
        parser.error("Choose --local, OAuth credentials, or an allowlist command.")
    if args.owner and (change is None or not change[2]):
        parser.error("--owner requires --allow or --allow-google.")
    os.umask(0o077)
    store = AuthStore(args.state_dir / "access.sqlite3")
    if resetting:
        profiles = (
            {profile for _, accounts in store.accounts() for profile in accounts}
            if args.reset_all_usage
            else set(_profiles(parser, store, args.reset_usage))
        )
        usage = UsageStore(args.state_dir / "usage.sqlite3")
        usage.reset_many(profiles, "all", actor="server command")
        noun = "account" if len(profiles) == 1 else "accounts"
        print(f"Usage reset for {len(profiles)} {noun}.")
        return
    if args.tier:
        _set_tier(parser, args.state_dir, store, args.tier)
        return
    if args.usage:
        print_usage(
            store,
            UsageStore(args.state_dir / "usage.sqlite3", config.load().testers, store.is_owner),
        )
        return
    if change is not None:
        account, google, permitted = change
        update = store.allow if google else store.allow_discord
        try:
            update(account, permitted=permitted, owner=args.owner)
        except ValueError:
            parser.error("Use the primary Google email or numeric Discord ID.")
        print("Tester approved." if permitted else "Tester access revoked.")
    else:
        _serve(parser, args, store)


def _profiles(parser: argparse.ArgumentParser, store: AuthStore, account: str) -> list[str]:
    """Find every signed-in profile linked to one approved account."""
    try:
        profiles = store.profiles_of(account)
    except ValueError:
        parser.error("Use the primary Google email or numeric Discord ID.")
    if not profiles:
        parser.error("No approved account that has signed in matched. Try again after sign-in.")
    return profiles


def _set_tier(
    parser: argparse.ArgumentParser, state_dir: Path, store: AuthStore, change: list[str]
) -> None:
    """Give every profile of one approved person a tier, as the owner's change (ADR 0061)."""
    tier, account = change
    if tier not in TIERS:
        parser.error(f"Use one of {', '.join(TIERS)}.")
    profiles = _profiles(parser, store, account)
    usage = UsageStore(state_dir / "usage.sqlite3", config.load().testers, store.is_owner)
    for profile in profiles:
        usage.set_tier(profile, tier, actor="server command")
    print(f"Tier {tier} set.")


def print_usage(store: AuthStore, usage: UsageStore, now: float | None = None) -> None:
    """Print each account's tier and use, then the share of prompt tokens Strata had cached."""
    clock = time.time() if now is None else now
    for person, profiles in store.accounts():
        for profile in profiles:
            used = usage.usage(profile)
            windows = (("5 h", used.five), ("week", used.week))
            parts = [
                f"{name} {window.used:,}" + (f"/{window.limit:,}" if window.limit else "")
                for name, window in windows
            ]
            label = person["label"] or person["id"]
            print(f"{label} ({used.tier}{', paused' if used.paused else ''}): {', '.join(parts)}")
    cached = usage.cache_share(clock - 86_400)
    words = "no calls" if cached is None else f"{cached:.0%} of prompt tokens"
    print(f"Strata cache hits in the last 24 h: {words}.")


def forget_worker_logs(profiles: Path, keep_days: int) -> None:
    """Delete the logs that the web's agents wrote in each profile, once they are too old.

    Agents did so before ADR 0074. Their lines go to this server's files now, so nothing else would
    ever delete the old ones, which may hold what was asked.
    """
    today = datetime.now().astimezone().date()
    for profile in profiles.resolve().glob("*/"):
        with (
            contextlib.suppress(OSError),  # there are none, or a link is there
            held(profile, profile / "state/jarvis/logs", make=False) as logs,
        ):
            logfiles.prune(logs, keep_days, today)


def forgetting(keep_days: int) -> Callable[[Path], None]:
    """Return what the regular sweep deletes below the profiles: what was kept too long."""

    def forget(profiles: Path) -> None:
        forget_unsent(profiles)
        forget_worker_logs(profiles, keep_days)

    return forget


def _usage(args: argparse.Namespace, cfg: config.Config, store: AuthStore) -> UsageStore:
    """Each account's use of its tier; without sign-in the one person is the owner (preview)."""
    signed_in = bool(args.discord or args.google)
    owner = store.is_owner if signed_in else lambda _profile: True
    return UsageStore(args.state_dir / "usage.sqlite3", cfg.testers, owner)


def _load_auth[T: OAuthProvider](
    provider: type[T], path: Path | None, origin: str, store: AuthStore
) -> T | None:
    if path is None:
        return None
    try:
        return provider.load(path, origin, store)
    except AuthError, OSError, ValueError:
        name = provider.__name__.removesuffix("Auth")
        msg = f"The private {name} credentials file could not be read."
        raise AuthError(msg) from None


def _tls_paths(
    parser: argparse.ArgumentParser, args: argparse.Namespace, origin: str
) -> tuple[Path, Path] | None:
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error("--tls-cert and --tls-key must be given together.")
    if args.https and args.tls_cert:
        parser.error("Use either --https or --tls-cert/--tls-key, not both.")
    if args.tls_cert and args.tls_key:
        return args.tls_cert, args.tls_key
    if args.https:
        host = urlsplit(origin).hostname or ""
        return ensure_self_signed_cert(args.state_dir / "tls", (host,) if host else ())
    return None


def listener(
    port: int, site: Site, tls: tuple[Path, Path] | None, settings: WebchatConfig
) -> Listener:
    """Bind the address, for the server the settings choose."""
    # Before anyone asks: HTML that comes to the artifacts from now on is no page (ADR 0085).
    site.artifact_store().prepare()
    if settings.server == "rust":
        path = front.program(settings)
        try:
            return (
                front.serve_https(path, port, site, *tls)
                if tls
                else front.serve_http(path, port, site)
            )
        except front.FrontError as exc:
            LOG.error(  # ruff: ignore[logging-error-instead-of-exception] - its words say it all
                "The Python server holds the address, not the Rust one: %s",
                exc,
                extra={"event": "program.refused", "fields": {"program": front.NAME}},
            )
    return TlsHttp3Server(port, site, *tls) if tls else Server(port, site)


def drain_on_term(site: Site, server: Listener) -> None:
    """On SIGTERM take no new request, set the running ones aside to resume, then stop."""

    def stop() -> None:
        began = time.perf_counter()
        cut = site.chat.drain(DRAIN_S)
        server.shutdown()
        event(
            LOG,
            "program.stopped",
            "The web server stopped",
            cut_runs=cut,
            duration_ms=ms_since(began),
        )

    def on_term(_signal: int, _frame: object) -> None:
        # The listener's loop runs on this thread: stopping it must be done from another.
        threading.Thread(target=stop, name="jarvis-web-drain", daemon=True).start()

    signal.signal(signal.SIGTERM, on_term)


def resume_cut_runs(site: Site, store: AuthStore, state_dir: Path) -> None:
    """Take up the requests the last stop set aside, each in its own profile."""
    resumed = site.chat.resume_runs(
        state_dir,
        lambda profile: Chats(state_dir / "profiles" / profile / "chat.sqlite3"),
        lambda profile: (lambda: store.approved(profile)) if site.auth_store is not None else None,
    )
    if resumed:
        event(LOG, "web.runs.resumed", "Requests a restart cut go on", runs=resumed)


def with_engine(
    sandbox: Sandbox,
    settings: WebchatConfig,
    store: AuthStore,
    tools: ToolsConfig,
) -> Sandbox | EngineSandbox:
    """Let the Rust engine answer whom `[webchat]` names; without a usable one, Python answers."""
    others: set[str] = set()
    for account in settings.engine_accounts:
        try:
            found = store.profiles_of(account)
        except ValueError:
            found = []
        if not found:
            LOG.warning("[webchat] engine_accounts names an account that has not signed in.")
        others.update(found)
    path = enginelink.program(settings.engine_program)
    why = enginelink.problem(path)
    if settings.engine == "python" and not others and why:
        return sandbox  # with a usable engine, a request it began before a restart goes on
    if why:
        why = hostprogram.nameless(why, path)
        LOG.error("The Rust engine does not answer: %s. The Python worker does.", why)
        return sandbox
    return EngineSandbox(sandbox, path, settings.engine, frozenset(others), tools=tools)


def _serve(  # ruff: ignore[too-many-locals] - the server's parts, wired together here
    parser: argparse.ArgumentParser, args: argparse.Namespace, store: AuthStore
) -> None:
    began = time.perf_counter()
    setup_logging("web")
    stratalog.move_when_full()
    scheme = "https" if args.https or args.tls_cert or args.tls_key else "http"
    loopback = f"{scheme}://127.0.0.1:{args.port}"
    origin = args.origin or loopback
    if origin != loopback and (origin.startswith("http:") or args.local):
        parser.error(f"The HTTP origin must be {loopback}.")
    tls_pair = _tls_paths(parser, args, origin)
    try:
        discord = _load_auth(DiscordAuth, args.discord, origin, store)
        google = _load_auth(GoogleAuth, args.google, origin, store)
    except AuthError as exc:
        parser.error(str(exc))
    if (discord or google) and not args.workspaces:
        parser.error("Web sign-in requires isolated workspaces.")
    if bool(args.workspaces) != bool(args.fuse2fs):
        parser.error("--workspaces and --fuse2fs must be given together.")
    disks = Workspaces(args.workspaces, args.fuse2fs) if args.workspaces and args.fuse2fs else None
    cfg = config.load()
    spotify = cfg.spotify.client_id if args.spotify else ""
    if args.spotify and (not spotify or not (discord or google) or disks is None):
        parser.error("--spotify requires isolated profiles, sign-in and a configured Spotify app.")
    sandbox = (
        Sandbox(
            disks,
            spotify,
            cfg.research.searxng_url,
            agent_browser=args.agent_browser,
            videos=VideoHost(),
            limits=Limits.from_config(cfg, args.command_seconds),
        )
        if disks
        else None
    )
    if sandbox is not None:
        sandbox = with_engine(sandbox, cfg.webchat, store, cfg.tools)
    key = services.read_key(cfg)
    if not key:
        parser.error("The installed Jarvis configuration has no Strata key.")
    sweep(args.state_dir)  # pictures left waiting while the service was down
    old = forgetting(cfg.logging.keep_days)
    start_sweeper(args.state_dir / "profiles", threading.Event(), old)
    usage = _usage(args, cfg, store)
    site = Site(
        origin,
        args.state_dir,
        ChatService(
            strata_model(cfg, key),
            args.slots,
            sandbox,
            Speech(cfg),
            vision=services.reads_pictures(cfg),
            on_spent=lambda profile, spent: usage.record(profile, spent, channel="web"),
            on_workspace_written=lambda profile, amount: usage.record_transfer(
                profile, "upload", amount, source="agent"
            ),
        ),
        discord,
        loopback,
        SpotifyLink(spotify, store, cfg.tools) if spotify else None,
        page=args.page or "",
        google=google,
        testers=cfg.testers,
        research=ResearchGateway.of(cfg),
        services=ServiceMonitor(
            "" if "web_search" in switched_off(cfg) else cfg.research.searxng_url
        ),
        usage=usage,
        tools=cfg.tools,
    )
    try:
        bound = listener(args.port, site, tls_pair, cfg.webchat)
        with speech_wanted(cfg), bound as server:
            if site.chat.speech is not None:
                site.chat.speech.warm()
            protocols = " (HTTP/3, HTTP/2, HTTP/1.1)" if tls_pair is not None else ""
            print(f"Jarvis Chat is listening at {site.origin}{protocols}", flush=True)
            log_start(began)
            compare_in_background()
            drain_on_term(site, server)
            resume_cut_runs(site, store, args.state_dir)
            server.serve_forever()
    finally:
        if disks is not None:
            disks.close()


if __name__ == "__main__":
    main()
