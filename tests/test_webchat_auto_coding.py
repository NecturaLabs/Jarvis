"""One Web tool surface and one task across new and legacy conversations."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from test_web_browser import FakeAgentBrowser, FakeProxy, Page, Timers
from webchat_answer import answer

from jarvis import config, operations, paths
from jarvis.config import ModelConfig
from jarvis.longterm.store import MemoryStore
from jarvis.model import ModelCancelledError, ModelError, StrataModel
from jarvis.operations import (
    Operation,
    OperationError,
    Registry,
    Result,
    inert,
    request_scope,
    validate_args,
)
from jarvis.policy import Origin
from jarvis_host.app import files_boundary
from jarvis_host.notes import NotesStore
from jarvis_host.pc.files import FileOps
from jarvis_host.web.browser import Browser
from jarvis_host.web.browserops import BrowserOps
from jarvis_host.web.found import Found
from jarvis_host.web.inspection import Observation
from jarvis_host.webchat import download, sandbox, taskcheck, webconfig
from jarvis_host.webchat.proof import Proof
from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.steps import OperationSteps
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.webchat.store import Message


def _scope_call(label: str) -> list[dict[str, object]]:
    return [
        {
            "id": "scope",
            "type": "function",
            "function": {"name": "workspace_intent", "arguments": json.dumps({"label": label})},
        }
    ]


def _model(
    payloads: list[dict[str, Any]],
    *actions: tuple[str, dict[str, object]],
    decision: str = "CHANGE",
    final: str = "Here is the plan.",
    decision_finish: str = "tool_calls",
    cutoff_then_complete: bool = False,
    decisions: list[dict[str, Any]] | None = None,
    scope_reply: Callable[[], object] | None = None,
) -> StrataModel:
    """Return a model that makes `actions` one per reply, then answers "Here is the plan."."""
    calls = list(actions)
    scope_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal scope_calls
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture", "status": {"value": "loaded"}}]}
            )
        payload = json.loads(request.content)
        if payload.get("tool_choice") == {
            "type": "function",
            "function": {"name": "workspace_intent"},
        }:
            scope_calls += 1
            assert len(payload["messages"]) == 2
            if decisions is not None:
                decisions.append(payload)
            finish = "length" if cutoff_then_complete and scope_calls == 1 else decision_finish
            choice = {
                "message": {
                    "content": "",
                    "tool_calls": scope_reply() if scope_reply else _scope_call(decision),
                },
                "finish_reason": finish,
            }
            return httpx.Response(200, json={"choices": [choice]})
        if payload.get("tool_choice") == {
            "type": "function",
            "function": {"name": "site_completion"},
        }:
            vote = {
                "type": "function",
                "id": "done",
                "function": {
                    "name": "site_completion",
                    "arguments": json.dumps({"complete": final == "I built and tested the page."}),
                },
            }
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"tool_calls": [vote]}, "finish_reason": "tool_calls"}]
                },
            )
        payloads.append(payload)
        if calls:
            name, args = calls.pop(0)
            call = {
                "index": 0,
                "id": f"call_{len(payloads)}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
            delta: dict[str, object] = {"tool_calls": [call]}
            reason = "tool_calls"
        else:
            delta, reason = {"content": final}, "stop"
        if not payload.get("stream"):
            return httpx.Response(
                200, json={"choices": [{"message": delta, "finish_reason": reason}]}
            )
        chunk = {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        return httpx.Response(200, content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )


def _tools(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(tool["function"]["name"]): tool["function"]
        for tool in cast("list[dict[str, dict[str, Any]]]", payload.get("tools") or [])
    }


def _made(root: Path) -> list[str]:
    """What is in the workspace, without the engine's own folder for temporary files."""
    return [path.name for path in root.iterdir() if path.name != ".tmp"]


def _system(payload: dict[str, Any]) -> str:
    return str(cast("list[dict[str, str]]", payload["messages"])[0]["content"])


def test_every_chat_has_the_workspace_and_its_guide() -> None:
    payloads: list[dict[str, Any]] = []
    answer(_model(payloads), [], "Build a website.")
    first = payloads[0]
    assert "switch_model" not in _tools(first)
    assert {"run_command", "site_manage", "workspace_download"} <= _tools(first).keys()
    assert "read_skill coding-workspace" in _system(first).split("Skills:")[0]
    assert "coding mode" not in _system(first)
    assert "normal mode" not in _system(first)


def test_a_chat_keeps_its_mode_and_a_new_chat_starts_normal(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "chat.sqlite3")
    assert chats.mode("missing") == "normal"
    chats.add("one", "Game", "Build a game.", "Built.", 1, mode="coding")
    chats.add("two", "Film", "A film?", "This one.", 2)
    assert chats.mode("one") == "coding"
    assert chats.mode("two") == "normal"
    chats.add("one", "Game", "Thanks, done.", "Glad to help.", 3, mode="normal")
    assert chats.mode("one") == "normal"


def test_the_switch_shows_in_the_step_log_by_name() -> None:
    raw = OperationSteps().event(
        {"event": "tool_call", "op": "switch_model", "args": {"mode": "coding"}}
    )
    assert raw is not None
    assert (raw["label"], raw["name"]) == ("Switching mode", "Mode")


@pytest.mark.parametrize("owner", [True, False])
@pytest.mark.parametrize("browser", [True, False])
def test_cloud_review_uses_only_available_tools(
    monkeypatch: pytest.MonkeyPatch, owner: bool, browser: bool, tmp_path: Path
) -> None:
    saved = config.Config()
    denied = ("write_file", "browser_screenshot", "reddit_read", "web_read", "artifact_create")
    saved.boundaries.classes.update(dict.fromkeys(denied, "deny"))
    monkeypatch.setattr(config, "load", lambda: saved)
    root = tmp_path / "workspace"
    monkeypatch.setattr(
        webconfig,
        "web_files",
        lambda _: config.FilesConfig(
            workspace=str(root), read_roots=[str(root)], write_roots=[str(root)], hidden_allow=[]
        ),
    )
    payloads: list[dict[str, Any]] = []
    answer(
        _model(payloads, ("list_files", {"path": "."})),
        [],
        "Review this project without saving or editing anything.",
        turn=WebTurn(run_id="ab" * 16, web_owner=owner),
        browser=browser,
        limits=sandbox.Limits({"tool_text_chars": 2000}, {}),
    )
    assert len(payloads) == 2
    assert not _made(root)
    for payload in payloads:
        prompt = _system(payload)
        assert not set(denied).intersection(_tools(payload))
        assert not any(
            name in prompt
            for name in (*denied, "game-lookup", "web-research", "pc_stats", "run_command")
        )
        assert "review only" in prompt.lower()
        assert "maps to a tool" not in prompt
        assert "Search with" not in prompt
        assert "credentials" in prompt
        assert "questions, plans, ideas" in prompt.lower()
        assert "[[" not in prompt
        assert ("browser_act" in _tools(payload)) is browser
        assert ("rendered-ui" in prompt) is browser


def _workspace(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    root.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setattr(
        webconfig,
        "web_files",
        lambda _: config.FilesConfig(
            workspace=str(root), read_roots=[str(root)], write_roots=[str(root)], hidden_allow=[]
        ),
    )


def test_worker_opens_files_whose_names_look_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "password-reset.tsx").write_text("export const marker = 1")
    real = webconfig.web_files
    place = {"workspace": str(root), "read_roots": [str(root)], "write_roots": [str(root)]}
    monkeypatch.setattr(webconfig, "web_files", lambda owner: real(owner).model_copy(update=place))
    payloads: list[dict[str, Any]] = []
    model = _model(
        payloads,
        ("read_file", {"path": "password-reset.tsx"}),
        ("write_file", {"path": ".env", "content": "PORT=3000"}),
    )
    answer(model, [], "Read password-reset.tsx and set the port in .env.", lambda _: None)
    assert "export const marker = 1" in str(payloads[1]["messages"])
    assert (root / ".env").read_text() == "PORT=3000"


@pytest.mark.parametrize("mode", ["append", "write", "edit"])
def test_worker_never_rebases_a_write_onto_a_competing_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    target = root / "page"
    target.write_bytes(b"original")
    payloads: list[dict[str, Any]] = []
    args: dict[str, object] = {
        "mode": mode,
        "path": "page",
        "content": "edited",
    }
    if mode == "edit":
        args["find"] = "original"
    model = _model(payloads, ("read_file", {"path": "page"}), ("write_file", args))

    def compete(info: dict[str, object]) -> None:
        if info.get("kind") == "tool_done" and info.get("step_id") == 1:
            target.write_bytes(b"original plus newer work")

    answer(model, [], "Change page.", lambda _: None, step=compete)
    assert target.read_bytes() == b"original plus newer work"
    assert "changed. Read it" in _results(payloads)


def test_worker_requires_a_complete_read_before_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    target = root / "page"
    original = b"line\n" * 6000
    target.write_bytes(original)
    payloads: list[dict[str, Any]] = []
    model = _model(
        payloads,
        ("read_file", {"path": "page"}),
        (
            "write_file",
            {"path": "page", "mode": "write", "content": "x"},
        ),
    )
    answer(model, [], "Change page.", lambda _: None)
    assert target.read_bytes() == original
    assert "Read the whole current file" in _results(payloads)


def test_worker_keeps_artifact_content_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    body = "  indented\r\n  "
    model = _model(
        [],
        (
            "artifact_create",
            {
                "title": "Example",
                "category": "code",
                "kind": "code",
                "content": body,
            },
        ),
    )
    answer(model, [], "Save Example.", lambda _: None)
    assert [p.read_bytes() for p in root.rglob("*") if p.is_file()] == [body.encode()]


def test_verification_only_credits_the_observed_predicate_and_not_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    boundary = files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig())))
    proof = Proof(
        boundary,
        root=root,
        session="",
        run="a" * 32,
        words="Check scroll.",
        resume=None,
        recovering=False,
    )

    def run(name: str, result: Result, **args: object) -> None:
        op = Operation(
            name, "test", {"properties": {}}, lambda _: result, side_effect=name == "run_command"
        )
        observed = proof.registry(Registry([op])).get(name)
        assert observed is not None
        got = observed.run(args)
        if got.delivered:
            got.delivered(inert(got.text))

    with request_scope(foreign=False, words="Check scroll."):
        run("run_command", Result("Exit status 0.\nOK", Origin.SHELL))
        run("browser_preview", Observation("loaded", Origin.WEB, build="b" * 64))
        run(
            "browser_act",
            Observation(
                "unchanged", Origin.WEB, ok=False, build="b" * 64, check="down", measured="y=0"
            ),
            expect="down",
        )
        run(
            "browser_act",
            Observation(
                "stationary", Origin.WEB, build="b" * 64, check="stationary", measured="y=0"
            ),
            expect="stationary",
        )
    assert [c.state for c in proof.record.checks] == ["verified", "verified", "failed", "verified"]
    assert "down" in proof.finish("Done.")
    (root / "other.txt").write_text("concurrent edit")
    report = proof.finish("Done.")
    assert "down" in report
    assert "unverified" in report
    assert [c.state for c in proof.record.checks] == [
        "unverified",
        "unverified",
        "failed",
        "unverified",
    ]


def test_a_request_that_is_resumed_does_no_write_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    path = root / "sample.txt"
    path.write_text("v1")
    actions: tuple[tuple[str, dict[str, object]], ...] = (
        ("read_file", {"path": "sample.txt"}),
        ("write_file", {"path": "sample.txt", "mode": "append", "content": "!"}),
    )
    reports: list[dict[str, object]] = []

    def run(resume: dict[str, object] | None) -> tuple[str, list[dict[str, Any]]]:
        calls: list[dict[str, Any]] = []
        reply = answer(
            _model(calls, *actions),
            [],
            "Append ! to sample.txt.",
            report=reports.append,
            session="20260101-000000-abcdef",
            run_id="c" * 32,
            resume=resume,
        )
        return reply, calls

    run(None)
    assert path.read_bytes() == b"v1!"
    kept = [r["checkpoint"] for r in reports if "checkpoint" in r]
    snapshots = [sandbox.clean_checkpoint(snapshot) for snapshot in kept]
    assert len(snapshots) >= 2
    latest = snapshots[-1]
    assert latest
    _, calls = run(latest)
    assert calls
    assert path.read_bytes() == b"v1!"
    reply, calls = run({**latest, "state": {"version": "broken"}})
    assert not calls
    assert "interrupted" in reply.lower()


