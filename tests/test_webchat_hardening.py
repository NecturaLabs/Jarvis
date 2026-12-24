"""Security-hardening and coverage tests for webchat auth, speech, reply images, and site."""

import argparse
import base64
import contextlib
import hashlib
import importlib.util
import io
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from front_server import needs_program
from front_sides import get, serving
from PIL import Image

from jarvis import contract
from jarvis_host.webchat.reply_images import (
    MAX_ENCODED_IMAGE,
    clean_reply_image,
)

if TYPE_CHECKING:
    from types import ModuleType

    from web_accounts import Accounts


def _load_webchat_site() -> ModuleType:
    path = Path(__file__).parents[1] / "tools" / "webchat_site.py"
    spec = importlib.util.spec_from_file_location("webchat_site", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _png_bytes(size: tuple[int, int] = (16, 16)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (40, 80, 120)).save(buf, format="PNG")
    return buf.getvalue()


def _keep_flows(store: Accounts, name: str, verifier: str, count: int) -> None:
    """Put `count` sign-ins that are under way in the store."""
    expires = int(time.time()) + 600
    rows = [
        (hashlib.sha256(f"{name}-{n}".encode()).hexdigest(), f"{verifier}-{n}", expires)
        for n in range(count)
    ]
    with contextlib.closing(sqlite3.connect(store.file)) as db, db:
        db.executemany("INSERT INTO flow VALUES (?, ?, ?)", rows)


@needs_program
def test_only_so_many_sign_ins_are_under_way_and_the_oldest_goes(tmp_path: Path) -> None:
    with serving(tmp_path / "state") as side:
        most: int = contract.LIMITS["session"]["flows"]
        _keep_flows(side.store, "under-way", "verifier:", most)
        assert side.send(get("/auth/start")(side)).startswith(b"HTTP/1.1 303 ")
        with contextlib.closing(sqlite3.connect(side.store.file)) as db:
            kept = {state for (state,) in db.execute("SELECT state FROM flow")}
    assert len(kept) == most
    names = [hashlib.sha256(f"under-way-{n}".encode()).hexdigest() for n in (0, 1)]
    assert [name in kept for name in names] == [False, True]


def test_a_picture_that_cannot_be_read_is_not_kept() -> None:
    assert clean_reply_image(123, "cap") is None
    assert clean_reply_image("", "cap") is None
    assert clean_reply_image("a" * (MAX_ENCODED_IMAGE + 4), "cap") is None
    assert clean_reply_image("!!!not-base64!!!", "cap") is None
    assert clean_reply_image(base64.b64encode(b"not-a-png").decode("ascii"), "cap") is None
    corrupt_png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode("ascii")
    assert clean_reply_image(corrupt_png, "cap") is None
    valid_b64 = base64.b64encode(_png_bytes()).decode("ascii")
    pic = clean_reply_image(valid_b64, "Cat\x00meme")
    assert pic is not None
    assert pic.name == "Catmeme"


def test_webchat_site_rejects_userinfo_and_emits_hsts_and_status_favicons(tmp_path: Path) -> None:
    site_mod = _load_webchat_site()
    for bad in ("https://user@example.com", "https://Example.com", "http://example.com"):
        with pytest.raises(argparse.ArgumentTypeError):
            site_mod.origin(bad)
    assert site_mod.origin("https://chat-api.example.com") == "https://chat-api.example.com"

    out = tmp_path / "dist"
    site_mod.build("https://chat-api.example.com", out)
    headers = (out / "_headers").read_text(encoding="utf-8")
    assert "Strict-Transport-Security: max-age=86400" in headers
    assert any(p.name.startswith("mark-busy.") and p.suffix == ".svg" for p in out.iterdir())
    assert any(p.name.startswith("mark-ready.") and p.suffix == ".svg" for p in out.iterdir())


def test_the_page_never_sets_raw_html() -> None:
    ui_src = Path(__file__).parents[1] / "webchat-ui" / "src"
    for ts_file in sorted(ui_src.rglob("*.ts*")):
        text = ts_file.read_text(encoding="utf-8")
        assert "dangerouslySetInnerHTML" not in text, f"raw HTML injection found in {ts_file}"
        assert ".innerHTML" not in text, f"innerHTML assignment found in {ts_file}"
