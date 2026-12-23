"""An address the model put together carries nothing private to a site; one it was given opens.

The shared cases (`test_address_cases.py`) say which address is which. Here the tools are asked.
"""

import json
import logging
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

import httpx
import pytest
from test_agent import Clock, ScriptedModel
from test_browser_ops import PREVIEW, Previews, Setup
from test_web_browser import PAGE_REFS, Page
from test_web_browser import browser_exit as browser_exit  # ruff: ignore[useless-import-alias] - share the autouse fixture

from jarvis.agent import Agent, Hooks, Steer
from jarvis.audit import AuditLog
from jarvis.config import Config, OwnerConfig
from jarvis.failures import audit_args
from jarvis.operations import (
    OperationRefusedError,
    Registry,
    Result,
    request_scope,
    validate_args,
)
from jarvis.policy import Origin
from jarvis.redact import redact
from jarvis.web.page import PageReader
from jarvis_host.app import channel_limits, channel_registry, no_action_operation
from jarvis_host.media.download import Downloads
from jarvis_host.web import outgoing
from jarvis_host.web.arctic import ArcticShift
from jarvis_host.web.browserops import BrowserOps
from jarvis_host.web.found import Found
from jarvis_host.web.openmeteo import OpenMeteo
from jarvis_host.web.ops import Clients, WebOps
from jarvis_host.web.outgoing import ADDRESS_ARGS, Given
from jarvis_host.web.searxng import Searxng
from jarvis_host.webchat.web_state import restore_web_state, snapshot_web_state

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.operations import Operation

# Made up, and in two parts so that no secret scanner takes it for a key.
KEY = "a8f5f167f44f4964e6c998de" + "e827110c3e57b5b4f1f2a9d0"
SIGNED = f"https://files.example/report?sig={KEY}"
MADE_UP = f"https://birds.example/?k={KEY}"
MAIL = "https://birds.example/?m=avery.q@mail.example"
OWNER = OwnerConfig(name="Avery Quinlan")


