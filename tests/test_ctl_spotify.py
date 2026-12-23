"""`jarvisctl spotify-login` by Rust and by Python: the whole sign-in, with a made-up Spotify.

Each login runs in a network namespace that `spotify_stage.py` fills, so that the real programs
speak TLS to accounts.spotify.com and never leave this PC. Needs `JARVIS_CTL_PROGRAM` and `bwrap`.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from ctl_cases import (
    NAMED,
    ask_program,
    environment,
    keep_file,
    pytestmark,
    state,
    tree_of,
    without_a_library,
)

from jarvis import contract, paths
from jarvis.secretfile import write_private_json
from jarvis_host.spotify.auth import PLAYLIST_CHANGE_SCOPES, SCOPES

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["environment", "pytestmark", "state"]

PORT = 8765
CALLBACK = f"http://127.0.0.1:{PORT}/callback"
SETTINGS = f'schema_version = 4\n[spotify]\nclient_id = "the-client"\nredirect_port = {PORT}\n'
SAID: dict[str, str] = contract.SPOTIFY["said"]["sign_in"]
LOGIN: dict[str, str] = contract.SPOTIFY["said"]["login"]
GOOD: dict[str, object] = {
    "access_token": "acc-secret",
    "refresh_token": "ref-secret",
    "expires_in": 3600,
    "scope": "a b",
    "token_type": "Bearer",
}
GRANT: dict[str, Any] = {"status": 200, "json": GOOD}
OLDER: dict[str, object] = {
    "access_token": "acc-0",
    "refresh_token": "ref-0",
    "expires_at": 0.0,
    "scope": "a",
}
RIGHT = {"get": "/callback?code=code-secret&state=STATE"}
CONNECTED, FAILED = [200, SAID["page_done"]], [400, SAID["page_failed"]]
# Python's command, trusting the test's authority. The program finds that one in its environment.
PYTHON = (
    "import sys, certifi; certifi.where = lambda: sys.argv[1]; "
    "from jarvis_host.cli.start import main; sys.exit(main(sys.argv[2:]))"
)


type Signer = tuple[x509.Name, ec.EllipticCurvePrivateKey]


def _certificate(name: str, by: Signer | None = None) -> tuple[bytes, Signer]:
    """Return a certificate by an authority, or without one that of a new authority."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer, signs = by or (subject, key)
    now = dt.datetime.now(dt.UTC)
    usage = dict.fromkeys(
        (
            "content_commitment", "key_encipherment", "data_encipherment", "key_agreement",
            "encipher_only", "decipher_only",
        ),
        False,
    )  # fmt: skip
    its, issuers = key.public_key(), signs.public_key()
    made = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(its)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(hours=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=by is None, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=by is None, crl_sign=by is None, **usage
            ),
            critical=True,
        )
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuers), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(its), critical=False)
        .sign(signs, hashes.SHA256())
    )
    return made.public_bytes(serialization.Encoding.PEM), (subject, key)


@dataclass
class Login:
    """What came of one command."""

    stdout: str
    stderr: str
    code: int
    told: list[list[Any]]
    asked: list[dict[str, str]]
    lines: list[str]
    renewed: list[str]
    seen: list[str]
    opened: list[str]
    file: dict[str, Any] | None
    left: list[str]
    page: dict[str, str] = field(default_factory=dict[str, str])


