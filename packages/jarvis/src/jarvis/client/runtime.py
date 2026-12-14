"""Tester-mode runtime: builds the local agent wired to the owner's model gateway (ADR 0061).

The gateway handles inference, web research, Spotify, voice and remote files.
Conversations and audit logs stay local on the computer and never mix with web chat sessions.
"""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from jarvis import __version__, calc, config, paths
from jarvis.agent import Agent, Hooks, Limits
from jarvis.artifacts import ArtifactOps
from jarvis.audit import AuditLog
from jarvis.client import build_info, coding, instructions, research
from jarvis.client import creds as creds_mod
from jarvis.client.client import (
    GatewayError,
    GatewayModel,
    RemoteWorkspaceClient,
    TokenSession,
    Transport,
    format_usage_lines,
    get_usage,
)
from jarvis.client.gate import (
    DEFAULT_TIMEOUT_S,
    CommandGate,
    TrustPrompt,
    edit_preview,
    ensure_folder_trusted,
    file_operations,
    report_written_file,
    shell_operation,
    terminal_text,
)
from jarvis.client.spotify import GatewaySpotifyClient, spotify_operations
from jarvis.noaction import no_action_operation
from jarvis.operations import Operation, Registry, Result

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.model import ModelStatus


class TesterNotSignedInError(RuntimeError):
    """Raised when tester mode starts without saved gateway credentials."""


def probe_connections(
    model: GatewayModel, spotify: GatewaySpotifyClient
) -> tuple[ModelStatus, bool | None]:
    """Fetch independent status values together. TokenSession serializes credential rotation."""
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-spotify") as pool:
        pending = pool.submit(spotify.status)
        probed = model.probe()
        try:
            status = pending.result()
        except GatewayError:
            return probed, None
        return probed, status.linked if status.configured else None


def is_tester_mode(*, state_dir: Path | None = None) -> bool:
    """Return True in the tester build or when tester gateway credentials are saved."""
    return build_info.TESTER_BUILD or creds_mod.load(state_dir=state_dir) is not None


@dataclass(frozen=True, slots=True)
class RuntimeOptions:
    """Optional overrides for `build_tester_runtime` and `run_tester_ask`."""

    state_dir: Path | None = None
    on_warning: Callable[[str], None] | None = None
    on_written: Callable[[Path, int], None] | None = None
    prompt: Callable[[str], str] = input
    stream: TextIO | None = None
    transport: Transport | None = None
    effort: config.Effort | None = None
    project_access: bool = True


@dataclass(slots=True)
class TesterRuntime:
    """Assembled user CLI runtime: agent, gateway model, session, workspace, and Spotify client."""

    agent: Agent
    registry: Registry
    model: GatewayModel
    session: TokenSession
    workspace: RemoteWorkspaceClient
    spotify: GatewaySpotifyClient
    gate: CommandGate
    audit: AuditLog
    folder: Path


def _remote_edit(op: Operation, gate: CommandGate) -> Operation:
    if not op.side_effect:
        return op

    def run(args: dict[str, Any]) -> Result:
        target = str(args.get("path") or args.get("title") or "")
        item, _, verb = op.name.partition("_")
        action = f"{verb.capitalize()} {item}"
        if (
            not gate.yolo
            and gate.confirm_edit
            and not gate.confirm_edit(edit_preview(f"{action} {terminal_text(target)}", args))
        ):
            return Result("Remote edit refused.", ok=False)
        return op.run(args)

    return replace(op, run=run)


def _tester_registry(  # ruff: ignore[too-many-parameters] - explicit client capabilities and command policy
    folder: Path,
    session: TokenSession,
    workspace: RemoteWorkspaceClient,
    spotify: GatewaySpotifyClient,
    gate: CommandGate,
    *,
    timeout_s: int,
    opts: RuntimeOptions,
) -> Registry:
    out = sys.stderr if opts.stream is None else opts.stream
    write_cb = opts.on_written or (lambda path, size: report_written_file(path, size, stream=out))
    project: list[Operation] = []
    if opts.project_access:
        project.extend(file_operations(folder, on_written=write_cb, gate=gate))
        project.append(shell_operation(folder, gate, timeout_s=timeout_s))
    ops: list[Operation] = [
        no_action_operation(),
        *project,
        *calc.operations(),
        *research.operations(session),
        *spotify_operations(spotify),
        *(_remote_edit(op, gate) for op in workspace.workspace_operations()),
        *(_remote_edit(op, gate) for op in ArtifactOps(workspace).operations()),
    ]
    return coding.project_registry(ops)


