"""tools/hooks/agent-guard.sh: what a coding agent may not run, and the silent audio prefix.

The script is fed the hook's JSON on stdin, as Claude Code does, and its verdict is read from the
JSON it prints (code.claude.com/docs/en/hooks, "PreToolUse decision control"): a `deny` with a
reason, an `updatedInput` that prefixes the silent audio environment, or no output at all.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

GUARD = Path(__file__).resolve().parent.parent / "tools" / "hooks" / "agent-guard.sh"
SILENT = (
    "export PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent SDL_AUDIODRIVER=dummy; "
)
SCRATCH = "/scratch-root"
SANDBOX = f"XDG_CONFIG_HOME={SCRATCH}/c XDG_STATE_HOME={SCRATCH}/s XDG_DATA_HOME={SCRATCH}/d"

Verdict = Literal["allow", "deny", "silent"]


@pytest.fixture
def guard_tools(host_program: Callable[..., Path]) -> None:
    """Link the host's jq and awk, which the guard calls beside the shell userland."""
    for name in ("jq", "awk"):
        host_program(name)


# The guard is the code under test: it runs with the host's bash, jq and the tools it calls.
pytestmark = pytest.mark.usefixtures("shell_userland", "guard_tools")


def run(command: str, *, raw: str | None = None) -> subprocess.CompletedProcess[str]:
    payload = (
        raw
        if raw is not None
        else json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    )
    return subprocess.run(
        ["bash", str(GUARD)],
        input=payload,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ["PATH"], "JARVIS_AGENT_SCRATCH": SCRATCH, "TMPDIR": "/data-tmp"},
    )


