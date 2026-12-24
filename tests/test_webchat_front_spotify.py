"""An account's Spotify through the Rust program, beside the Python server's own.

Both ask the same small Spotify on loopback, and what it heard of them is compared, too.
"""

import base64
import hashlib
import json
import re
import shutil
import socket
import threading
from dataclasses import dataclass, field
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, Literal, cast, override
from urllib.parse import SplitResult, parse_qs, urlsplit

import httpx
import pytest
from front_chats import Served, Working
from front_files import Workspaces
from front_server import needs_program
from front_sides import (
    SITE,
    TESTER,
    Side,
    alike,
    from_now,
    get,
    kept_files,
    post,
    remember,
    serving,
)
from frozen import held
from test_spotify_ops import GLASS_HARBOR, LOW_TIDE, NIGHT_FERRY, FakeSpotify
from test_webchat_front_gateway import ask, sign_in
from waiting import wait_until
from web_site import TERMS_VERSION, spotify_path

from jarvis.secretfile import write_private_json
from jarvis_host.spotify import api, auth
from jarvis_host.webchat import maintenance

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from front_sides import Step

    from jarvis_host.webchat.engine import EngineSandbox


pytestmark = needs_program
STATUS, CONNECT, DISCONNECT, ACTION = (
    f"/gateway/v1/spotify/{name}" for name in ("status", "connect", "disconnect", "action")
)
LOGIN: dict[str, object] = {"access_token": "a", "refresh_token": "r", "expires_at": 1e11}
PLAYLIST = {"name": "Rainy Days", "uri": "spotify:playlist:rain", "id": "rain", "tracks": {}}
CONSENT = "accounts.spotify.com"
HEADERS = ("Authorization", "Content-Type", "Content-Length", "Accept")


@dataclass
class Music:
    """A Spotify with its token service, and what the server sent it."""

    spotify: FakeSpotify = field(default_factory=FakeSpotify)
    heard: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])
    grants: list[httpx.Response] = field(default_factory=list[httpx.Response])
    renews: Callable[[], object] = lambda: None

    def answer(self, request: httpx.Request) -> httpx.Response:
        sent = [request.headers.get(name, "") for name in HEADERS]
        body = re.sub(r"code_verifier=[\w-]{86}(&|$)", r"VERIFIER\1", request.content.decode())
        self.heard.append((request.method, request.url.raw_path.decode(), *sent, body))
        if request.url.path != "/api/token":
            return self.spotify.handle(request)
        self.renews()
        said = {"access_token": "new", "refresh_token": "newer", "expires_in": 3600, "scope": "x"}
        return self.grants.pop(0) if self.grants else httpx.Response(200, json=said)