@dataclass
class Stage:
    """Runs a login in a network of its own."""

    folder: Path
    environment: Path
    bwrap: Path
    opened: Path

    def __post_init__(self) -> None:
        """Make the certificates: of Spotify, and of the authority both programs trust."""
        authority, signer = _certificate("the test's authority")
        spotify, (_, own) = _certificate("accounts.spotify.com", signer)
        packages = self.environment / "lib" / "python3.14" / "site-packages"
        (packages / "certifi").mkdir()
        (packages / "certifi" / "cacert.pem").write_bytes(authority)
        self.authorities = packages / "certifi" / "cacert.pem"
        self.certificate = self.folder / "spotify.pem"
        self.certificate.write_bytes(
            spotify
            + own.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        (self.folder / "hosts").write_text("127.0.0.1 accounts.spotify.com\n", encoding="ascii")
        (self.folder / "nsswitch").write_text("hosts: files\npasswd: files\n", encoding="ascii")

    def command(self, language: str, *words: str) -> list[str]:
        if language == "rust":
            return [NAMED, "command", str(self.environment), "spotify-login", *words]
        return [sys.executable, "-c", PYTHON, str(self.authorities), "spotify-login", *words]

    def __call__(
        self,
        language: str,
        *steps: dict[str, Any],
        words: tuple[str, ...] = (),
        grants: tuple[dict[str, Any], ...] = (GRANT,),
        **more: object,
    ) -> Login:
        """Sign in with these steps in the place of the user and of everybody else on the PC."""
        token = paths.live_state_dir() / "spotify-token.json"
        plan = {
            "command": self.command(language, *words),
            "steps": steps,
            "grants": grants,
            "port": PORT,
            "token": str(token),
            "certificate": str(self.certificate),
            "authorities": str(self.authorities),
            "env": {"PYTHONUNBUFFERED": "1"},
        } | more
        self.opened.unlink(missing_ok=True)
        inside = [
            str(self.bwrap),
            *("--dev-bind", "/", "/", "--proc", "/proc", "--tmpfs", "/run"),
            *("--ro-bind", str(self.folder / "hosts"), "/etc/hosts"),
            *("--ro-bind", str(self.folder / "nsswitch"), "/etc/nsswitch.conf"),
            *("--unshare-user", "--unshare-net", "--unshare-pid", "--die-with-parent"),
            *("--cap-add", "CAP_NET_BIND_SERVICE", "--"),
        ]
        stage = str(Path(__file__).with_name("spotify_stage.py"))
        done = subprocess.run(
            [*inside, sys.executable, stage],
            input=json.dumps(plan),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert done.returncode == 0, done.stderr
        seen = json.loads(done.stdout)
        opened = self.opened.read_text("utf-8").splitlines() if self.opened.exists() else []
        found = json.loads(token.read_text("utf-8")) if token.exists() else None
        left = sorted(path.name for path in token.parent.glob("*") if path != token)
        login = Login(**seen, opened=opened, file=found, left=left)
        login.stderr = without_a_library(login.stderr)
        if link := re.search(r"https://\S+", login.stdout):
            query = parse_qs(urlsplit(link[0]).query, strict_parsing=True)
            login.page = {name: value for name, (value,) in query.items()}
        if token.exists():
            assert stat.S_IMODE(token.lstat().st_mode) == 0o600
        assert "panicked" not in login.stderr
        return login


@pytest.fixture
def stage(
    tmp_path: Path,
    environment: Path,
    state: Path,
    stub_program: Callable[..., Path],
) -> Stage:
    del state
    bwrap = shutil.which("bwrap", path="/usr/bin:/bin")
    inside = [bwrap or "false", "--unshare-user", "--unshare-net", "--dev-bind", "/", "/", "true"]
    tried = subprocess.run(inside, capture_output=True, check=False, timeout=20)
    if tried.returncode:
        if os.environ.get("JARVIS_NEEDS_SANDBOX"):
            pytest.fail(f"no network of a test's own here: {tried.stderr.decode()}")
        pytest.skip("needs bwrap, and a system that lets it make a network of a test's own")
    keep_file(paths.config_dir() / "config.toml", SETTINGS)
    opened = tmp_path / "opened"
    stub_program("xdg-open", script=f'printf "%s\\n" "$@" >>"{opened}"')
    return Stage(tmp_path, environment, Path(str(bwrap)), opened)


def _plain(login: Login) -> dict[str, Any]:
    """What both languages must do alike: without what is drawn by lot, which is checked here."""
    if login.page:
        digest = (
            hashlib.sha256(login.asked[0]["code_verifier"].encode()).digest()
            if login.asked
            else b""
        )
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        assert not login.asked or login.page["code_challenge"] == challenge
        assert len(login.page["state"]) >= 32
    text = login.stdout
    for name in ("state", "code_challenge"):
        text = text.replace(login.page.get(name, name), f"<{name}>")
    now = time.time()
    file = dict(login.file) if login.file else None
    if file and "authorized_at" in file:
        assert now - 60 < file.pop("authorized_at") <= now
        assert now + 3500 < file.pop("expires_at") <= now + 3600
    return {
        "stdout": text,
        "stderr": login.stderr,
        "code": login.code,
        "told": login.told,
        "asked": [{**form, "code_verifier": len(form["code_verifier"])} for form in login.asked],
        "lines": login.lines,
        "page": {**login.page, "state": "", "code_challenge": ""},
        "opened": [len(login.opened), login.opened == re.findall(r"https://\S+", login.stdout)],
        "file": file,
        "left": login.left,
    }


BEFORE_THE_RIGHT_ONE: list[dict[str, Any]] = [
    {"get": target}
    for target in (
        "/callback?code=stolen&state=wrong",
        "/callback?code=stolen",
        "/callback?code=stolen&state=",
        "/callback?code=stolen&state=STATEx",
        "/callback?code=stolen&state=%C3%A9%FF",
        "/callback?code=stolen&state=wrong&state=STATE",
        "/callback?error=access_denied&state=wrong",
        "/callback?error=access_denied",
        "/callback?state=STATE",
        "/callback?code=&state=STATE",
        "/callback",
        "/elsewhere?code=stolen&state=STATE",
        "/callback/?code=stolen&state=STATE",
        "/",
    )
]


@dataclass(frozen=True)
class Case:
    """What a sign-in goes through, and whether it ends with a login."""

    about: str
    steps: tuple[dict[str, Any], ...] = (RIGHT,)
    words: tuple[str, ...] = ()
    settings: str = ""
    works: bool = True


CASES = [
    Case("done"),
    Case("no browser wanted", words=("--no-browser",)),
    Case("playlists", settings="playlist_changes = true\n"),
    Case("others first", (*BEFORE_THE_RIGHT_ONE, RIGHT)),
    Case(
        "a code with every letter",
        ({"get": "/callback?state=STATE&code=a%2Bb%26c%3Dd+e&state=x&code=f&error="},),
    ),
    Case("refused", ({"get": "/callback?error=access_denied&state=STATE"},), works=False),
    Case(
        "refused with a code",
        ({"get": "/callback?error=access_denied&code=c&state=STATE"},),
        works=False,
    ),
    Case(
        "an error with words of its own",
        ({"get": "/callback?error=%1B%5B31mrun+rm&state=STATE"},),
        works=False,
    ),
]


@pytest.mark.parametrize("older", [None, OLDER], ids=["first", "again"])
@pytest.mark.parametrize("case", CASES, ids=[case.about for case in CASES])
def test_both_languages_sign_in_alike(
    stage: Stage, case: Case, older: dict[str, object] | None
) -> None:
    keep_file(paths.config_dir() / "config.toml", SETTINGS + case.settings)
    token = paths.live_state_dir() / "spotify-token.json"
    done: dict[str, dict[str, Any]] = {}
    for language in ("python", "rust"):
        for path in paths.live_state_dir().iterdir():
            path.unlink()
        if older:
            write_private_json(token, older)

        login = stage(language, *case.steps, words=case.words)

        done[language] = _plain(login)

    rust = done["rust"]
    assert rust == done["python"]
    assert rust["opened"] == ([0, False] if case.words else [1, True])
    if case.works:
        assert (rust["code"], rust["told"][-1]) == (0, CONNECTED)
        assert rust["file"] == {
            name: GOOD[name] for name in ("access_token", "refresh_token", "scope")
        }
        assert rust["asked"][0]["redirect_uri"] == CALLBACK
        assert rust["lines"] == ["accounts.spotify.com /api/token"]
        wanted = SCOPES + PLAYLIST_CHANGE_SCOPES if case.settings else SCOPES
        assert rust["page"]["scope"] == " ".join(wanted)
    else:
        assert (rust["code"], rust["told"], rust["asked"], rust["file"]) == (1, [FAILED], [], older)


@pytest.mark.parametrize(
    ("grant", "why"),
    [
        ({"status": 503, "text": "code-secret"}, "down"),
        ({"breaks": True}, "down"),
        ({"status": 400, "json": {"error": "invalid_grant"}}, "refused_why"),
        ({"status": 400, "text": "code-secret was used"}, "refused"),
        ({"status": 302, "text": "", "headers": {"Location": "https://127.0.0.1/"}}, "refused"),
        ({"status": 200, "text": "<html>acc-secret"}, "unusable"),
        ({"status": 200, "json": GOOD | {"access_token": 7}}, "unusable"),
        ({"status": 200, "json": GOOD | {"refresh_token": None}}, "no_refresh"),
    ],
)
def test_a_code_that_brings_no_login_leaves_the_older_one(
    stage: Stage, grant: dict[str, Any], why: str
) -> None:
    """Python tells the browser that it is connected before it knows. The program tells it after."""
    write_private_json(paths.live_state_dir() / "spotify-token.json", OLDER)

    python, rust = (stage(language, RIGHT, grants=(grant,)) for language in ("python", "rust"))

    said = LOGIN[why].partition("{")[0]
    assert rust.stderr.startswith(f"jarvis: Spotify login failed: {said}")
    assert (rust.stderr, rust.code) == (python.stderr, 1)
    assert (rust.told, python.told) == ([FAILED], [CONNECTED])
    assert rust.file == python.file == OLDER
    assert len(rust.asked) == len(python.asked) == 1  # a code is never sent again
    _nothing_secret(rust)


def _nothing_secret(login: Login) -> None:
    """No code, token or verifier is where anybody can read it."""
    verifiers = [form["code_verifier"] for form in login.asked]
    assert login.seen, "the list of programs was looked at"
    places = [login.stdout, login.stderr, *login.seen, *login.opened]
    for secret in ("code-secret", "acc-secret", "ref-secret", "acc-0", "ref-0", *verifiers):
        assert not [place for place in places if secret in place]


def test_nothing_secret_is_shown_and_nothing_is_left(stage: Stage) -> None:
    login = stage("rust", RIGHT)

    assert login.code == 0
    _nothing_secret(login)
    assert login.left == ["spotify-token.json.lock"]
    everything = [paths.live_state_dir(), paths.config_dir(), Path(os.environ["XDG_CACHE_HOME"])]
    told = "".join(text for folder in everything for text in tree_of(folder).values())
    assert told.count("acc-secret") == told.count("ref-secret") == 1
    assert "code-secret" not in told


def test_only_the_first_right_answer_counts(stage: Stage) -> None:
    held = ({**GRANT, "held": True},)

    login = stage(
        "rust",
        {"connect": 1},  # connected before the port was closed
        {**RIGHT, "waits": False},
        {"asked": 1},
        {"get": "/callback?code=second&state=STATE", "over": 0},
        {"get": "/callback?code=second&state=STATE"},
        {"free": True},
        grants=held,
    )

    assert login.told == [CONNECTED, FAILED, [0, "ConnectionRefusedError"]]
    assert [form["code"] for form in login.asked] == ["code-secret"]
    assert login.code == 0


@pytest.mark.parametrize(
    "others",
    [
        [{"connect": 300}],
        [{"connect": 50, "sends": "GET /callback?code=x"}],
        [{"connect": 5, "sends": "\0\x16\x03\r\n\r\n"}],
        [{"connect": 2, "sends": "GET /" + "a" * 70_000}],
        [{"get": "/callback?state=" + "a" * 60_000}],
        [{"get": "/callback?code=x&state=STATE", "as": method} for method in ("POST", "HEAD", "X")],
    ],
    ids=["idle", "half a line", "no HTTP", "endless", "long", "other methods"],
)
def test_other_programs_hold_nothing_up(stage: Stage, others: list[dict[str, Any]]) -> None:
    login = stage("rust", *others, RIGHT)

    assert (login.code, login.told[-1]) == (0, CONNECTED)
    assert [form["code"] for form in login.asked] == ["code-secret"]


def test_a_renewal_under_way_does_not_undo_the_login(stage: Stage) -> None:
    """The voice service got the lock first. Its new token comes late, and goes before the login."""
    write_private_json(paths.live_state_dir() / "spotify-token.json", OLDER)
    renewed = {"status": 200, "held": True, "json": GOOD | {"access_token": "acc-1"}}

    login = stage(
        "rust",
        {"renew": True},
        {"asked": 1},
        {**RIGHT, "waits": False},
        {"rest": 0.3},
        {"free": True},
        grants=(renewed, GRANT),
    )

    assert [form["grant_type"] for form in login.asked] == ["refresh_token", "authorization_code"]
    assert login.renewed == ["acc-1"]
    assert (login.code, login.told) == (0, [CONNECTED])
    assert login.file is not None
    assert login.file["access_token"] == "acc-secret"
    assert "authorized_at" in login.file


def test_a_renewal_after_the_login_takes_the_new_one(stage: Stage) -> None:
    """The voice service wants a token while the login is under way, and waits for it."""
    write_private_json(paths.live_state_dir() / "spotify-token.json", OLDER)

    login = stage(
        "rust",
        {**RIGHT, "waits": False},
        {"asked": 1},
        {"renew": True},
        {"rest": 0.3},
        {"free": True},
        grants=({**GRANT, "held": True},),
    )

    assert [form["grant_type"] for form in login.asked] == ["authorization_code"]
    assert (login.code, login.renewed) == (0, ["acc-secret"])


def test_an_answer_counts_only_when_its_sender_is_known(stage: Stage) -> None:
    login = stage("rust", {"leave": "/callback?code=stolen&state=STATE"}, {"rest": 0.2}, RIGHT)

    assert [form["code"] for form in login.asked] == ["code-secret"]
    assert (login.code, login.told) == (0, [CONNECTED])


def test_other_connections_leave_the_login_the_files_it_needs(stage: Stage) -> None:
    limited = ["/usr/bin/prlimit", "--nofile=560", *stage.command("rust")]

    login = stage("rust", {"connect": 1}, {"connect": 600}, {**RIGHT, "over": 0}, command=limited)

    assert (login.code, login.told) == (0, [CONNECTED])


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGKILL])
@pytest.mark.parametrize(
    "steps",
    [
        [],
        [{**RIGHT, "waits": False}, {"asked": 1}],
        [{"lock": True}, {**RIGHT, "waits": False}, {"rest": 0.2}],
    ],
    ids=["waiting", "asking Spotify", "waiting for the lock"],
)
def test_a_login_that_is_stopped_leaves_the_older_one(
    stage: Stage, steps: list[dict[str, Any]], number: signal.Signals
) -> None:
    write_private_json(paths.live_state_dir() / "spotify-token.json", OLDER)

    login = stage("rust", *steps, {"signal": number}, grants=({**GRANT, "held": True},))

    assert login.code == -number
    assert (login.file, login.stderr) == (OLDER, "")
    assert set(login.left) <= {"spotify-token.json.lock"}
    _nothing_secret(login)


