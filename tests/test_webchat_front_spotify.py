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

import front_sides
import httpx
import pytest
from front_chats import Served, Working
from front_files import Workspaces
from front_program import needs_program
from front_sides import SITE, TESTER, Side, alike, both, get, kept_files, post, remember, serving
from test_spotify_ops import GLASS_HARBOR, LOW_TIDE, NIGHT_FERRY, FakeSpotify
from test_webchat_front_gateway import ask, sign_in
from waiting import wait_until

from jarvis.config_tools import ToolsConfig
from jarvis.secretfile import write_private_json
from jarvis_host.spotify import api, auth
from jarvis_host.webchat import maintenance
from jarvis_host.webchat.profile import spotify_path
from jarvis_host.webchat.terms import TERMS_VERSION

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
    """A Spotify with its token service, and what one of the servers sent it."""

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
        self.of: dict[str, Music] = {}
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def _handle(self) -> None:
        assert isinstance(self.server, _Service)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        side = "python" if "httpx" in str(self.headers["User-Agent"]) else "rust"
        url = f"https://api.spotify.com{self.path}"
        asked = httpx.Request(self.command, url, headers=dict(self.headers.items()), content=body)
        said = self.server.of[side].answer(asked)
        self.send_response(said.status_code)
        for name, value in said.headers.items():
            if name.lower() != "content-length":
                self.send_header(name, value)
        if said.status_code != 204:
            self.send_header("Content-Length", str(len(said.content)))
        self.send_header("Connection", "close")  # Python's client would leave it open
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
    """Both servers with their Spotify, the Python one first."""

    sides: tuple[Side, Side]
    music: tuple[Music, Music]

    def link(self, **changed: object) -> None:
        """Give the tester's account a login."""
        for side in self.sides:
            write_private_json(file_of(side), LOGIN | changed)

    def each(self, change: Callable[[Music], None]) -> None:
        for music in self.music:
            change(music)

    def same(self, name: str, step: Step) -> str:
        """Send a step to both, and return the Rust side's answer once the two are the same."""
        replies = [side.send(step(side)).decode() for side in self.sides]
        plain = [re.sub(r"ticket=[\w-]{43}", "TICKET", alike(reply)) for reply in replies]
        assert plain[1] == plain[0], name
        for side, reply in zip(self.sides, replies, strict=True):
            _keep(side, name, reply)
        assert self.music[1].heard == self.music[0].heard, name
        kept = [
            {
                file: words
                for file, words in kept_files(side.site.root).items()
                if "spotify" in file or file.endswith(" flow")
            }
            for side in self.sides
        ]
        assert _apart(kept[1], self.sides[1]) == _apart(kept[0], self.sides[0]), name
        return replies[1]


def _keep(side: Side, name: str, reply: str) -> str:
    """Keep what a browser would keep of a reply, and return it."""
    remember(side, name, reply)
    if found := re.search(r"ticket=([\w-]{43})", reply):
        side.kept["ticket"] = found[1]
    if found := re.search(r"jarvis-spotify=([\w-]{43})", reply):
        side.kept["flow"] = found[1]
    return reply


def _apart(kept: dict[str, str], side: Side) -> dict[str, str]:
    """Take out the accounts' names and when a login ends, to the minute."""
    for file, held in kept.items():
        if file.endswith("spotify-token.json"):  # its keys are in no order
            mode, _, login = held.partition(" ")
            kept[file] = f"{mode} {json.dumps(json.loads(login), sort_keys=True)}"
    words = re.sub(r"\b([0-9a-f]{64}:)?[\w-]{86}(?=')", "BOUND", json.dumps(kept))
    for name, profile in side.kept.items():
        if name.endswith("profile"):
            words = words.replace(profile, name)
    near = re.sub(r"\b1[78]\d{8}(\.\d+)?\b", lambda found: str(round(float(found[0]), -2)), words)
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
    """Two servers whose accounts can link Spotify."""
    with both(tmp_path, spotify=f"127.0.0.1:{spotify.server_address[1]}") as sides:
        spotify.of = {"python": Music(), "rust": Music()}
        for side in sides:
            for who in ("tester", "owner", "second"):
                sign_in(side, who)
        sides[1].handed_on.clear()
        yield Pair(sides, (spotify.of["python"], spotify.of["rust"]))


def act(op: object, args: object = None, *, who: str = "tester", **more: object) -> Step:
    body = {"op": op} | ({} if args is None else {"args": args}) | more
    return ask(ACTION, body, who)


def words(reply: str) -> dict[str, Any]:
    return json.loads(reply.partition("\r\n\r\n")[2])


