"""The Python server behind `jarvis-web`, for what only Python does yet (ADR 0070).

The program serves Jarvis Web and starts this process with a socket as its standard input. When one
of the two ends, so does the other (`behind.py`). It has looked at the options and the settings
before, so what is wrong with them here ends this process and thereby both.
"""

import argparse
import logging
import os
import signal
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlsplit

from jarvis import config, contract
from jarvis.logline import event, ms_since
from jarvis_host import enginelink, services, stratalog
from jarvis_host.app import strata_model, switched_off
from jarvis_host.logsetup import log_start, setup_logging
from jarvis_host.settingscheck import compare_in_background
from jarvis_host.webchat import behind, program
from jarvis_host.webchat.auth import AuthError, AuthStore, DiscordAuth, GoogleAuth, OAuthProvider
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.gateway_research import ResearchGateway
from jarvis_host.webchat.profile import SpotifyLink
from jarvis_host.webchat.sandbox import Limits, Sandbox, speech_wanted
from jarvis_host.webchat.server import Site
from jarvis_host.webchat.services import ServiceMonitor
from jarvis_host.webchat.speech import Speech
from jarvis_host.webchat.transport import ensure_self_signed_cert
from jarvis_host.webchat.usage import UsageStore
from jarvis_host.webchat.videos import VideoHost
from jarvis_host.webchat.workspaces import Workspaces

if TYPE_CHECKING:
    from jarvis.config_webchat import WebchatConfig

LOG = logging.getLogger(__name__)
_SAID: dict[str, str] = contract.jarvisctl()["webchat"]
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
    parser.add_argument("--local", action="store_true", help="single-user loopback preview")
    parser.add_argument("--discord", type=Path, help="private Discord credentials JSON")
    parser.add_argument("--google", type=Path, help="private Google OAuth credentials JSON")
    parser.add_argument("--origin", type=_origin, help="backend origin for OAuth callbacks")
    parser.add_argument(
        "--page", type=_origin, help="origin of the separately hosted page (e.g. on Netlify)"
    )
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
    """Answer what the program asks, until one of the two ends."""
    parser = _parser()
    args = parser.parse_args()
    if (link := behind.link_of_program()) is None:
        parser.error("jarvis-web starts this: jarvisctl webchat serve starts jarvis-web.")
    began = time.perf_counter()
    os.umask(0o077)
    behind.choose_folders()
    setup_logging("web")
    stratalog.move_when_full()
    made = _made(parser, args, AuthStore(args.state_dir / "access.sqlite3"))
    try:
        bound = behind.Behind(made.site, link, port=args.port, secure=made.tls is not None)
        with speech_wanted(), bound as server:
            log_start(began)
            compare_in_background()
            drain_on_term(made.site, server)
            server.serve_forever()
    finally:
        if made.disks is not None:
            made.disks.close()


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


def drain_on_term(site: Site, server: behind.Behind) -> None:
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


def with_engine(sandbox: Sandbox, settings: WebchatConfig) -> EngineSandbox:
    """Return what answers requests. Without a usable engine the server starts all the same.

    The chat then says that it is under maintenance, until the program is there. `jarvis-web` has
    logged at its start why.
    """
    engine = enginelink.program(settings.engine_program)
    return EngineSandbox(sandbox, engine, program.program(settings))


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
    sandbox = with_engine(setup, cfg.webchat) if setup else None
    try:
        key = services.read_key(cfg)
    except PermissionError as exc:  # it says what helps
        parser.error(str(exc))
    if not key:
        parser.error(_SAID["no_key"])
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


if __name__ == "__main__":
    main()