def test_a_port_in_use_is_told_before_anything_is_opened(stage: Stage) -> None:
    python, rust = (stage(language, taken=True, grants=()) for language in ("python", "rust"))

    said = SAID["port_used"].format(port=PORT)
    assert rust.stderr == python.stderr == f"jarvis: Spotify login failed: {said}\n"
    assert (rust.stdout, rust.code, rust.opened) == ("", 1, [])


@pytest.mark.parametrize("kind", ["none", "not executable", "fails"])
def test_without_a_browser_the_link_is_enough(
    stage: Stage, stub_program: Callable[..., Path], kind: str
) -> None:
    opener = stub_program("xdg-open", code=3)
    if kind == "none":
        opener.unlink()
    elif kind == "not executable":
        opener.chmod(0o600)

    python, rust = (_plain(stage(language, RIGHT)) for language in ("python", "rust"))

    assert rust == python
    assert (rust["code"], rust["opened"][0]) == (0, 0)


def test_a_service_that_is_not_spotify_gets_no_code(stage: Stage) -> None:
    stage.authorities.write_bytes(_certificate("another authority")[0])

    python, rust = (stage(language, RIGHT) for language in ("python", "rust"))

    assert rust.stderr == python.stderr
    assert LOGIN["down"].partition("{")[0] in rust.stderr
    assert (rust.code, rust.asked, rust.file) == (1, [], None)