def test_a_computer_does_what_it_does_beside_the_python_server(servers: Pair) -> None:
    handed_on = servers.sides[1].handed_on

    def stock(music: Music) -> None:
        spotify = music.spotify
        spotify.search = {"track": [LOW_TIDE, NIGHT_FERRY], "artist": [GLASS_HARBOR]}
        spotify.top_artists = [{"name": "Glass Harbor", "uri": "spotify:artist:glassharbor"}]
        spotify.playlists = [PLAYLIST]
        spotify.saved = [LOW_TIDE]

    servers.each(stock)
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
    assert not file_of(servers.sides[1]).exists()
    assert " 200 " in servers.same("disconnect again", ask(DISCONNECT, {}))
    assert " 401 " in servers.same("nobody", ask(STATUS, bearer="Bearer no"))
    assert " 403 " in servers.same("without the terms", ask(STATUS, who="second"))
    assert handed_on == []


def test_a_call_that_is_no_plain_object_or_too_large_is_refused_alike(servers: Pair) -> None:
    servers.link()
    for name, body in {
        "no JSON": "{",
        "a list": "[]",
        "too large": json.dumps({"op": "spotify_pause", "more": "a" * 33_000}),
        "as large as it may be": json.dumps({"op": "spotify_pause"}).ljust(32_768),
    }.items():
        servers.same(name, ask(ACTION, body))
    rust = servers.sides[1]
    heard = len(servers.music[1].heard)
    none = ask(ACTION, '{"op": "spotify_pause", "args": NaN}')  # only Python reads that at all
    assert words(rust.send(none(rust)).decode()) == {"error": "Invalid request."}
    assert len(servers.music[1].heard) == heard


def test_what_spotify_refuses_is_told_alike_and_a_limit_holds(servers: Pair) -> None:
    servers.link()

    def refuses(path: str, *answers: tuple[int, object, dict[str, str]]) -> None:
        for music in servers.music:
            made = [httpx.Response(code, json=body, headers=more) for code, body, more in answers]
            music.spotify.script("PUT", path, *made)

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
    servers.each(
        lambda music: music.grants.append(httpx.Response(400, json={"error": "invalid_grant"}))
    )
    servers.same("one that is over", act("spotify_pause"))
    servers.link()
    refuses("/me/player/pause", (500, {}, {}))
    assert words(servers.same("unknown", act("spotify_pause")))["origin"] == "tool_status"
    refuses("/me/player/pause", (429, {}, {"Retry-After": "600"}))
    servers.same("too many", act("spotify_pause"))
    heard = len(servers.music[1].heard)
    assert words(servers.same("still too many", act("spotify_pause")))["ok"] is False
    assert len(servers.music[1].heard) == heard


def test_a_login_that_cannot_be_used_is_told_alike(servers: Pair) -> None:
    for change in (
        lambda file: file.write_text("{}"),
        lambda file: file.chmod(0o644),
        lambda file: (file.unlink(), file.symlink_to(file.with_name("elsewhere"))),
    ):
        servers.link()
        for side in servers.sides:
            change(file_of(side))
        servers.same("status", ask(STATUS))
        servers.same("pause", act("spotify_pause"))
        for side in servers.sides:
            file_of(side).unlink()
    for side in servers.sides:  # a folder that leads to another account's
        folder = file_of(side).parent
        for file in folder.iterdir():
            file.unlink()
        folder.rmdir()
        folder.symlink_to(file_of(side, "owner").parent)
        write_private_json(file_of(side, "owner"), LOGIN)
    assert '"linked": false' in servers.same("status of a linked folder", ask(STATUS))
    assert " 428 " in servers.same("a linked folder", act("spotify_pause"))
    assert " 500 " in servers.same("disconnect", ask(DISCONNECT, {}))
    assert file_of(servers.sides[1], "owner").exists()


def leads_to(answer: str) -> SplitResult:
    """Return the address that an answer sends the browser to."""
    found = re.search(r"Location: (\S+)", answer)
    assert found is not None
    return urlsplit(found[1])


def test_a_computer_links_an_account_through_a_browser(servers: Pair) -> None:
    handed_on = servers.sides[1].handed_on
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
        servers.each(lambda m, a=answer: m.grants.append(httpx.Response(a[0], json=a[1])))
        assert " 400 " in servers.same(name, get(back, cookies=cookie))
    servers.same("connect", ask(CONNECT, {}))
    servers.same("open", get("/spotify/cli?ticket={ticket}"))
    for side in servers.sides:
        file_of(side).unlink()
        side.store.revoke_entry("google", TESTER)
    assert " 400 " in servers.same("revoked meanwhile", get(back, cookies=cookie))
    assert not any(file_of(side).exists() for side in servers.sides)
    assert handed_on == []


