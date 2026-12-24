"""The Python process behind `jarvis-web`, for what only Python does yet (ADR 0070).

The program serves Jarvis Web and starts this process with a socket as its standard input. When one
of the two ends, so does the other (`behind.py`). It has looked at the options and the settings
before, so what is wrong with them here ends this process and thereby both.
"""

import argparse
import os
import signal
import time
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import config, contract
from jarvis_host import enginelink, services, stratalog
from jarvis_host.logsetup import log_start, setup_logging
from jarvis_host.modelclient import strata_model
from jarvis_host.settingscheck import compare_in_background
from jarvis_host.webchat import behind, program
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.sandbox import Limits, Sandbox, speech_wanted
from jarvis_host.webchat.speech import Speech
from jarvis_host.webchat.videos import VideoHost
from jarvis_host.webchat.workspaces import Workspaces

if TYPE_CHECKING:
    from jarvis.config_webchat import WebchatConfig

_SAID: dict[str, str] = contract.jarvisctl()["webchat"]


def _parser() -> argparse.ArgumentParser:
    """Read what `jarvis-web` passes on of its own options (`host-rs/serving/src/options.rs`)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--workspaces", type=Path)
    parser.add_argument("--fuse2fs", type=Path)
    parser.add_argument("--agent-browser", type=Path)
    parser.add_argument("--spotify", action="store_true")
    parser.add_argument("--command-seconds", type=int, default=300)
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
    has_disks = args.workspaces and args.fuse2fs
    disks = Workspaces(args.workspaces, args.fuse2fs) if has_disks else None
    try:
        site = _site(parser, args, disks)
        with speech_wanted(), link:
            log_start(began)
            compare_in_background()
            # A stop reaches both. The program sets the requests aside, for which it needs this
            # process, and then ends the socket. What this starts must not pass over a stop.
            signal.signal(signal.SIGTERM, lambda _signal, _frame: None)
            behind.Behind(site, link).serve_forever()
    finally:
        if disks is not None:
            disks.close()


def with_engine(sandbox: Sandbox, settings: WebchatConfig) -> EngineSandbox:
    """Return what answers requests. Without a usable engine the server starts all the same.

    The chat then says that it is under maintenance, until the program is there. `jarvis-web` has
    logged at its start why.
    """
    engine = enginelink.program(settings.engine_program)
    return EngineSandbox(sandbox, engine, program.program(settings))


def _site(
    parser: argparse.ArgumentParser, args: argparse.Namespace, disks: Workspaces | None
) -> behind.Site:
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        parser.error(str(exc))
    spotify = cfg.spotify.client_id if args.spotify else ""
    sandbox = None
    if disks is not None:
        setup = Sandbox(
            disks,
            spotify,
            cfg.research.searxng_url,
            agent_browser=args.agent_browser,
            videos=VideoHost(),
            limits=Limits.from_config(cfg, args.command_seconds),
        )
        sandbox = with_engine(setup, cfg.webchat)
    try:
        key = services.read_key(cfg)
    except PermissionError as exc:  # it says what helps
        parser.error(str(exc))
    if not key:
        parser.error(_SAID["no_key"])
    model, pictures = strata_model(cfg, key), services.reads_pictures(cfg)
    chat = ChatService(model, sandbox, Speech(cfg), vision=pictures)
    return behind.Site(args.state_dir, chat, spotify=bool(spotify))


if __name__ == "__main__":
    main()