def verdict(command: str) -> tuple[Verdict, str]:
    """`deny` with its reason, `silent` with the rewritten command, or `allow` with no output."""
    done = run(command)
    assert done.returncode == 0, done.stderr
    if not done.stdout:
        return "allow", ""
    output = json.loads(done.stdout)["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    if "permissionDecision" in output:
        assert output["permissionDecision"] == "deny"
        assert "updatedInput" not in output
        return "deny", output["permissionDecisionReason"]
    return "silent", output["updatedInput"]["command"]


def test_a_denial_names_only_the_variables_the_guard_checks() -> None:
    _, reason = verdict("XDG_CONFIG_HOME=/scratch-root/c jarvis run")
    assert "XDG_STATE_HOME" in reason
    assert "XDG_DATA_HOME" not in reason


def test_a_quoted_payload_is_scanned_for_a_sandbox_and_gets_the_silent_prefix() -> None:
    command = f'bash -c "{SANDBOX} jarvis ask hi"'
    assert verdict(command) == ("silent", SILENT + command)
    assert verdict('bash -c "jarvis ask hi"')[0] == "deny"


def test_the_guard_needs_jq() -> None:
    assert shutil.which("jq") is not None, "agent-guard.sh reads and writes JSON with jq"


DENIED = {
    "process by name": [
        "pkill jarvis",
        "killall -9 python",
        "sudo pkill -f jarvis",
        "cd /x && pkill -f strata",
        "pgrep -f strata | xargs kill",
        "kill $(pgrep -f jarvis)",
        "timeout 10 pkill jarvis",
        "nice -n 5 killall x",
        "env FOO=1 pkill x",
        "nohup pkill -f x &",
        "command pkill x",
        'bash -c "pkill jarvis"',
        "sh -c 'killall x'",
        "eval 'killall x'",
    ],
    "explicit paths": [
        "git add -A",
        "git add .",
        "git add --all",
        "git -C /x add -A && git commit -m x",
        "git add src/a.py .",
        'git add "."',
        "git add .; git commit -m x",
        "(git add -A)",
        "git add '-A'",
        "stdbuf -oL git add -A",
        'bash -c "git add -A && git commit -m x"',
    ],
    "by path": [
        "git clean -fd",
        "git reset --hard origin/dev",
        "git checkout .",
        "git checkout -- .",
        "git clean; ls",
        "git reset --hard; ls",
        "(cd x && git checkout .)",
    ],
    "skip the hooks": [
        "git commit --no-verify -m x",
        "git push --no-verify",
        'bash -lc "git commit --no-verify -m x"',
        "timeout 60 git push --no-verify",
        "if git diff --quiet; then git push --no-verify; fi",
    ],
    "user units": [
        "uv run jarvis setup --enable",
        "jarvis start",
        ".venv/bin/jarvis restart",
        "XDG_CONFIG_HOME=/scratch-root/c jarvis stop",
        "jarvis --config x restart",
        "jarvis --agent restart",
        "uv run jarvis --agent=1 setup",
        'bash -c "jarvis start"',
        "timeout 5 jarvis stop",
        "uv run jarvisctl setup --enable",
        "jarvisctl start",
        ".venv/bin/jarvisctl restart",
        "jarvisctl stop",
        "jarvisctl --agent restart",
        'bash -c "jarvisctl stop"',
        "uv run --no-sync jarvisctl stop",
        "uv run -- jarvisctl stop",
        "uv run --with x jarvisctl stop",
        ".venv/bin/python .venv/bin/jarvisctl stop",
        "{ jarvisctl stop; }",
        "if true; then jarvisctl stop; fi",
        "for i in 1 2; do jarvis restart; done",
        "(jarvisctl stop)",
        "jarvisctl stop&& echo done",
    ],
    "XDG_CONFIG_HOME": [
        "jarvis run",
        "uv run jarvis ask 'what time is it'",
        "XDG_STATE_HOME=/scratch-root/s jarvis chat",
        "XDG_CONFIG_HOME=/home/me/.config XDG_STATE_HOME=/scratch-root/s jarvis chat",
        "XDG_CONFIG_HOME=/scratch-root/../elsewhere/c XDG_STATE_HOME=/scratch-root/s jarvis run",
        "jarvisctl run",
        "uv run jarvisctl -p 'what time is it'",
        "jarvisctl --agent --print hi",
        "jarvisctl --p hi",
        "jarvisctl --pri=hi",
        "jarvisctl run; ls",
        "XDG_STATE_HOME=/scratch-root/s jarvisctl speech-test record",
    ],
    "XDG_STATE_HOME": ["XDG_CONFIG_HOME=/scratch-root/c jarvis run"],
}


@pytest.mark.parametrize(
    ("command", "reason"), [(c, r) for r, commands in DENIED.items() for c in commands]
)
def test_a_forbidden_command_is_denied_with_its_reason(command: str, reason: str) -> None:
    kind, said = verdict(command)
    assert kind == "deny"
    assert reason in said


@pytest.mark.parametrize(
    "command",
    [
        "git add src/jarvis/config.py tests/test_config.py",
        "git add ./docs/README.md",
        "git add .gitignore",
        "git add -u src",
        "git status --short",
        "git checkout -b feature/x origin/dev",
        "git restore src/a.py",
        "git commit -m 'never use git add -A or --no-verify, or pkill'",
        'echo "pkill and killall are refused"',
        "git commit -m \"$(cat <<'EOF'\nfix: do not git add .\n\nrun git clean by hand\nEOF\n)\"",
        "kill 12345",
        "grep -rn pkill docs",
        "uv run jarvis --help",
        "uv run jarvis doctor",
        "uv run jarvis status --json",
        "uv run pytest -q tests/test_cli.py",
        "uv run jarvis consent",
        'bash -c "echo hello"',
        "sh -c 'git status --short'",
        "timeout 10 uv run pytest -q",
        "env FOO=1 uv run pytest -q",
        "nice -n 5 uv run pytest -q",
        "git ls-files | xargs grep -n pkill",
        'echo "git add -A"',
        'git commit -m "$(cat <<\'EOF\'\nuse bash -c "git add -A" never\nEOF\n)"',
        'bash -c "echo pkill is refused"',
        "jarvis --agent doctor",
        "jarvis --config x status",
        "jarvisctl --help",
        "uv run jarvisctl doctor",
        "jarvisctl --agent status",
        "jarvisctl logs",
        "uv run --no-sync jarvisctl status",
        "if true; then jarvisctl doctor; fi",
        "uv run --no-sync pytest -q tests/test_jarvis.py",
        "for f in a b; do git add $f; done",
    ],
)
def test_an_ordinary_command_passes_unchanged(command: str) -> None:
    assert verdict(command) == ("allow", "")


@pytest.mark.parametrize(
    "command",
    [
        f"{SANDBOX} uv run jarvis ask hello",
        f"{SANDBOX} jarvis run",
        f"export {SANDBOX}; jarvis chat",
        "XDG_CONFIG_HOME=\"/scratch-root/c\" XDG_STATE_HOME='/scratch-root/s' jarvis speech-test",
        "XDG_CONFIG_HOME=$TMPDIR/c XDG_STATE_HOME=${TMPDIR}/s jarvis ask hi",
        "XDG_CONFIG_HOME=/tmp/c XDG_STATE_HOME=/var/tmp/s jarvis ask hi",
        "XDG_CONFIG_HOME=$(mktemp -d) XDG_STATE_HOME=$(mktemp -d) jarvis ask hi",
        f"{SANDBOX} uv run jarvisctl -p hello",
        f"{SANDBOX} jarvisctl run",
    ],
)
def test_an_audio_command_in_a_scratch_sandbox_gets_the_silent_audio_environment(
    command: str,
) -> None:
    assert verdict(command) == ("silent", SILENT + command)


def test_an_audio_command_already_silent_is_left_as_it_is() -> None:
    command = f"PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent {SANDBOX} jarvis ask hi"
    assert verdict(command) == ("allow", "")


def test_the_rewrite_keeps_every_other_field_of_the_tool_input() -> None:
    command = f"{SANDBOX} jarvis ask hi"
    tool_input = {"command": command, "description": "Ask", "timeout": 5000}
    payload = json.dumps({"tool_name": "Bash", "tool_input": tool_input})
    output = json.loads(run("", raw=payload).stdout)["hookSpecificOutput"]
    assert output["updatedInput"] == {**tool_input, "command": SILENT + command}


def test_input_that_is_not_a_bash_command_is_refused_unchecked() -> None:
    for payload in (
        "",
        "not json",
        json.dumps({"tool_input": {}}),
        json.dumps({"tool_input": {"command": 3}}),
    ):
        done = run("", raw=payload)
        assert done.returncode == 2
        assert "refusing it unchecked" in done.stderr
