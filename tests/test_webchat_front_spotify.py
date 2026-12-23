"""An account's Spotify through the Rust program, beside the Python server's own.

Both ask the same small Spotify on loopback, and what it heard of them is compared, too.
"""

import json
import re
import socket
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, override
from urllib.parse import parse_qs, urlsplit

import front_sides
import httpx
import pytest
from front_program import needs_program
from front_sides import SITE, TESTER, Side, alike, both, get, kept_files, post, remember, serving
from test_spotify_ops import GLASS_HARBOR, LOW_TIDE, NIGHT_FERRY, FakeSpotify
from test_webchat_front_gateway import ask, sign_in
from waiting import wait_until

from jarvis.config_tools import ToolsConfig
from jarvis.secretfile import write_private_json
from jarvis_host.spotify import api, auth
from jarvis_host.webchat import maintenance
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.profile import spotify_path

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from front_sides import Step


pytestmark = needs_program
STATUS, CONNECT, DISCONNECT, ACTION = (
    f"/gateway/v1/spotify/{name}" for name in ("status", "connect", "disconnect", "action")
)
LOGIN: dict[str, object] = {"access_token": "a", "refresh_token": "r", "expires_at": 1e11}
PLAYLIST = {"name": "Rainy Days", "uri": "spotify:playlist:rain", "id": "rain", "tracks": {}}
HEADERS = ("Authorization", "Content-Type", "Content-Length", "Accept")


@dataclass
class Music:
    """A Spotify with its token service, and what one of the servers sent it."""

    spotify: FakeSpotify = field(default_factory=FakeSpotify)
    heard: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])
    grants: list[httpx.Response] = field(default_factory=list[httpx.Response])
    renews: Callable[[], None] = lambda: None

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
            remember(side, name, reply)
            if found := re.search(r"ticket=([\w-]{43})", reply):
                side.kept["ticket"] = found[1]
            if found := re.search(r"jarvis-spotify=([\w-]{43})", reply):
                side.kept["flow"] = found[1]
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


def act(op: object, args: object = None, **more: object) -> Step:
    body = {"op": op} | ({} if args is None else {"args": args}) | more
    return ask(ACTION, body)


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
        "no number": '{"op": "spotify_pause", "args": NaN}',
        "too large": json.dumps({"op": "spotify_pause", "more": "a" * 33_000}),
        "as large as it may be": json.dumps({"op": "spotify_pause"}).ljust(32_768),
    }.items():
        servers.same(name, ask(ACTION, body))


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


def test_a_computer_links_an_account_through_a_browser(servers: Pair) -> None:
    handed_on = servers.sides[1].handed_on
    cookie = "__Host-jarvis-spotify={flow}"
    back = "/spotify/callback?code=a+code&state={flow}"
    assert '"expires_in": 600' in servers.same("connect", ask(CONNECT, {}))
    assert "accounts.spotify.com" in servers.same("open", get("/spotify/cli?ticket={ticket}"))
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


def test_the_page_links_the_account_of_whoever_is_signed_in(
    servers: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed_on = servers.sides[1].handed_on
    stopped: list[str] = []
    monkeypatch.setattr(ChatService, "stop_profile", lambda _self, who: stopped.append(who))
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
    assert stopped == [side.kept["tester profile"] for side in servers.sides]
    servers.same("leave as nobody", post("/spotify/disconnect", {}))
    for side in servers.sides:
        (side.site.root / maintenance.FILE).touch()
    servers.same("start while it is closed", get("/spotify/start", "tester"))
    servers.same("leave while it is closed", post("/spotify/disconnect", {}, "tester"))
    servers.same("a computer while it is closed", ask(STATUS))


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
    to = servers.same("open", get("/spotify/cli?ticket={ticket}"))
    found = re.search(r"Location: (\S+)", to)
    assert found is not None
    asked = parse_qs(urlsplit(found[1]).query)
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