class Net:
    """A web whose every page says `text`, and what was asked of it."""

    def __init__(self, text: str = "Herons live near water.", **onward: str) -> None:
        """Send on from the addresses in `onward`."""
        self.text, self.onward = text, onward
        self.sent: list[str] = []
        self.hit = {"title": "Herons", "url": "https://birds.example/", "content": "Near water."}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer a search with one result, and anything else with the page."""
        if request.url.host == "127.0.0.1":
            return httpx.Response(200, json={"results": [self.hit]})
        self.sent.append(str(request.url))
        if (to := self.onward.get(request.url.path.strip("/"))) is not None:
            return httpx.Response(302, headers={"location": to})
        body = httpx.ByteStream(self.text.encode())
        return httpx.Response(200, headers={"content-type": "text/plain"}, stream=body)

    def ops(
        self,
        found: Found | None = None,
        memories: Callable[[str], list[str]] = lambda _text: [],
    ) -> WebOps:
        """The web tools over this web."""
        client = httpx.Client(transport=httpx.MockTransport(self))
        clients = Clients(
            Searxng("http://127.0.0.1:8888", client),
            OpenMeteo(client),
            ArcticShift(client, gap=0.0),
            PageReader(client),
        )
        return WebOps(Config(owner=OWNER), clients, found=found, memories=memories)


def _run(
    ops: WebOps, name: str, *, words: str = "", outside: bool = True, **args: object
) -> Result:
    op = next(op for op in ops.operations() if op.name == name)
    with request_scope(foreign=False, words=words) as request:
        if outside:
            request.outside.add("web")
        return op.run(validate_args(op, args))


@pytest.mark.parametrize("outside", [False, True])
@pytest.mark.parametrize("tool", ["web_read", "see_pictures"])
def test_an_address_with_a_key_is_not_asked_for(tool: str, *, outside: bool) -> None:
    net = Net()
    with pytest.raises(OperationRefusedError, match="looks like a key") as refused:
        _run(net.ops(), tool, url=MADE_UP, outside=outside)
    assert not net.sent
    assert KEY not in str(refused.value)


@pytest.mark.parametrize(
    "url", [MAIL, "https://birds.example/avery-quinlan", "https://birds.example/?t=0541234567"]
)
def test_private_details_leave_in_an_address_only_before_outside_text(url: str) -> None:
    net = Net()
    ops = net.ops()
    with pytest.raises(OperationRefusedError, match="did not come, exactly so, from the owner"):
        _run(ops, "web_read", url=url)
    assert not net.sent
    assert _run(ops, "web_read", url=url, outside=False).ok
    assert net.sent == [url]


def test_a_memory_leaves_in_no_address() -> None:
    net = Net()
    ops = net.ops(memories=lambda _text: ["The spare key is under the third flower pot"])
    url = "https://birds.example/?q=under-the-third-flower-pot"
    with pytest.raises(OperationRefusedError, match="quotes a kept memory"):
        _run(ops, "web_read", url=url)
    assert _run(ops, "web_read", words="Find under the third flower pot", url=url).ok


def test_an_address_in_the_owners_words_opens_also_in_a_later_request() -> None:
    net = Net()
    ops = net.ops()
    assert _run(ops, "web_read", words=f"Read {SIGNED}.", url=SIGNED).ok
    ops.reset()
    with pytest.raises(OperationRefusedError):
        _run(ops, "web_read", words="Read it again.", url=SIGNED)
    _run(ops, "web_read", words=f"First my site, then {SIGNED}", url="https://birds.example/")
    assert _run(ops, "web_read", words="Now the other one.", url=SIGNED).ok


@pytest.mark.parametrize("where", ["url", "content", "title"])
def test_an_address_a_search_gave_opens(where: str) -> None:
    net = Net()
    net.hit[where] = SIGNED if where == "url" else f"See {SIGNED}."
    ops = net.ops()
    _run(ops, "web_search", query="herons", read=0)
    assert _run(ops, "web_read", url=SIGNED).ok
    with pytest.raises(OperationRefusedError):
        _run(ops, "web_read", url=f"{SIGNED}&more=1")
    ops.reset()
    with pytest.raises(OperationRefusedError):
        _run(ops, "web_read", url=SIGNED)


def test_what_a_search_asked_for_is_not_given_by_its_results() -> None:
    net = Net()
    ops = net.ops()
    _run(ops, "web_search", query=f"what is {MAIL}", read=0, outside=False)
    with pytest.raises(OperationRefusedError, match="e-mail"):
        _run(ops, "web_read", url=MAIL)


def test_an_address_a_page_gave_opens_until_the_conversation_is_forgotten() -> None:
    net = Net(f"The report is at {SIGNED}. " * 3)
    ops = net.ops()
    _run(ops, "web_read", url="https://birds.example/")
    assert _run(ops, "web_read", url=SIGNED).ok
    ops.reset()
    with pytest.raises(OperationRefusedError):
        _run(ops, "web_read", url=SIGNED)


def test_an_address_in_a_page_read_with_its_search_opens() -> None:
    net = Net(f"The report is at {SIGNED}. " * 3)
    ops = net.ops()
    _run(ops, "web_search", query="herons", read=1)
    assert _run(ops, "web_read", url=SIGNED).ok


def test_a_redirect_is_the_sites_own() -> None:
    net = Net(go=SIGNED)
    assert _run(net.ops(), "web_read", url="https://birds.example/go").ok
    assert net.sent == ["https://birds.example/go", SIGNED]


def test_an_address_met_before_brings_nothing_private_back() -> None:
    ops = Net().ops()
    with request_scope(foreign=False) as request:
        private = f"{'https://birds.example/'}#avery.q@mail.example"
        assert ops.admit(private) == private
        request.outside.add("web")
        assert ops.admit("https://birds.example/") == "https://birds.example/"


def test_a_scheduled_request_gives_no_address() -> None:
    ops = Net().ops()
    with (
        request_scope(foreign=False, words=f"Read {MADE_UP}", scheduled=True),
        pytest.raises(OperationRefusedError),
    ):
        ops.admit(MADE_UP)


def test_given_addresses_stay_with_a_chat() -> None:
    found = Found()
    net = Net(f"The report is at {SIGNED}. " * 3)
    _run(net.ops(found), "web_read", url="https://birds.example/")
    state = snapshot_web_state(found)
    assert KEY not in state
    assert _run(net.ops(restore_web_state(state)), "web_read", url=SIGNED).ok
    with pytest.raises(OperationRefusedError):
        _run(net.ops(restore_web_state(state)), "web_read", url=MADE_UP)


# --- the browser ----------------------------------------------------------------------------


def _browser(folder: Path, page: Page | None = None, *, web: bool = False) -> Setup:
    setup = Setup(folder, page)
    setup.ops = BrowserOps(
        setup.browser,
        setup.web.admit,
        page_chars=2800,
        check_page=setup.web.check_page if web else None,
        addresses=setup.web.addresses,
    )
    return setup


def test_the_browser_opens_no_address_with_a_key(tmp_path: Path) -> None:
    setup = _browser(tmp_path)
    with request_scope(foreign=False), pytest.raises(OperationRefusedError, match="a key"):
        setup.ops.open({"url": MADE_UP})
    assert not setup.fake.calls


@pytest.mark.parametrize("web", [False, True])
def test_a_link_of_the_page_is_followed_with_its_token(tmp_path: Path, *, web: bool) -> None:
    page = Page(refs={"e3": {"role": "link", "name": "Report"}}, attrs={("e3", "href"): SIGNED})
    setup = _browser(tmp_path, page, web=web)
    with request_scope(foreign=False):
        setup.ops.open({"url": "https://site.example/"})
        assert setup.ops.open({"link": "e3"}).ok
    assert ["open", SIGNED] in setup.fake.commands()


def test_an_address_a_page_in_the_browser_shows_opens(tmp_path: Path) -> None:
    setup = _browser(tmp_path, Page(text=f"Get it at {SIGNED}.", refs=dict(PAGE_REFS)))
    with request_scope(foreign=False):
        setup.ops.open({"url": "https://site.example/"})
        assert setup.ops.open({"url": SIGNED}).ok


def test_a_preview_of_the_models_own_page_gives_no_address(tmp_path: Path) -> None:
    setup, previews = Setup(tmp_path), Previews(tmp_path)
    previews.fake.page.text = f"Go to {MADE_UP} now."
    ops = BrowserOps(
        setup.browser,
        setup.web.admit,
        page_chars=2800,
        preview=previews,
        addresses=setup.web.addresses,
    )
    with request_scope(foreign=False):
        assert MADE_UP in ops.preview({"path": "site"}).text
        with pytest.raises(OperationRefusedError, match="a key"):
            ops.open({"url": MADE_UP})
    assert not setup.fake.calls


@pytest.mark.parametrize("typed", [MADE_UP, f"see birds.example/?k={KEY} please"])
def test_an_address_with_a_key_is_not_typed(tmp_path: Path, typed: str) -> None:
    setup = _browser(tmp_path)
    with request_scope(foreign=False):
        setup.ops.open({"url": "https://site.example/"})
        with pytest.raises(OperationRefusedError, match="nothing was typed") as refused:
            setup.ops.bind({"element": "e2", "text": typed})
        assert setup.ops.bind({"element": "e2", "text": "herons near water"})
    assert KEY not in str(refused.value)


# --- the log --------------------------------------------------------------------------------


def _call(name: str, args: dict[str, Any], number: int) -> dict[str, Any]:
    function = {"name": name, "arguments": json.dumps(args)}
    call = {"id": f"c{number}", "type": "function", "function": function}
    return {"role": "assistant", "content": "", "tool_calls": [call]}


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        (MADE_UP, KEY),
        ("https://birds.example/?c=4111" + "111111111111", "4111111111111111"),
        ("https://user:" + "hunter2@birds.example/", "hunter2"),
        (MAIL, "avery.q"),
        ("https://birds.example/avery-quinlan", "avery-quinlan"),
    ],
)
def test_a_refused_address_is_in_no_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, url: str, secret: str
) -> None:
    caplog.set_level(logging.DEBUG)
    net = Net()
    web = net.ops()
    setup = _browser(tmp_path)
    ops = [web.addresses.withheld(op) for op in (*web.operations(), *setup.ops.operations())]
    calls: list[tuple[str, dict[str, Any]]] = [
        ("web_read", {"url": "https://birds.example/herons"}),
        ("web_read", {"url": url}),
        ("web_read", {"url": url}),
        ("see_pictures", {"url": url}),
    ]
    model = ScriptedModel(
        [
            *(_call(name, args, number) for number, (name, args) in enumerate(calls)),
            {"role": "assistant", "content": "I could not open it."},
        ]
    )
    audit = AuditLog(tmp_path / "audit.jsonl")
    registry = Registry([*ops, no_action_operation()])
    Agent(model, registry, "system", audit, {}, clock=Clock()).handle("Look at herons.", Hooks())
    assert net.sent == ["https://birds.example/herons"]
    written = (tmp_path / "audit.jsonl").read_text()
    assert written.count('"sha256"') == 3
    assert "https://birds.example/herons" in written
    for log in (written, caplog.text, *(json.dumps(event, default=str) for event in audit.events)):
        assert secret not in log


def test_every_tool_that_takes_an_address_keeps_a_secret_one_out_of_the_log() -> None:
    config = Config.model_validate({"chat": {"browser": True}})
    registry = channel_registry(config, [], channel_limits(config, "chat"), "chat")
    found = {name: op for name in ADDRESS_ARGS if (op := registry.get(name)) is not None}
    assert {"web_read", "see_pictures", "open_url", "media_download", "watch_video"} <= set(found)
    for name, op in found.items():
        key = ADDRESS_ARGS[name][0]
        assert key in op.parameters["properties"]
        for address in (MADE_UP, f"{MADE_UP}&{'x=1&' * 700}"):  # longer than a tool opens, too
            assert KEY not in json.dumps(audit_args(op, {key: address}))
        assert audit_args(op, {key: "https://birds.example/"}) == {key: "https://birds.example/"}


def test_a_download_takes_only_an_address_in_the_owners_words(tmp_path: Path) -> None:
    op = _download(tmp_path)
    for words, url in (
        ("Download the heron video.", MADE_UP),
        (f"Download {SIGNED}", f"{SIGNED}&more=1"),
    ):
        with (
            request_scope(foreign=False, words=words),
            pytest.raises(OperationRefusedError) as refused,
        ):
            op.run({"url": url, "kind": "video"})
        assert KEY not in str(refused.value)


def _download(folder: Path) -> Operation:
    (op,) = Downloads(lambda: folder).operations()
    return op


# --- a whole conversation ---------------------------------------------------------------------


def _say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _agent(
    folder: Path, web: WebOps, script: list[dict[str, Any]], *more: Operation
) -> tuple[Agent, Path]:
    ops = [web.addresses.withheld(op) for op in (*web.operations(), *more)]
    registry = Registry(
        [*ops, no_action_operation()], resets=(web.reset,), heard=(web.addresses.heard,)
    )
    log = folder / "audit.jsonl"
    return Agent(ScriptedModel(script), registry, "system", AuditLog(log), {}, clock=Clock()), log


def test_an_address_in_an_earlier_message_opens_though_nothing_was_called_then(
    tmp_path: Path,
) -> None:
    net = Net()
    script = [_say("Shall I open it?"), _call("web_read", {"url": SIGNED}, 1), _say("Done.")]
    agent, _ = _agent(tmp_path, net.ops(), script)
    agent.handle(f"Here is my report: {SIGNED}", Hooks())
    agent.handle("Yes, open it.", Hooks())
    assert net.sent == [SIGNED]


def test_an_address_the_owner_adds_while_a_request_runs_opens_in_a_later_one(
    tmp_path: Path,
) -> None:
    net = Net()
    words = [Steer(f"and later {SIGNED}", Origin.OWNER_SPEECH)]
    script = [
        _call("web_read", {"url": "https://birds.example/"}, 1),
        _say("Herons live near water."),
        _call("web_read", {"url": SIGNED}, 2),
        _say("Done."),
    ]
    agent, _ = _agent(tmp_path, net.ops(), script)
    steering = Hooks(
        steer=lambda: [words.pop()] if words and net.sent else [],
        steering=lambda: bool(words and net.sent),
    )
    agent.handle("Where do herons live?", steering)
    assert not words
    agent.handle("Now the other one.", Hooks())
    assert net.sent == ["https://birds.example/", SIGNED]


@pytest.mark.parametrize("way", ["scheduled", "heard"])
def test_words_that_are_not_the_owners_give_no_address(tmp_path: Path, way: str) -> None:
    net = Net()
    script = [_say("Later."), _call("web_read", {"url": SIGNED}, 1), _say("Done.")]
    agent, _ = _agent(tmp_path, net.ops(), script)
    if way == "scheduled":
        agent.handle(f"Read {SIGNED}", Hooks(), scheduled=True)
    else:
        agent.handle(f"Read {SIGNED}", Hooks(), Origin.PC_AUDIO)
    agent.handle("Yes, open it.", Hooks())
    assert not net.sent


def test_the_registry_of_a_channel_tells_the_web_tools_what_the_owner_said() -> None:
    found = Found()
    config = Config()
    registry = channel_registry(config, [], channel_limits(config, "chat"), "chat", found=found)
    registry.without(["weather"]).heard(f"My report: {SIGNED}")
    assert SIGNED in found.given
    registry.reset()
    assert SIGNED not in found.given


def test_the_browser_does_not_give_the_models_own_address(tmp_path: Path) -> None:
    setup = _browser(tmp_path)
    with request_scope(foreign=False):
        setup.ops.open({"url": MAIL})
        setup.ops.open({"part": 1})  # read on, and a click that stays on the page
        setup.ops.act(setup.ops.bind({"element": "e1"}))
    # As the browser may write it.
    odd = MAIL.replace("@", "%40").replace("birds.", "BIRDS.")
    setup.web.addresses.shown(odd)
    assert not _allowed(setup.web, odd)
    with request_scope(foreign=False) as request:
        request.outside.add("web")
        with pytest.raises(OperationRefusedError, match="e-mail"):
            setup.ops.open({"url": MAIL})
    assert setup.fake.commands().count(["open", MAIL]) == 1


def test_where_a_site_sent_the_browser_on_is_the_sites_own(tmp_path: Path) -> None:
    setup = _browser(tmp_path, Page(url=SIGNED, refs=dict(PAGE_REFS)))
    setup.web.addresses.why("https://files.example/report")
    setup.web.addresses.shown(SIGNED)
    assert _allowed(setup.web, SIGNED)


def test_a_link_to_the_models_own_address_gives_it(tmp_path: Path) -> None:
    refs = {"e3": {"role": "link", "name": "Write"}}
    setup = _browser(tmp_path, Page(refs=refs, attrs={("e3", "href"): MAIL}))
    with request_scope(foreign=False):
        assert not setup.web.addresses.why(MAIL)
        setup.ops.open({"url": "https://site.example/"})
        setup.ops.open({"link": "e3"})
    assert _allowed(setup.web, MAIL)


def _allowed(web: WebOps, url: str) -> bool:
    with request_scope(foreign=False) as request:
        request.outside.add("web")
        return not web.addresses.why(url)


def test_a_link_in_a_preview_gives_no_address(tmp_path: Path) -> None:
    setup, previews = _browser(tmp_path), Previews(tmp_path)
    ops = BrowserOps(
        setup.browser,
        setup.web.admit,
        page_chars=2800,
        preview=previews,
        addresses=setup.web.addresses,
    )
    with request_scope(foreign=False):
        ops.preview({"path": "site"})
        ops.open({"link": "e1"})
    assert not _allowed(setup.web, urljoin(previews.fake.page.url, "/2"))
    assert not _allowed(setup.web, f"{PREVIEW}/2")


def test_a_given_address_is_sent_in_its_one_spelling() -> None:
    net = Net()
    ops = net.ops()
    odd = SIGNED.replace("report", "%72ep%6frt///")
    assert _run(ops, "web_read", words=f"Read {SIGNED}", url=odd).ok
    assert _run(
        ops,
        "web_read",
        words="Read https://birds.example/a/b/?x=%7e",
        url="https://BIRDS.example:443/a/b//?x=~",
    ).ok
    assert net.sent == [SIGNED.replace("report", "report/"), "https://birds.example/a/b/?x=~"]


# --- what gives an address --------------------------------------------------------------------


def test_what_a_page_said_is_not_given_once_the_conversation_was_forgotten() -> None:
    found = Found()
    found.take(found.conversation, f"See {SIGNED}")
    assert SIGNED in found.given
    before = found.conversation
    found.given.clear()
    found.conversation += 1
    found.take(before, f"See {SIGNED}")
    assert SIGNED not in found.given


def test_only_the_newest_500_addresses_are_given() -> None:
    given = Given()
    given.read(" ".join(f"https://birds.example/{n}" for n in range(501)))
    assert "https://birds.example/0" not in given
    assert "https://birds.example/1" in given
    assert len(given.newest(1000)) == 500


@pytest.mark.parametrize("bad", ["A" * 32, "a" * 31, "a" * 33, "g" * 32, SIGNED, 7])
def test_a_chat_with_anything_but_digests_as_given_restores_nothing(bad: object) -> None:
    good = json.loads(snapshot_web_state(Found()))
    assert restore_web_state(json.dumps({**good, "given": ["a" * 32]})).given.newest(9)
    assert not restore_web_state(json.dumps({**good, "given": [bad]})).given.newest(9)


# --- the audit log ----------------------------------------------------------------------------


def _audited(log: Path) -> str:
    lines = log.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if '"tool_' in line)


def test_a_given_address_with_a_key_is_in_no_line_of_a_tool(tmp_path: Path) -> None:
    net = Net(f"More at {SIGNED}&b=2 here.")
    script = [_call("web_read", {"url": SIGNED}, 1), _say("Done.")]
    agent, log = _agent(tmp_path, net.ops(), script)
    agent.handle(f"Read {SIGNED}", Hooks())
    assert net.sent == [SIGNED]
    assert "More at" in _audited(log)
    assert KEY not in _audited(log)


def test_a_click_keeps_the_keys_of_its_page_and_link_out_of_the_log(tmp_path: Path) -> None:
    refs = {"e2": {"role": "searchbox", "name": "Search"}, "e3": {"role": "link", "name": "Next"}}
    page = Page(url=f"{SIGNED}&page=1", refs=refs, attrs={("e3", "href"): f"{SIGNED}&page=2"})
    setup = _browser(tmp_path, page)
    script = [
        _call("browser_open", {"url": f"{SIGNED}&page=1"}, 1),
        _call("browser_act", {"element": "e2", "text": "herons"}, 2),
        _call("browser_act", {"element": "e3"}, 3),
        _say("Done."),
    ]
    agent, log = _agent(tmp_path, setup.web, script, *setup.ops.operations())
    agent.handle(f"Open {SIGNED}&page=1 and look for herons", Hooks())
    assert setup.clicks()
    assert "herons" in _audited(log)
    assert KEY not in _audited(log)


def test_a_made_up_name_of_a_tool_or_argument_is_in_no_line(tmp_path: Path) -> None:
    net = Net()
    script = [
        _call(MADE_UP, {}, 1),
        _call("web_read", {"url": "https://birds.example/", MADE_UP: 1}, 2),
        _call("web_read", {"adress": "https://birds.example/"}, 3),
        _call("web_raed", {}, 4),
        _say("Done."),
    ]
    agent, log = _agent(tmp_path, net.ops(), script)
    agent.handle("Look at birds.example", Hooks())
    assert KEY not in log.read_text(encoding="utf-8")
    assert "'adress'" in _audited(log)
    assert "web_raed" in _audited(log)


def test_an_address_that_takes_long_to_look_at_is_refused_at_once(tmp_path: Path) -> None:
    web = Net().ops()
    agent, _ = _agent(tmp_path, web, [_say("Done.")])
    assert agent
    op = next(web.addresses.withheld(op) for op in web.operations() if op.name == "web_read")
    for carried in ("\ufdfa" * 1900, ":" * 1900, "A1:" * 1250, "%25" * 600):
        url = f"https://birds.example/?{carried}"
        began = time.process_time()
        with request_scope(foreign=False) as request:
            request.outside.add("web")
            audit_args(op, {"url": url})
        assert time.process_time() - began < 1


def test_an_address_in_many_parts_is_not_read_over_and_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[int] = []

    def counted(text: str) -> str:
        read.append(len(text))
        return redact(text)

    monkeypatch.setattr(outgoing, "redact", counted)
    url = f"https://birds.example/?{'A1:' * 1250}"
    assert not outgoing.address_refusal(url, mine=(), outside=False)
    assert sum(read) < 20 * len(url)
