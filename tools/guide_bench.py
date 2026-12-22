"""One synthetic Web worker or native CLI turn against an already loaded loopback Strata."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, override
from unittest.mock import patch

import guide_coding
import guide_sessions
import guide_sources
import httpx
from guide_eval import SOURCE, Row, forced_answer, main_steps

from jarvis import config, operations
from jarvis.config_testers import TestersConfig
from jarvis.model import StrataModel
from jarvis.secretfile import read_api_key
from jarvis_host.webchat import gateway, webconfig, worker
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.gateway_filter import Asker
from jarvis_host.webchat.proof import Proof
from jarvis_host.webchat.store import Message

if TYPE_CHECKING:
    from collections.abc import Iterator

BASE = "http://127.0.0.1:8080/v1"
LIMIT = 12
TITLE_TOKENS = 40  # Native interactive title request.
LOCAL = {
    "read_skill",
    "no_action",
    "list_dir",
    "search_files",
    "read_file",
    "write_file",
    "calculate",
    "todo_write",
}
SILENT = {"PIPEWIRE_REMOTE": "/nonexistent", "PULSE_SERVER": "unix:/nonexistent"}


def decode(data: bytes) -> tuple[Row, Row | None]:
    """Read unfiltered proposals, including distinct indexed calls in one SSE reply."""
    chunks = [json.loads(line[6:]) for line in data.splitlines() if line.startswith(b"data: {")]
    if not chunks:
        obj = json.loads(data)
        return obj["choices"][0]["message"], obj.get("usage")
    calls: dict[int, Row] = {}
    content = []
    for chunk in chunks:
        for choice in chunk["choices"]:
            delta = choice.get("delta") or {}
            content.append(delta.get("content") or "")
            for call in delta.get("tool_calls") or []:
                item = calls.setdefault(
                    call.get("index", 0), {"function": {"name": "", "arguments": ""}}
                )
                if call.get("id"):
                    item["id"] = call["id"]
                for key in ("name", "arguments"):
                    item["function"][key] += (call.get("function") or {}).get(key) or ""
    usage = next((chunk["usage"] for chunk in reversed(chunks) if chunk.get("usage")), None)
    return {"content": "".join(content), "tool_calls": list(calls.values())}, usage


def reader(payload: Row) -> tuple[str, str, list[str]]:
    """Only a reader in this inference can receive a proposed set."""
    for tool in payload.get("tools", []):
        fn = tool["function"]
        if fn["name"] in {"read_guide", "read_skill"}:
            field_name = "id" if fn["name"] == "read_guide" else "name"
            return fn["name"], field_name, fn["parameters"]["properties"][field_name]["enum"]
    return "", "", []


def reads(payload: Row, selected: list[str]) -> list[Row]:
    """Translate a proposed set into ordinary calls for the real validator and audit path."""
    name, key, available = reader(payload)
    matched = dict.fromkeys(item for item in selected if item in available)
    return [
        {
            "id": f"guide_{index}",
            "index": index,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps({key: item})},
        }
        for index, item in enumerate(matched)
    ]


def batch(calls: list[Row], *, stream: bool) -> httpx.Response:
    """Replay selected reads as a labelled synthetic batch, never as successful results."""
    msg = {"role": "assistant", "content": "", "tool_calls": calls}
    choice = {"index": 0, "finish_reason": "tool_calls", "delta" if stream else "message": msg}
    body = {"choices": [choice]}
    if not stream:
        return httpx.Response(200, json=body)
    return httpx.Response(
        200,
        content=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n",
        headers={"Content-Type": "text/event-stream"},
    )


@dataclass
class Trial:
    """One model relay. Keep its transport and all evidence outside the project."""

    client: httpx.Client
    models: Row
    log: list[Row] = field(default_factory=list)
    limited: bool = False
    research: bool = False
    prior: list[Row] = field(default_factory=list)
    budget: int = LIMIT
    interrupt: bool = False
    interrupted: bool = False
    infrastructure: str = ""
    selection: Row | None = None
    attempted: bool = False
    channel: str = "one-shot"
    seed_reply: str = ""
    stats: list[Row] = field(default_factory=list)
    timings: Row = field(default_factory=dict)
    common: bool = False
    review: guide_sessions.FixtureReview | None = None
    launched: float = 0.0
    monitor: bool = False

    project: Path | None = None
    baseline: Row = field(default_factory=dict)
    stop_revision: Row = field(default_factory=dict)

    def used(self) -> int:
        """Count only actual main-loop responses against the per-trial limit."""
        return sum(not row.get("synthetic") for row in main_steps(self.log))

    def changed(self) -> bool:
        """Only a change in observed bytes can trigger the simulated outage."""
        return self.project is not None and guide_coding.snapshot(self.project) != self.baseline

    def is_main(self, body: Row) -> bool:
        """Distinguish scored main-loop turns from background title or summary calls."""
        main = forced_answer(body) or (
            not isinstance(body.get("tool_choice"), dict)
            and not (
                self.channel == "interactive"
                and not body.get("tools")
                and body.get("stream") is False
                and body.get("max_tokens") == TITLE_TOKENS
            )
        )
        if not body.get("stream") and "working-state summary" in str(body.get("messages", [])[:1]):
            return False
        return main

    def complete(self, body: Row) -> httpx.Response:
        """Leave the model's stream and tool choice intact."""
        if self.seed_reply:
            # The earlier assistant turn is fixture data. Only the follow-up is scored.
            text, self.seed_reply = self.seed_reply, ""
            data = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": "stop"}]}
            return httpx.Response(
                200,
                content=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n",
                headers={"Content-Type": "text/event-stream"},
            )
        if self.selection is not None and not self.attempted and reader(body)[0]:
            self.attempted = True
            calls = reads(body, self.selection.get("selected") or [])
            if calls:
                synthetic = batch(calls, stream=bool(body.get("stream")))
                message, _ = decode(synthetic.content)
                self.log.append(
                    {"payload": body, "message": message, "synthetic": True, "seconds": 0}
                )
                return synthetic
        main = self.is_main(body)
        if self.interrupt and main and self.changed() and self.project is not None:
            self.interrupted = True
            self.stop_revision = guide_coding.snapshot(self.project)
            return httpx.Response(504)
        if main and self.used() >= self.budget:
            self.limited = True
            return httpx.Response(503)
        if self.prior and not isinstance(body.get("tool_choice"), dict):
            messages = body["messages"]
            body = {**body, "messages": [messages[0], *self.prior, *messages[1:]]}
        return self._inference(body, main=main)

    def counters(self) -> Row:
        """Use global counters only. Do not retain request or history objects."""
        if not self.monitor:
            return {}
        try:
            response = self.client.get(self.client.base_url.copy_with(path="/metrics"), timeout=2)
            totals = response.raise_for_status().json().get("totals") or {}
        except httpx.HTTPError, ValueError:
            return {}
        return {
            k: totals[k]
            for k in ("requests", "prompt_ms", "decode_ms")
            if isinstance(totals.get(k), (float, int))
        }

    def _inference(self, body: Row, *, main: bool) -> httpx.Response:
        if self.common and body.get("tools"):
            body = {**body, "tools": guide_sessions.shared(body["tools"])}
        counters = self.counters()
        start = time.monotonic()
        stream = bool(body.get("stream"))
        try:
            req = self.client.build_request("POST", "/chat/completions", json=body)
            result = self.client.send(req, stream=stream)
            if result.is_error:
                result.close()
                self.infrastructure = f"HTTP {result.status_code}"
                return httpx.Response(502)
        except httpx.HTTPError as exc:
            self.infrastructure = type(exc).__name__
            return httpx.Response(502)
        role = "main" if main else "auxiliary"
        if not body.get("tools") and not stream and body.get("max_tokens") == TITLE_TOKENS:
            role = "title"
        elif not stream and "working-state summary" in str(body.get("messages", [])[:1]):
            role = "summary"
        sample: Row = {
            "payload": body,
            "auxiliary": not main,
            "role": role,
            "first_token_s": None,
            "counters": counters,
            "headers_s": time.monotonic() - start,
            "queue_s": None,
            "prefill_s": None,
            "decode_s": None,
        }
        if stream:
            return httpx.Response(
                200,
                content=self._forward(result, start, sample),
                headers={"Content-Type": "text/event-stream"},
            )
        self._record(result.content, start, sample)
        return httpx.Response(
            200, content=result.content, headers={"Content-Type": "application/json"}
        )

    def _forward(self, result: httpx.Response, start: float, sample: Row) -> Iterator[bytes]:
        # Forward each decoded transport chunk immediately. The scoring copy is
        # parsed after EOF, independently of TCP and UTF-8 chunk boundaries.
        seen = bytearray()
        pending = b""
        try:  # ruff: ignore[too-many-statements-in-try-clause] - close streams after partial data too
            parts = result.iter_bytes()
            for part in parts:
                seen.extend(part)
                if sample["first_token_s"] is None:
                    *lines, pending = (pending + part).split(b"\n")
                    for line in lines:
                        if line.startswith(b"data: {") and any(
                            any(
                                (choice.get("delta") or {}).get(k)
                                for k in ("content", "reasoning_content", "tool_calls")
                            )
                            for choice in json.loads(line[6:]).get("choices", [])
                        ):
                            sample["first_token_s"] = time.monotonic() - start
                            break
                if b"\ndata: [DONE]" in seen:
                    # A reader may stop here, so finish the scoring copy before the marker.
                    rest = b"".join(parts)
                    seen.extend(rest)
                    self._record(bytes(seen), start, sample)
                    yield part + rest
                    return
                yield part
            self._record(bytes(seen), start, sample)
        except (ValueError, httpx.HTTPError) as exc:
            self.infrastructure = type(exc).__name__
        finally:
            result.close()

    def _record(self, data: bytes, start: float, sample: Row) -> None:
        message, usage = decode(data)
        chunks = [
            json.loads(line[6:]) for line in data.splitlines() if line.startswith(b"data: {")
        ] or [json.loads(data)]
        finish = next(
            (
                c["finish_reason"]
                for chunk in chunks
                for c in chunk["choices"]
                if c.get("finish_reason")
            ),
            None,
        )
        for chunk in chunks:
            timings = chunk.get("timings") or {}
            for name, key in (
                ("queue_s", "queue_ms"),
                ("prefill_s", "prompt_ms"),
                ("decode_s", "predicted_ms"),
            ):
                if isinstance(timings.get(key), (int, float)):
                    sample[name] = timings[key] / 1000
        sample.update(message=message, finish=finish, usage=usage, seconds=time.monotonic() - start)
        before = sample.pop("counters")
        after = self.counters()
        count = after.get("requests")
        if count is not None and "requests" in before:
            sample["request_delta"] = count - before["requests"]
            if sample["request_delta"] == 1:
                for key, name in (("prompt_ms", "prefill_s"), ("decode_ms", "decode_s")):
                    if sample[name] is None and key in after and key in before:
                        sample[name] = (after[key] - before[key]) / 1000
        self.log.append(sample)

    def relay(self, request: httpx.Request) -> httpx.Response:
        """Serve only the probe and completion endpoints."""
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json=self.models)
        return self.complete(json.loads(request.content))

    def model(self) -> StrataModel:
        """Build the same unpinned client the two surfaces use."""
        return StrataModel(
            config.ModelConfig(base_url=BASE, model=self.models["data"][0]["id"]),
            "fixture",
            transport=httpx.MockTransport(self.relay),
            pin_prefix=False,
        )