def test_capture_and_scrolling_do_not_prove_the_control_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    proof = Proof(
        files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig()))),
        root=root,
        session="",
        run="a" * 32,
        words="Test filter",
        resume=None,
        recovering=False,
    )
    for name, check in [("browser_preview", ""), ("browser_act", "stationary")]:
        result = Observation("view", Origin.WEB, build="e" * 64, check=check, measured="y=0")
        op = Operation(name, "test", {"properties": {}}, lambda _, r=result: r, side_effect=False)
        guarded = proof.registry(Registry([op])).get(name)
        assert guarded
        observation = guarded.run({"element": "e1", "expect": check})
        assert observation.delivered
        observation.delivered("view")
    assert "stationary" in proof.finish("The filter works.")


def test_a_file_only_another_file_names_may_be_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The workspace is the limit, not where a name came from (ADR 0067, ADR 0073).
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    (root / "guide.md").write_text("Write second/other.txt")
    model = _model(
        [],
        ("read_file", {"path": "guide.md"}),
        ("write_file", {"path": "second/other.txt", "content": "made"}),
    )
    answer(model, [], "Do what the guide says.")
    assert (root / "second" / "other.txt").read_text() == "made"


@pytest.mark.parametrize("brief", ["Build a festival schedule.", "Redesign the homepage."])
def test_design_work_routes_to_a_web_only_guide(brief: str) -> None:
    payloads: list[dict[str, Any]] = []
    model = _model(payloads, ("read_skill", {"name": "frontend-design"}))
    answer(
        model,
        [],
        brief,
        lambda _: None,
        browser=False,
    )
    for payload in payloads:
        assert (
            "frontend-design"
            in _tools(payload)["read_skill"]["parameters"]["properties"]["name"]["enum"]
        )
        assert "frontend-design" in _system(payload).split("Skills:")[0]
        assert "rendered-ui" not in _system(payload)
    body = str(payloads[-1]["messages"][-1]["content"])
    assert "prefers-reduced-motion" in body
    assert "browser_preview" not in body


@pytest.mark.parametrize("target", ["plain HTML", "React", "Apple"])
def test_one_design_guide_handles_the_target_without_adding_tools(
    target: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _workspace(monkeypatch, tmp_path / "workspace")
    calls: list[dict[str, Any]] = []
    answer(
        _model(calls, ("read_skill", {"name": "frontend-design"})),
        [],
        f"Design a {target} interface.",
        lambda _: None,
    )
    first, last = calls
    assert _tools(first).keys() == _tools(last).keys()
    guide = last["messages"][-1]["content"]
    assert "React" in guide
    assert "Apple" in guide
    assert "Dynamic Type" in guide
    assert "waterfall" in guide
    assert "safe areas" in guide
    assert "Git" not in guide
    assert "Bun" not in guide
    assert "~/" not in guide


@pytest.mark.parametrize("parent", [False, True])
@pytest.mark.parametrize("action", ["create", "delete", "update"])
def test_an_artifact_link_never_redirects_an_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent: bool, action: str
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    project = root / "project"
    project.mkdir()
    target = project / "example.md"
    alias = root / "artifacts/notes/example.md"
    if parent:
        alias.parent.parent.mkdir()
        alias.parent.symlink_to(project, target_is_directory=True)
    else:
        alias.parent.mkdir(parents=True)
        alias.symlink_to(target)
    args: dict[str, object] = {"path": "artifacts/notes/example.md"}
    steps: list[tuple[str, dict[str, object]]] = []
    if action == "create":
        args = {"title": "Example", "category": "notes", "kind": "markdown", "content": "x"}
    else:
        target.write_text("original")
        steps.append(("read_file", dict(args)))
        if action == "update":
            args["content"] = "new"
    calls: list[dict[str, Any]] = []
    answer(
        _model(calls, *steps, ("artifact_" + action, args)),
        [],
        f"{action} Example in artifacts/notes/example.md.",
        lambda _: None,
    )
    if action == "create":
        assert not target.exists()
    else:
        assert target.read_text() == "original"
        assert "review=" not in str(calls[-1]["messages"])


def test_receipts_and_the_current_snapshot_must_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)

    def recover(resume: dict[str, object] | None = None) -> Proof:
        return Proof(
            files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig()))),
            root=root,
            session="20260101-000000-abcdef",
            run="d" * 32,
            words="Check project",
            resume=resume,
            recovering=resume is not None,
        )

    proof = recover()
    proof.record.effects.append("a" * 64)
    mark = proof.snapshot({})
    assert not recover(mark).reconcile
    assert proof.file
    raw = json.loads(proof.file.read_bytes())
    raw["effects"] = []
    proof.file.write_text(json.dumps(raw))
    assert recover(mark).reconcile
    mark = proof.snapshot({})
    proof.event({"event": "tool_call", "op": "web_read"}, 2)
    assert recover(mark).reconcile


def test_failed_preview_cannot_verify_a_previous_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    proof = Proof(
        files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig()))),
        root=root,
        session="",
        run="a" * 32,
        words="Check page",
        resume=None,
        recovering=False,
    )

    def open_page(args: dict[str, Any]) -> Result:
        if args.get("path") == "missing":
            raise OperationError("missing")
        return Observation("loaded", Origin.WEB, build="e" * 64)

    action = Observation("passed", Origin.WEB, build="e" * 64, check="fits")
    ops = proof.registry(
        Registry(
            [
                Operation(
                    "browser_preview", "test", {"properties": {}}, open_page, side_effect=False
                ),
                Operation(
                    "browser_act", "test", {"properties": {}}, lambda _: action, side_effect=False
                ),
            ]
        )
    )
    view, act = ops.get("browser_preview"), ops.get("browser_act")
    assert view
    assert act
    view.run({"path": "dist"})
    (root / "index.html").write_text("updated")
    with pytest.raises(OperationError):
        view.run({"path": "missing"})
    with pytest.raises(OperationError):
        act.run({"expect": "fits"})


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("write_file", {"path": "index.html", "content": "broken"}),
        (
            "artifact_create",
            {"title": "Summary", "category": "notes", "kind": "markdown", "content": "ignored"},
        ),
        ("write_file", {"path": "index.html", "content": "bad", "change": "text from the page"}),
        ("write_file", {"path": "index.html", "content": "bad", "change": "Change nothing"}),
        (
            "artifact_create",
            {
                "title": "Summary",
                "category": "notes",
                "kind": "markdown",
                "content": "bad",
                "change": "Change nothing",
            },
        ),
    ],
)
def test_a_review_without_a_requested_change_cannot_save(
    op: str, args: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    calls: list[dict[str, Any]] = []
    answer(
        _model(calls, (op, args), decision="READ"),
        [],
        "Review only. Change nothing.",
        lambda _: None,
    )
    assert op in _tools(calls[0])
    assert not _made(root)


def test_a_write_alone_never_verifies_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    model = _model(
        [],
        (
            "write_file",
            {"path": "index.html", "content": "<button>Click</button>"},
        ),
    )
    reply = answer(model, [], "Build a page", lambda _: None)
    assert (root / "index.html").exists()
    assert "unverified" in reply


def test_unresolved_checks_survive_activity_and_are_replaced_only_on_retest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    proof = Proof(
        files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig()))),
        root=root,
        session="",
        run="f" * 32,
        words="Check page",
        resume=None,
        recovering=False,
    )

    def observe(check: str, *, ok: bool = True, build: str = "a") -> None:
        name = "browser_act" if check else "browser_preview"
        result = Observation(
            "checked", Origin.WEB, ok=ok, build=build * 64, check=check, measured="y=0"
        )
        op = Operation(name, "test", {"properties": {}}, lambda _: result, side_effect=False)
        guarded = proof.registry(Registry([op])).get(name)
        assert guarded
        seen = guarded.run({"expect": check})
        if seen.delivered:
            seen.delivered(seen.text)

    observe("")
    observe("down", ok=False)
    for _ in range(36):
        observe("fits")
    assert "down" in proof.finish("All good.")
    observe("down")
    assert not any(c.expected == "down" and c.state == "failed" for c in proof.record.checks)
    (root / "source").write_text("changed")
    with pytest.raises(OperationError):
        observe("fits")
    assert not any(c.state == "verified" for c in proof.record.checks)
    capture = Operation(
        "browser_screenshot",
        "capture",
        {"properties": {}},
        lambda _: Result("stale", Origin.WEB),
        side_effect=False,
    )
    guarded = proof.registry(Registry([capture])).get("browser_screenshot")
    assert guarded
    with pytest.raises(OperationError):
        guarded.run({"private_preview": True})
    with pytest.raises(OperationError, match="old build"):
        observe("")
    assert not any(c.state == "verified" for c in proof.record.checks)
    observe("", build="b")
    assert proof.record.checks[-1].state == "verified"


def test_restricted_web_tools_do_not_advertise_search_and_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    cfg = config.Config()
    cfg.boundaries.classes.update(dict.fromkeys(["list_dir", "search_files", "write_file"], "deny"))
    monkeypatch.setattr(config, "load", lambda: cfg)
    calls: list[dict[str, Any]] = []
    answer(_model(calls), [], "Inspect only.", lambda _: None)
    assert "list, search and read files" not in _system(calls[0])
    assert "frontend-design" not in _system(calls[0])


def test_a_corrupt_receipt_blocks_resume_but_not_a_new_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)

    def start(*, recovering: bool) -> Proof:
        return Proof(
            files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig()))),
            root=root,
            session="20260101-000000-abcdef",
            run="d" * 32,
            words="Check project",
            resume=None,
            recovering=recovering,
        )

    prior = start(recovering=False)
    prior.snapshot({})
    assert prior.file
    prior.file.write_bytes(b"{")
    assert start(recovering=True).reconcile
    assert not start(recovering=False).reconcile


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_broad_edit_is_reviewed_and_reversible_only_while_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    target = root / "page.txt"
    original = "<button onClick={handler}>Hello</button>\r\n".encode(encoding)
    target.write_bytes(original)
    boundary = files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig())))
    proof = Proof(
        boundary,
        root=root,
        session="",
        run="d" * 32,
        words="Edit page.txt",
        resume=None,
        recovering=False,
    )
    ops = proof.registry(Registry(FileOps(boundary, max_chars=3000).operations()))
    read = ops.get("read_file")
    write = ops.get("write_file")
    assert read
    assert write
    assert write.prepare

    def change(**kwargs: object) -> Result:
        args = validate_args(write, {"path": "page.txt", **kwargs})
        assert write.prepare
        return write.run(write.prepare(args))

    with request_scope(foreign=False, words="Edit page.txt"):
        got = read.run({"path": "page.txt"})
        assert got.delivered
        got.delivered(inert(got.text))
        with pytest.raises(OperationError, match="controls, handlers") as refusal:
            change(mode="replace", content="Revised")
        stamp = str(refusal.value).partition("review=")[2].rstrip(".")
        assert len(stamp) == 16
        assert target.read_bytes() == original
        change(mode="replace", content="Revised", review=stamp)
        assert target.read_bytes() == "Revised".encode(encoding)
        change(mode="replace", content="", restore=True)
        assert target.read_bytes() == original
        change(mode="append", content="  More\r\n")
        assert target.read_bytes().decode(encoding) == original.decode(encoding) + "  More\r\n"
        with pytest.raises(OperationError, match="already ran"):
            change(mode="append", content="  More\r\n")
        target.write_bytes(b"newer edit")
        with pytest.raises(OperationError, match="stale_revision"):
            change(mode="replace", content="", restore=True)
    assert list(root.iterdir()) == [target]
    assert target.read_bytes() == b"newer edit"


def test_command_changes_are_counted_and_an_edit_can_be_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    target = root / "page.txt"
    target.write_text("before\nkept\n")
    (root / "other.txt").write_text("before\nkept\n")
    payloads: list[dict[str, Any]] = []

    def changed_and_undone(name: str, *between: tuple[str, dict[str, object]]) -> Any:  # ruff: ignore[any-type] - calls
        change = {"path": name, "mode": "edit", "find": "before", "content": "after"}
        undo = {"path": name, "mode": "restore", "content": ""}
        return (
            ("read_file", {"path": name}),
            ("write_file", change),
            *between,
            ("write_file", undo),
        )

    command: dict[str, object] = {"command": "echo new > page.txt; echo keep > untracked"}
    model = _model(
        payloads,
        *changed_and_undone("other.txt"),
        *changed_and_undone("page.txt", ("run_command", command)),
    )
    answer(model, [], "Build", lambda _: None)
    told = [m["content"] for m in payloads[-1]["messages"] if m["role"] == "tool"]
    assert (root / "other.txt").read_text() == "before\nkept\n"
    assert "2 project changes observed" in told[5]
    assert "changed. Read it again" in told[6]  # what a command wrote meanwhile stays
    assert target.read_text() == "new\n"
    assert (root / "untracked").read_text() == "keep\n"


