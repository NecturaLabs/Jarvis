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
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlsplit

from jarvis import cliout, config, contract, logfiles
from jarvis.logline import event, ms_since
from jarvis_host import enginelink, services, stratalog
from jarvis_host.app import strata_model, switched_off
from jarvis_host.logsetup import log_start, setup_logging
from jarvis_host.settingscheck import compare_in_background
from jarvis_host.webchat import behind, front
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
from jarvis_host.webchat.transport import TlsHttp3Server, ensure_self_signed_cert
from jarvis_host.webchat.usage import TIERS, UsageStore
from jarvis_host.webchat.videos import VideoHost
from jarvis_host.webchat.workspaces import Workspaces

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import ToolsConfig
    from jarvis.config_webchat import WebchatConfig

LOG = logging.getLogger(__name__)
_SAID: dict[str, str] = contract.jarvisctl()["webchat"]
MAX_PORT = 65535
_LIMITS: dict[str, int] = contract.LIMITS["web_server"]
MAX_SLOTS = _LIMITS["slots"]
# The longest one command may be allowed to run (the worker checks it too).
MAX_COMMAND_S = _LIMITS["command_s"]
type Listener = Server | TlsHttp3Server | front.FrontServer | behind.Behind

DRAIN_S = 20.0  # how long a restart waits for running requests to be set aside


def _origin(value: str) -> str:
    parts = urlsplit(value)
    canonical = value == f"{parts.scheme}://{parts.netloc.lower()}"
    secure = parts.scheme == "https" or (parts.scheme == "http" and parts.hostname == "127.0.0.1")
    if not canonical or not secure or not parts.hostname or "@" in parts.netloc:
        msg = _SAID["site_origin"]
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
    # `jarvis-web` holds the address and started this process, with a socket to it.
    parser.add_argument("--behind", action="store_true", help=argparse.SUPPRESS)
    return parser


def main() -> None:
    """Bind the loopback server or change which accounts can enter."""
    parser = _parser()
    args = parser.parse_args()
    if not 1 <= args.port <= MAX_PORT or not 1 <= args.slots <= MAX_SLOTS:
        parser.error(_SAID["ports"].format(port=MAX_PORT, slots=MAX_SLOTS))
    if not 1 <= args.command_seconds <= MAX_COMMAND_S:
        parser.error(_SAID["seconds"].format(seconds=MAX_COMMAND_S))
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
        parser.error(_SAID["choose"])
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
        said = _SAID["reset_one" if len(profiles) == 1 else "reset"]
        print(said.format(count=len(profiles)))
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
            parser.error(_SAID["no_account"])
        print(_SAID["approved" if permitted else "revoked"])
    else:
        _serve(parser, args, store)


def _profiles(parser: argparse.ArgumentParser, store: AuthStore, account: str) -> list[str]:
    """Find every signed-in profile linked to one approved account."""
    try:
        profiles = store.profiles_of(account)
    except ValueError:
        parser.error(_SAID["no_account"])
    if not profiles:
        parser.error(_SAID["nobody"])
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
        msg = _SAID["credentials"].format(provider=name)
        raise AuthError(msg) from None


def _tls_paths(
    parser: argparse.ArgumentParser, args: argparse.Namespace, origin: str
) -> tuple[Path, Path] | None:
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error(_SAID["both_tls"])
    if args.https and args.tls_cert:
        parser.error(_SAID["one_tls"])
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
                "The Python server holds the address and answers no message: %s",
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

    begun = threading.Event()

    def on_term(_signal: int, _frame: object) -> None:
        if begun.is_set():  # systemd and the program in front may both say so
            return
        begun.set()
        # The listener's loop runs on this thread: stopping it must be done from another.
        threading.Thread(target=stop, name="jarvis-web-drain", daemon=True).start()

    signal.signal(signal.SIGTERM, on_term)