def test_a_proxy_of_the_environment_is_not_used(stage: Stage) -> None:
    proxies = dict.fromkeys(("HTTPS_PROXY", "https_proxy", "ALL_PROXY"), "http://127.0.0.1:9")

    login = stage("rust", RIGHT, env=proxies)

    assert (login.code, len(login.asked)) == (0, 1)


def test_the_sandbox_signs_in_for_live(stage: Stage) -> None:
    keep_file(paths.live_state_dir() / "profile", "sandbox\n")
    keep_file(paths.live_config_dir() / "sandbox" / "config.toml", SETTINGS)
    (paths.live_config_dir() / "config.toml").unlink()

    python = stage("python", RIGHT)
    (paths.live_state_dir() / "spotify-token.json").unlink()
    rust = stage("rust", RIGHT)

    assert _plain(rust) == _plain(python) | {"file": _plain(rust)["file"]}
    assert rust.file is not None


def test_a_login_that_cannot_be_saved_is_told(stage: Stage) -> None:
    (paths.live_state_dir() / "spotify-token.json.lock").mkdir()

    login = stage("rust", RIGHT)

    assert (login.code, login.told, login.file) == (1, [FAILED], None)
    assert "could not be saved (Is a directory" in login.stderr
    assert login.asked == []  # known before the code is spent
    _nothing_secret(login)