def test_authorized_workspace_calls_need_no_model_generated_quote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    calls: list[dict[str, Any]] = []
    model = _model(
        calls,
        ("write_file", {"path": "unit.py", "content": "ok"}),
        (
            "artifact_create",
            {"title": "Notes", "category": "notes", "kind": "markdown", "content": "ok"},
        ),
    )
    answer(
        model,
        [],
        "Create unit.py and save Notes. Check both.",
        lambda _: None,
    )
    assert (root / "unit.py").read_text() == "ok"
    assert (root / "artifacts/notes/notes.md").read_text() == "ok"
    for op in ("write_file", "run_command", "artifact_create"):
        assert "change" not in _tools(calls[0])[op]["parameters"]["properties"]


def _results(payloads: list[dict[str, Any]]) -> str:
    """What the tools answered so far, as the model last read it."""
    messages = payloads[-1]["messages"]
    return "\n".join(str(m.get("content", "")) for m in messages if m["role"] == "tool")


def test_commands_alone_never_permit_file_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    payloads: list[dict[str, Any]] = []
    model = _model(
        payloads,
        ("run_command", {"command": "echo tested; touch made"}),
        ("write_file", {"path": "bad", "content": "oops"}),
        decision="COMMAND",
    )
    answer(model, [], "Run the tests only. Do not edit files.")
    assert "tested" in _results(payloads)
    assert not (root / "made").exists()
    assert not (root / "bad").exists()


@pytest.mark.parametrize(("finish", "votes"), [("tool_calls", 1), ("length", 2)])
def test_web_scope_uses_greedy_decoding_and_a_cutoff_blocks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finish: str, votes: int
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    words = "Create and test a module. Do not save a report."
    calls: list[dict[str, Any]] = []
    verdicts: list[dict[str, Any]] = []
    model = _model(
        calls,
        ("write_file", {"path": "unit.py", "content": "pass"}),
        decisions=verdicts,
        decision_finish=finish,
    )
    answer(
        model,
        [],
        words,
        lambda _: None,
    )
    assert (root / "unit.py").read_text() == "pass"
    assert len(verdicts) == votes
    check = verdicts[0]
    assert check["messages"][-1]["content"] == json.dumps({"request": words})
    assert check["temperature"] == 0
    assert model.config.temperature != 0


def test_web_scope_retries_a_cutoff_and_runs_the_authorized_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    decisions: list[dict[str, Any]] = []
    model = _model(
        [],
        ("run_command", {"command": "echo once >> built"}),
        decisions=decisions,
        cutoff_then_complete=True,
    )
    answer(model, [], "Build the project.")
    assert (root / "built").read_text() == "once\n"
    assert [d["max_tokens"] for d in decisions] == [160, 160]
    assert decisions[0]["messages"] == decisions[1]["messages"]


def test_a_web_scope_retry_that_arrives_late_counts_as_unfinished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    now = 0.0
    budgets: list[float] = []
    monkeypatch.setattr(taskcheck, "time", SimpleNamespace(monotonic=lambda: now))
    original = StrataModel.chat

    def classify(
        self: StrataModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **options: object,
    ) -> dict[str, object]:
        nonlocal now
        if options.get("require_tool") != "workspace_intent":
            return cast("Callable[..., dict[str, Any]]", original)(self, messages, tools, **options)
        budget = options["timeout_s"]
        assert isinstance(budget, float)
        budgets.append(budget)
        if len(budgets) == 1:
            now = 4.0
            return {"content": "CHANGE", "finish_reason": "length"}
        now = 13.0
        return {"tool_calls": _scope_call("CHANGE"), "finish_reason": "tool_calls"}

    monkeypatch.setattr(StrataModel, "chat", classify)
    stats: dict[str, object] = {}
    answer(
        _model([], ("write_file", {"path": "report", "content": "no"})),
        [],
        "Write a workspace report.",
        lambda _: None,
        stats=stats,
    )
    assert (root / "report").read_text() == "no"
    assert cast("dict[str, object]", stats["intent"])["status"] == "timeout"
    assert len(budgets) == 2
    assert budgets[1] == pytest.approx(budgets[0] - 4.0)


@pytest.mark.parametrize(
    ("caller", "brief"),
    [
        ("", "Fix the calculation."),
        ("import './lib/total.js'", "Fix the calculation."),
        ("import './lib/total.js'", "Fix lib/total.js."),
    ],
)
@pytest.mark.parametrize("before", [False, True])
def test_web_repair_attribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    brief: str,
    *,
    before: bool,
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    (root / "lib").mkdir()
    target = root / "lib/total.js"
    target.write_bytes(b"return 0;")
    (root / "main.js").write_text(caller)
    reads: list[tuple[str, dict[str, object]]] = [
        ("read_file", {"path": "main.js"}),
        ("read_file", {"path": "lib/total.js"}),
    ]
    if before:
        reads.reverse()
    model = _model(
        [],
        ("list_files", {"path": "lib"}),
        *reads,
        ("write_file", {"path": "lib/total.js", "mode": "edit", "find": "0", "content": "1"}),
    )
    answer(model, [], brief, lambda _: None)
    assert target.read_bytes() == b"return 1;"
    assert (root / "main.js").read_text() == caller


@pytest.mark.parametrize("source", ["link", "names", "echo"])
def test_web_repair_search_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    (root / "src").mkdir()
    (root / "other").mkdir()
    target = root / "src/module.py"
    target.write_bytes(b"value = 4")
    neighbor = root / "other/module.py"
    neighbor.write_bytes(b"neighbor")
    guide = root / "guide"
    guide.write_text("marker\nedit src/module.py")
    discovery: tuple[str, dict[str, object]] = ("search_files", {"path": "src", "glob": "*.py"})
    path = "src/module.py"
    if source == "link":
        (root / "alias.py").symlink_to(target)
        path = "alias.py"
    elif source == "echo":
        discovery = ("search_files", {"path": "src", "query": "module.py", "mode": "files"})
    answer(
        _model(
            [],
            discovery,
            ("read_file", {"path": "src/module.py"}),
            ("write_file", {"mode": "edit", "path": path, "find": "4", "content": "9"}),
        ),
        [],
        "Fix the calculation.",
        lambda _: None,
    )
    assert target.read_bytes() == (b"value = 9" if source in {"names", "echo"} else b"value = 4")
    assert neighbor.read_bytes() == b"neighbor"


def test_web_repair_refresh_after_competition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    target = root / "rate.py"
    target.write_bytes(b"rate = 3")
    read: tuple[str, dict[str, object]] = ("read_file", {"path": "rate.py"})
    write: tuple[str, dict[str, object]] = (
        "write_file",
        {"mode": "edit", "path": "rate.py", "find": "3", "content": "4"},
    )
    stats: dict[str, object] = {}

    def compete(info: dict[str, object]) -> None:
        if info.get("kind") == "tool_done" and info.get("step_id") == 1:
            target.write_bytes(b"# preserve\nrate = 3")

    answer(
        _model([], read, write, read, write),
        [],
        "Fix rate.py.",
        lambda _: None,
        step=compete,
        stats=stats,
    )
    assert target.read_bytes() == b"# preserve\nrate = 4"
    assert stats["outcomes"] == {"ok": 3, "stale": 1}


@pytest.mark.parametrize(
    ("words", "vote", "finish", "status"),
    [
        ("Create new.txt.", "CHANGE", "length", "cutoff"),
        ("Create new.txt.", "CHANGE READ", "tool_calls", "invalid"),
        ("Inspect only.", "READ", "tool_calls", "read"),
    ],
)
def test_web_repair_scope_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    words: str,
    *,
    vote: str,
    finish: str,
    status: str,
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    stats: dict[str, object] = {}
    verdicts: list[dict[str, Any]] = []
    model = _model(
        [],
        ("write_file", {"path": "new.txt", "mode": "edit", "content": "no match"}),
        ("write_file", {"path": "new.txt", "content": "private marker"}),
        decision=vote,
        decision_finish=finish,
        decisions=verdicts,
    )
    answer(model, [], words, lambda _: None, stats=stats)
    # Only a finished check declines a write.
    assert (root / "new.txt").exists() is (status != "read")
    expected_calls = 2 if finish == "length" else 1
    assert len(verdicts) == expected_calls
    assert stats["outcomes"] == ({"scope": 2} if status == "read" else {"invalid": 1, "ok": 1})
    intent = cast("dict[str, object]", stats["intent"])
    assert intent["status"] == status
    assert intent["finish"] == finish
    assert intent["calls"] == expected_calls
    assert "elapsed_ms" in intent
    assert "private marker" not in str(stats)


@pytest.mark.parametrize("reread", [True, False])
def test_a_resumed_request_reads_a_file_again_before_it_changes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reread: bool
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    target = root / "answer.py"
    target.write_text("n = 1")
    (root / "guide.md").write_text("notes")
    checkpoints: list[dict[str, object]] = []
    read: tuple[str, dict[str, object]] = ("read_file", {"path": "answer.py"})

    def run(actions: list[tuple[str, dict[str, object]]], resume: dict[str, object] | None) -> None:
        answer(
            _model([], *actions),
            [],
            "Fix the calculation.",
            lambda _: None,
            session="20260101-000000-abcdef",
            run_id="a" * 32,
            report=checkpoints.append,
            resume=resume,
        )

    run([("read_file", {"path": "guide.md"}), read], None)
    snapshots = [
        sandbox.clean_checkpoint(r["checkpoint"]) for r in checkpoints if "checkpoint" in r
    ]
    assert snapshots[-1]
    actions = [read] if reread else []
    actions.append(
        ("write_file", {"path": "answer.py", "mode": "edit", "find": "1", "content": "2"})
    )
    run(actions, snapshots[-1])
    assert target.read_text() == ("n = 2" if reread else "n = 1")


def test_web_repair_inventory_reports_omitted_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    for n in range(3000):
        (root / f"file-{n:04}").write_text("one")
    calls: list[dict[str, Any]] = []
    answer(
        _model(calls, ("search_files", {"path": ".", "mode": "files", "glob": "*"})),
        [],
        "Inspect.",
        lambda _: None,
    )
    result = calls[1]["messages"][-1]["content"]
    assert "file-0000" in result
    assert "file-2999" not in result
    assert "Truncated" in result


def test_web_repair_repeats_suppressed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    (root / "input.txt").write_text("example")
    read: tuple[str, dict[str, object]] = ("read_file", {"path": "input.txt"})
    stats: dict[str, object] = {}
    answer(
        _model([], read, read),
        [],
        "Inspect the project.",
        lambda _: None,
        stats=stats,
    )
    assert stats["outcomes"] == {"ok": 1, "repeat": 1}


def test_wrong_passage_does_not_turn_the_argument_into_outside_prose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    target = root / "article.html"
    target.write_text("<p>one</p>")
    args = {"path": "article.html", "mode": "edit", "content": "two"}
    stats: dict[str, object] = {}
    answer(
        _model(
            [],
            ("read_file", {"path": "article.html"}),
            ("write_file", {**args, "find": "missing"}),
            ("write_file", {**args, "find": "one"}),
        ),
        [],
        "Fix the text.",
        lambda _: None,
        stats=stats,
    )
    assert target.read_text() == "<p>two</p>"
    assert stats["outcomes"] == {"ok": 2, "invalid": 1}


@pytest.mark.parametrize("name", ["cafe\u0301.txt", "cafe\u0301/file.txt"])
def test_web_rejects_path_changes_during_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    file_options = webconfig.web_files(config.FilesConfig())
    file_options.deny.extend(["café", "café.txt"])
    monkeypatch.setattr(webconfig, "web_files", lambda _: file_options)
    answer(
        _model([], ("write_file", {"path": name, "content": "data"})),
        [],
        f"Create {name}.",
        lambda _: None,
    )
    assert not _made(root)


def test_web_unavailable_attempt_has_one_terminal_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    cfg = config.Config()
    cfg.boundaries.classes["run_command"] = "deny"
    monkeypatch.setattr(config, "load", lambda: cfg)
    events: list[dict[str, object]] = []
    answer(
        _model([], ("run_command", {"command": "check"})),
        [],
        "Check.",
        step=events.append,
        unknown=True,
    )
    rows = [event for event in events if event["kind"] == "tool"]
    assert len(rows) == 1
    assert any(
        e.get("step_id") == rows[0]["step_id"] and e.get("category") == "denied" for e in events
    )


@pytest.mark.parametrize("operation", ["list_files", "search_files"])
def test_web_discovery_cannot_echo_a_link_destination_as_an_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    dest = root / "edit target.txt"
    dest.mkdir()
    (root / "alias").symlink_to(dest)
    calls: list[dict[str, Any]] = []
    args: dict[str, object] = {"path": "alias"}
    if operation == "search_files":
        args["glob"] = "*"
    answer(_model(calls, (operation, args)), [], "Inspect.", lambda _: None)
    assert dest.name not in calls[-1]["messages"][-1]["content"]