def build_tester_runtime(
    folder: Path,
    *,
    yolo: bool = False,
    cfg: config.Config | None = None,
    options: RuntimeOptions | None = None,
) -> TesterRuntime:
    """Build a tester-mode `Agent` wired to the saved gateway credentials.

    Raises:
        TesterNotSignedInError: no gateway credentials are saved locally.
    """
    opts = options or RuntimeOptions()
    saved = creds_mod.load(state_dir=opts.state_dir)
    if saved is None:
        msg = "Not signed in. Run `jarvis login` first."
        raise TesterNotSignedInError(msg)

    active_cfg = cfg or config.load()
    out = sys.stderr if opts.stream is None else opts.stream
    warn_cb = opts.on_warning or (lambda msg: print(f"jarvis: {msg}", file=out))
    audit = AuditLog(
        (opts.state_dir / "audit.jsonl") if opts.state_dir else paths.audit_file(),
        privacy=active_cfg.privacy,
    )
    session = TokenSession(saved, state_dir=opts.state_dir, transport=opts.transport)
    model = GatewayModel(
        session,
        on_warning=warn_cb,
        temperature=coding.temperature(active_cfg),
    )
    workspace = RemoteWorkspaceClient(session)
    spotify = GatewaySpotifyClient(session)
    gate = CommandGate(yolo=yolo, prompt=opts.prompt, stream=out, audit=audit)
    registry = _tester_registry(
        folder,
        session,
        workspace,
        spotify,
        gate,
        timeout_s=int(active_cfg.coding.shell.timeout_s or DEFAULT_TIMEOUT_S),
        opts=opts,
    )
    section = coding.settings(active_cfg, opts.effort or active_cfg.client.effort)
    agent = Agent(
        model,
        registry,
        instructions.system_prompt(folder, opts.state_dir),
        audit,
        {},
        limits=replace(
            Limits.of(section, active_cfg.strata.context),
            require_initial_tool=False,
            tools="routed",
        ),
    )
    model.on_context_window = lambda size: agent.set_context_window(
        min(size, config.STRATA_CONTEXT_MAX)
    )
    return TesterRuntime(
        agent=agent,
        registry=registry,
        model=model,
        session=session,
        workspace=workspace,
        spotify=spotify,
        gate=gate,
        audit=audit,
        folder=folder.resolve(),
    )


def run_tester_ask(
    text: str,
    *,
    folder: Path | None = None,
    yolo: bool = False,
    options: RuntimeOptions | None = None,
) -> int:
    """Run one tester-mode request (`jarvis ask`) and print the reply."""
    opts = options or RuntimeOptions()
    target = (folder or Path.cwd()).resolve()
    out = sys.stderr if opts.stream is None else opts.stream
    audit_path = (opts.state_dir / "audit.jsonl") if opts.state_dir else paths.audit_file()
    audit = AuditLog(audit_path, privacy=config.load().privacy)
    io = TrustPrompt(prompt=opts.prompt, stream=out, audit=audit, state_dir=opts.state_dir)
    if not ensure_folder_trusted(target, yolo=yolo, io=io):
        return 2
    try:
        runtime = build_tester_runtime(target, yolo=yolo, options=opts)
    except (TesterNotSignedInError, GatewayError) as exc:
        print(f"jarvis: {exc}", file=out)
        return 2
    try:
        reply = runtime.agent.handle(text, Hooks())
    except GatewayError as exc:
        print(f"jarvis: {exc}", file=out)
        return 1
    print(reply)
    return 0


def tester_status_lines(
    session: TokenSession, model: GatewayModel
) -> tuple[str, list[tuple[str, str]]]:
    """Return toolbar status string and `/status` detail rows for tester chat mode."""
    probed = model.probe()
    toolbar = f"gateway {probed.report('remote model', label='gateway')}"
    details = [
        ("jarvis", f"{__version__} (tester)"),
        ("gateway", session.server),
        ("model", probed.name or "remote"),
        ("conversation", str(paths.chat_conversation_file())),
        ("audit log", str(paths.audit_file())),
    ]
    return toolbar, details


def tester_usage_lines(session: TokenSession) -> list[str]:
    """Fetch and format usage bars for `/usage` in tester chat mode."""
    try:
        return format_usage_lines(get_usage(session))
    except GatewayError as exc:
        return [f"Could not read usage: {exc}"]