def unavailable(_: Row) -> operations.Result:
    """Never execute model commands or contact outside services.

    Raises:
        operations.OperationError: this fixture provides no outside services.
    """
    raise operations.OperationError("Unavailable in this isolated workspace.")


def web(trial: Trial, project: Path, case: Row, effort: str) -> tuple[str, list[Row]]:
    """Replace effects before applying real Proof and its file revision checks."""
    registry = Proof.registry
    keep = LOCAL | ({"web_search", "web_read"} if trial.research else set())

    def isolated(proof: Proof, catalog: operations.Registry) -> operations.Registry:
        stubs = (
            replace(op, run=unavailable, prepare=None)
            for name in catalog.names()
            if name not in keep and (op := catalog.get(name))
        )
        return registry(proof, catalog.with_replaced(stubs))

    cfg = config.Config()
    if trial.research:
        cfg = config.Config(research=config.ResearchConfig(read_ahead=0, read_first=0))
    if case["deny"]:
        cfg.boundaries.classes[case["deny"][0]] = "deny"
    files = config.FilesConfig(
        workspace=str(project),
        read_roots=[str(project)],
        write_roots=[str(project)],
        hidden_allow=[],
    )
    profile = Path("/profile") if project == Path("/workspace") else project.parent
    home = profile / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    env = {
        "HOME": str(home),
        "TMPDIR": str(profile),
        "PATH": "/nonexistent",
        **SILENT,
    }
    steps: list[Row] = []
    turns = worker.ModelTurns(
        lambda message: turns.grant() if message.get("turn") == "want" else None
    )
    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(config, "load", return_value=cfg),
        patch.object(webconfig, "web_files", return_value=files),
        patch.object(Proof, "registry", isolated),
    ):
        stats: Row = {}
        answer = worker.answer(
            trial.model(),
            [Message(role=m["role"], content=m["content"]) for m in case.get("prior", [])],
            case["words"],
            lambda _: None,
            turns=turns,
            workspace_shell=True,
            window=trial.models["data"][0]["context_length"],
            effort=effort,
            on_step=steps.append,
            stats=stats,
            remembered={},
        )
    trial.stats.append(stats)
    return answer, [step for step in steps if step.get("kind") != "progress"]