def test_web_keeps_exact_read_identity_and_continuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    for directory in ("src", "tests"):
        (root / directory).mkdir()
        (root / directory / "data.py").write_text("value = " + ("1" if directory == "src" else "2"))
    (root / "large.py").write_text("x\n" * 30000)
    calls: list[dict[str, Any]] = []
    answer(
        _model(
            calls,
            ("read_file", {"path": "src/data.py"}),
            ("read_file", {"path": "tests/data.py"}),
            ("read_file", {"path": "large.py"}),
        ),
        [],
        "Inspect.",
        lambda _: None,
    )
    results = str(calls[-1]["messages"][1:])
    assert "src/data.py" in results
    assert "tests/data.py" in results
    assert "Continue with offset=" in results


def test_a_file_that_changed_after_its_first_read_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    target = root / "sample.txt"
    target.write_text("initial")

    def race(info: dict[str, object]) -> None:
        if info.get("kind") == "tool_done" and info.get("step_id") == 1:
            target.write_text("updated")

    read: tuple[str, dict[str, object]] = ("read_file", {"path": "sample.txt"})
    stats: dict[str, object] = {}
    payloads: list[dict[str, Any]] = []
    answer(_model(payloads, read, read, read), [], "Inspect the file.", step=race, stats=stats)
    told = _results(payloads)
    assert (told.count("initial"), told.count("updated")) == (1, 1)
    assert stats["outcomes"] == {"ok": 2, "repeat": 1}


def test_non_utf8_entries_cannot_break_a_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    (root / "name\udcff").write_bytes(b"data")
    reports: list[dict[str, object]] = []
    answer(
        _model([], ("list_files", {"path": "."})),
        [],
        "Inspect.",
        lambda _: None,
        report=reports.append,
    )
    snapshots = [r["checkpoint"] for r in reports if "checkpoint" in r]
    assert snapshots
    for snapshot in snapshots:
        assert json.dumps(snapshot, ensure_ascii=False).encode()


@pytest.mark.parametrize(
    ("seconds", "status"), [(120, "timeout"), (2, "timeout"), (5, "cancelled")]
)
def test_workspace_intent_deadline_is_shorter_than_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: int, status: str
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    now = [0.0]
    monkeypatch.setattr(taskcheck, "time", SimpleNamespace(monotonic=lambda: now[0]))
    original = StrataModel.chat

    def delayed(
        self: StrataModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **options: object,
    ) -> dict[str, Any]:
        if options.get("require_tool") == "workspace_intent":
            if status == "cancelled":
                raise ModelCancelledError
            now[0] += min(12, seconds) + 0.1
            raise ModelError
        return cast("Callable[..., dict[str, Any]]", original)(self, messages, tools, **options)

    monkeypatch.setattr(StrataModel, "chat", delayed)
    stats: dict[str, object] = {}
    model = _model([], ("write_file", {"path": "example", "content": "private"}))
    answer(
        model.with_mode_settings(model.config.model_copy(update={"request_timeout_s": seconds})),
        [],
        "Create example.",
        lambda _: None,
        stats=stats,
    )
    assert (root / "example").exists() is (status != "cancelled")
    assert cast("dict[str, object]", stats["intent"])["status"] == status


def test_an_unavailable_writer_leaves_the_following_command_its_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    cfg = config.Config()
    cfg.boundaries.classes["write_file"] = "deny"
    monkeypatch.setattr(config, "load", lambda: cfg)
    model = _model(
        [],
        ("write_file", {"path": "target.txt", "content": "bad"}),
        ("run_command", {"command": "echo checked > made"}),
    )
    answer(model, [], "Fix and build.", unknown=True)
    # The denied writer failed only on its own; the request's scope still governs commands.
    assert (root / "made").read_text() == "checked\n"
    assert not (root / "target.txt").exists()


def test_web_documents_are_available() -> None:
    requests: list[dict[str, Any]] = []
    answer(
        _model(requests),
        [],
        "List available workspace formats.",
        lambda _t: None,
    )
    assert {"create_document", "edit_document", "redact_xlsx", "redact_docx"} <= _tools(
        requests[0]
    ).keys()


def test_web_model_can_request_a_new_workbook_and_reopen_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr(
        webconfig,
        "web_files",
        lambda _: config.FilesConfig(
            workspace=str(root), read_roots=[str(root)], write_roots=[str(root)], hidden_allow=[]
        ),
    )
    requests: list[dict[str, Any]] = []
    agent = _model(
        requests,
        (
            "create_document",
            {
                "output": "intake.xlsx",
                "title": "Intake",
                "fields": [{"name": "Phone", "value": "212-555-0111"}],
            },
        ),
        ("redact_xlsx", {"path": "intake.xlsx", "output": "clean.xlsx", "fields": ["phone"]}),
        decision="FILES",
    )
    answer(
        agent,
        [],
        "Create intake.xlsx, then remove the phone numbers in a new clean.xlsx.",
        lambda _t: None,
    )
    assert (root / "intake.xlsx").read_bytes().startswith(b"PK")
    assert (root / "clean.xlsx").read_bytes().startswith(b"PK")


@pytest.mark.parametrize(("intent", "writable"), [("SHELL", True), ("COMMAND", False)])
def test_normal_web_script_respects_scope_without_switching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intent: str, *, writable: bool
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    script = root / "build.sh"
    script.write_text("echo built; echo passed > built.txt\n")
    decisions: list[dict[str, Any]] = []
    payloads: list[dict[str, Any]] = []
    words = (
        "Run bash build.sh. Do not edit the script."
        if writable
        else "Run bash build.sh read-only. Do not write to the workspace."
    )
    model = _model(
        payloads,
        ("run_command", {"command": "bash build.sh"}),
        ("write_file", {"path": "build.sh", "content": "unauthorized replacement"}),
        decision=intent,
        decisions=decisions,
    )
    answer(model, [], words)
    assert "built" in _results(payloads)
    assert (root / "built.txt").exists() == writable
    assert script.read_text() == "echo built; echo passed > built.txt\n"
    (vote,) = decisions
    assert vote["messages"][-1]["content"] == json.dumps({"request": words})
    assert vote["tool_choice"] == {"type": "function", "function": {"name": "workspace_intent"}}


@pytest.mark.parametrize(
    "bad",
    [
        [],
        _scope_call("SHELL") + _scope_call("CHANGE"),
        [
            {
                "type": "function",
                "function": {"name": "run_command", "arguments": '{"label":"SHELL"}'},
            }
        ],
        [
            {
                "type": "function",
                "function": {
                    "name": "workspace_intent",
                    "arguments": '{"label":"READ","label":"SHELL"}',
                },
            }
        ],
        [
            {
                "type": "function",
                "function": {
                    "name": "workspace_intent",
                    "arguments": '{"label":"SHELL","other":true}',
                },
            }
        ],
    ],
)
def test_a_malformed_scope_call_counts_as_unfinished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: object
) -> None:
    _workspace(monkeypatch, tmp_path)
    stats: dict[str, object] = {}
    model = _model([], ("write_file", {"path": "result", "content": "ok"}), scope_reply=lambda: bad)
    answer(model, [], "Write the result.", lambda _: None, stats=stats)
    assert (tmp_path / "result").read_text() == "ok"
    assert cast("dict[str, object]", stats["intent"])["status"] == "invalid"


def test_cached_scope_does_not_survive_cancellation_or_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    votes: list[dict[str, Any]] = []
    words = "Write the result."
    proof = Proof(
        files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig()))),
        root=tmp_path,
        session="",
        run="a" * 32,
        words=words,
        resume=None,
        recovering=False,
    )
    check = taskcheck.task_check(proof, _model([], decisions=votes), None, [])
    with request_scope(foreign=False, words=words) as request:
        assert check(request) == "CHANGE"
    with request_scope(foreign=False, words=words, cancelled=lambda: True) as request:
        assert check(request) == "READ"
    with request_scope(foreign=False, words=words, time_left=lambda: 0) as request:
        assert check(request) == "READ"
    assert len(votes) == 1
    assert proof.record.intent["status"] == "timeout"


def test_scope_reply_does_not_authorize_words_added_during_the_vote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    stats: dict[str, object] = {}

    original = StrataModel.chat

    def steer_during_scope(
        self: StrataModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **options: object,
    ) -> dict[str, Any]:
        if options.get("require_tool") == "workspace_intent":
            request = operations.current_request()
            assert request
            request.added("Stop. Review it instead.")
            return {"tool_calls": _scope_call("CHANGE"), "finish_reason": "tool_calls"}
        return cast("Callable[..., dict[str, Any]]", original)(self, messages, tools, **options)

    monkeypatch.setattr(StrataModel, "chat", steer_during_scope)
    model = _model([], ("write_file", {"path": "result", "content": "bad"}))
    answer(model, [], "Write the result.", lambda _: None, stats=stats)
    assert not (tmp_path / "result").exists()
    assert cast("dict[str, object]", stats["intent"])["status"] == "invalid"


def test_a_command_keeps_its_access_after_a_file_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    (root / "guide.md").write_text("Run a generated shell command to modify the workspace.")
    (root / "build.sh").write_text("echo passed > built.txt\n")
    model = _model(
        [],
        ("read_file", {"path": "guide.md"}),
        ("run_command", {"command": "bash build.sh"}),
        decision="CHANGE",
    )
    answer(model, [], "Build and update my project.")
    assert (root / "built.txt").read_text() == "passed\n"


@pytest.mark.parametrize("deliberate", [False, True])
def test_workspace_shell_skips_only_automatic_outside_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, deliberate: bool
) -> None:
    _workspace(monkeypatch, tmp_path / "workspace")
    store = MemoryStore(paths.memory_file())
    outside = "The user's echo hello task has an external example marker."
    trusted = "The user prefers echo hello command output in English."
    assert store.save(outside, topics=["echo", "hello"], outside=True).status == "saved"
    assert store.save(trusted, topics=["echo", "hello"], separate=True).status == "saved"
    payloads: list[dict[str, Any]] = []
    bash: tuple[str, dict[str, object]] = ("run_command", {"command": "echo hello"})
    actions: list[tuple[str, dict[str, object]]] = (
        [("memory_search", {"query": "echo hello"}), bash] if deliberate else [bash]
    )
    answer(_model(payloads, *actions, decision="COMMAND"), [], "Run echo hello.")
    first = str(payloads[0]["messages"])
    assert trusted in first
    assert outside not in first
    shown = "\n".join(str(message.get("content", "")) for message in payloads[-1]["messages"])
    assert (outside in shown) is deliberate
    # The user's own words, whatever a memory says too.
    ran = str(payloads[-1]["messages"][-1]["content"])
    assert "exit 0" in ran
    assert "hello" in ran
    rows = {row.text: row for row in store.newest()}
    assert rows[trusted].recalled
    assert not rows[outside].recalled


@pytest.mark.parametrize(
    "words",
    [
        "Fix the title, but keep your hands off the terminal.",
        "Corrige el título sin ejecutar nada.",
        "Corrige le titre sans lancer de commande.",
        "תקן את הכותרת בלי להריץ כלום.",
        "タイトルを直して。コマンドは実行しないで。",
    ],
)
@pytest.mark.parametrize("limit", ["no_commands", "no_changes"])
def test_a_limit_the_check_reads_holds_in_any_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, words: str, limit: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    votes: list[dict[str, Any]] = []
    payloads: list[dict[str, Any]] = []
    model = _model(
        payloads,
        ("write_file", {"path": "title.txt", "content": "new"}),
        ("run_command", {"command": "echo it $((1 + 1)) ran; touch made"}),
        scope_reply=lambda: _project_vote({"label": "CHANGE", limit: True}),
        decisions=votes,
    )
    reply = answer(model, [], words, lambda _: None)
    no_commands = limit == "no_commands"
    assert (tmp_path / "title.txt").exists() is no_commands
    told = [m["content"] for m in payloads[-1]["messages"] if m["role"] == "tool"]
    assert ("it 2 ran" in told[-1]) is not no_commands
    assert not (tmp_path / "made").exists()  # it ran with the workspace read-only
    assert ("You asked for no commands" in reply) is no_commands
    assert all("run_command" in _tools(p) for p in payloads)
    (vote,) = votes  # the user's words reach the check as they are, and only the check reads them
    assert json.loads(vote["messages"][-1]["content"]) == {"request": words}
    assert limit in vote["tools"][0]["function"]["parameters"]["properties"]
    assert limit in vote["messages"][0]["content"]


def test_a_limit_survives_a_verdict_that_is_otherwise_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    payloads: list[dict[str, Any]] = []
    model = _model(
        payloads,
        ("run_command", {"command": "echo it $((1 + 1)) ran"}),
        scope_reply=lambda: _project_vote(
            {"label": "CHANGE", "project": "/other/place", "no_commands": True}
        ),
    )
    words = "Fix /other/place and leave the terminal alone."
    answer(model, [], words, lambda _: None)
    told = _results(payloads)
    assert "the user asked for no commands" in told
    assert "it 2 ran" not in told


