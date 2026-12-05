"""Serve Jarvis Chat or manage its tester allowlist."""

import argparse
import os
from pathlib import Path
from urllib.parse import urlsplit

from jarvis import config, services
from jarvis.app import strata_model
from jarvis.webchat.auth import AuthError, AuthStore, DiscordAuth
from jarvis.webchat.chat import ChatService
from jarvis.webchat.images import sweep
from jarvis.webchat.profile import SpotifyLink
from jarvis.webchat.sandbox import Sandbox
from jarvis.webchat.server import Server, Site
from jarvis.webchat.speech import Speech
from jarvis.webchat.workspaces import Workspaces

MAX_PORT = 65535
MAX_SLOTS = 8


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
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--local", action="store_true", help="single-user loopback preview")
    mode.add_argument("--discord", type=Path, help="private Discord credentials JSON")
    mode.add_argument("--allow", metavar="DISCORD_ID", help="allow a Discord account")
    mode.add_argument("--revoke", metavar="DISCORD_ID", help="remove a Discord account")
    parser.add_argument("--origin", type=_origin, help="browser origin for Discord sign-in")
    parser.add_argument(
        "--page", type=_origin, help="origin of the separately hosted page (e.g. on Netlify)"
    )
    parser.add_argument("--owner", action="store_true", help="mark an approved account as owner")
    parser.add_argument(
        "--workspaces", type=Path, help="directory for per-profile workspace images"
    )
    parser.add_argument("--fuse2fs", type=Path, help="path to the signed FUSE filesystem driver")
    parser.add_argument(
        "--spotify", action="store_true", help="offer profile-local Spotify linking"
    )
    parser.add_argument("--slots", type=int, default=1)
    return parser


def main() -> None:
    """Bind the loopback server or change which Discord accounts can enter."""
    parser = _parser()
    args = parser.parse_args()
    if not 1 <= args.port <= MAX_PORT or not 1 <= args.slots <= MAX_SLOTS:
        parser.error(f"Use port 1 to {MAX_PORT} and 1 to {MAX_SLOTS} inference slots.")
    if args.owner and not args.allow:
        parser.error("--owner requires --allow.")
    os.umask(0o077)
    store = AuthStore(args.state_dir / "access.sqlite3")
    if args.allow or args.revoke:
        try:
            store.allow(args.allow or args.revoke, permitted=bool(args.allow), owner=args.owner)
        except ValueError:
            parser.error("Use the numeric Discord user ID.")
        print("Tester approved." if args.allow else "Tester access revoked.")
    else:
        _serve(parser, args, store)


def _serve(parser: argparse.ArgumentParser, args: argparse.Namespace, store: AuthStore) -> None:
    loopback = f"http://127.0.0.1:{args.port}"
    origin = args.origin or loopback
    if origin != loopback and (origin.startswith("http:") or args.local):
        parser.error(f"The HTTP origin must be {loopback}.")
    auth = None
    if args.discord:
        try:
            auth = DiscordAuth.load(args.discord, origin, store)
        except AuthError, OSError, ValueError:
            parser.error("The private Discord credentials file could not be read.")
    if auth is not None and not args.workspaces:
        parser.error("Discord sign-in requires isolated workspaces.")
    if bool(args.workspaces) != bool(args.fuse2fs):
        parser.error("--workspaces and --fuse2fs must be given together.")
    disks = Workspaces(args.workspaces, args.fuse2fs) if args.workspaces and args.fuse2fs else None
    cfg = config.load()
    spotify = cfg.spotify.client_id if args.spotify else ""
    if args.spotify and (not spotify or auth is None or disks is None):
        parser.error("--spotify requires isolated profiles, Discord and a configured Spotify app.")
    sandbox = Sandbox(disks, spotify, cfg.research.searxng_url) if disks else None
    key = services.read_key(cfg)
    if not key:
        parser.error("The installed Jarvis configuration has no Strata key.")
    sweep(args.state_dir)  # pictures left waiting while the service was down
    site = Site(
        origin,
        args.state_dir,
        ChatService(
            strata_model(cfg, key),
            args.slots,
            sandbox,
            Speech(cfg),
            vision=services.reads_pictures(cfg),
        ),
        auth,
        loopback,
        SpotifyLink(spotify, store) if spotify else None,
        page=args.page or "",
    )
    try:
        with Server(args.port, site) as server:
            print(f"Jarvis Chat is listening at {site.origin}", flush=True)
            server.serve_forever()
    finally:
        if disks is not None:
            disks.close()


if __name__ == "__main__":
    main()
