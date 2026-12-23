#!/usr/bin/env python3
"""Print how large Jarvis's fixed prompt is, in estimated tokens, for each channel (A-10).

Every request starts with the same text: the system prompt and the schema of each tool offered.
The model reads it all again whenever its cache misses (5 to 8 s cold, `docs/models.md`), so its
size is a cost to hold down. This builds the prompt and the tools the way `jarvis_host.app` does for
each channel, from a config, without starting Jarvis, the audio, a model or a server, and prints:

- the system prompt as sent, and its parts: `core.md`, the channel's own prompt and the skill
  lists (the rest is the persona, the toolbox and every other fill-in);
- the tools' schemas, in all and for each tool group (the core tools count as a group);
- the total of the first call: the prompt plus the tools.

The figures are estimates: `jarvis.memory.tokens`, the one Jarvis budgets its context with
(characters divided by 3, plus a message's overhead). The model server counts its own, usually
fewer; `tools/router_bench.py` reports those. Use the estimate to compare one change with another,
not to predict a server's count. Each part is estimated alone, so the parts add up to a few tokens
over the whole.

By default every optional tool is switched on and the machine's own guides and programs are
replaced by fixed ones (the router benchmark's, `tools/router_bench.py`), so the figures are
the same on every machine and are the largest the default settings reach. `--as-configured` builds
what this config offers on this machine instead. `tests/test_prompt_size.py` holds the voice's
total to a recorded ceiling.

    uv run python tools/prompt_size.py
    uv run python tools/prompt_size.py --channel voice --json
    uv run python tools/prompt_size.py --channel web --json  # assembled totals only
    uv run python tools/prompt_size.py --config my-config.toml --as-configured
    uv run python tools/prompt_size.py --client  # the native CLI's embedded prompt and tools
"""

import argparse
import contextlib
import json
import sys
import tempfile
from dataclasses import asdict, dataclass
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

import httpx
from router_bench import (
    Variant,
    isolated,
    offering_everything,
    settings_for,
)

from jarvis import config
from jarvis.memory import tokens
from jarvis.model import StrataModel
from jarvis.toolgroups import CORE_NAME
from jarvis_host import app, osskills, plugins, skills
from jarvis_host.pc.screenshot import ScreenshotOps
from jarvis_host.pc.watch import ScreenWatch
from jarvis_host.pc.windows import WindowOps
from jarvis_host.spotify.api import SpotifyApi
from jarvis_host.spotify.auth import TokenStore
from jarvis_host.spotify.ops import SpotifyOps
from jarvis_host.voices import VoiceControl
from jarvis_host.webchat import webconfig, worker

if TYPE_CHECKING:
    from collections.abc import Sequence

    from jarvis.operations import Registry

CHANNELS: tuple[app.Channel, ...] = ("voice", "chat")
ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "contracts/catalog.json"
SYSTEM = ROOT / "contracts/guides/system.md"
EXIT_USAGE = 2


@dataclass(frozen=True, slots=True)
class GroupSize:
    """One tool group: how many tools it offers and what their schemas cost."""

    name: str
    tools: int
    tokens: int


@dataclass(frozen=True, slots=True)
class Sizes:
    """What one channel's first call carries, in estimated tokens."""

    channel: str
    system_prompt: int
    core: int
    channel_prompt: int
    skill_lists: int
    tools: int
    tool_count: int
    groups: tuple[GroupSize, ...]

    @property
    def other(self) -> int:
        """The rest of the system prompt: persona, toolbox and the fill-ins."""
        return self.system_prompt - self.core - self.channel_prompt - self.skill_lists

    @property
    def first_call(self) -> int:
        """The system prompt and the tool schemas: what a call with no cache reads before words."""
        return self.system_prompt + self.tools


def skill_lists(cfg: config.Config, channel: app.Channel, registry: Registry) -> str:
    """Return the prompt's lists of skills, as `app.system_prompt` puts them in."""
    extra = plugins.loaded(cfg.plugins, cfg.data_dir)
    listed = tuple(
        skill
        for skill in skills.usable(
            skills.available(extra=extra.skills), lambda tool: registry.get(tool) is not None
        )
        if skill.name not in extra.always_on(channel)
    )
    return skills.prompt_section(listed) + osskills.prompt_section(
        osskills.available(osskills.catalog(), channel)
    )