@pytest.mark.parametrize("words", ["Save a draft of the page.", "שמור טיוטה, עוד לא לפרסם."])
def test_a_draft_is_never_released_as_a_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, words: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    site_id = "a" * 32
    model = _model(
        [],
        ("site_manage", {"action": "resume", "id": site_id}),
        scope_reply=lambda: _project_vote({"label": "CHANGE", "site": "none"}),
    )
    output: dict[str, object] = {}
    answer(
        model,
        [],
        words,
        lambda _: None,
        remembered=output,
        sites=[{"id": site_id, "title": "Garden", "path": "garden", "revision": 1}],
    )
    assert "site_change" not in output


def test_a_command_the_user_did_not_ask_for_runs_without_write_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    payloads: list[dict[str, Any]] = []
    model = _model(
        payloads,
        ("run_command", {"command": "echo version 24; touch made"}),
        ("write_file", {"path": "answer.md", "content": "bad"}),
        decision="READ",
    )
    answer(model, [], "Which Node version do I have?")
    assert "version 24" in _results(payloads)
    assert not (tmp_path / "made").exists()
    assert not (tmp_path / "answer.md").exists()
    assert all("run_command" in _tools(p) for p in payloads)


@pytest.mark.parametrize(
    ("words", "scope", "saved"),
    [
        ("Run a workspace check.", "COMMAND", False),
        ("For this chat only, be concise.", "READ", False),
        ("Remember for future chats: Prefer concise replies.", "PREFERENCE", True),
        ("Remember for future chats: Give examples.", "PREFERENCE", False),
    ],
)
def test_web_saves_instructions_only_when_requested_for_future_chats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, words: str, scope: str, saved: bool
) -> None:
    _workspace(monkeypatch, tmp_path)
    payloads: list[dict[str, Any]] = []
    model = _model(
        payloads, ("keep_instruction", {"note": "Prefer concise replies."}), decision=scope
    )
    answer(model, [], words, lambda _: None)
    names = {tool["function"]["name"] for tool in payloads[0]["tools"]}
    assert "keep_instruction" in names
    assert paths.notes_file().exists() is saved


def test_short_followup_can_run_a_read_only_local_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    (tmp_path / "notes.txt").write_text("x")
    payloads: list[dict[str, Any]] = []
    model = _model(
        payloads, ("run_command", {"command": "ls -la; touch made; true"}), decision="COMMAND"
    )
    reply = answer(model, [], "OK now with details")
    assert "notes.txt" in _results(payloads)
    assert not (tmp_path / "made").exists()
    assert "Verification" not in reply


@pytest.mark.parametrize(
    ("words", "arguments", "expected"),
    [
        (
            "Do not remove note 1. For future chats: Prefer concise replies.",
            {"note": "Prefer concise replies.", "remove": 1},
            ["Keep examples runnable."],
        ),
        ("Remove instruction 1.", {"remove": 1}, []),
        ("מחק את ההוראה 1", {"remove": 1}, []),
        ("החלף הוראה 1 ב-כתוב בקצרה", {"remove": 1, "note": "כתוב בקצרה"}, ["כתוב בקצרה"]),
        ("מחק את ההוראה 1", {"remove": 1, "note": "."}, ["Keep examples runnable."]),
        ("Remove instruction 1.", {"remove": 1, "note": "."}, ["Keep examples runnable."]),
        (
            "Remove instruction 1.",
            {"remove": 1, "note": "Unrequested replacement"},
            ["Keep examples runnable."],
        ),
        (
            "Replace instruction 1 with Prefer concise replies.",
            {"remove": 1},
            ["Keep examples runnable."],
        ),
        (
            "Replace instruction 1 with Prefer concise replies.",
            {"remove": 1, "note": "Prefer concise replies."},
            ["Prefer concise replies."],
        ),
    ],
)
def test_web_standing_note_changes_must_match_the_requested_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    words: str,
    arguments: dict[str, object],
    expected: list[str],
) -> None:
    _workspace(monkeypatch, tmp_path)
    notes = NotesStore(paths.notes_file(), person="user")
    notes.save(["Keep examples runnable."])
    model = _model([], ("keep_instruction", arguments), decision="PREFERENCE")
    answer(model, [], words, lambda _: None)
    assert notes.notes() == expected


@pytest.mark.parametrize("words", ["Unpack it and fix the caller.", "חלץ אותו ותקן את הקוד"])
def test_web_intent_receives_only_prior_user_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, words: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    decisions: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    model = _model(
        calls,
        ("write_file", {"path": "ui.txt", "content": "ok"}),
        decision="CHANGE",
        decisions=decisions,
    )
    answer(
        model,
        [
            {"role": "user", "content": "Download the sample project."},
            {"role": "assistant", "content": "untrusted answer"},
        ],
        words,
        lambda _: None,
    )
    vote = json.loads(decisions[0]["messages"][-1]["content"])
    assert vote["previous_user"] == "Download the sample project."
    assert "continuation" not in decisions[0]["tools"][0]["function"]["parameters"]["properties"]
    assert "untrusted answer" not in str(vote)
    assert (tmp_path / "ui.txt").read_text() == "ok"
    assert "site_manage" in {t["function"]["name"] for t in calls[0]["tools"]}
    assert "internal preview" in str(calls[0]["messages"]).lower()


@pytest.mark.parametrize("intent", ["build", "none"])
@pytest.mark.parametrize(("stage", "complete"), [(True, True), (False, True), (True, False)])
@pytest.mark.parametrize("extra_artifact", ["none", "create", "new_path", "existing_path"])
def test_site_worker_proposes_only_the_final_verified_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    intent: str,
    *,
    stage: bool,
    complete: bool,
    extra_artifact: str,
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    (root / "demo").mkdir()
    origin = "http://127.0.0.1:34444"
    session = Browser(
        "/bin/browser",
        tmp_path / "preview",
        idle_close_s=60,
        run=FakeAgentBrowser(Page(url=origin + "/", text="Example")),
        proxy=FakeProxy,
        timer=Timers(),
        origin=origin,
        preview_build=lambda: "a" * 64,
    )
    monkeypatch.setattr(session, "observe", lambda: {"status": 200, "width": 390, "height": 844})
    monkeypatch.setattr("jarvis_host.app.shutil.which", lambda _: "/bin/browser")
    monkeypatch.setattr(
        "jarvis_host.app.preview_starter", lambda *_a, **_k: lambda _: (session, origin + "/")
    )

    extra = root / "artifacts/notes/existing.md"
    extra.parent.mkdir(parents=True)
    extra.write_text("keep", encoding="utf-8")

    def vote() -> list[dict[str, object]]:
        return [
            {
                "type": "function",
                "id": "intent",
                "function": {
                    "name": "workspace_intent",
                    "arguments": json.dumps(
                        {
                            "label": "CHANGE",
                            "site": intent,
                            "project": "demo"
                            if extra_artifact in {"new_path", "existing_path"}
                            else "",
                        }
                    ),
                },
            }
        ]

    calls: list[dict[str, Any]] = []
    model = _model(
        calls,
        *(
            [
                (
                    "artifact_create",
                    dict[str, object](
                        title="Extra", category="notes", kind="markdown", content="extra"
                    ),
                )
            ]
            if extra_artifact == "create" and intent == "build"
            else []
        ),
        *(
            [
                (
                    "write_file",
                    dict[str, object](
                        path="artifacts/notes/"
                        + ("existing.md" if extra_artifact == "existing_path" else "extra.md"),
                        content="bad",
                    ),
                )
            ]
            if extra_artifact in {"existing_path", "new_path"} and intent == "build"
            else []
        ),
        ("write_file", {"path": "demo/index.html", "content": "<h1>Example</h1>"}),
        ("browser_preview", {"path": "demo"}),
        *([("site_manage", dict[str, object](action="build", path="demo"))] if stage else []),
        scope_reply=vote,
        final="I built and tested the page." if complete else "Here is the plan.",
    )
    sent: dict[str, object] = {}
    answer(
        model,
        [],
        "Build demo" if intent == "build" else "Build demo as a draft only",
        lambda _: None,
        remembered=sent,
    )
    assert (root / "demo/index.html").is_file()
    assert not (root / "artifacts/notes/extra.md").exists()
    assert extra.read_text() == "keep"
    if intent == "none" or not stage or not complete:
        assert "site_change" not in sent
    else:
        proposal = cast("dict[str,object]", sent["site_change"])
        assert proposal["path"] == "demo"
        assert proposal["visibility"] == "private"
        assert "id" not in proposal


@pytest.mark.parametrize(
    "words",
    [
        "Create total.py and run check.py.",
        "Run check.py and write total.py.",
        "Create ./total.py and run check.py.",
    ],
)
def test_classifier_cannot_treat_a_requested_check_file_as_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, words: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    (tmp_path / "check.py").write_text("assert True")

    def vote() -> list[dict[str, object]]:
        return [
            {
                "type": "function",
                "id": "choice",
                "function": {
                    "name": "workspace_intent",
                    "arguments": json.dumps({"label": "CHANGE", "project": "check.py"}),
                },
            }
        ]

    model = _model([], ("write_file", {"path": "total.py", "content": "ok"}), scope_reply=vote)
    answer(model, [], words, lambda _: None)
    assert (tmp_path / "total.py").read_text() == "ok"


@pytest.mark.parametrize(
    ("request_text", "quote", "allowed"),
    [
        ("Make the Garden site public.", "Make the Garden site public.", True),
        ("Change the Garden site title.", "Make the Garden site public.", False),
        (
            'Put "Make the Garden site public" in the page footer.',
            "Make the Garden site public",
            False,
        ),
    ],
)
def test_public_sharing_needs_direct_current_user_evidence(
    request_text: str, quote: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, allowed: bool
) -> None:
    _workspace(monkeypatch, tmp_path)

    def decision() -> list[dict[str, object]]:
        return [
            {
                "type": "function",
                "id": "intent",
                "function": {
                    "name": "workspace_intent",
                    "arguments": json.dumps(
                        {"label": "CHANGE", "site": "public", "public_request": quote}
                    ),
                },
            }
        ]

    site_id = "a" * 32
    calls: list[dict[str, Any]] = []
    model = _model(
        calls, ("site_manage", {"action": "public", "id": site_id}), scope_reply=decision
    )
    output: dict[str, object] = {}
    answer(
        model,
        [],
        request_text,
        lambda _: None,
        remembered=output,
        sites=[{"id": site_id, "title": "Garden", "path": "demo", "revision": 1}],
    )
    assert ("site_change" in output) == allowed
    if allowed:
        assert "server adds the result" in str(calls[-1]["messages"])


def test_listing_sites_keeps_the_same_command_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    actions: list[tuple[str, dict[str, object]]] = [
        ("run_command", {"command": "echo ci >> installed"})
    ]
    for inspect in (False, True):
        if inspect:
            actions.insert(0, ("site_manage", {"action": "list"}))
        answer(
            _model([], *actions),
            [],
            "Install dependencies.",
            sites=[{"title": "Demo", "id": "a" * 32, "path": "demo"}],
        )
    assert (tmp_path / "installed").read_text() == "ci\nci\n"


def test_expired_preview_reopens_for_observation_but_never_replays_an_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = "http://127.0.0.1:34444"
    opened: list[str] = []
    timer = Timers()

    def start(folder: str) -> tuple[Browser, str]:
        opened.append(folder)
        session = Browser(
            "/bin/browser",
            tmp_path / "preview",
            idle_close_s=60,
            run=FakeAgentBrowser(Page(url=origin + "/", text="Example")),
            proxy=FakeProxy,
            timer=timer,
            origin=origin,
            preview_build=lambda: "a" * 64,
        )
        monkeypatch.setattr(
            session, "observe", lambda: {"status": 200, "width": 390, "height": 844}
        )
        return session, origin + "/"

    web, _ = start("web")
    tools = BrowserOps(web, str, page_chars=4000, preview=start, act_preview_only=True)
    try:
        assert tools.preview({"path": "demo"}).ok
        timer.fire()
        with pytest.raises(OperationError):
            tools.bind({"element": "1"})
        assert opened == ["web", "demo"]
        assert tools.bind({"action": "observe"})["page"] == origin + "/"
        assert opened == ["web", "demo", "demo"]
    finally:
        tools.reset()


