"""Made-up setups of Jarvis for `jarvisctl doctor`: every part right, missing or wrong at random.

`make(random, stub_program)` writes one into the test's own folders and returns the doctor's words.
Every file is a few bytes long, and every program a stub.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from strata_fixture import engine_run_config, inkling_run_config, touch

from jarvis import config, contract, paths
from jarvis_host import services

if TYPE_CHECKING:
    import random
    from collections.abc import Callable

VOICES = (
    "kokoro:af_heart",
    "kokoro:bf_emma",
    "piper",
    "bluetts:dana",
    "bluetts:lost",
    "pockettts:ron",
    "rvc:narrator",
)
CLOSED = 9009  # nothing listens there
WAKE = ("hey_jarvis", "yo_jarvis", "hey_you")
PROGRAMS = (
    "voxtype", "playerctl", "wpctl", "pw-record", "pw-play", "pw-cat", "pw-dump", "agent-browser",
    "grim", "ffmpeg", "t3", "jarvisctl", "wl-copy", "wl-paste", "hyprctl", "tesseract", "slurp",
    "omarchy", "omarchy-shell", "git", "strata", "wtype", "nmcli", "bluetoothctl",
)  # fmt: skip
CHROMES = (
    ".agent-browser/browsers/chrome-158.0.1/chrome-linux64/chrome",
    ".agent-browser/browsers/chrome-158.0.1/chrome",
    ".cache/puppeteer/chrome/linux-158.0.1/chrome-linux64/chrome",
    ".cache/ms-playwright/chromium-1200/chrome-linux/chrome",
    ".cache/ms-playwright/chromium-1200/other/chrome",
)
MANUAL = "---\nname: {name}\ndescription: How to do it.\n---\nDo it so.\n"


def toml(table: dict[str, Any]) -> str:
    """Return the tables of a config file; a value that is a table is a table of its own."""
    lines = ["schema_version = " + str(table.pop("schema_version", config.SCHEMA_VERSION))]

    def written(name: str, values: dict[str, Any]) -> None:
        lines.append(f"[{name}]")
        plain = {key: one for key, one in values.items() if not isinstance(one, dict)}
        lines.extend(f"{json.dumps(key)} = {json.dumps(one)}" for key, one in plain.items())
        for key in values.keys() - plain.keys():
            written(f"{name}.{json.dumps(key)}", values[key])

    for name, values in table.items():
        written(name, values)
    return "\n".join(lines) + "\n"


def happens(any_of: random.Random, share: float) -> bool:
    """Return whether something that happens this often does."""
    return any_of.random() < share


def make(  # ruff: ignore[complex-structure, too-many-branches, too-many-locals, too-many-statements] - a list of choices, each on its own
    any_of: random.Random, stub: Callable[..., Path]
) -> list[str]:
    """Write a made-up setup, and return the words that follow `jarvisctl doctor`."""
    home = Path.home()

    def often(share: float = 0.7) -> bool:
        return happens(any_of, share)

    words = [word for word in ("--essential", "--quick", "--no-service") if often(0.35)]
    asks_nobody = "--no-service" in words  # an address of another computer is never asked
    data = paths.state_dir() if often(0.8) else home / "my data"
    mode = any_of.choice(("local", "local", "remote", "backend"))
    run_config = engine_run_config(home / "normal")
    run = json.loads(run_config.read_text(encoding="utf-8"))
    if often(0.3):
        run["args"] += ["--mtp", str(home / "normal" / "mtp")]
    if often(0.3):
        run["args"] += ["--expert-profile", str(home / "learned.bin")]
        run["args"] += ["--expert-profile-save", str(home / "learned.bin")]
    if often(0.2):
        run["sampling"] = {"temperature": 0.6}
    if often(0.5):
        run["tokenizer"] = str(home / "tokenizer")
        efforts = any_of.choice(
            ("'low', 'high'", "'low', 'medium', 'high'", "'off', 'xhigh'", "'?'")
        )
        template = "{% if reasoning_effort not in [" + efforts + "] %}"
        if often():
            touch(home / "tokenizer" / "chat_template.jinja").write_text(template, encoding="utf-8")
        settings = json.dumps({"chat_template": [{"name": "default", "template": template}]})
        touch(home / "tokenizer" / "tokenizer_config.json").write_text(settings, encoding="utf-8")
    if often(0.1):
        del run["model_name"]
    text = json.dumps(run) if often(0.92) else any_of.choice(('{"args": 5}', "{", "[]", ""))
    run_config.write_text(text, encoding="utf-8")
    if often(0.2):
        (home / "normal" / "models" / "q4.gguf").unlink()
    if often(0.2):
        (home / "normal" / "models" / "mmproj.gguf").unlink()
    if often(0.2):
        (home / "normal" / "models" / "q4.gguf").write_bytes(b"model")

    strata: dict[str, Any] = {"mode": mode, "home": str(home / "strata")}
    if mode != "remote":
        strata["run_config"] = str(run_config) if often(0.9) else ""
    if mode == "local":
        strata["pictures"] = often()
        strata["port"] = any_of.choice((8080, 9000))
        if often(0.4):
            coder = any_of.choice((engine_run_config, inkling_run_config))(home / "coder")
            strata["coding_run_config"] = str(coder if often(0.9) else home / "nothing.json")
    if mode == "remote":
        strata["allow_plain_http"] = True
        strata["url"] = any_of.choice((f"http://127.0.0.1:{CLOSED}", f"https://127.0.0.1:{CLOSED}"))
        if asks_nobody:
            strata["url"] = "http://10.0.0.1:8080"
    if mode == "backend":
        strata["listen"] = "10.0.0.1" if asks_nobody else "127.0.0.1"
        strata["port"] = CLOSED
    for key, values in {
        "learn_experts": (True, False),
        "keep_in_ram": (True, False),
        "vram_reserve_mib": (0, 4096),
        "conversation_cache_mib": (0, 16384),
        "conversation_cache_slots": (0, 32),
        "conversation_cache_min_tokens": (0, 2048),
        "min_free_ram_mib": (0, 4096, 65536),
    }.items():
        strata[key] = any_of.choice(values)
    if often(0.6):
        touch(home / any_of.choice(CHROMES))
    if often(0.5):
        control = home / "strata" / "components" / "control"
        control.mkdir(parents=True)
        version = any_of.choice(("0.1.66", "0.1.69", "0.1.89"))
        about = json.dumps({"version": version, "folder": version})
        (control / "active.json").write_text(about, encoding="utf-8")

    voice = any_of.choice(VOICES)
    audio: dict[str, Any] = {
        "voice": str(data / "voices" / "own.onnx") if voice == "piper" else voice,
        "wake_words": any_of.sample(WAKE, any_of.randint(1, 3)),
        "listen_to_pc": often(0.3),
        "follow_up_over_audio": often(0.5),
        "listen_when_locked": often(0.5),
        "speech_process": often(0.4),
        "transcribe_engine": any_of.choice(("whisper", "", "parakeet", "gguf", "cohere")),
        "transcribe_model": any_of.choice(("large-v3-turbo", "small", str(home / "speech.bin"))),
        "bluetts": {"voices": {"dana": {"file": str(home / "dana.json")}}},
        "pockettts": {"voices": {"ron": {"file": str(home / "ron.npz")}}},
        "rvc": {
            "directory": str(home / "rvc"),
            "f0_method": any_of.choice(("rmvpe", "pm")),
            "voices": {
                "narrator": {
                    "model": str(home / "narrator.pth"),
                    "base": any_of.choice(("kokoro:bm_george", "bluetts:dana")),
                    "index": any_of.choice(("", str(home / "narrator.index"))),
                }
            },
        },
    }
    if often(0.3):
        audio["wake_thresholds"] = {any_of.choice(WAKE): 0.4}
    if often(0.3):
        audio["source"] = any_of.choice(("alsa_input.here", "alsa_input.lost"))
    if often(0.2):
        audio["speech_server"] = f"http://127.0.0.1:{CLOSED}"
    if often(0.2):
        audio["wake_engine"] = "azure"
        audio["azure_keyword_model"] = any_of.choice(("", str(data / "wake" / "jarvis.table")))
    for name in ("speech.bin", "dana.json", "ron.npz", "narrator.pth", "narrator.index"):
        if often():
            touch(home / name)
    for name in (
        "infer/cli.py",
        "assets/hubert_base/config.json",
        "assets/hubert_base/preprocessor_config.json",
        "assets/hubert_base/model.safetensors",
        "assets/rmvpe/rmvpe.pt",
        ".venv/bin/python",
    ):
        if often():
            touch(home / "rvc" / name).chmod(any_of.choice((0o600, 0o700)))
    for known in contract.models()["known"]:
        if "file" in known and often(0.6):
            touch(data / known["file"]).write_bytes(any_of.choice((b"", b"other", b"\0" * 5000)))
            if often(0.1):
                (data / known["file"]).chmod(0o000)
    for name in WAKE:
        file = data / "wake" / f"{name}.onnx"
        if often(0.5) and not file.exists():
            touch(file).write_bytes(any_of.choice((b"", b"no model")))
    if often(0.5):
        touch(data / "voices" / "own.onnx")
        touch(data / "voices" / "own.onnx.json")

    if often(0.6):
        runner(any_of, data / "sing" / "audiocpp", home)
    if often(0.5):
        touch(data / "sing" / "soulx-singer-q8_0.gguf")
    if often(0.5):
        touch(data / "wake" / "jarvis.table")
        touch(data / "azure-wake" / "venv" / "bin" / "python").chmod(any_of.choice((0o600, 0o700)))

    base = f"http://127.0.0.1:{any_of.choice((8080, 9000))}/v1"
    temperatures = (None, 0.7, "model")
    whole: dict[str, Any] = {
        "schema_version": config.SCHEMA_VERSION if often(0.8) else any_of.choice((1, 2, 3)),
        "data_dir": str(data),
        "strata": strata,
        "audio": audio,
        "model": {"base_url": base if mode == "local" and often(0.3) else ""},
        "coding": {"keep_in_ram": often()},
        "sing": {"engine": any_of.choice(("auto", "soulx", "speech"))},
        "chat": {"browser": often()},
        "spotify": {
            "client_id": any_of.choice(("", "a" * 32)),
            "playlist_changes": often(0.5),
        },
        "acp": {"push_to_t3": often(0.3), "t3_provider": any_of.choice(("", "jarvis", "x'y"))},
        "persona": {"tone": any_of.choice(("", "", "dry"))},
        "update": {"auto": often(0.3)},
        "webchat": {
            "server": any_of.choice(("rust", "python")),
            "start": any_of.choice(("rust", "python")),
        },
        "agent": {"engine": any_of.choice(("rust", "python"))},
        "tools": {
            name: any_of.choice(("rust", "python"))
            for name in ("web", "spotify", "media", "documents", "calculate", "guides")
        },
    }
    for section, key in (
        ("model", "temperature"),
        ("model", "thinking_temperature"),
        ("coding", "temperature"),
    ):
        value = any_of.choice(
            temperatures[: 2 if key == "temperature" and section == "model" else 3]
        )
        if value is not None:
            whole[section][key] = value
    if often(0.1):
        whole["boundaries"] = {"classes": {"sing": "deny"}}
    for section, key, name in (
        ("tools", "program", "jarvis-tools"),
        ("webchat", "program", "jarvis-web"),
        ("webchat", "engine_program", "jarvis-engine"),
        ("agent", "engine_program", "jarvis-engine"),
    ):
        if often(0.4):
            path = home / "programs" / f"{section}-{name}"
            whole[section][key] = str(path)
            protocol = contract.doctor()["programs"][name]
            speaks = any_of.choice((protocol, protocol, protocol + 1))
            line = any_of.choice(
                (f"echo {name} 1.0 protocol {speaks} sources {'0' * 64}", "exit 1")
            )
            if often(0.8):
                touch(path).write_text(f"#!/bin/sh\n{line}\n", encoding="utf-8")
                path.chmod(any_of.choice((0o700, 0o700, 0o600)))
    folder = whole.pop("data_dir")
    written = toml(whole).replace("\n", f"\ndata_dir = {json.dumps(folder)}\n", 1)
    if often(0.04):
        written += "[oops]\nmistyped = 1\n"
    settings = paths.config_file()
    settings.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if often(0.95):
        settings.write_text(written, encoding="utf-8")
        settings.chmod(0o600 if often(0.8) else 0o644)

    state = paths.state_dir()
    state.mkdir(parents=True, exist_ok=True)
    state.chmod(0o700 if often(0.8) else 0o755)
    if often():
        key = paths.strata_key_file()
        touch(key).write_text(any_of.choice(("a-key\n", "")), encoding="utf-8")
        key.chmod(any_of.choice((0o600, 0o600, 0o644)))
    if often(0.6):
        login: dict[str, Any] = {
            "access_token": "a",
            "refresh_token": any_of.choice(("b", "b", "")),
            "expires_at": 5.0,
            "scope": any_of.choice(("", "playlist-read-private user-library-read")),
        }
        if often():
            days = any_of.choice((1, 150, 175, 300))
            login["authorized_at"] = time.time() - (days + 0.5) * 86400
        file = touch(paths.spotify_token_file())
        file.write_text(json.dumps(login) if often(0.9) else "{", encoding="utf-8")
        file.chmod(any_of.choice((0o600, 0o600, 0o644)))
    if often(0.5):
        rows = [
            {"event": "update", "result": "updated", "ts": "2026-12-01T10:00:00"},
            {"event": "strata-update", "result": "low-ram", "ts": "2026-12-02T10:00:00"},
            {"event": "other"},
        ]
        log = "".join(json.dumps(row) + "\n" for row in rows if often())
        touch(paths.audit_file()).write_text(log, encoding="utf-8")
    if often(0.4):
        chosen = json.dumps({name: often(0.5) for name in contract.filters()})
        touch(state / "web-filters.json").write_text(chosen, encoding="utf-8")
    if often(0.2):
        touch(home / "Documents" / "Jarvis")
    elif often(0.3):
        (home / "Documents" / "Jarvis").mkdir(parents=True, mode=any_of.choice((0o700, 0o755)))
    guides = settings.parent / "skills"
    for number in range(any_of.choice((0, 0, 2, 9))):
        manual = touch(guides / f"guide-{number}.md")
        said = MANUAL.format(name=f"guide-{number}") if often(0.5) else "no guide"
        manual.write_text(said, encoding="utf-8")
        manual.chmod(any_of.choice((0o600, 0o644, 0o666)))
        guides.chmod(any_of.choice((0o700, 0o700, 0o755, 0o775)))
    if often(0.4):
        t3 = touch(home / ".t3" / "userdata" / "settings.json")
        entry = {"config": {"commandPath": "/x/jarvisctl", "commandArgs": ["acp"]}}
        t3.write_text(json.dumps({"providerInstances": {"jarvis": entry}}), encoding="utf-8")
    for unit in (services.STRATA_UNIT, services.SPEECH_UNIT, "jarvis-update.timer"):
        if often(0.5):
            touch(services.unit_dir() / unit)

    listed = {"engines": {"whisper": {"models": [{"name": "small", "installed": True}]}}}
    graph = [{"type": "PipeWire:Interface:Node", "info": {"props": {
        "node.name": "alsa_input.here", "media.class": "Audio/Source"}}}]  # fmt: skip
    says = {
        "voxtype": f"echo '{json.dumps(listed)}'\nexit {any_of.choice((0, 0, 1))}",
        "pw-dump": f"echo '{json.dumps(graph)}'" if often(0.8) else "exit 1",
        "git": f"echo {'a' * 40}" if often() else "echo no >&2; exit 128",
        "strata": "echo '{}'" if often() else "echo no >&2; exit 1",
    }
    for program in PROGRAMS:
        if often(0.8):
            stub(program, script=says.get(program, ""))
    for program in contract.doctor()["lock_query"][:1]:
        if often():
            stub(program, script=f"echo {any_of.choice(('true', 'false', 'what'))}")
    limit = any_of.choice(("infinity", "8388608", "3", ""))
    active = any_of.choice(("active", "inactive"))
    stub("systemctl", script=f'case "$*" in\nshow*) echo {limit};;\n*) echo {active};;\nesac')
    return words


def runner(any_of: random.Random, folder: Path, home: Path) -> None:
    """Write the folder of the singer's program, never the pinned one."""
    license_ = contract.models()["singer"]["files"][0]
    size = license_["size"] + any_of.choice((0, 0, 1))
    file = touch(folder / license_["name"])
    file.write_bytes(b"x" * size)
    file.chmod(any_of.choice((0o600, 0o600, 0o000)))
    if happens(any_of, 0.2):
        file.chmod(0o600)
        file.rename(home / "elsewhere")
        file.symlink_to(home / "elsewhere")
    if happens(any_of, 0.8):
        touch(folder / "audiocpp_cli").chmod(any_of.choice((0o600, 0o700)))
    if happens(any_of, 0.15):
        folder.rename(home / "runner")
        folder.symlink_to(home / "runner")