def _group_sizes(registry: Registry) -> tuple[GroupSize, ...]:
    """Return the core tools and each tool group the registry has, with their schemas' cost."""
    named = [
        (CORE_NAME, registry.core_names()),
        *((g.name, list(g.tools)) for g in registry.groups()),
    ]
    return tuple(
        GroupSize(
            name,
            len(names),
            tokens(json.dumps([op.tool_schema() for n in names if (op := registry.get(n))])),
        )
        for name, names in named
    )


def measure(cfg: config.Config, channel: app.Channel, registry: Registry) -> Sizes:
    """Return the sizes of the prompt and the tools `registry` gives a channel under `cfg`."""
    prompts = files("jarvis").joinpath("prompts")
    schemas = registry.tool_schemas(every=True)
    return Sizes(
        channel,
        tokens(app.system_prompt(cfg, channel, registry=registry)),
        tokens(prompts.joinpath("core.md").read_text(encoding="utf-8")),
        tokens(prompts.joinpath(f"{channel}.md").read_text(encoding="utf-8")),
        tokens(skill_lists(cfg, channel, registry)),
        tokens(json.dumps(schemas)),
        len(schemas),
        _group_sizes(registry),
    )


def registry_for(
    cfg: config.Config, channel: app.Channel, root: Path, *, everything: bool
) -> Registry:
    """Return the operations a channel offers under `cfg`, made as the running app makes them.

    With `everything` Spotify's operations are there without an account and the voice has the
    screen watches. Call it inside `isolated(root)`: the operations read where Jarvis keeps state.
    """
    written = channel == "chat"
    watching = None
    spotify = app.spotify_operations(cfg)
    if everything:
        spotify = SpotifyOps(
            SpotifyApi(TokenStore("sizes", root / "spotify-token.json")), cfg.spotify
        ).operations()
        if not written:
            windows = WindowOps()
            watching = ScreenWatch(windows, ScreenshotOps(windows, root / "screenshots"))
    return app.offered_registry(
        cfg,
        spotify,
        channel,
        coding=False,
        via="web" if written else None,
        can_switch=True,
        voice_control=None if written else VoiceControl(cfg.audio.voice, lambda _voice: None),
        watching=watching,
    )


def sizes_for(
    base: config.Config, channels: Sequence[app.Channel] = CHANNELS, *, everything: bool = True
) -> list[Sizes]:
    """Return each channel's sizes under `base`, built in an empty home."""
    found: list[Sizes] = []
    with tempfile.TemporaryDirectory(prefix="jarvis-prompt-size-") as folder:
        for channel in channels:
            cfg = settings_for(base, Variant(channel, "all")) if everything else base
            root = Path(folder) / channel
            with isolated(root), offering_everything() if everything else contextlib.nullcontext():
                found.append(
                    measure(cfg, channel, registry_for(cfg, channel, root, everything=everything))
                )
    return found