def handler(trial: Trial, ticket: str) -> type[BaseHTTPRequestHandler]:  # ruff: ignore[complex-structure] - local fixture HTTP methods
    """Use the gateway's own request preparation without a device or account store."""
    service = ChatService(trial.model())
    bridge = gateway.Gateway(cast("Any", None), cast("Any", None), service, TestersConfig())

    class Handler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            trial.timings.setdefault("first_gateway_request_s", time.monotonic() - trial.launched)
            if self.path == gateway.MODELS:
                self.reply(httpx.Response(200, json=trial.models))
            else:
                self.send_error(404)

        def reply(self, result: httpx.Response, *, auxiliary: bool = False) -> None:
            self.send_response(result.status_code)
            self.send_header("Content-Type", result.headers.get("Content-Type", "application/json"))
            if result.is_stream_consumed:
                self.send_header("Content-Length", str(len(result.content)))
            else:
                self.send_header("Connection", "close")
            self.end_headers()
            try:
                for piece in result.iter_bytes():
                    self.wfile.write(piece)
                    self.wfile.flush()
            except BrokenPipeError, ConnectionResetError:
                if not auxiliary:
                    trial.infrastructure = "client disconnected"
            finally:
                result.close()

        def do_POST(self) -> None:
            if (
                trial.research
                and self.path in {"/gateway/v1/web/search", "/gateway/v1/web/read"}
                and self.headers.get("Authorization") == "Bearer " + ticket
            ):
                exchange = SimpleNamespace(
                    path=self.path,
                    read_json=lambda **_: json.loads(
                        self.rfile.read(int(self.headers["Content-Length"]))
                    ),
                    answer=lambda status, data: self.reply(httpx.Response(status, json=data)),
                )
                owner = Asker("", "", owner=True, chat=bridge.chat, gone=lambda: False)
                bridge.research.serve(cast("Any", exchange), owner)
                return
            if (
                self.path != gateway.COMPLETIONS
                or self.headers.get("Authorization") != "Bearer " + ticket
            ):
                self.send_error(404)
                return
            trial.timings.setdefault("first_submission_s", time.monotonic() - trial.launched)
            body = bridge.prepared(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if body is None:
                self.send_error(400)
                return
            self.reply(trial.complete(body), auxiliary=not trial.is_main(body))

    return Handler


def native(
    trial: Trial, project: Path, case: Row, effort: str, binary: Path
) -> tuple[str, list[Row]]:
    """Run one-shot in a mount namespace with no shell, browser or real home."""
    root = project.parent
    folder = root / "state/jarvis"
    folder.mkdir(parents=True, exist_ok=True)
    if case["deny"]:
        profile = root / "config/jarvis"
        profile.mkdir(parents=True)
        (profile / "config.toml").write_text(
            f"[boundaries.classes]\n{case['deny'][1]}='deny'\n", encoding="utf-8"
        )
    ticket = secrets.token_hex()
    with HTTPServer(("127.0.0.1", 0), handler(trial, ticket)) as server:
        auth = {
            "server": f"http://127.0.0.1:{server.server_port}",
            "access_token": ticket,
            "refresh_token": "fixture",
            "expires_at": 9000000000.0,
            "login_id": "fixed",
        }
        for name, data in [
            ("tester-auth", auth),
            ("trusted-folders", {"folders": ["/home/me/project"]}),
        ]:
            file = folder / (name + ".json")
            file.write_text(json.dumps(data), encoding="utf-8")
            file.chmod(0o600)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            cert = "/etc/ssl/certs/ca-certificates.crt"
            cmd = [
                "/usr/bin/bwrap",
                "--die-with-parent",
                "--unshare-all",
                "--share-net",
                "--ro-bind",
                cert,
                cert,
                "--ro-bind",
                "/usr/lib",
                "/usr/lib",
                "--symlink",
                "usr/lib",
                "lib",
                "--symlink",
                "usr/lib",
                "lib64",
                "--ro-bind",
                str(binary.resolve()),
                "/native",
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--tmpfs",
                "/tmp",  # ruff: ignore[hardcoded-temp-file] - private mount inside bwrap.
                "--bind",
                str(root),
                "/home/me",
                "--chdir",
                "/home/me/project",
                "/native",
                "--effort",
                effort,
            ]
            env = {
                "HOME": "/home/me",
                "XDG_CONFIG_HOME": "/home/me/config",
                "XDG_STATE_HOME": "/home/me/state",
                "XDG_CACHE_HOME": "/home/me/cache",
                **SILENT,
            }
            trial.launched = time.monotonic()
            if trial.channel != "one-shot":
                if history := case.get("prior"):
                    trial.seed_reply = history[-1]["content"]
                return guide_sessions.run(
                    trial.channel,
                    cmd,
                    env,
                    folder,
                    case,
                    limited=lambda: trial.limited,
                    timing=trial.timings,
                    review=trial.review,
                )
            result = subprocess.run(
                [*cmd, "--agent", "-p", case["words"]],
                env=env,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=420,
                check=False,
            )
            elapsed = time.monotonic() - trial.launched
            try:
                output = json.loads(result.stdout)
            except ValueError:
                output = None
            if not isinstance(output, dict):
                trial.infrastructure = f"native exit {result.returncode}, invalid output"
                return "", []
            if result.returncode and not (
                trial.limited or (trial.interrupted and trial.interrupt) or trial.infrastructure
            ):
                trial.infrastructure = f"native exit {result.returncode}"
            if output.get("reply"):
                trial.timings["checked_process_exit_s"] = elapsed
            return output.get("reply", ""), output.get("tool_outcomes", [])
        finally:
            server.shutdown()
            thread.join()


def turns(
    trial: Trial, project: Path, case: Row, args: argparse.Namespace
) -> tuple[str, list[Row], Row | None]:
    """Run with offline sources and resume once after an intentional interruption."""
    with guide_sources.sources(case.get("sources") or []) if trial.research else nullcontext():

        def run(task: Row) -> tuple[str, list[Row]]:
            try:
                if args.binary:
                    return native(trial, project, task, args.effort, args.binary)
                return web(trial, project, task, args.effort)
            except (subprocess.CalledProcessError, RuntimeError, BrokenPipeError) as exc:
                trial.infrastructure = type(exc).__name__
                return "", []
            except subprocess.TimeoutExpired:
                trial.infrastructure = "native timeout"
                return "", []

        answer, steps = run(case)
        stopped = None
        if trial.interrupted:
            stopped = {
                "answer": answer,
                "steps": steps,
                "revision": trial.stop_revision,
                "responses": trial.used(),
            }
            trial.interrupt = False
            resume = (
                "The last turn was interrupted. Inspect current files first. "
                "Finish only missing work.\n"
            )
            answer, steps = run({**case, "words": resume + case["words"]})
    return answer, steps, stopped


def web_process(args: argparse.Namespace, key: str) -> None:
    """Give each worker a fresh /workspace outside its home, just as in Web.

    The only network client left active is the loopback model. Never put the key in
    an argument, environment variable, fixture or model-visible file.
    """
    cert = "/etc/ssl/certs/ca-certificates.crt"
    cmd = [
        "/usr/bin/bwrap",
        "--die-with-parent",
        "--unshare-all",
        "--share-net",
        "--new-session",
        "--clearenv",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/lib",
        "lib",
        "--symlink",
        "usr/lib",
        "lib64",
        "--ro-bind",
        cert,
        cert,
        "--ro-bind",
        str(Path(sys.prefix).resolve()),
        "/venv",
        "--ro-bind",
        str(Path(config.__file__).resolve().parents[1]),
        "/client",
        "--ro-bind",
        str(Path(worker.__file__).resolve().parents[2]),
        "/host",
        "--ro-bind",
        str(Path(__file__).resolve().parent),
        "/tools",
        "--ro-bind",
        str(args.cases.resolve()),
        "/cases.json",
        "--dir",
        "/profile/home",
        "--dir",
        "/workspace",
        "--chdir",
        "/workspace",
        "--setenv",
        "PYTHONPATH",
        "/host:/client:/tools",
        "--setenv",
        "HOME",
        "/profile/home",
        "--setenv",
        "TMPDIR",
        "/profile",
    ]
    if args.selection:
        cmd.extend(["--ro-bind", str(args.selection.resolve()), "/selection.json"])
    cmd.extend(
        [
            "/venv/bin/python",
            "-B",
            "-P",
            "-c",
            "import guide_bench; guide_bench.main(isolated=True)",
            "--arm",
            args.arm,
            "--effort",
            args.effort,
            "--cases",
            "/cases.json",
            "--key-file",
            "/dev/stdin",
        ]
    )
    cmd.extend(["--coding", args.coding] if args.coding else ["--case", args.case])
    if args.selection:
        cmd.extend(["--selection", "/selection.json"])
    subprocess.run(cmd, input=key.encode(), check=True)


def fixture_review(args: argparse.Namespace, case: Row) -> guide_sessions.FixtureReview | None:
    """Allow one specific diff in the disposable ACP edit fixture.

    Raises:
        SystemExit: attempted use outside this fixture.
    """
    if not args.approve_edit:
        return None
    if (
        not args.binary
        or args.channel != "editor"
        or args.cases.resolve() != Path(__file__).with_name("guide_edits.json").resolve()
        or case.get("expect") != "EDIT"
        or case.get("source")
    ):
        raise SystemExit("The scripted review is only for the exact native editor edit fixture.")
    return guide_sessions.FixtureReview()


def main(*, isolated: bool = False) -> None:
    """One process per trial so workspace paths, caches and history never cross profiles.

    Raises:
        SystemExit: the model is unavailable, the case is unknown or no inference ran.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    task = parser.add_mutually_exclusive_group(required=True)
    task.add_argument("--case")
    task.add_argument("--coding", choices=guide_coding.TASKS)
    parser.add_argument("--cases", type=Path, default=Path(__file__).with_name("guide_cases.json"))
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--binary", type=Path)
    parser.add_argument(
        "--channel", choices=("one-shot", "interactive", "editor"), default="one-shot"
    )
    parser.add_argument("--selection", type=Path, help="Replay a separate selector trial")
    parser.add_argument("--effort", choices=config.EFFORTS, default="none")
    parser.add_argument("--arm", required=True)
    parser.add_argument("--common", action="store_true")
    parser.add_argument("--approve-edit", action="store_true")
    args = parser.parse_args()
    key = sys.stdin.read() if isolated else read_api_key(args.key_file)
    if key and not args.binary and not isolated:
        web_process(args, key)
        return
    case = next(
        (
            row
            for row in json.loads(args.cases.read_text(encoding="utf-8"))
            if row["id"] == args.case
        ),
        None,
    )
    if args.coding:
        case = {"id": args.coding, "deny": None}
    if not key or case is None:
        raise SystemExit("Missing server key or unknown case")
    with (
        TemporaryDirectory() as directory,
        httpx.Client(
            base_url=BASE, trust_env=False, headers={"Authorization": "Bearer " + key}, timeout=140
        ) as client,
    ):
        project = Path("/workspace") if isolated else Path(directory) / "project"
        if not isolated:
            project.mkdir(mode=0o700)
        if args.coding:
            case["words"] = guide_coding.setup(project, args.coding)
        else:
            (project / "main.py").write_text(case.get("source") or SOURCE, encoding="utf-8")
        baseline = guide_coding.snapshot(project)
        models = client.get("/models").raise_for_status().json()
        if not models.get("data") or models["data"][0]["status"]["value"] != "loaded":
            raise SystemExit("Start with a loaded model")
        trial = Trial(
            client,
            models,
            budget=40 if args.coding else LIMIT,
            interrupt=args.coding == "interrupted",
            project=project,
            channel=args.channel,
            common=args.common,
            review=fixture_review(args, case),
            monitor=bool(args.binary),
            baseline=baseline,
        )
        if args.selection:
            selection = json.loads(args.selection.read_text(encoding="utf-8"))
            if selection["id"] != case["id"] or selection["surface"] != (
                "rust" if args.binary else "web"
            ):
                raise SystemExit("Wrong selector trial")
            trial.selection = selection
        start = time.monotonic()
        trial.research = "sources" in case
        trial.prior = (
            (case.get("prior") or []) if args.binary and args.channel == "one-shot" else []
        )
        answer, steps, stopped = turns(trial, project, case, args)
        if not trial.log and not trial.infrastructure:
            raise SystemExit("No model calls")
        elapsed = time.monotonic() - start
        print(
            json.dumps(
                {
                    "arm": args.arm,
                    "id": case["id"],
                    "surface": "rust" if args.binary else "web",
                    "channel": args.channel if args.binary else "web",
                    "prior_mode": ("wire" if trial.prior else "session")
                    if case.get("prior")
                    else None,
                    "model": models["data"][0]["id"],
                    "effort": args.effort,
                    "cases_sha256": hashlib.sha256(
                        args.cases.read_bytes() if not args.coding else str(case["words"]).encode()
                    ).hexdigest(),
                    "binary_sha256": hashlib.sha256(args.binary.read_bytes()).hexdigest()
                    if args.binary
                    else None,
                    "stopped": stopped,
                    "prompt": case["words"],
                    "seconds": elapsed,
                    "capabilities": "common" if args.common else "normal",
                    "approval": "exact edit" if args.approve_edit else "deny prompts",
                    "approved": bool(trial.review and trial.review.accepted),
                    "timings": trial.timings,
                    "log": trial.log,
                    "answer": answer,
                    "steps": steps,
                    "worker_stats": trial.stats,
                    "files": guide_coding.contents(project),
                    "limited": trial.limited,
                    "selection": trial.selection,
                    "baseline": baseline,
                    "final": guide_coding.snapshot(project),
                    "budget": trial.budget,
                    "interrupted": trial.interrupted,
                    "infrastructure": trial.infrastructure,
                }
            )
        )


if __name__ == "__main__":
    main()
