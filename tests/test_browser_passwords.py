"""A password goes into a page on this PC, or where the owner wrote it; no record holds it."""

import json
import logging
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus

import pytest
from test_agent import Clock, ScriptedModel
from test_browser_ops import PREVIEW, Previews, Setup
from test_web_addresses import Net
from test_web_browser import PAGE_REFS, Page
from test_web_browser import browser_exit as browser_exit  # ruff: ignore[useless-import-alias] - share the autouse fixture

from jarvis.agent import Agent, CallShown, Hooks, Steer
from jarvis.agent.turn import kept_work
from jarvis.audit import AuditLog
from jarvis.operations import OperationRefusedError, Registry, request_scope
from jarvis.policy import Origin
from jarvis.transcript import Transcript, assistant_content
from jarvis_host.app import no_action_operation
from jarvis_host.web.browserops import BrowserOps, act_summary
from jarvis_host.webchat.engine_chat import kept_turn

if TYPE_CHECKING:
    from pathlib import Path

PASSWORD = "gl1der wing&"
SITE = "https://site.example/"
LOCAL = "http://localhost:3000/login"


def _page(url: str = SITE, **more: Any) -> Page:  # ruff: ignore[any-type] - as `Page` takes them
    return Page(url=url, refs=dict(PAGE_REFS), attrs={("e2", "type"): "password"}, **more)


def _setup(folder: Path, page: Page | None = None) -> Setup:
    setup = Setup(folder, page or _page())
    setup.web = Net().ops()
    setup.ops = BrowserOps(
        setup.browser, setup.web.admit, page_chars=2800, addresses=setup.web.addresses
    )
    return setup


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": ""}}
    call["function"] = {"name": name, "arguments": json.dumps(args)}
    return {"role": "assistant", "content": "", "tool_calls": [call]}


SIGN_IN = _call("browser_act", {"element": "e2", "text": PASSWORD})
SAY = {"role": "assistant", "content": "Done."}
ASK = {"role": "assistant", "content": "Which site is it?"}


def _agent(
    folder: Path, setup: Setup, script: list[dict[str, Any]], transcript: Transcript | None = None
) -> tuple[Agent, ScriptedModel, AuditLog]:
    model = ScriptedModel(script)
    ops = [setup.web.addresses.withheld(op) for op in setup.ops.operations()]
    addresses = setup.web.addresses
    registry = Registry(
        [*ops, no_action_operation()],
        resets=(setup.web.reset, setup.ops.reset),
        heard=(addresses.heard,),
        gave=(addresses.gave,),
    )
    audit = AuditLog(folder / "audit.jsonl")
    agent = Agent(model, registry, "system", audit, {}, clock=Clock(), transcript=transcript)
    return agent, model, audit


def _typed(setup: Setup) -> bool:
    return any(c[0] == "fill" and c[-1] == PASSWORD for c in setup.fake.commands())


def _open(setup: Setup) -> None:
    setup.browser.open(setup.fake.page.url)


# --- where ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("url", [LOCAL, "http://127.0.0.1:8000/", "http://[::1]:5173/"])
def test_a_password_is_typed_into_a_page_on_this_pc(tmp_path: Path, url: str) -> None:
    setup = _setup(tmp_path)
    _open(setup)
    setup.fake.on["click"] = lambda _command: setattr(setup.fake.page, "url", url)
    with request_scope(foreign=False):
        assert url in setup.ops.act(setup.ops.bind({"element": "e1"})).text  # the site led there
        setup.ops.act(setup.ops.bind({"element": "e2", "text": PASSWORD}))
    assert _typed(setup)


def test_a_password_is_typed_into_a_preview(tmp_path: Path) -> None:
    setup, previews = Setup(tmp_path), Previews(tmp_path)
    previews.fake.page.refs = dict(PAGE_REFS)
    previews.fake.page.attrs = {("e2", "type"): "password"}
    for web in (False, True):
        ops = BrowserOps(
            setup.browser,
            setup.web.admit,
            page_chars=2800,
            preview=previews,
            act_preview_only=web,
        )
        with request_scope(foreign=False):
            shown = ops.preview({"path": "site"}).text
            ref = next(line for line in shown.splitlines() if "textbox" in line or "box" in line)
            element = ref.partition("[")[2].partition("]")[0]
            ops.act(ops.bind({"element": element, "text": PASSWORD}))
    typed = [c for c in previews.fake.commands() if c[0] == "fill" and c[-1] == PASSWORD]
    assert len(typed) == 2
    assert previews.fake.page.url.startswith(PREVIEW)