class _Service(ThreadingHTTPServer):
    def __init__(self) -> None:
        self.music = Music()
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def _handle(self) -> None:
        assert isinstance(self.server, _Service)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        url = f"https://api.spotify.com{self.path}"
        asked = httpx.Request(self.command, url, headers=dict(self.headers.items()), content=body)
        said = self.server.music.answer(asked)
        self.send_response(said.status_code)
        for name, value in said.headers.items():
            if name.lower() != "content-length":
                self.send_header(name, value)
        if said.status_code != 204:
            self.send_header("Content-Length", str(len(said.content)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(said.content)

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def do_PUT(self) -> None:
        self._handle()

    def do_DELETE(self) -> None:
        self._handle()


def file_of(side: Side, who: str = "tester") -> Path:
    """Return the file with the login of an account."""
    return spotify_path(side.site.root / "profiles" / side.kept[f"{who} profile"])


@dataclass
class Pair:
    """A server with its Spotify."""

    side: Side
    music: Music

    def link(self, **changed: object) -> None:
        """Give the tester's account a login."""
        write_private_json(file_of(self.side), LOGIN | changed)

    def same(self, name: str, step: Step) -> str:
        """Send a step, hold all that comes of it to what it was, and return the answer."""
        reply = self.side.send(step(self.side)).decode()
        held(name, re.sub(r"ticket=[\w-]{43}", "TICKET", alike(reply)))
        _keep(self.side, name, reply)
        held(f"{name}, heard", self.music.heard)
        kept = {
            file: words
            for file, words in kept_files(self.side.site.root).items()
            if "spotify" in file or file.endswith(" flow")
        }
        held(f"{name}, kept", _apart(kept, self.side), since="kept")
        return reply


def _keep(side: Side, name: str, reply: str) -> str:
    """Keep what a browser would keep of a reply, and return it."""
    remember(side, name, reply)
    if found := re.search(r"ticket=([\w-]{43})", reply):
        side.kept["ticket"] = found[1]
    if found := re.search(r"jarvis-spotify=([\w-]{43})", reply):
        side.kept["flow"] = found[1]
    return reply


def _apart(kept: dict[str, str], side: Side) -> dict[str, str]:
    """Take out the accounts' names and when a login ends."""
    for file, content in kept.items():
        if file.endswith("spotify-token.json"):  # its keys are in no order
            mode, _, login = content.partition(" ")
            kept[file] = f"{mode} {json.dumps(json.loads(login), sort_keys=True)}"
    words = re.sub(r"\b([0-9a-f]{64}:)?[\w-]{86}(?=')", "BOUND", json.dumps(kept))
    for name, profile in side.kept.items():
        if name.endswith("profile"):
            words = words.replace(profile, name)
    near = re.sub(r"\b1[78]\d{8}(\.\d+)?\b", lambda found: from_now(found[0]), words)
    return json.loads(near)


@pytest.fixture
def spotify(monkeypatch: pytest.MonkeyPatch) -> Generator[_Service]:
    with _Service() as service:
        at = f"http://127.0.0.1:{service.server_address[1]}"
        monkeypatch.setattr(api, "API", f"{at}/v1")
        monkeypatch.setattr(auth, "TOKEN_URL", f"{at}/api/token")
        threading.Thread(target=service.serve_forever, daemon=True).start()
        yield service
        service.shutdown()


@pytest.fixture
def servers(tmp_path: Path, spotify: _Service) -> Generator[Pair]:
    """A server whose accounts can link Spotify."""
    with serving(tmp_path, spotify=f"127.0.0.1:{spotify.server_address[1]}") as side:
        for who in ("tester", "owner", "second"):
            sign_in(side, who)
        yield Pair(side, spotify.music)


def act(op: object, args: object = None, *, who: str = "tester", **more: object) -> Step:
    body = {"op": op} | ({} if args is None else {"args": args}) | more
    return ask(ACTION, body, who)


def words(reply: str) -> dict[str, Any]:
    return json.loads(reply.partition("\r\n\r\n")[2])


def test_a_computer_does_what_it_does_beside_the_python_server(servers: Pair) -> None:
    def stock(music: Music) -> None:
        spotify = music.spotify
        spotify.search = {"track": [LOW_TIDE, NIGHT_FERRY], "artist": [GLASS_HARBOR]}
        spotify.top_artists = [{"name": "Glass Harbor", "uri": "spotify:artist:glassharbor"}]
        spotify.playlists = [PLAYLIST]
        spotify.saved = [LOW_TIDE]

    stock(servers.music)
    assert '"linked": false' in servers.same("status before", ask(STATUS))
    assert " 428 " in servers.same("not linked", act("spotify_pause"))
    servers.link()
    assert '"linked": true' in servers.same("status", ask(STATUS))
    for name, step in {
        "pause": act("spotify_pause"),
        "a song": act("spotify_play", {"kind": "track", "query": " low tide ", "artist": "glass"}),
        "an artist misheard": act("spotify_play", {"kind": "artist", "query": "grass harbor"}),
        "a playlist": act("spotify_play", {"kind": "playlist", "query": "rainy days"}),
        "no such song": act("spotify_play", {"kind": "track", "query": "nobody sang this"}),
        "now": act("spotify_now_playing", {"more": True}),
        "volume": act("spotify_set_volume", {"percent": 400.0}),
        "louder": act("spotify_change_volume", {"delta": 10}),
        "seek": act("spotify_seek", {"by_s": 30}),
        "seek nowhere": act("spotify_seek"),
        "shuffle": act("spotify_shuffle", {"on": True}),
        "repeat": act("spotify_repeat", {"mode": "track"}),
        "queue": act("spotify_queue", {"query": "night ferry"}),
        "like": act("spotify_like"),
        "unlike": act("spotify_library", {"change": "unlike"}),
        "playlists": act("spotify_playlists", {}),
        "resume": act("spotify_resume"),
        "resume elsewhere": act("spotify_resume", {"device": "attic"}),
    }.items():
        assert " 200 " in servers.same(name, step), name
    for name, step in {
        "no operation": act("spotify_dance"),
        "an odd operation": act('it\'s "odd"\n\u2028é'),
        "no name": act(5),
        "no list": act("spotify_pause", [1]),
        "words": act("spotify_pause", "now"),
        "an empty list is nothing": act("spotify_pause", []),
        "an argument it has not": act("spotify_pause", {"loud": 1}),
        "another": act("spotify_play", {"kind": "track", "it's": 1}),
        "nothing said": act("spotify_play", {"kind": "track", "query": " "}),
        "missing": act("spotify_play", {"query": "x"}),
        "too long": act("spotify_play", {"kind": "track", "query": "é" * 121}),
        "no such kind": act("spotify_play", {"kind": "film"}),
        "a long kind": act("spotify_play", {"kind": "a" * 201}),
        "no number": act("spotify_set_volume", {"percent": "7"}),
        "half": act("spotify_set_volume", {"percent": 7.5}),
        "yes is no number": act("spotify_set_volume", {"percent": True}),
        "no yes": act("spotify_shuffle", {"on": 1}),
        "a playlist's change": act("spotify_library", {"change": "add", "playlist": "x"}),
    }.items():
        servers.same(name, step)
    assert " 200 " in servers.same("disconnect", ask(DISCONNECT, {}))
    assert not file_of(servers.side).exists()
    assert " 200 " in servers.same("disconnect again", ask(DISCONNECT, {}))
    assert " 401 " in servers.same("nobody", ask(STATUS, bearer="Bearer no"))
    assert " 403 " in servers.same("without the terms", ask(STATUS, who="second"))


def test_a_call_that_is_no_plain_object_or_too_large_is_refused_alike(servers: Pair) -> None:
    servers.link()
    for name, body in {
        "no JSON": "{",
        "a list": "[]",
        "too large": json.dumps({"op": "spotify_pause", "more": "a" * 33_000}),
        "as large as it may be": json.dumps({"op": "spotify_pause"}).ljust(32_768),
    }.items():
        servers.same(name, ask(ACTION, body))
    side = servers.side
    heard = len(servers.music.heard)
    none = ask(ACTION, '{"op": "spotify_pause", "args": NaN}')
    assert words(side.send(none(side)).decode()) == {"error": "Invalid request."}
    assert len(servers.music.heard) == heard


def test_what_spotify_refuses_is_told_alike_and_a_limit_holds(servers: Pair) -> None:
    servers.link()

    def refuses(path: str, *answers: tuple[int, object, dict[str, str]]) -> None:
        made = [httpx.Response(code, json=body, headers=more) for code, body, more in answers]
        servers.music.spotify.script("PUT", path, *made)

    odd = {"error": {"status": 400, "message": "Not on a Tuesday"}}
    refuses("/me/player/pause", (400, odd, {}))
    said = words(servers.same("refused", act("spotify_pause")))
    assert said["ok"] is False
    assert said["origin"] == "spotify"
    refuses("/me/player/pause", (401, {}, {}))
    servers.same("a login that ended early", act("spotify_pause"))
    servers.link(expires_at=0)
    servers.same("one that is renewed", act("spotify_pause"))
    servers.link(expires_at=0)
    servers.music.grants.append(httpx.Response(400, json={"error": "invalid_grant"}))
    servers.same("one that is over", act("spotify_pause"))
    servers.link()
    refuses("/me/player/pause", (500, {}, {}))
    assert words(servers.same("unknown", act("spotify_pause")))["origin"] == "tool_status"
    refuses("/me/player/pause", (429, {}, {"Retry-After": "600"}))
    servers.same("too many", act("spotify_pause"))
    heard = len(servers.music.heard)
    assert words(servers.same("still too many", act("spotify_pause")))["ok"] is False
    assert len(servers.music.heard) == heard


def test_a_login_that_cannot_be_used_is_told_alike(servers: Pair) -> None:
    for change in (
        lambda file: file.write_text("{}"),
        lambda file: file.chmod(0o644),
        lambda file: (file.unlink(), file.symlink_to(file.with_name("elsewhere"))),
    ):
        servers.link()
        side = servers.side
        change(file_of(side))
        servers.same("status", ask(STATUS))
        servers.same("pause", act("spotify_pause"))
        side = servers.side
        file_of(side).unlink()
    side = servers.side
    folder = file_of(side).parent  # one that leads to another account's
    for file in folder.iterdir():
        file.unlink()
    folder.rmdir()
    folder.symlink_to(file_of(side, "owner").parent)
    write_private_json(file_of(side, "owner"), LOGIN)
    assert '"linked": false' in servers.same("status of a linked folder", ask(STATUS))
    assert " 428 " in servers.same("a linked folder", act("spotify_pause"))
    assert " 500 " in servers.same("disconnect", ask(DISCONNECT, {}))
    assert file_of(servers.side, "owner").exists()


def leads_to(answer: str) -> SplitResult:
    """Return the address that an answer sends the browser to."""
    found = re.search(r"Location: (\S+)", answer)
    assert found is not None
    return urlsplit(found[1])


def test_a_computer_links_an_account_through_a_browser(servers: Pair) -> None:
    cookie = "__Host-jarvis-spotify={flow}"
    back = "/spotify/callback?code=a+code&state={flow}"
    assert '"expires_in": 600' in servers.same("connect", ask(CONNECT, {}))
    assert leads_to(servers.same("open", get("/spotify/cli?ticket={ticket}"))).netloc == CONSENT
    assert " 400 " in servers.same("open again", get("/spotify/cli?ticket={ticket}"))
    assert " 400 " in servers.same("no ticket", get("/spotify/cli"))
    assert " 400 " in servers.same("two", get("/spotify/cli?ticket={ticket}&ticket=x"))
    servers.same("another browser", get(back))
    servers.same("no code", get("/spotify/callback?state={flow}", cookies=cookie))
    assert "You can close this tab" in servers.same("back", get(back, cookies=cookie))
    assert '"linked": true' in servers.same("status", ask(STATUS))
    servers.same("back again", get(back, cookies=cookie))
    for name, answer in {
        "refused": (400, {"error": "invalid_grant"}),
        "no refresh": (200, {"access_token": "a", "expires_in": 5}),
        "down": (503, {}),
    }.items():
        servers.same("connect", ask(CONNECT, {}))
        servers.same("open", get("/spotify/cli?ticket={ticket}"))
        servers.music.grants.append(httpx.Response(answer[0], json=answer[1]))
        assert " 400 " in servers.same(name, get(back, cookies=cookie))
    servers.same("connect", ask(CONNECT, {}))
    servers.same("open", get("/spotify/cli?ticket={ticket}"))
    side = servers.side
    file_of(side).unlink()
    side.store.revoke_entry("google", TESTER)
    assert " 400 " in servers.same("revoked meanwhile", get(back, cookies=cookie))
    assert not file_of(servers.side).exists()


type How = Literal["page", "computer"]
HOW: list[How] = ["page", "computer"]
COOKIE = "__Host-jarvis-spotify={flow}"
BACK = "/spotify/callback?code=a+code&state={flow}"


@pytest.mark.parametrize("how", HOW)
def test_the_challenge_is_that_of_the_verifier(servers: Pair, how: How) -> None:
    """The comparison hides as they are random."""
    side, music = servers.side, servers.music
    heard = music.answer
    forms: list[dict[str, list[str]]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        forms.append(parse_qs(request.content.decode()))
        return heard(request)

    music.answer = answer
    if how == "computer":
        _keep(side, "", side.send(ask(CONNECT, {})(side)).decode())
    page = how == "page"
    start = get("/spotify/start", "tester") if page else get("/spotify/cli?ticket={ticket}")
    opened = _keep(side, "", side.send(start(side)).decode())
    [challenge] = parse_qs(leads_to(opened).query)["code_challenge"]
    side.send(get(BACK, "tester" if page else "", cookies=COOKIE)(side))
    [verifier] = forms[0]["code_verifier"]
    digest = hashlib.sha256(verifier.encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge


def _begin(servers: Pair, how: How) -> Step:
    """Begin a sign-in at Spotify, and return the way back from there."""
    if how == "page":
        servers.same("start", get("/spotify/start", "tester"))
        return get(BACK, "tester", cookies=COOKIE)
    servers.same("connect", ask(CONNECT, {}))
    servers.same("open", get("/spotify/cli?ticket={ticket}"))
    return get(BACK, cookies=COOKIE)


def _meanwhile(servers: Pair, change: Callable[[Side], object]) -> None:
    """Have `change` happen while Spotify works out its next answer about a login."""
    servers.music.renews = partial(change, servers.side)


def _refused(reply: str) -> bool:
    return "spotify=failed" in reply or " 400 " in reply


def _profile(side: Side) -> Path:
    return side.site.root / "profiles" / side.kept["tester profile"]


@pytest.mark.parametrize("how", HOW)
def test_a_login_that_is_disconnected_during_its_exchange_is_gone(servers: Pair, how: How) -> None:
    servers.link()
    leaves, waited = list[threading.Thread](), list[bool]()
    said = list[str]()

    def disconnect(side: Side) -> None:
        step = ask(DISCONNECT, {})
        leave = threading.Thread(target=lambda: said.append(alike(side.send(step(side)).decode())))
        leave.start()
        leave.join(0.4)
        waited.append(leave.is_alive())
        leaves.append(leave)

    back = _begin(servers, how)
    _meanwhile(servers, disconnect)
    reply = alike(servers.side.send(back(servers.side)).decode())
    for leave in leaves:
        leave.join(5)

    held("replies", reply)
    assert _refused(reply)
    assert waited == [True]
    held("said", said[0])
    assert '"disconnected": true' in said[0]
    assert not file_of(servers.side).exists()


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("deleted", [False, True])
def test_an_account_revoked_during_the_exchange_gets_no_login(
    servers: Pair, how: How, deleted: bool
) -> None:
    def revoke(side: Side) -> None:
        side.store.revoke_entry("google", TESTER)
        if deleted:
            shutil.rmtree(_profile(side))

    servers.link()
    back = _begin(servers, how)
    _meanwhile(servers, revoke)

    assert _refused(servers.same("back", back))

    side = servers.side
    assert _profile(side).exists() == (not deleted)
    assert deleted or json.loads(file_of(side).read_text()) == LOGIN


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("when", ["before", "during"])
def test_a_paused_account_gets_no_login(servers: Pair, how: How, when: str) -> None:
    def pause(side: Side) -> None:
        who = side.kept["tester profile"]
        side.site.usage_store().pause(who, paused=True, actor="owner")

    servers.link()
    back = _begin(servers, how)
    if when == "before":
        side = servers.side
        pause(side)
    else:
        _meanwhile(servers, pause)

    assert _refused(servers.same("back", back))

    assert len(servers.music.heard) == (when == "during")
    assert json.loads(file_of(servers.side).read_text()) == LOGIN


def test_an_account_has_three_requests_under_way_and_can_still_disconnect(servers: Pair) -> None:
    servers.link(expires_at=0)
    side = servers.side
    write_private_json(file_of(side, "owner"), LOGIN)
    go_on = threading.Event()
    servers.music.renews = lambda: go_on.wait(10)
    replies, left = list[str](), list[str]()

    def pause(into: list[str], step: Step) -> threading.Thread:
        one = threading.Thread(target=lambda: into.append(side.send(step(side)).decode()))
        one.start()
        return one

    asked = [pause(replies, act("spotify_pause")) for _ in range(5)]
    assert wait_until(lambda: len(replies) >= 2, 5)
    leaves = pause(left, ask(DISCONNECT, {}))
    others = side.send(act("spotify_pause", who="owner")(side)).decode()
    leaves.join(0.3)
    assert leaves.is_alive()
    assert len(replies) == 2, "the other three wait for Spotify"
    go_on.set()
    for one in (*asked, leaves):
        one.join(8)

    busy = "This account's earlier Spotify requests are still running. This one was not done."
    assert [words(reply) for reply in replies[:2]] == [
        {"ok": False, "text": busy, "origin": "tool_status"}
    ] * 2
    assert words(others)["ok"] is True
    assert len(replies) == 5
    assert all(words(reply)["text"] != busy for reply in replies[2:])
    assert words(left[0]) == {"disconnected": True, "linked": False}
    assert not file_of(side).exists()
    servers.link()
    assert words(side.send(act("spotify_pause")(side)).decode())["ok"] is True


@pytest.mark.parametrize("callers", [True, 1, 0, None, "", [], "no"])
def test_what_is_not_plainly_the_accounts_own_request_is_for_the_short_list(
    servers: Pair, callers: object
) -> None:
    servers.link()
    reply = servers.same("callers", act("spotify_set_volume", {"percent": 5}, callers=callers))
    assert words(reply)["ok"] is False
    assert servers.music.heard == []


def test_a_sign_in_of_a_computer_is_not_finished_as_another_account(servers: Pair) -> None:
    side = servers.side

    def send(step: Step) -> str:
        return _keep(side, "", side.send(step(side)).decode())

    send(ask(CONNECT, {}))
    opened = send(get("/spotify/cli?ticket={ticket}", "owner"))
    assert opened.startswith("HTTP/1.1 409 ")
    assert "signed in to Jarvis with another account" in opened
    send(ask(CONNECT, {}))
    assert " 303 " in send(get("/spotify/cli?ticket={ticket}"))

    back = send(get(BACK, "owner", cookies=COOKIE))

    assert back.startswith("HTTP/1.1 409 ")
    assert "signed in to Jarvis with another account" in back
    assert servers.music.heard == []
    assert not file_of(side).exists()
    assert not file_of(side, "owner").exists()
    assert "You can close this tab" not in send(get(BACK, cookies=COOKIE)), "it works once"
    assert not file_of(side).exists()
    send(ask(CONNECT, {}))
    send(get("/spotify/cli?ticket={ticket}", "tester"))
    assert "You can close this tab" in send(get(BACK, "tester", cookies=COOKIE))


def test_the_page_links_the_account_of_whoever_is_signed_in(servers: Pair) -> None:
    cookie = "__Host-jarvis-spotify={flow}"
    back = "/spotify/callback?code=a+code&state={flow}"
    for who in ("", "second", "gone"):
        servers.same(f"start as {who}", get("/spotify/start", who))
        servers.same(f"back as {who}", get("/spotify/callback?code=a&state=b", who))
    servers.same("start", get("/spotify/start", "tester"))
    servers.same("another account", get(back, "owner", cookies=cookie))
    servers.same("start", get("/spotify/start", "tester"))
    servers.same("another browser", get(back, "tester"))
    assert "spotify=connected" in servers.same("back", get(back, "tester", cookies=cookie))
    assert '"linked": true' in servers.same("status", ask(STATUS))
    assert "spotify=failed" in servers.same("back again", get(back, "tester", cookies=cookie))
    servers.same("start", get("/spotify/start", "tester"))
    servers.music.grants.append(httpx.Response(500))
    assert "spotify=failed" in servers.same("down", get(back, "tester", cookies=cookie))
    assert " 200 " in servers.same("leave", post("/spotify/disconnect", {}, "tester"))
    assert not file_of(servers.side).exists()
    servers.same("leave as nobody", post("/spotify/disconnect", {}))
    side = servers.side
    (side.site.root / maintenance.FILE).touch()
    servers.same("start while it is closed", get("/spotify/start", "tester"))
    servers.same("leave while it is closed", post("/spotify/disconnect", {}, "tester"))
    servers.same("a computer while it is closed", ask(STATUS))


def test_who_disconnects_has_no_request_that_goes_on_with_the_login(
    servers: Pair, tmp_path: Path
) -> None:
    servers.link()
    side = servers.side
    worker = Working(Workspaces(tmp_path / "files"))
    side.site.chat.sandbox = cast("EngineSandbox", worker)
    served = Served(side, worker)
    chats: list[str] = []
    for who, words, request in (("tester", "Play it.", "a"), ("owner", "Will it rain?", "b")):
        side.site.terms().accept(side.kept[f"{who} profile"], TERMS_VERSION)
        chats.append(served.send(words, request, who=who))
    served.works_on("Play it.")
    assert b" 200 " in side.send(post("/spotify/disconnect", {}, "tester")(side))[:20]
    # The owner's was in line behind it, and is answered.
    served.end("Will it rain?")
    assert wait_until(lambda: not side.is_busy())
    assert served.said(chats[1], "owner") == ["Will it rain?", "Done."]
    assert "Done." not in served.said(chats[0])


def test_a_login_being_renewed_is_saved_before_the_program_ends(servers: Pair) -> None:
    servers.link(expires_at=0)
    asked, go_on = threading.Event(), threading.Event()

    def slowly() -> None:
        asked.set()
        go_on.wait(10)

    side = servers.side
    servers.music.renews = slowly
    with socket.create_connection(("127.0.0.1", side.port), timeout=5) as client:
        client.sendall(act("spotify_pause")(side).encode())
        assert asked.wait(5)
    ends = threading.Thread(target=side.server.shutdown)
    ends.start()
    ends.join(3)  # past the time for the last answers, and its client is gone
    go_on.set()
    ends.join(10)
    assert wait_until(lambda: json.loads(file_of(side).read_text())["refresh_token"] == "newer")


def test_the_words_of_a_link_hold_its_own_address_alone(servers: Pair) -> None:
    url = words(servers.same("connect", ask(CONNECT, {})))["url"]
    assert url.startswith(f"{SITE}/spotify/cli?ticket=")
    asked = parse_qs(leads_to(servers.same("open", get("/spotify/cli?ticket={ticket}"))).query)
    assert asked["redirect_uri"] == [f"{SITE}/spotify/callback"]
    assert asked["client_id"] == ["a client"]