type How = Literal["page", "computer"]
HOW: list[How] = ["page", "computer"]
COOKIE = "__Host-jarvis-spotify={flow}"
BACK = "/spotify/callback?code=a+code&state={flow}"


@pytest.mark.parametrize("how", HOW)
def test_the_challenge_is_that_of_the_verifier(servers: Pair, how: How) -> None:
    """The comparison hides both, as they are random."""
    for side, music in zip(servers.sides, servers.music, strict=True):
        forms: list[dict[str, list[str]]] = []

        def answer(
            request: httpx.Request,
            forms: list[dict[str, list[str]]] = forms,
            of: Callable[[httpx.Request], httpx.Response] = music.answer,
        ) -> httpx.Response:
            forms.append(parse_qs(request.content.decode()))
            return of(request)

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
    """Begin a sign-in at Spotify on both servers, and return the way back from there."""
    if how == "page":
        servers.same("start", get("/spotify/start", "tester"))
        return get(BACK, "tester", cookies=COOKIE)
    servers.same("connect", ask(CONNECT, {}))
    servers.same("open", get("/spotify/cli?ticket={ticket}"))
    return get(BACK, cookies=COOKIE)


def _meanwhile(servers: Pair, change: Callable[[Side], object]) -> None:
    """Have `change` happen while Spotify works out its next answer about a login."""
    for side, music in zip(servers.sides, servers.music, strict=True):
        music.renews = partial(change, side)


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
    replies = [alike(side.send(back(side)).decode()) for side in servers.sides]
    for leave in leaves:
        leave.join(5)

    assert replies[1] == replies[0]
    assert _refused(replies[1])
    assert waited == [True, True]
    assert said[1] == said[0]
    assert '"disconnected": true' in said[1]
    assert not any(file_of(side).exists() for side in servers.sides)
    assert servers.sides[1].handed_on == []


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

    for side in servers.sides:
        assert _profile(side).exists() == (not deleted)
        assert deleted or json.loads(file_of(side).read_text()) == LOGIN
    assert servers.sides[1].handed_on == []


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("when", ["before", "during"])
def test_a_paused_account_gets_no_login(servers: Pair, how: How, when: str) -> None:
    def pause(side: Side) -> None:
        who = side.kept["tester profile"]
        side.site.usage_store().pause(who, paused=True, actor="owner")

    servers.link()
    back = _begin(servers, how)
    if when == "before":
        for side in servers.sides:
            pause(side)
    else:
        _meanwhile(servers, pause)

    assert _refused(servers.same("back", back))

    assert [len(music.heard) for music in servers.music] == [when == "during"] * 2
    assert all(json.loads(file_of(side).read_text()) == LOGIN for side in servers.sides)
    assert servers.sides[1].handed_on == []


def test_an_account_has_three_requests_under_way_and_can_still_disconnect(servers: Pair) -> None:
    servers.link(expires_at=0)
    rust = servers.sides[1]
    write_private_json(file_of(rust, "owner"), LOGIN)
    go_on = threading.Event()
    servers.music[1].renews = lambda: go_on.wait(10)
    replies, left = list[str](), list[str]()

    def pause(into: list[str], step: Step) -> threading.Thread:
        one = threading.Thread(target=lambda: into.append(rust.send(step(rust)).decode()))
        one.start()
        return one

    asked = [pause(replies, act("spotify_pause")) for _ in range(5)]
    assert wait_until(lambda: len(replies) >= 2, 5)
    leaves = pause(left, ask(DISCONNECT, {}))
    others = rust.send(act("spotify_pause", who="owner")(rust)).decode()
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
    assert not file_of(rust).exists()
    servers.link()
    assert words(rust.send(act("spotify_pause")(rust)).decode())["ok"] is True


@pytest.mark.parametrize("callers", [True, 1, 0, None, "", [], "no"])
def test_what_is_not_plainly_the_accounts_own_request_is_for_the_short_list(
    servers: Pair, callers: object
) -> None:
    servers.link()
    reply = servers.same("callers", act("spotify_set_volume", {"percent": 5}, callers=callers))
    assert words(reply)["ok"] is False
    assert servers.sides[1].handed_on == []
    assert servers.music[1].heard == []