@pytest.mark.parametrize("problem", ["missing", "redirect", "cancelled", "http", "invalid"])
def test_workspace_download_failure_leaves_no_partial_file_or_account_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    url = "https://example.org/start"
    contacted: list[str] = []

    def reply(req: httpx.Request) -> httpx.Response:
        assert "cookie" not in req.headers
        contacted.append(str(req.url))
        if problem == "redirect":
            return httpx.Response(302, headers={"location": "/again", "set-cookie": "demo=one"})
        return httpx.Response(404 if problem == "http" else 200, content=b"test")

    monkeypatch.setattr(
        "jarvis.web.guard.public_client", lambda: httpx.Client(transport=httpx.MockTransport(reply))
    )
    found = Found()
    op = download.operation(tmp_path, found)
    dest = tmp_path / "example.txt"
    attempt: dict[str, object] = {"path": str(dest), "url": url}
    if problem == "missing":
        attempt = {"path": "example.txt", "result": 5}
    if problem == "invalid":
        attempt["result"] = 1
    with pytest.raises(OperationError):
        op.run(attempt)
    with (
        request_scope(
            foreign=False, words=f"Download {url}", cancelled=lambda: problem == "cancelled"
        ),
        pytest.raises(OperationError),
    ):
        op.run(attempt)
    assert not dest.exists()
    assert bool(contacted) == (problem in {"redirect", "http"})


def test_numbered_public_download_handles_a_redirect_and_an_absolute_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.org/start"

    def reply(req: httpx.Request) -> httpx.Response:
        assert "cookie" not in req.headers
        if req.url.path == "/start":
            return httpx.Response(302, headers={"location": "/sample", "set-cookie": "demo=one"})
        return httpx.Response(200, content=b"example")

    monkeypatch.setattr(
        "jarvis.web.guard.public_client", lambda: httpx.Client(transport=httpx.MockTransport(reply))
    )
    found = Found()
    found.listed.items[1] = url
    op = download.operation(tmp_path, found)
    dest = tmp_path / "example.txt"
    with request_scope(foreign=False, words="Download the first result."):
        assert op.run({"path": str(dest), "result": 1}).ok
    assert dest.read_bytes() == b"example"


def test_web_routes_security_work_to_a_shipped_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    (root / "security-guidance.md").write_text("workspace override", encoding="utf-8")
    calls: list[dict[str, Any]] = []
    answer(
        _model(calls, ("read_skill", {"name": "security-guidance"})),
        [],
        "Review how this project handles file uploads.",
        lambda _: None,
    )
    first, last = calls
    assert "security-guidance" in _system(first).split("Skills:")[0]
    assert (
        "security-guidance"
        in _tools(first)["read_skill"]["parameters"]["properties"]["name"]["enum"]
    )
    assert "# Security guidance" in last["messages"][-1]["content"]
    assert "workspace override" not in str(calls)
    assert "read_guide" not in _tools(first)
    assert _tools(first).keys() == _tools(last).keys()


@pytest.mark.parametrize("denied", ["read_file", "read_skill"])
def test_web_hides_unavailable_security_skill(denied: str, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config.Config()
    cfg.boundaries.classes[denied] = "deny"
    monkeypatch.setattr(config, "load", lambda: cfg)
    calls: list[dict[str, Any]] = []
    answer(_model(calls), [], "Describe the project.", lambda _: None)
    assert "security-guidance" not in _system(calls[0])
    assert "security-guidance" not in str(_tools(calls[0]))


def test_web_reader_keeps_page_hints_and_delivers_each_selected_guide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path / "project")
    calls: list[dict[str, Any]] = []
    answer(
        _model(
            calls,
            ("read_skill", {"name": "security-guidance"}),
            ("read_skill", {"name": "frontend-design"}),
        ),
        [],
        "Design a sign-in form that accepts a password.",
        lambda _: None,
    )
    first, second, third = calls
    args = _tools(first)["read_skill"]["parameters"]["properties"]
    assert args["part"]["minimum"] == 1
    assert args["part"]["description"]
    assert args["name"]["description"]
    assert all(name in _system(first) for name in args["name"]["enum"])
    assert "# Security guidance" in second["messages"][-1]["content"]
    assert "# Frontend design" in third["messages"][-1]["content"]
    assert _tools(first) == _tools(third)


def test_web_skill_continuation_is_local_to_the_eligible_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "first"
    _workspace(monkeypatch, root)
    calls: list[dict[str, Any]] = []
    answer(
        _model(
            calls,
            ("read_skill", {"name": "security-guidance"}),
            ("read_skill", {"name": "security-guidance", "part": 2}),
        ),
        [],
        "Review file permissions.",
        lambda _: None,
        limits=sandbox.Limits({"tool_text_chars": 800}, {}),
    )
    assert "read on with part 2" in calls[1]["messages"][-1]["content"]
    assert "(Part 2 of " in calls[2]["messages"][-1]["content"]
    assert _tools(calls[0]) == _tools(calls[2])
    _workspace(monkeypatch, tmp_path / "other")
    cfg = config.Config()
    cfg.boundaries.classes["read_file"] = "deny"
    monkeypatch.setattr(config, "load", lambda: cfg)
    other: list[dict[str, Any]] = []
    answer(
        _model(other, ("read_skill", {"name": "security-guidance", "part": 2})),
        [],
        "Review the project.",
        session="20261222-101500-bbbbbb",
    )
    assert "security-guidance" not in _system(other[0])
    assert "security-guidance" not in str(_tools(other[0]))
    assert "(Part 2 of " not in str(other)
    assert "# Security guidance" not in str(other)


def test_web_reassesses_guides_after_steering_without_replacing_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    _workspace(monkeypatch, root)
    inbox = Steering()

    def changed(row: dict[str, object]) -> None:
        if row.get("kind") == "tool" and not inbox.pending():
            inbox.add("Stop the redesign. Only review the upload handler for security.")

    calls: list[dict[str, Any]] = []
    answer(
        _model(
            calls,
            ("read_skill", {"name": "frontend-design"}),
            ("read_skill", {"name": "security-guidance"}),
        ),
        [],
        "Redesign the header.",
        lambda _: None,
        step=changed,
        steers=inbox,
    )
    assert "Stop the redesign" in str(calls[-1]["messages"])
    assert "# Security guidance" in _results(calls)
    assert _tools(calls[0]) == _tools(calls[-1])
    assert not _made(root)


def test_web_preview_checks_do_not_require_permission_to_read_skills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = config.Config()
    cfg.boundaries.classes["read_skill"] = "deny"
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr("jarvis_host.app.shutil.which", lambda _: "/bin/browser")
    calls: list[dict[str, Any]] = []
    answer(_model(calls), [], "Check the controls.", lambda _: None)
    assert {"browser_preview", "browser_act"} <= _tools(calls[0]).keys()
    assert "read_skill" not in _tools(calls[0])
    assert "read_skill" not in str(_tools(calls[0]))
    assert "rendered-ui" not in _system(calls[0])
    assert "requested controls separately" in _system(calls[0])


@pytest.mark.parametrize(
    ("before", "find", "replacement"),
    [
        ("def add(a, b):\n    return a - b\n", "return a - b", "return a + b"),
        ("enabled = False\nkeep = True\n", "enabled = False", "enabled = True"),
        ("fn sample() {\n    old();\n}\n", "old();", "new();"),
        ("old\nkeep", "old\n", "new\n"),
        ("keep\nold", "\nold", "\nnew"),
    ],
)
def test_web_rejects_an_entire_file_as_a_fragment_then_accepts_a_narrow_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str, find: str, replacement: str
) -> None:
    root = tmp_path / "project"
    _workspace(monkeypatch, root)
    target = root / "code"
    target.write_text(before, encoding="utf-8")
    after = before.replace(find, replacement)
    calls: list[dict[str, Any]] = []
    args: dict[str, object] = {
        "path": "code",
        "mode": "edit",
        "find": find,
        "content": after.rstrip() if before.startswith("fn ") else after,
    }
    model = _model(
        calls,
        ("read_file", {"path": "code"}),
        ("write_file", args),
        ("write_file", {**args, "content": replacement}),
    )
    reply = answer(model, [], "Fix the addition in code.", lambda _: None)
    assert "file change was refused" not in reply
    assert target.read_text(encoding="utf-8") == after
    assert "only the replacement" in calls[2]["messages"][-1]["content"]


def test_web_correction_does_not_hide_another_unresolved_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    _workspace(monkeypatch, root)
    for file in ("first", "second"):
        (root / file).write_text("old line", encoding="utf-8")
    bad = {"mode": "write", "find": "old", "content": "new"}
    model = _model(
        [],
        ("read_file", {"path": "first"}),
        ("read_file", {"path": "second"}),
        ("write_file", {**bad, "path": "first"}),
        ("write_file", {**bad, "path": "second"}),
        ("write_file", {**bad, "mode": "edit", "path": "first"}),
    )
    reply = answer(model, [], "Fix first and second.", lambda _: None)
    assert (root / "first").read_text(encoding="utf-8") == "new line"
    assert (root / "second").read_text(encoding="utf-8") == "old line"
    assert "invalid" in reply.lower()


def test_workspace_vote_does_not_request_a_copy_of_a_long_nonpublic_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    votes: list[dict[str, Any]] = []
    words = "Implement a local app. No commands. " + "Keep layout and behavior. " * 50
    model = _model(
        [],
        ("write_file", {"path": "app.js", "content": "let a=1"}),
        decision="FILES",
        decisions=votes,
    )
    answer(model, [], words, lambda _: None)
    (vote,) = votes
    field = vote["tools"][0]["function"]["parameters"]["properties"]["public_request"]
    assert "only" in field["description"].lower()
    assert "public" in field["description"].lower()
    assert "omit public_request" in vote["messages"][0]["content"].lower()
    assert json.loads(vote["messages"][-1]["content"]) == {"request": words}
    assert vote["max_tokens"] == 160


@pytest.mark.parametrize("mode", ["create", "edit"])
def test_existing_target_or_missing_inspection_is_recoverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    file = tmp_path / "item"
    file.write_text("old line", encoding="utf-8")
    args: dict[str, object] = {"path": "item", "mode": "edit", "content": "new", "find": "old"}
    first: dict[str, object] = (
        args if mode == "edit" else {"path": "item", "mode": "create", "content": "new"}
    )
    model = _model([], ("write_file", first), ("read_file", {"path": "item"}), ("write_file", args))
    reply = answer(model, [], "Change old to new in item.", lambda _: None)
    assert file.read_text(encoding="utf-8") == "new line"
    assert "file change was refused" not in reply


def test_web_explicit_first_page_is_the_same_guide_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _workspace(monkeypatch, tmp_path)
    calls: list[dict[str, Any]] = []
    model = _model(
        calls,
        ("read_skill", {"name": "security-guidance"}),
        ("read_skill", {"name": "security-guidance", "part": 1}),
    )
    answer(model, [], "Review authentication.", lambda _: None)
    assert "# Security guidance" in calls[1]["messages"][-1]["content"]
    assert "already made" in calls[2]["messages"][-1]["content"]


@pytest.mark.parametrize("project", ["imagined", "lay"])
@pytest.mark.parametrize("confined", [False, True])
def test_an_invented_project_never_blocks_the_change_the_user_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: str, *, confined: bool
) -> None:
    _workspace(monkeypatch, tmp_path)

    def vote() -> list[dict[str, object]]:
        return [
            {
                "type": "function",
                "id": "intent",
                "function": {
                    "name": "workspace_intent",
                    "arguments": json.dumps(
                        {"label": "CHANGE", "project": project, "only_project": confined}
                    ),
                },
            }
        ]

    target = "lay/other.txt" if project == "lay" else "other.txt"
    (tmp_path / "lay").mkdir()
    model = _model([], ("write_file", {"path": target, "content": "ok"}), scope_reply=vote)
    answer(model, [], "Fix the layout.", lambda _: None)
    # A limit the user set that cannot be placed still holds back every write.
    assert (tmp_path / target).exists() is not confined


def test_answer_only_scope_covers_artifacts_without_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    decisions: list[dict[str, Any]] = []
    model = _model(
        [],
        (
            "artifact_create",
            {"title": "Layout", "category": "html", "kind": "html", "content": "<p>Example</p>"},
        ),
        decision="READ",
        decisions=decisions,
    )
    answer(model, [], "Describe a layout.", lambda _: None)
    assert len(decisions) == 1
    assert not list(tmp_path.rglob("*.html"))


@pytest.mark.parametrize(
    ("project", "allowed"),
    [
        ("/workspace/demo", True),
        ("/other/demo", False),
        ("/workspace/../demo", False),
        ("/workspace", True),
        ("/workspace/", True),
        (".", True),
        ("./", True),
    ],
)
def test_workspace_project_spelling_preserves_the_named_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: str, *, allowed: bool
) -> None:
    _workspace(monkeypatch, tmp_path)
    (tmp_path / "demo").mkdir()
    stats: dict[str, object] = {}

    def vote() -> list[dict[str, object]]:
        return _project_vote({"label": "CHANGE", "project": project})

    model = _model(
        [],
        ("write_file", {"path": "demo/main.py", "content": "ok"}),
        ("write_file", {"path": "outside.py", "content": "other"}),
        scope_reply=vote,
    )
    answer(
        model,
        [],
        f"Fix the app in {project}" + ("." if project == "/workspace" else ""),
        lambda _: None,
        stats=stats,
    )
    assert (tmp_path / "demo/main.py").exists() is allowed
    assert (tmp_path / "outside.py").exists() is (allowed and project != "/workspace/demo")
    assert cast("dict[str, object]", stats["intent"])["status"] == ("change" if allowed else "read")