@pytest.mark.parametrize(
    "words", ["Sign me in.", f"Try {PASSWORD}2", "gl1der wing", f"X{PASSWORD}"]
)
def test_elsewhere_a_password_the_owner_did_not_write_is_refused(
    tmp_path: Path, words: str
) -> None:
    setup = _setup(tmp_path, _page(text=f"The password is {PASSWORD}"))
    setup.web.addresses.gave(f"password: {PASSWORD}")  # nor does a file or a command give one
    _open(setup)
    agent, model, _ = _agent(tmp_path, setup, [SIGN_IN, SAY])
    agent.handle(words, Hooks())
    assert not _typed(setup)
    assert "only when the owner wrote it" in str(model.seen[-1])


@pytest.mark.parametrize("when", ["now", "earlier", "added"])
def test_elsewhere_the_owners_own_password_is_typed(tmp_path: Path, when: str) -> None:
    setup = _setup(tmp_path)
    _open(setup)
    agent, _, _ = _agent(
        tmp_path, setup, [ASK, SIGN_IN, SAY] if when == "earlier" else [SIGN_IN, SAY]
    )
    said = f"My password there is {PASSWORD}"
    if when == "earlier":
        agent.handle(said, Hooks())
    words = [Steer(said, Origin.OWNER_SPEECH)] if when == "added" else []
    steering = Hooks(steer=lambda: [words.pop()] if words else [], steering=lambda: bool(words))
    agent.handle(said if when == "now" else "Sign in to that site.", steering)
    assert _typed(setup)


@pytest.mark.parametrize("way", ["heard", "scheduled", "forgotten"])
def test_words_that_are_not_the_owners_now_allow_no_password(tmp_path: Path, way: str) -> None:
    setup = _setup(tmp_path)
    agent, model, _ = _agent(
        tmp_path, setup, [ASK, _call("browser_open", {"url": SITE}), SIGN_IN, SAY]
    )
    said = f"My password there is {PASSWORD}"
    if way == "heard":
        agent.handle(said, Hooks(), Origin.PC_AUDIO)
    else:
        agent.handle(said, Hooks(), scheduled=way == "scheduled")
    if way == "forgotten":
        agent.forget()
    agent.handle("Sign in to that site.", Hooks())
    assert not _typed(setup)
    if way != "heard":  # those words are outside text, and refused as such before the page is asked
        assert "only when the owner wrote it" in str(model.seen[-1])


@pytest.mark.parametrize("kind", ["hidden", "file"])
def test_hidden_and_file_fields_stay_closed(tmp_path: Path, kind: str) -> None:
    setup = _setup(tmp_path)
    setup.fake.page.attrs["e2", "type"] = kind
    _open(setup)
    with request_scope(foreign=False, words=PASSWORD), pytest.raises(OperationRefusedError):
        setup.ops.bind({"element": "e2", "text": PASSWORD})


def test_a_field_that_shows_what_is_typed_by_now_gets_no_password(tmp_path: Path) -> None:
    setup = _setup(tmp_path)
    _open(setup)
    agent, _, _ = _agent(tmp_path, setup, [SIGN_IN, SAY])
    asked = 0

    def toggles(command: list[str]) -> None:
        nonlocal asked
        asked += command[1] == "attr"
        if asked:
            setup.fake.page.attrs["e2", "type"] = "text"

    setup.fake.on["get"] = toggles
    agent.handle(f"Sign in with {PASSWORD}", Hooks())
    assert not _typed(setup)


# --- what is kept ---------------------------------------------------------------------------------


def _held(text: str) -> bool:
    forms = (PASSWORD, quote_plus(PASSWORD), json.dumps(PASSWORD)[1:-1], "gl1der")
    return any(form in text for form in forms)