def web_requests(
    base: config.Config, *, everything: bool = True, vision: bool = False
) -> dict[str, dict[str, Any]]:
    """Return the first request that Jarvis Web's worker sends in each mode, by the mode's name."""
    found: dict[str, dict[str, Any]] = {}
    captured: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture", "status": {"value": "loaded"}}]}
            )
        captured.append(request.content.decode())
        choice = {"choices": [{"delta": {"content": "Ready."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(choice)}\n\ndata: [DONE]\n\n")

    with tempfile.TemporaryDirectory(prefix="jarvis-web-") as folder:
        root = Path(folder)
        workspace = str(root / "workspace")
        settings = config.FilesConfig(
            workspace=workspace, read_roots=[workspace], write_roots=[workspace], hidden_allow=[]
        )
        with (
            isolated(root),
            offering_everything() if everything else contextlib.nullcontext(),
            mock.patch.object(config, "load", return_value=base),
            mock.patch.object(webconfig, "web_files", return_value=settings),
            mock.patch.object(app.TranscriptSearch, "index", return_value=app.Index()),
        ):
            model = StrataModel(
                config.ModelConfig(base_url="http://127.0.0.1:9999/v1", model="fixture"),
                "fixture",
                transport=httpx.MockTransport(reply),
            )
            for mode in ("normal", "coding"):
                # Compare legacy entry flags with identical, empty history on each call.
                captured.clear()
                worker.answer(
                    model,
                    [],
                    "Hello",
                    lambda _: None,
                    mode=mode,
                    workspace_shell=True,
                    vision=vision,
                )
                found[mode] = json.loads(captured[0].replace(workspace, "/workspace"))
    return found


def web_sizes(base: config.Config, *, everything: bool = True) -> list[Sizes]:
    """Measure the formatted system message and exact schemas sent by each Web mode."""
    rows: list[Sizes] = []
    for mode, body in web_requests(base, everything=everything).items():
        tools = body.get("tools", [])
        size = tokens(json.dumps(tools))
        rows.append(
            Sizes(
                f"web-{mode}",
                tokens(body["messages"][0]["content"]),
                0,
                0,
                0,
                size,
                len(tools),
                (GroupSize("all", len(tools), size),),
            )
        )
    return rows


def table(found: Sequence[Sizes]) -> str:
    """Return the sizes as Markdown tables: the parts of the first call, then each tool group."""
    lines = [
        (
            "| Channel | System prompt | of it: core.md | channel prompt | skill lists | the rest"
            " | Tool schemas | Tools | First call |"
        ),
        "|---|---|---|---|---|---|---|---|---|",
        *(
            f"| {s.channel} | {s.system_prompt:,} | {s.core:,} | {s.channel_prompt:,}"
            f" | {s.skill_lists:,} | {s.other:,} | {s.tools:,} | {s.tool_count}"
            f" | {s.first_call:,} |"
            for s in found
        ),
    ]
    for s in found:
        lines += [
            "",
            f"Tool groups, {s.channel}:",
            "",
            "| Group | Tools | Schema tokens |",
            "|---|---|---|",
            *(f"| {g.name} | {g.tools} | {g.tokens:,} |" for g in s.groups),
        ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(
        prog="prompt_size.py",
        description="Print the estimated token size of Jarvis's prompt and tool schemas.",
    )
    parser.add_argument("--config", type=Path, help="a config file (default: Jarvis's defaults)")
    parser.add_argument(
        "--channel",
        action="append",
        choices=(*CHANNELS, "web"),
        help="only this channel (repeatable)",
    )
    parser.add_argument(
        "--as-configured",
        action="store_true",
        help="what this config offers on this machine, not every tool switched on",
    )
    parser.add_argument(
        "--client",
        action="store_true",
        help="measure the prompt and the schemas the native CLI embeds, by tool group",
    )
    parser.add_argument("--json", action="store_true", help="print the sizes as JSON")
    return parser


def client_sizes() -> dict[str, object]:
    """Return the tokens of the native CLI's shared prompt and of each tool group's schemas."""
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    groups: dict[str, list[object]] = {}
    for tool in catalog["tools"]:
        groups.setdefault(tool["group"], []).append(tool["schema"])
    return {
        "system": tokens(SYSTEM.read_text(encoding="utf-8").rstrip()),
        "tools": len(catalog["tools"]),
        "groups": {name: tokens(json.dumps(rows)) for name, rows in groups.items()},
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Print the sizes and return the exit status: 0, or 2 when the config cannot be read."""
    args = build_parser().parse_args(argv)
    try:
        base = config.load(args.config) if args.config else config.Config()
    except (OSError, config.ConfigError) as exc:
        print(f"prompt_size: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.client:
        print(json.dumps(client_sizes(), indent=None if args.json else 2))
        return 0
    channels = args.channel or CHANNELS
    found = sizes_for(
        base, [c for c in CHANNELS if c in channels], everything=not args.as_configured
    )
    if "web" in channels:
        found.extend(web_sizes(base, everything=not args.as_configured))
    if args.json:
        print(
            json.dumps([{**asdict(s), "other": s.other, "first_call": s.first_call} for s in found])
        )
    else:
        print(table(found))
    return 0


if __name__ == "__main__":
    sys.exit(main())