def with_engine(
    sandbox: Sandbox, settings: WebchatConfig, tools: ToolsConfig, *, looks: bool = True
) -> EngineSandbox:
    """Return what answers requests. Without a usable engine the server starts all the same.

    The chat then says that it is under maintenance, until the program is there. The log says so at
    once when this `looks`.
    """
    answers = EngineSandbox(sandbox, enginelink.program(settings.engine_program), tools=tools)
    if looks:
        answers.usable()
    return answers


class Made(NamedTuple):
    """The site to serve and what it is served with."""

    site: Site
    cfg: config.Config
    tls: tuple[Path, Path] | None
    disks: Workspaces | None


def _for_this_pc(
    parser: argparse.ArgumentParser, args: argparse.Namespace, origin: str, loopback: str
) -> None:
    """End with why a site without accounts, or without encryption, would be for others, too."""
    if origin != loopback and (origin.startswith("http:") or args.local):
        parser.error(_SAID["http_origin"].format(origin=loopback))
    if args.local and args.page:
        parser.error(_SAID["local_page"])


def _made(parser: argparse.ArgumentParser, args: argparse.Namespace, store: AuthStore) -> Made:
    scheme = "https" if args.https or args.tls_cert or args.tls_key else "http"
    loopback = f"{scheme}://127.0.0.1:{args.port}"
    origin = args.origin or loopback
    _for_this_pc(parser, args, origin, loopback)
    tls_pair = _tls_paths(parser, args, origin)
    try:
        discord = _load_auth(DiscordAuth, args.discord, origin, store)
        google = _load_auth(GoogleAuth, args.google, origin, store)
    except AuthError as exc:
        parser.error(str(exc))
    if (discord or google) and not args.workspaces:
        parser.error(_SAID["isolated"])
    if bool(args.workspaces) != bool(args.fuse2fs):
        parser.error(_SAID["both_disks"])
    disks = Workspaces(args.workspaces, args.fuse2fs) if args.workspaces and args.fuse2fs else None
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        parser.error(str(exc))
    spotify = cfg.spotify.client_id if args.spotify else ""
    if args.spotify and (not spotify or not (discord or google) or disks is None):
        parser.error(_SAID["spotify"])
    setup = (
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
    sandbox = (  # the program that started this one looked already
        with_engine(setup, cfg.webchat, cfg.tools, looks=not args.behind) if setup else None
    )
    try:
        key = services.read_key(cfg)
    except PermissionError as exc:  # it says what helps
        parser.error(str(exc))
    if not key:
        parser.error(_SAID["no_key"])
    if not args.behind:  # else the program does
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
    return Made(site, cfg, tls_pair, disks)


def _serve(parser: argparse.ArgumentParser, args: argparse.Namespace, store: AuthStore) -> None:
    began = time.perf_counter()
    link = behind.link_of_program() if args.behind else None
    if args.behind and link is None:
        parser.error("--behind is for the program jarvis-web, which starts this.")
    if link is not None:
        behind.choose_folders()
    setup_logging("web")
    stratalog.move_when_full()
    made = _made(parser, args, store)
    try:
        if link is None:
            bound = listener(args.port, made.site, made.tls, made.cfg.webchat)
        else:
            bound = behind.Behind(made.site, link, port=args.port, secure=made.tls is not None)
        with speech_wanted(), bound as server:
            # The Rust program has the voices loaded itself, where it has the accounts.
            if made.site.chat.speech is not None and made.site.chat.keeper is None:
                made.site.chat.speech.warm()
            if link is None:  # else the program says it
                protocols = _SAID["protocols"] if made.tls is not None else ""
                print(
                    _SAID["listening"].format(origin=made.site.origin, protocols=protocols),
                    flush=True,
                )
            log_start(began)
            compare_in_background()
            drain_on_term(made.site, server)
            front.resume(made.site)
            server.serve_forever()
    finally:
        if made.disks is not None:
            made.disks.close()


if __name__ == "__main__":
    main()
