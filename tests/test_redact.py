"""Token-shaped secrets are masked in what Jarvis keeps; ordinary text is left alone."""

import time

import pytest

from jarvis.redact import MARK, credential_input, redact, redact_value

GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"


@pytest.mark.parametrize(
    "secret",
    [
        GITHUB,
        "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz",
        "sk-proj-" + "Zx9" * 12,
        "xoxb-1234567890-0987654321-AbCdEfGhIjKl",
        "AKIAIOSFODNN7EXAMPLE",
        JWT,
    ],
)
def test_a_token_is_masked_and_marked(secret: str) -> None:
    masked = redact(f"api_key = {secret}\nnext line")

    assert secret not in masked
    assert MARK in masked
    assert masked.startswith("api_key = ")
    assert masked.endswith("\nnext line")


def test_a_long_token_keeps_its_ends_and_a_short_one_none() -> None:
    assert redact(GITHUB) == f"ghp_a1{MARK}q7R8"
    assert redact("Bearer abcdefgh1234567890") == f"Bearer abcdef{MARK}7890"
    assert redact("Authorization: bearer 0123456789abcdef") == f"Authorization: bearer {MARK}"


def test_a_private_key_block_is_masked_whole_even_when_cut_short() -> None:
    block = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----"
    )

    assert redact(f"key:\n{block}\ndone") == f"key:\n{MARK} private key\ndone"
    assert redact("-----BEGIN RSA PRIVATE KEY-----\nMIIEow") == f"{MARK} private key"


def test_the_password_in_a_url_is_masked_and_the_rest_kept() -> None:
    assert (
        redact("postgres://jarvis:hunter2secret@db.example.com:5432/app")
        == f"postgres://jarvis:{MARK}@db.example.com:5432/app"
    )


@pytest.mark.parametrize(
    "text",
    [
        "The weather today is sunny with a high of 21.",
        "sha256 e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855 matched",
        "commit 3882f78a1b2c3d4e5f60718293a4b5c6d7e8f901",
        "See https://example.com/path?q=1 and http://localhost:8080/v1",
        "mail me at someone@example.com, ok",
        "a task-list item and the sk-short flag",
        "ghp_tooShort and Bearer of bad news",
        "public key: -----BEGIN PUBLIC KEY-----",
    ],
)
def test_ordinary_text_is_untouched(text: str) -> None:
    assert redact(text) == text


def test_masking_twice_changes_nothing() -> None:
    once = redact(f"{GITHUB} Bearer {JWT} https://u:pw12345@h")

    assert redact(once) == once


def test_every_string_in_a_nested_value_is_masked() -> None:
    value = {"args": {"headers": [f"Bearer {GITHUB}"]}, "n": 3, "ok": True}

    assert redact_value(value) == {
        "args": {"headers": [f"Bearer ghp_a1{MARK}q7R8"]},
        "n": 3,
        "ok": True,
    }


def test_a_token_used_as_a_key_is_masked_too() -> None:
    token = "ghp_" + "a1B2c3D4e5" * 4

    assert token not in str(redact_value({token: {"inner": [token]}}))


@pytest.mark.parametrize(
    "command",
    [
        "echo private-fixture | sudo -nS true",
        "echo private-fixture | /usr/bin/sudo -u root --stdin true",
        "echo private-fixture | sudo --prompt='prompt text' '-S' true",
        "sudo FOO=bar -S true",
        "echo private-fixture | sudo 2>/dev/null -S true",
    ],
)
def test_sudo_stdin_input_remains_masked(command: str) -> None:
    assert redact(command) == MARK


@pytest.mark.parametrize(
    "command",
    [
        "sudo pacman -Syu",
        "sudo -u root pacman -Syu",
        "sudo --user=root -- pacman -Syu",
        "sudo -p 'prompt -S' pacman -Syu",
        "sudo USER_TEST=1 tee --stdin",
    ],
)
def test_program_options_are_not_treated_as_sudo_password_input(command: str) -> None:
    assert redact(command) == command


@pytest.mark.parametrize("text", ["\n" * 800, "\n " * 400], ids=["blank lines", "lines of a space"])
def test_text_with_many_blank_lines_is_masked_at_once(text: str) -> None:
    before = time.process_time()
    assert redact(text) == text
    assert time.process_time() - before < 0.5  # it grew with the cube of their number


@pytest.mark.parametrize(
    "command",
    ["\n\n  sudo -S id", "ls\n\n\tsudo -S id", "a | \t! \tsudo -S id", "sudo\nsudo -S id"],
)
def test_sudo_is_found_behind_blank_lines_and_an_exclamation_mark(command: str) -> None:
    assert credential_input(command)