def test_a_sign_in_of_a_computer_is_not_finished_as_another_account(servers: Pair) -> None:
    rust = servers.sides[1]

    def send(step: Step) -> str:
        return _keep(rust, "", rust.send(step(rust)).decode())

    send(ask(CONNECT, {}))
    opened = send(get("/spotify/cli?ticket={ticket}", "owner"))
    assert opened.startswith("HTTP/1.1 409 ")
    assert "signed in to Jarvis with another account" in opened
    send(ask(CONNECT, {}))
    assert " 303 " in send(get("/spotify/cli?ticket={ticket}"))

    back = send(get(BACK, "owner", cookies=COOKIE))

    assert back.startswith("HTTP/1.1 409 ")
    assert "signed in to Jarvis with another account" in back
    assert servers.music[1].heard == []
    assert not file_of(rust).exists()
    assert not file_of(rust, "owner").exists()
    assert "You can close this tab" not in send(get(BACK, cookies=COOKIE)), "it works once"
    assert not file_of(rust).exists()
    send(ask(CONNECT, {}))
    send(get("/spotify/cli?ticket={ticket}", "tester"))
    assert "You can close this tab" in send(get(BACK, "tester", cookies=COOKIE))


def test_the_page_links_the_account_of_whoever_is_signed_in(servers: Pair) -> None:
    handed_on = servers.sides[1].handed_on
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
    servers.each(lambda music: music.grants.append(httpx.Response(500)))
    assert "spotify=failed" in servers.same("down", get(back, "tester", cookies=cookie))
    assert handed_on == []
    assert " 200 " in servers.same("leave", post("/spotify/disconnect", {}, "tester"))
    assert not file_of(servers.sides[1]).exists()
    servers.same("leave as nobody", post("/spotify/disconnect", {}))
    for side in servers.sides:
        (side.site.root / maintenance.FILE).touch()
    servers.same("start while it is closed", get("/spotify/start", "tester"))
    servers.same("leave while it is closed", post("/spotify/disconnect", {}, "tester"))
    servers.same("a computer while it is closed", ask(STATUS))


def test_who_disconnects_has_no_request_that_goes_on_with_the_login(
    servers: Pair, tmp_path: Path
) -> None:
    servers.link()
    for number, side in enumerate(servers.sides):
        worker = Working(Workspaces(tmp_path / f"files {number}"))
        side.site.chat.sandbox = cast("EngineSandbox", worker)
        served = Served(side, worker)
        for who, words, request in (("tester", "Play it.", "a"), ("owner", "Will it rain?", "b")):
            side.site.terms().accept(side.kept[f"{who} profile"], TERMS_VERSION)
            served.send(words, request, who=who)
        served.works_on("Play it.")
        side.handed_on.clear()
        assert b" 200 " in side.send(post("/spotify/disconnect", {}, "tester")(side))[:20]
        assert side.handed_on == []
        assert wait_until(lambda served=served: not served.is_busy())
        assert served.is_busy("owner")
        worker.closing.set()
        assert wait_until(lambda served=served: not served.is_busy("owner"))


def test_a_login_being_renewed_is_saved_before_the_program_ends(servers: Pair) -> None:
    servers.link(expires_at=0)
    asked, go_on = threading.Event(), threading.Event()

    def slowly() -> None:
        asked.set()
        go_on.wait(10)

    rust = servers.sides[1]
    servers.music[1].renews = slowly
    with socket.create_connection(("127.0.0.1", rust.port), timeout=5) as client:
        client.sendall(act("spotify_pause")(rust).encode())
        assert asked.wait(5)
    assert rust.front is not None
    ends = threading.Thread(target=rust.front.shutdown)
    ends.start()
    ends.join(3)  # past the time for the last answers, and its client is gone
    go_on.set()
    ends.join(10)
    assert wait_until(lambda: json.loads(file_of(rust).read_text())["refresh_token"] == "newer")


def test_the_words_of_a_link_hold_its_own_address_alone(servers: Pair) -> None:
    url = words(servers.same("connect", ask(CONNECT, {})))["url"]
    assert url.startswith(f"{SITE}/spotify/cli?ticket=")
    asked = parse_qs(leads_to(servers.same("open", get("/spotify/cli?ticket={ticket}"))).query)
    assert asked["redirect_uri"] == [f"{SITE}/spotify/callback"]
    assert asked["client_id"] == ["a client"]


def test_the_setting_that_keeps_spotify_in_python_holds_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spotify: _Service
) -> None:
    monkeypatch.setattr(front_sides, "ToolsConfig", lambda **_: ToolsConfig(spotify="python"))
    at = f"127.0.0.1:{spotify.server_address[1]}"
    with serving(tmp_path, rust=True, spotify=at) as side:
        sign_in(side, "tester")
        for step in (ask(STATUS), ask(CONNECT, {}), get("/spotify/start", "tester")):
            side.handed_on.clear()
            assert side.send(step(side)).startswith((b"HTTP/1.1 200 ", b"HTTP/1.1 303 "))
            assert side.handed_on
