"""What a search query may carry off this PC (`jarvis.web.outgoing`, #162)."""

import pytest

from jarvis.web.outgoing import refusal

# Shaped like an API key but invented; built in two parts so secret scanners don't take it for one.
FAKE_KEY = "sk-" + "proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD"
OWNER = ("Avery Quinlan", "12 March", "I build robots and fly gliders on weekends")


@pytest.mark.parametrize(
    "query",
    [
        "api key " + FAKE_KEY,
        "ghp_0123456789abcdefghijklmnopqrstuvwxyzAB leaked",
        "ghp_0123456789abcdefghij\u200bklmnopqrstuvwxyzAB split",
        "https://user:hunter2@example.com/login",
        "4111 1111 1111 1111 balance",
        "a8f5f167f44f4964e6c998dee827110c3e57b5b4f1f2a9d0 token",
    ],
)
def test_a_secret_is_refused_even_before_outside_text(query: str) -> None:
    assert "key, a token, a password or a card number" in refusal(query, mine=(), outside=False)


@pytest.mark.parametrize(
    ("query", "kind"),
    [
        ("avery.q@mail.example contact", "e-mail address"),
        ("avery\u200b.q\uff20mail\u200b.example", "e-mail address"),
        ("\uff11\uff19\uff12.168.1.20 panel", "address on this PC or a private network"),
        ("who called +1 (415) 555-0134", "phone number"),
        ("whose number is 054-123-4567", "phone number"),
        ("020 7946 0958 owner", "phone number"),
        ("caller 4155550134", "phone number"),
        ("router at 192.168.1.20 setup", "address on this PC or a private network"),
        ("fd12:3456:789a::1 service", "address on this PC or a private network"),
        ("nas.local share", "address on this PC or a private network"),
        ("localhost 8080 admin", "address on this PC or a private network"),
        ("avery quinlan home address", "owner's own details"),
        ("AVERY  QUINLAN", "owner's own details"),
        ("12 march birthday gifts", "owner's own details"),
        ("i build robots and fly", "owner's own details"),
    ],
)
def test_private_details_are_refused_after_outside_text(query: str, kind: str) -> None:
    assert kind in refusal(query, mine=OWNER, outside=True)
    assert not refusal(query, mine=OWNER, outside=False)  # the owner may search them on purpose


@pytest.mark.parametrize(
    "query",
    [
        "rtx 5090 vs 4090 benchmark 2026",
        "1920x1080 wallpaper",
        "python 3.14.2 release notes",
        "8.8.8.8 dns speed",
        "avery johnson basketball",  # one word of the name is not the name
        "robots",  # nor one word of the about line
        "flight times 12:30:45",
        "isbn 978-0",
        "best phones 2024 2025 2026 compared",
        "monitor 2560 1440 3840 2160",
    ],
)
def test_ordinary_queries_pass_after_outside_text(query: str) -> None:
    assert not refusal(query, mine=OWNER, outside=True)


def test_a_short_or_empty_detail_is_never_looked_for() -> None:
    assert not refusal("al pacino films", mine=("Al", "", "  "), outside=True)