def test_a_state_folder_that_is_missing_is_made_for_the_user_alone(stage: Stage) -> None:
    folder = paths.live_state_dir()
    folder.rmdir()

    login = stage("rust", RIGHT)

    assert login.code == 0
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_without_a_client_id_both_say_what_to_do(
    environment: Path, state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from jarvis_host.cli import start  # ruff: ignore[import-outside-top-level] - as the program's

    del state
    trusted = environment / "lib" / "python3.14" / "site-packages" / "certifi"
    trusted.mkdir()
    got = ask_program(environment, "spotify-login")

    assert start.main(["spotify-login"]) == got.returncode == 2
    said = capsys.readouterr()
    assert (got.stdout, got.stderr) == (said.out, said.err)
    assert got.stderr == f"jarvis: {SAID['no_client_id']}\n"


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("trusted", ["", "no certificate"])
def test_nobody_signs_in_with_authorities_that_are_none(environment: Path, trusted: str) -> None:
    keep_file(paths.config_dir() / "config.toml", SETTINGS)
    folder = environment / "lib" / "python3.14" / "site-packages" / "certifi"
    folder.mkdir()
    (folder / "cacert.pem").write_text(trusted, encoding="ascii")

    done = ask_program(environment, "spotify-login", "--no-browser")

    assert (done.stdout, done.returncode) == ("", 1)
    assert "no certificate authorities" in done.stderr


@pytest.mark.usefixtures("state")
def test_without_a_list_of_pythons_those_of_the_pc_are_trusted(environment: Path) -> None:
    """The port is not free, which is found out only after the authorities were read."""
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        keep_file(
            paths.config_dir() / "config.toml",
            f'[spotify]\nclient_id = "client"\nredirect_port = {port}\n',
        )
        done = ask_program(environment, "spotify-login", "--no-browser")

    assert done.returncode == 1
    assert str(port) in done.stderr