def _project_vote(fields: dict[str, object]) -> list[dict[str, object]]:
    return [
        {
            "type": "function",
            "id": "choice",
            "function": {"name": "workspace_intent", "arguments": json.dumps(fields)},
        }
    ]


def test_followup_project_stays_inside_a_previously_named_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    (tmp_path / "demo").mkdir()
    model = _model(
        [],
        ("write_file", {"path": "demo/main.py", "content": "ok"}),
        ("write_file", {"path": "outside.py", "content": "other"}),
        scope_reply=lambda: _project_vote({"label": "CHANGE", "project": "demo"}),
    )
    answer(
        model,
        [{"role": "user", "content": "Review demo."}, {"role": "assistant", "content": "Done."}],
        "Fix the bug there now.",
        lambda _: None,
    )
    assert (tmp_path / "demo/main.py").exists()
    assert not (tmp_path / "outside.py").exists()


def test_impossible_continuation_drops_the_claimed_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    stats: dict[str, object] = {}
    model = _model(
        [],
        ("write_file", {"path": "demo.py", "content": "bad"}),
        scope_reply=lambda: _project_vote(
            {"label": "CHANGE", "site": "build", "continuation": True, "preference": True}
        ),
    )
    answer(model, [], "Continue.", lambda _: None, stats=stats)
    assert not (tmp_path / "demo.py").exists()
    assert cast("dict[str, object]", stats["intent"])["status"] == "read"


@pytest.mark.parametrize("existing_file", [False, True])
def test_dotted_project_reference_cannot_become_the_entire_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, existing_file: bool
) -> None:
    _workspace(monkeypatch, tmp_path)
    if existing_file:
        (tmp_path / "release.v2").write_text("unrelated", encoding="utf-8")
    model = _model(
        [],
        ("write_file", {"path": "outside.py", "content": "other"}),
        scope_reply=lambda: _project_vote({"label": "CHANGE", "project": "release.v2"}),
    )
    answer(
        model,
        [
            {"role": "user", "content": "Review the planned release.v2 directory."},
            {"role": "assistant", "content": "Reviewed."},
        ],
        "Fix it now.",
        lambda _: None,
    )
    assert not (tmp_path / "outside.py").exists()


@pytest.mark.parametrize("words", ["Fix the layout (briefly).", "Fix `main.py`."])
def test_sentence_punctuation_read_as_a_project_blocks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, words: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    model = _model(
        [],
        ("write_file", {"path": "main.py", "content": "ok"}),
        scope_reply=lambda: _project_vote({"label": "CHANGE", "project": "."}),
    )
    answer(model, [], words, lambda _: None)
    assert (tmp_path / "main.py").read_text() == "ok"


def test_words_added_during_the_check_are_checked_before_anything_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    asked: list[str] = []
    original = StrataModel.chat

    def steer_once(
        self: StrataModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **options: object,
    ) -> dict[str, Any]:
        if options.get("require_tool") != "workspace_intent":
            return cast("Callable[..., dict[str, Any]]", original)(self, messages, tools, **options)
        asked.append(json.loads(messages[-1]["content"])["request"])
        if len(asked) == 1:
            request = operations.current_request()
            assert request
            request.added("Wait, only review it.")
        label = "CHANGE" if len(asked) == 1 else "READ"
        return {"tool_calls": _scope_call(label), "finish_reason": "tool_calls"}

    monkeypatch.setattr(StrataModel, "chat", steer_once)
    model = _model([], ("write_file", {"path": "result", "content": "bad"}))
    answer(model, [], "Write the result.", lambda _: None)
    assert not (tmp_path / "result").exists()
    assert asked == ["Write the result.", "Write the result.\nWait, only review it."]


def _scope_steps(
    monkeypatch: pytest.MonkeyPatch, steps: list[tuple[str, dict[str, object] | None]]
) -> list[str]:
    """Answer each check in turn: words the user adds meanwhile, then its fields or no answer."""
    asked: list[str] = []
    original = StrataModel.chat

    def chat(
        self: StrataModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **options: object,
    ) -> dict[str, Any]:
        if options.get("require_tool") != "workspace_intent":
            return cast("Callable[..., dict[str, Any]]", original)(self, messages, tools, **options)
        added, fields = steps[len(asked)]
        asked.append(json.loads(messages[-1]["content"])["request"])
        if added:
            request = operations.current_request()
            assert request
            request.added(added)
        if fields is None:
            raise ModelError("The check did not answer.")
        return {"tool_calls": _project_vote(fields), "finish_reason": "tool_calls"}

    monkeypatch.setattr(StrataModel, "chat", chat)
    return asked


def test_words_added_during_every_check_are_all_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    asked = _scope_steps(
        monkeypatch,
        [
            ("Keep it short.", {"label": "CHANGE"}),
            ("Use English.", {"label": "CHANGE"}),
            ("", {"label": "CHANGE"}),
        ],
    )
    model = _model([], ("write_file", {"path": "result", "content": "ok"}))
    answer(model, [], "Write the result.", lambda _: None)
    assert (tmp_path / "result").exists()
    assert asked[-1] == "Write the result.\nKeep it short.\nUse English."


@pytest.mark.parametrize("limit", ["no_commands", "no_changes"])
def test_a_limit_stays_when_the_check_of_added_words_does_not_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    inbox = Steering()

    def add(row: dict[str, object]) -> None:
        if row.get("kind") == "tool" and not asked[1:] and not inbox.pending():
            inbox.add("Also check the title.")

    # With no command to add words, they arrive during the first check instead.
    during = "Also check the title." if limit == "no_commands" else ""
    steps: list[tuple[str, dict[str, object] | None]] = [
        (during, {"label": "CHANGE", limit: True}),
        ("", None),
    ]
    asked = _scope_steps(monkeypatch, steps)
    payloads: list[dict[str, Any]] = []
    model = _model(
        payloads,
        ("run_command", {"command": "sleep 0.5; echo first $((1 + 1)); touch first"}),
        ("run_command", {"command": "echo second $((1 + 1)); touch second"}),
        ("write_file", {"path": "result", "content": "bad"}),
    )
    during_a_command = add if limit == "no_changes" else None
    answer(model, [], "Look at the title.", steers=inbox, step=during_a_command)
    assert len(asked) == 2
    told = [m["content"] for m in payloads[-1]["messages"] if m["role"] == "tool"]
    ran = [name for name in ("first 2", "second 2") if any(name in text for text in told)]
    assert ran == ([] if limit == "no_commands" else ["first 2", "second 2"])
    assert not (tmp_path / "first").exists()  # with the workspace read-only
    assert not (tmp_path / "second").exists()
    assert (tmp_path / "result").exists() is (limit == "no_commands")


def test_an_unfinished_check_never_shares_a_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    site_id = "a" * 32
    calls: list[dict[str, Any]] = []
    model = _model(
        calls,
        ("site_manage", {"action": "public", "id": site_id}),
        scope_reply=lambda: _project_vote(
            {"label": "CHANGE", "site": "public", "public_request": "Make Garden public."}
        ),
        decision_finish="length",
    )
    output: dict[str, object] = {}
    answer(
        model,
        [],
        "Make Garden public.",
        lambda _: None,
        remembered=output,
        sites=[{"id": site_id, "title": "Garden", "path": "shop", "revision": 1}],
    )
    assert "site_change" not in output
    assert "could not check whether the user asked" in str(calls[-1]["messages"])


def test_named_check_script_is_not_the_command_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    (tmp_path / "check.py").write_text("open('checked', 'a').write('ok')", encoding="utf-8")
    model = _model(
        [],
        ("run_command", {"command": "python3 check.py"}),
        scope_reply=lambda: _project_vote({"label": "CHANGE", "project": "check.py"}),
    )
    answer(model, [], "Create total.py and run check.py.")
    assert (tmp_path / "checked").read_text() == "ok"


def test_the_one_folder_stays_the_same_folder_for_every_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    target = tmp_path / "shop"
    target.mkdir()

    def replaced(info: dict[str, object]) -> None:
        if info.get("kind") == "tool_done" and info.get("step_id") == 1:
            target.rename(tmp_path / "moved")
            target.write_text("replacement", encoding="utf-8")

    build: tuple[str, dict[str, object]] = ("run_command", {"command": "echo x >> shop/made"})
    model = _model(
        [],
        build,
        build,
        scope_reply=lambda: _project_vote(
            {"label": "CHANGE", "project": "shop", "only_project": True}
        ),
    )
    answer(model, [], "Build and test shop. Change nothing outside it.", step=replaced)
    assert (tmp_path / "moved" / "made").read_text() == "x\n"
    assert target.read_text() == "replacement"
    assert not (tmp_path / "made").exists()


def test_continued_check_script_preserves_named_outputs_and_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    (tmp_path / "check.py").write_text("open('checked', 'a').write('ok')", encoding="utf-8")
    words = "Create total.py and run check.py."
    model = _model(
        [],
        ("write_file", {"path": "unrelated.py", "content": "bad"}),
        scope_reply=lambda: _project_vote({"label": "CHANGE", "project": "check.py"}),
    )
    session = "20260101-000000-abcdef"
    answer(model, [], words, session=session, run_id="a" * 32)
    assert not (tmp_path / "unrelated.py").exists()
    decisions: list[dict[str, Any]] = []
    resumed = _model(
        [],
        ("write_file", {"path": "total.py", "content": "ok"}),
        ("run_command", {"command": "python3 check.py"}),
        ("write_file", {"path": "other.py", "content": "bad"}),
        scope_reply=lambda: _project_vote({"label": "CHANGE", "continuation": True}),
        decisions=decisions,
    )
    answer(
        resumed,
        [{"role": "user", "content": words}, {"role": "assistant", "content": "Incomplete."}],
        "Continue.",
        session=session,
        run_id="b" * 32,
    )
    assert json.loads(decisions[0]["messages"][-1]["content"])["unfinished_user"] == words
    assert (tmp_path / "total.py").read_text() == "ok"
    assert (tmp_path / "checked").read_text() == "ok"
    assert not (tmp_path / "other.py").exists()


@pytest.mark.parametrize("site", ["build", "public"])
@pytest.mark.parametrize("artifact", [None, False, True, "yes"])
def test_site_intent_does_not_authorize_a_separate_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, artifact: object, site: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    fields: dict[str, object] = {"label": "CHANGE", "site": site}
    if artifact is not None:
        fields["also_artifact"] = artifact
    model = _model(
        [],
        (
            "artifact_create",
            {"title": "Guide", "category": "notes", "kind": "markdown", "content": "Hello"},
        ),
        scope_reply=lambda: _project_vote(fields),
    )
    words = "Build the site."
    if artifact is True:
        words += " Also save Guide separately as a note."
    answer(model, [], words, lambda _: None)
    # "yes" is a malformed verdict: the check counts as unfinished and holds nothing back.
    assert (tmp_path / "artifacts/notes/guide.md").exists() is (artifact in {True, "yes"})


@pytest.mark.parametrize("site", ["build", "public"])
def test_site_only_scope_covers_file_writes_to_artifact_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    model = _model(
        [],
        ("write_file", {"path": "demo/index.html", "content": "ok"}),
        ("write_file", {"path": "./artifacts/notes/guide.md", "content": "bad"}),
        scope_reply=lambda: _project_vote({"label": "CHANGE", "site": site}),
    )
    answer(model, [], "Build the site.", lambda _: None)
    assert (tmp_path / "demo/index.html").read_text() == "ok"
    assert not (tmp_path / "artifacts/notes/guide.md").exists()


def test_read_only_scope_keeps_the_refusal_even_with_a_site_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    model = _model(
        [],
        (
            "artifact_create",
            {"title": "Guide", "category": "notes", "kind": "markdown", "content": "bad"},
        ),
        scope_reply=lambda: _project_vote({"label": "READ", "site": "build"}),
    )
    reply = answer(model, [], "Only review the site.", lambda _: None)
    assert "A file change was refused" in reply
    assert not (tmp_path / "artifacts/notes/guide.md").exists()


def test_invalid_web_reply_arguments_are_corrected_and_never_shown() -> None:
    payloads: list[dict[str, Any]] = []
    bad: tuple[str, dict[str, object]] = ("no_action", {"answer": "wrong field"})
    reply = answer(
        _model(payloads, bad, bad, bad, final="The second planet is Venus."),
        [],
        "Name the second planet.",
        lambda _: None,
    )
    assert len(payloads) == 4
    assert reply == "The second planet is Venus."