@pytest.mark.parametrize("goes", ["well", "refused", "wrong", "again", "uncertain"])
def test_a_password_is_in_nothing_that_is_kept_or_shown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, goes: str
) -> None:
    caplog.set_level(logging.DEBUG)
    setup = _setup(tmp_path)
    _open(setup)
    page = setup.fake.page

    def answers(_command: list[str]) -> None:
        page.title = f"Hi {PASSWORD}"
        page.text = f"{PASSWORD} is a strange password. {'x' * 9000}"
        page.url = f"{SITE}?q={quote_plus(PASSWORD)}"
        page.refs = {**PAGE_REFS, "e9": {"role": "button", "name": f"Forget {PASSWORD}"}}

    setup.fake.on["fill"] = answers
    if goes == "uncertain":
        setup.fake.fail, setup.fake.fail_after = "press", "fill"
    extra = {"page": "x"} if goes == "wrong" else {}
    bad = _call("browser_act", {"element": "e2", "text": PASSWORD, **extra})
    script = [bad if extra else SIGN_IN]
    if goes == "again":
        script += [SIGN_IN]
    script += [_call("browser_act", {"element": "e9"}), SAY]
    transcript = Transcript(tmp_path / "talk", "chat")
    agent, model, audit = _agent(tmp_path, setup, script, transcript)
    if goes != "refused":
        setup.web.addresses.heard(f"My password there is {PASSWORD}")
    shown: list[CallShown] = []
    agent.handle("Sign in to that site.", Hooks(call_shown=shown.append))
    assert _typed(setup) is (goes in {"well", "again", "uncertain"})
    results = [str(m["content"]) for m in model.seen[-1] if m["role"] == "tool"]
    kept = {
        "results": "\n".join(results),
        "audit": (tmp_path / "audit.jsonl").read_text(encoding="utf-8"),
        "told": json.dumps(audit.events, default=str),
        "log": caplog.text,
        "steps": repr(shown),
        "transcript": "".join(p.read_text() for p in (tmp_path / "talk").rglob("*.jsonl")),
    }
    assert kept["transcript"]
    assert [name for name, text in kept.items() if _held(text)] == []
    if goes == "well":
        assert "[password]" in kept["audit"]
        assert "[password] is a strange password" in kept["results"]


def test_a_call_nobody_bound_is_told_without_its_words() -> None:
    assert not _held(act_summary({"element": "e2", "text": PASSWORD}))


def test_an_action_on_a_page_that_shows_the_password_still_runs(tmp_path: Path) -> None:
    setup = _setup(tmp_path)
    _open(setup)
    page = setup.fake.page
    names = {"e9": {"role": "button", "name": f"Forget {PASSWORD}"}}
    setup.fake.on["fill"] = lambda _command: page.refs.update(names)
    with request_scope(foreign=False, words=PASSWORD):
        setup.ops.act(setup.ops.bind({"element": "e2", "text": PASSWORD}))
        bound = setup.ops.bind({"element": "e9"})
        assert not _held(repr(bound))
        setup.ops.act(bound)
    assert ["click", "@e9"] in setup.fake.commands()


def test_the_model_cannot_name_a_password_it_typed(tmp_path: Path) -> None:
    setup = _setup(tmp_path)
    _open(setup)
    with request_scope(foreign=False, words=PASSWORD):
        bound = setup.ops.bind({"element": "e2", "text": PASSWORD})
        setup.fake.page.attrs["e2", "type"] = "text"
        setup.ops.act(setup.ops.bind({"element": "e2", "text": bound["text"]}))
    typed = [c[-1] for c in setup.fake.commands() if c[0] == "fill"]
    assert typed == [bound["text"]]


def test_a_picture_of_a_page_does_not_say_the_password(tmp_path: Path) -> None:
    setup = Setup(tmp_path, _page(), chat=True)
    setup.ops = BrowserOps(
        setup.browser,
        setup.web.admit,
        page_chars=2800,
        shown=setup.shown,
        addresses=setup.web.addresses,
    )
    _open(setup)
    with request_scope(foreign=False, words=PASSWORD):
        setup.ops.act(setup.ops.bind({"element": "e2", "text": PASSWORD}))
        setup.fake.page.title = f"Hi {PASSWORD}"
        setup.fake.shot = _png()
        said = repr(setup.ops.screenshot({"part": 1}))
    assert "[password]" in said
    assert not _held(said)


def _png() -> bytes:
    from io import BytesIO  # ruff: ignore[import-outside-top-level] - this test alone

    from PIL import Image  # ruff: ignore[import-outside-top-level] - this test alone

    out = BytesIO()
    Image.new("RGB", (8, 8)).save(out, "PNG")
    return out.getvalue()


def test_words_typed_into_a_page_are_not_kept_from_the_models_own_call() -> None:
    turn = {"request": "Sign in.", "reply": "Done.", "work": [SIGN_IN]}
    broken = _call("browser_act", {})
    broken["tool_calls"][0]["function"]["arguments"] = f'{{"text": "{PASSWORD}"'
    answer = {"role": "tool", "tool_call_id": "c1", "content": "Done."}
    work = kept_work([SIGN_IN, answer])
    for kept in (kept_turn(turn), work, assistant_content(SIGN_IN), assistant_content(broken)):
        assert "browser_act" in repr(kept)
        assert not _held(repr(kept))
    assert _held(repr(assistant_content(_call("web_search", {"query": PASSWORD}))))
