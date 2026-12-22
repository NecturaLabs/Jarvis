"""What an account shared once it may not use Jarvis Web any more (ADR 0061)."""

import hashlib
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

import pytest
from front_files import files_of, lend
from front_program import needs_program
from front_sides import OWNER, TESTER, Side, get, post, serving

from jarvis_host.webchat.auth import Identity

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

ARTIFACT, LISTED = "artifacts/notes/open.md", "artifacts/notes/listed.md"
WHO = ("owner", "tester", "discord")


@pytest.fixture(params=["python", pytest.param("rust", marks=needs_program)])
def side(request: pytest.FixtureRequest, tmp_path: Path) -> Generator[Side]:
    with serving(tmp_path / "state", rust=request.param == "rust") as server:
        lend(server, tmp_path / "files")
        for who in WHO:
            _share(server, who)
        yield server


def _share(side: Side, who: str) -> None:
    profile, folder = side.kept[f"{who} profile"], files_of(side, who)
    (folder / ARTIFACT).parent.mkdir(parents=True)
    listed = [{"provider": "google", "target": "guest@example.com"}]
    for path, mode in ((ARTIFACT, "public"), (LISTED, "whitelist")):
        (folder / path).write_text(f"of {who}")
        shared = {"path": path, "mode": mode, "whitelist": listed}
        assert _status(side, post("/api/artifacts/share", shared, who)(side)) == 200
        share = side.site.artifact_store().get_by_path(profile, path)
        assert share is not None
        side.kept[f"{who} {mode}"] = share.id
    site = side.site.site_store().create(
        profile=profile,
        rel="web",
        title="Web",
        visibility="public",
        files={"index.html": b"<h1>A site</h1>", "about.html": b"<h1>About</h1>"},
    )
    side.kept[f"{who} site"] = site.site_id


def _status(side: Side, request: str) -> int:
    return int(side.send(request).split()[1])


def _links(who: str) -> dict[str, int]:
    """Every address of what `who` shared, and how a stranger is answered while it is there."""
    return {
        f"/a/{{{who} public}}": 200,
        f"/api/shared/artifact?id={{{who} public}}": 200,
        f"/a/{{{who} whitelist}}": 403,  # the page to sign in on
        f"/api/shared/artifact?id={{{who} whitelist}}": 403,
        f"/artifact-auth/google/start?artifact={{{who} whitelist}}": 303,
        f"/artifact-auth/discord/start?artifact={{{who} whitelist}}": 303,
        f"/sites/{{{who} site}}": 301,
        f"/sites/{{{who} site}}/": 200,
        f"/sites/{{{who} site}}/about.html": 200,
    }


def _is_there(side: Side, who: str) -> bool:
    """Whether all that `who` shared is shown. If not, it is as if it had never been."""
    found = {path: side.send(get(path)(side)) for path in _links(who)}
    if {path: int(reply.split()[1]) for path, reply in found.items()} == _links(who):
        assert all(b"\r\nCache-Control: no-store" in reply for reply in found.values())
        return True
    for path, reply in found.items():
        start, _, end = path.partition("{")
        nothing = f"{start}{'x' * (32 if 'site' in start else 24)}{end.partition('}')[2]}"
        assert _undated(reply) == _undated(side.send(get(nothing)(side))), path
        assert reply.split()[1] == b"404"
    return False


def _undated(reply: bytes) -> list[bytes]:
    return [line for line in reply.split(b"\r\n") if not line.startswith(b"Date: ")]


def _by_the_owner(side: Side) -> None:
    account = {"provider": "google", "account": TESTER}
    assert _status(side, post("/api/access/revoke", account, "owner")(side)) == 200


REMOVED: dict[str, tuple[str, Callable[[Side], None]]] = {
    "on the page": ("tester", _by_the_owner),
    "--revoke-google": ("tester", lambda side: side.store.allow(TESTER, permitted=False)),
    "--revoke": ("discord", lambda side: side.store.allow_discord("77", permitted=False)),
}


@pytest.mark.parametrize("way", REMOVED)
def test_what_a_removed_account_shared_is_gone_until_it_is_approved_again(
    side: Side, way: str
) -> None:
    who, remove = REMOVED[way]
    assert all(_is_there(side, name) for name in WHO)
    remove(side)
    assert {name: _is_there(side, name) for name in WHO} == {name: name != who for name in WHO}
    if who == "discord":
        side.store.allow_discord("77", permitted=True)
    else:
        side.store.allow(TESTER, permitted=True)
    assert all(_is_there(side, name) for name in WHO)


def test_an_account_with_two_sign_ins_shares_until_neither_may_enter(side: Side) -> None:
    session = side.store.session(side.kept["tester"])
    assert session is not None
    key = _key(side.kept["tester"])
    assert side.store.link(key, Identity("88", "Tester too", email="too@example.test"))
    side.store.allow_discord("88", permitted=True)
    side.store.allow(TESTER, permitted=False)
    assert _is_there(side, "tester")
    side.store.allow_discord("88", permitted=False)
    side.store.allow("too@example.test", permitted=False)
    assert not _is_there(side, "tester")


def _key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def test_what_a_deleted_profile_shared_is_gone(side: Side) -> None:
    with closing(sqlite3.connect(side.store.file)) as db, db:
        profile = (side.kept["tester profile"],)
        db.execute(
            "DELETE FROM email_session WHERE principal IN "
            "(SELECT principal FROM email_account WHERE profile = ?)",
            profile,
        )
        db.execute("DELETE FROM email_account WHERE profile = ?", profile)
    assert {name: _is_there(side, name) for name in WHO} == {
        "owner": True,
        "tester": False,
        "discord": True,
    }


def test_the_owners_pages_stay_whatever_is_revoked(side: Side) -> None:
    _by_the_owner(side)
    account = {"provider": "google", "account": OWNER}
    assert _status(side, post("/api/access/revoke", account, "owner")(side)) == 400
    assert _is_there(side, "owner")