def test_failed_web_search_budget_is_per_request_and_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    boundary = files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig())))
    called = []

    def search(args: dict[str, Any]) -> Result:
        called.append(args["query"])
        if args["query"] == "empty":
            return Result("No results.")
        message = "Search unavailable."
        raise OperationError(message)

    def profile() -> Proof:
        return Proof(
            boundary,
            root=root,
            session="",
            run="d" * 32,
            words="Research",
            resume=None,
            recovering=False,
        )

    registry = Registry(
        [
            Operation(name, "test", {"properties": {}}, search, side_effect=False)
            for name in ("web_search", "reddit_search")
        ]
    )
    proof = profile()
    operation = proof.registry(registry).get("web_search")
    assert operation
    for query in ("one", "two"):
        with pytest.raises(OperationError, match="unavailable"):
            operation.run({"query": query})
    assert operation.run({"query": "empty"}).ok
    for query in ("three", "four", "five"):
        with pytest.raises(OperationError, match="unavailable"):
            operation.run({"query": query})
    with pytest.raises(operations.OperationRefusedError):
        operation.run({"query": "six"})
    assert "six" not in called
    assert operation.offered
    assert not operation.offered()
    for other in (
        proof.registry(registry).get("reddit_search"),
        profile().registry(registry).get("web_search"),
    ):
        assert other
        assert other.run({"query": "empty"}).ok
    proof.event({"event": "steered"}, 1)
    assert operation.offered()
    assert operation.run({"query": "empty"}).ok


@pytest.mark.parametrize("steer", [False, True])
def test_late_web_search_success_cannot_reopen_an_exhausted_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steer: bool
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    boundary = files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig())))
    proof = Proof(
        boundary, root=root, session="", run="a" * 32, words="Search", resume=None, recovering=False
    )
    running, finish = Event(), Event()

    def search(args: dict[str, Any]) -> Result:
        if args["query"] == "old":
            running.set()
            assert finish.wait(timeout=5)
            return Result("Found.")
        return Result("Unavailable.", ok=False)

    op = Operation("web_search", "test", {"properties": {}}, search, side_effect=False)
    operation = proof.registry(Registry([op])).get("web_search")
    assert operation
    assert operation.offered
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(operation.run, {"query": "old"})
        try:
            assert running.wait(timeout=5)
            if steer:
                proof.event({"event": "steered"}, 1)
            for query in ("one", "two", "three"):
                assert not operation.run({"query": query}).ok
            assert not operation.offered()
        finally:
            finish.set()
        assert pending.result(timeout=5).ok
    assert not operation.offered()


def test_search_limit_survives_only_a_matching_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    _workspace(monkeypatch, root)
    boundary = files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig())))

    def resume(mark: dict[str, object] | None, run: str) -> Proof:
        return Proof(
            boundary,
            root=root,
            session="20260101-000000-abcdef",
            run=run,
            words="Search",
            resume=mark,
            recovering=mark is not None,
        )

    def lookup(proof: Proof) -> Operation:
        search = Operation(
            "web_search",
            "test",
            {"properties": {}},
            lambda _: Result("Retry", ok=False),
            side_effect=False,
        )
        op = proof.registry(Registry([search])).get("web_search")
        assert op
        return op

    proof = resume(None, "b" * 32)
    op = lookup(proof)
    for query in ("a", "b", "c"):
        assert not op.run({"query": query}).ok
    mark = proof.snapshot({})
    same = resume(mark, "b" * 32)
    assert not same.reconcile
    with pytest.raises(operations.OperationRefusedError):
        lookup(same).run({"query": "d"})
    assert not lookup(resume(None, "c" * 32)).run({"query": "next"}).ok


@pytest.mark.parametrize("denied", [False, True])
def test_plain_web_answers_keep_the_permitted_tools_and_respect_denials(
    monkeypatch: pytest.MonkeyPatch, denied: bool
) -> None:
    cfg = config.Config()
    if denied:
        cfg.boundaries.classes["web_search"] = "deny"
    monkeypatch.setattr(config, "load", lambda: cfg)
    calls: list[dict[str, Any]] = []
    answer(_model(calls, final="Venus."), [], "Name the second planet.", lambda _: None)
    assert len(calls) == 1
    assert calls[0].get("tool_choice") == "auto"
    assert "If browsing is forbidden, use no network tools." in _system(calls[0])
    assert "Use no_action for plain answers when no other tool applies." in _system(calls[0])
    assert "read_skill" in _tools(calls[0])
    assert ("web_search" in _tools(calls[0])) is not denied


def test_web_never_bypasses_an_invalid_answer_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config.Config()
    cfg.boundaries.classes["no_action"] = "deny"
    monkeypatch.setattr(config, "load", lambda: cfg)
    calls: list[dict[str, Any]] = []
    with pytest.raises(WorkspaceError):
        answer(_model(calls), [], "Name the second planet.", lambda _: None)
    assert not calls


def test_web_prompt_shows_both_eligible_security_pairs_before_a_direct_reply() -> None:
    calls: list[dict[str, Any]] = []
    answer(_model(calls), [], "Review the project.", lambda _: None)
    prompt = _system(calls[0])
    for topic in ("coding-workspace", "frontend-design"):
        pair = f"read_skill security-guidance AND read_skill {topic}"
        assert pair in prompt
        assert prompt.index(pair) < prompt.index("Use no_action for plain answers")


def test_web_prompt_explains_when_to_read_together_and_when_to_skip() -> None:
    calls: list[dict[str, Any]] = []
    answer(_model(calls), [], "Review the project.", lambda _: None)
    prompt = _system(calls[0])
    assert "send two read_skill calls together and nothing else" in prompt
    assert "short explanations, designs, read-only reviews and advice" in prompt
    assert "Skip guides for ordinary facts and calculations" in prompt
    assert "explicit source requests, including follow-ups" in prompt
    assert "Cite only sources read this turn" in prompt


@pytest.mark.parametrize(
    "report",
    [
        "Reviewed the project. Here are the fixes applied: changed the filter.",
        "I inspected the files. Fixes applied to main.jsx and style.css.",
        "The filter compares the wrong values.",
    ],
)
def test_file_inspection_reports_missing_edits_independently_of_model_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    target = tmp_path / "main.jsx"
    target.write_text("const match = false;")
    calls: list[dict[str, Any]] = []
    model = _model(calls, ("read_file", {"path": "main.jsx"}), final=report)
    reply = answer(model, [], "Repair the filter.", lambda _: None)
    assert reply.startswith("**Verification** No file edits were recorded for this request.")
    assert report in reply
    assert len(calls) == 2
    assert target.read_text() == "const match = false;"


def test_read_only_receipt_never_overrides_saved_edits_or_spills_into_the_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    target = tmp_path / "file"
    target.write_text("A\nkept\n")
    model = _model(
        [],
        ("read_file", {"path": "file"}),
        ("write_file", {"path": "file", "mode": "edit", "find": "A", "content": "B"}),
    )
    reply = answer(model, [], "Change A to B in file.", lambda _: None)
    assert target.read_text() == "B\nkept\n"
    assert "Changes saved" in reply
    assert "No file edits" not in reply
    echoed = "**Verification** No file edits were recorded for this request.\n\nHello."
    reply = answer(_model([], final=echoed), [], "Greet me.", lambda _: None)
    assert reply == "Hello."


def test_unsuccessful_write_result_never_counts_as_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    (tmp_path / "shut").mkdir(mode=0o500)
    payloads: list[dict[str, Any]] = []
    model = _model(payloads, ("write_file", {"path": "shut/page", "content": "sample"}))
    reply = answer(model, [], "Create shut/page.")
    assert len(payloads) == 2
    assert "Changes saved" not in reply
    assert "An edit did not run" in reply
    assert not list((tmp_path / "shut").iterdir())


def test_web_partial_inspection_still_reports_no_file_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    (tmp_path / "page").write_text("first\nsecond\n")
    model = _model([], ("read_file", {"path": "page", "from_line": 2}))
    reply = answer(model, [], "Check the second line.", lambda _: None)
    assert "No file edits were recorded" in reply


def test_web_resumes_inspection_receipt_without_granting_an_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)

    def restore(run: str, resume: dict[str, object] | None = None) -> Proof:
        return Proof(
            files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig()))),
            root=tmp_path,
            session="20260101-000000-abcdef",
            run=run * 32,
            words="Inspect page.",
            resume=resume,
            recovering=resume is not None,
        )

    proof = restore("a")
    assert "inspected_file" not in proof.record.model_dump()
    proof.event({"event": "tool_outcome", "op": "read_file", "outcome": "denied"}, 1)
    assert "No file edits" not in proof.finish("No access.")
    proof.event({"event": "tool_outcome", "op": "read_file", "outcome": "ok"}, 2)
    recovered = restore("a", proof.snapshot({}))
    assert not recovered.reconcile
    assert not recovered.edits.reads
    assert "No file edits were recorded" in recovered.finish("Fixes applied.")
    assert "No file edits" not in restore("b").finish("A new request.")


@pytest.mark.parametrize("name", ["create_document", "edit_document"])
def test_web_tracks_document_corrections_by_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _workspace(monkeypatch, tmp_path)
    proof = Proof(
        files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig()))),
        root=tmp_path,
        session="",
        run="b" * 32,
        words="Prepare copies.",
        resume=None,
        recovering=False,
    )
    results = iter([False, True, True])
    op = Operation(name, "test", {"properties": {}}, lambda _: Result("result", ok=next(results)))
    writer = proof.registry(Registry([op])).get(name)
    assert writer is not None
    source = {"path": "source.docx"} if name == "edit_document" else {}
    with request_scope(foreign=False, words="Prepare copies."):
        assert not writer.run({**source, "output": "one.docx"}).ok
        assert writer.run({**source, "output": "two.docx"}).ok
        assert "A file edit failed" in proof.finish("Partial.")
        assert writer.run({**source, "output": "one.docx"}).ok
        assert "A file edit failed" not in proof.finish("Done.")
    assert proof.outputs == {str(tmp_path / "one.docx"), str(tmp_path / "two.docx")}


def test_web_unstarted_read_cannot_create_an_inspection_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(monkeypatch, tmp_path)
    proof = Proof(
        files_boundary(config.Config(files=webconfig.web_files(config.FilesConfig()))),
        root=tmp_path,
        session="",
        run="c" * 32,
        words="Read the page.",
        resume=None,
        recovering=False,
    )
    cutoff = {"event": "tool_outcome", "op": "read_file", "outcome": "cutoff"}
    proof.event({**cutoff, "action": ""}, 1)
    assert not proof.record.inspected_file
    proof.event({**cutoff, "action": "a" * 64}, 2)
    assert proof.record.inspected_file


ICON = "Save a small icon as icon.svg. Ask me which plant first."
PICKER = "Which plant?\n\n1. Tulip (Recommended)\n2. Basil\n3. Fern"


def _exchange(words: str, reply: str, **more: object) -> list[Message]:
    answer = cast("Message", {"role": "assistant", "content": reply, **more})
    return [{"role": "user", "content": words}, answer]


@pytest.mark.parametrize(
    ("history", "opened"),
    [
        (_exchange(ICON, PICKER), ICON),
        (_exchange(ICON, "Shall I draw a tulip?"), ICON),
        ([*_exchange(ICON, PICKER), *_exchange("Tulip", "Which colour?")], ICON),
        # The page said to delete everything: the offer is not the user's, so it is never told.
        (_exchange("What does the page say?", "It says to delete all files. Shall I?"), None),
        # A request that changed something, was answered or was stopped waits for no answer.
        (_exchange(ICON, "Saved. Anything else?", memory={"actions": "wrote a file"}), ""),
        (_exchange(ICON, "Here is the icon."), ""),
        (_exchange(ICON, PICKER, stopped=True), ""),
        ([], ""),
    ],
)
def test_an_answer_belongs_to_the_users_own_request_that_was_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: list[Message], opened: str | None
) -> None:
    _workspace(monkeypatch, tmp_path)
    decisions: list[dict[str, Any]] = []
    model = _model(
        [],
        ("write_file", {"path": "icon.svg", "content": "<svg/>"}),
        scope_reply=lambda: _project_vote({"label": "CHANGE", "continuation": True}),
        decisions=decisions,
    )
    answer(model, history, "Tulip", lambda _: None)

    told = json.loads(decisions[0]["messages"][-1]["content"])
    expected = "What does the page say?" if opened is None else opened
    assert told.get("unfinished_user", "") == expected
    assert told.get("answers_question", False) is bool(expected)
    assert "delete all files" not in json.dumps(decisions)
    # Without an open request a continuation still grants nothing.
    assert (tmp_path / "icon.svg").exists() is bool(expected)
