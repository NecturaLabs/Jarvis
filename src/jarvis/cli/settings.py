"""The settings commands: `jarvis consent`, `speed`, `voice`, `tools`, `pc-audio` and `wake`."""

import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import config, control, paths, voices
from jarvis.app import spotify_operations
from jarvis.audit import AuditLog
from jarvis.cli.common import WAKE_DIR, WAKE_SUFFIX, load_config
from jarvis.cli.units import restart_if_running
from jarvis.pc.hearing import save_authority, saved_authority
from jarvis.toolswitch import WORDS as TOOL_WORDS
from jarvis.toolswitch import ToolSetting, tool_settings, with_class

if TYPE_CHECKING:
    import argparse

    from jarvis.policy import OpClass


def pc_audio_summary(audio: config.AudioConfig) -> str:
    """Return one line on PC audio: on or off, which apps, and how long a yes lasts."""
    try:
        granted = saved_authority(audio, paths.audio_authority_file())
    except OSError, ValueError, RecursionError:
        granted = False
    if not audio.listen_to_pc:
        return "off (authority on, for when listening is on)" if granted else "off"
    apps = ", ".join(audio.pc_audio_apps) or "all PC audio"
    if granted:
        return f"on ({apps}; authority on: no yes needed until it is turned off)"
    return f"on ({apps}; a yes lasts {audio.pc_audio_grant_s / 60:g} min)"


def _apply_or_restart(setting: str) -> bool:
    """Have a running voice service take the saved `setting`; restart it when it cannot.

    The service applies it in place when it can (`_live_settings`), and then nothing restarts. With
    no answer, an error or `applied: false` (an older service, a setting it takes only at start)
    the restart is today's: `restart_if_running`, which does nothing when the service is stopped.
    A service whose socket is not up yet may have read the config before the change, so it too is
    restarted. Return False when a restart was needed and failed.
    """
    reply = control.apply(setting)
    if reply is not None and reply.get("ok") is True and reply.get("applied") is True:
        return True
    return restart_if_running()


CONSENT_SAID = {
    True: "consent: bypassed (Jarvis acts without asking, except a serious action such as a "
    "restart or a dangerous command, which still waits for your yes; `deny` still refuses)",
    False: "consent: asks (a risky action, or one after outside text, needs your yes)",
}


def cmd_consent(args: argparse.Namespace) -> int:
    """Show or set whether Jarvis asks for a yes before acting."""
    cfg = load_config()
    if args.mode is not None:
        bypass = args.mode == "bypass"
        before = cfg
        cfg = cfg.model_copy(
            update={"boundaries": cfg.boundaries.model_copy(update={"bypass_consent": bypass})}
        )
        config.save(cfg, base=before)
        AuditLog(paths.audit_file(), privacy=cfg.privacy).record(
            "consent_changed", bypass_consent=bypass
        )
        # Applied in place when the service can; it says why on its own when a restart fails.
        restarted = _apply_or_restart("boundaries.bypass_consent")
        print(CONSENT_SAID[cfg.boundaries.bypass_consent])
        return 0 if restarted else 1
    print(CONSENT_SAID[cfg.boundaries.bypass_consent])
    return 0


def cmd_speed(args: argparse.Namespace) -> int:
    """Show or set how fast Jarvis speaks; a change restarts the voice service."""
    cfg = load_config()
    if args.value is not None:
        audio = cfg.audio.model_copy(update={"speech_speed": args.value})
        before, cfg = cfg, cfg.model_copy(update={"audio": audio})
        config.save(cfg, base=before)
        restarted = restart_if_running()  # it says why on its own when it could not
        print(f"speech speed: {cfg.audio.speech_speed:g}")
        return 0 if restarted else 1
    print(f"speech speed: {cfg.audio.speech_speed:g}")
    return 0


def cmd_voice(args: argparse.Namespace) -> int:
    """List the voices with what each sounds like, or switch to one and restart the voice."""
    cfg = load_config()
    if args.name is not None:
        chosen = voices.find(args.name, cfg.audio.rvc)
        if chosen is None:
            print(
                f"jarvis: no voice is called {args.name!r}; `jarvis voice` lists them",
                file=sys.stderr,
            )
            return 2
        config.save(voices.with_voice(cfg, chosen.setting), base=cfg)
        restarted = restart_if_running()
        print(f"voice: {chosen.choice} ({chosen.summary})")
        return 0 if restarted else 1
    current = cfg.audio.voice
    print(f"voice: {current.removeprefix(voices.KOKORO)}")
    for v in voices.VOICES:
        mark = "*" if v.setting == current else " "
        default = {voices.DEFAULT_FEMALE: "; female default", voices.DEFAULT_MALE: "; male default"}
        about = v.about + default.get(v.id, "")
        print(f"{mark} {v.id:<12} {v.accent:<8} {v.gender:<6} {v.grade:<3} {about}")
    for v in voices.rvc_voices(cfg.audio.rvc):
        mark = "*" if v.setting == current else " "
        base = cfg.audio.rvc.voices[v.id].base.removeprefix(voices.KOKORO)
        about = f"{v.about}; " if v.about else ""
        print(f"{mark} {v.choice:<12} {'RVC':<8} {'':<6} {'':<3} {about}converts {base}")
    print("Grades are Kokoro's own; `jarvis voice <name>`, `female` or `male` switches.")
    return 0


def all_tool_settings(cfg: config.Config) -> list[ToolSetting]:
    """Return every tool's setting under this config."""
    return tool_settings(cfg, spotify_operations(cfg))


def set_tool(name: str, cls: OpClass | None, *, source: str = "cli") -> ToolSetting:
    """Set one tool's class in the config on disk (None: as shipped) and audit it.

    `source` says where the change came from in the audit log. The caller restarts the voice
    service: `jarvis tools` at once, the chat once, when its settings close.

    Returns the tool's new setting.

    Raises:
        ConfigError: no tool has that name, or it does not allow that class.
    """
    cfg = config.load()
    found = next((s for s in all_tool_settings(cfg) if s.name == name), None)
    if found is None:
        msg = f"no tool is called {name!r}; `jarvis tools` lists them"
        raise config.ConfigError(msg)
    changed = with_class(cfg, found, found.shipped if cls is None else cls)
    now = next(s for s in all_tool_settings(changed) if s.name == name)
    config.save(changed, base=cfg)
    AuditLog(paths.audit_file(), privacy=cfg.privacy).record(
        "tool_class_changed", op=name, was=found.state.value, to=now.state.value, source=source
    )
    return now


def next_tool_setting(name: str, by: int = 1) -> ToolSetting:
    """Move one tool on (`by` 1) or back (`by` -1) round its settings, for the chat.

    The settings are on, asks first, needs the key, off, never below how the tool ships.

    Raises:
        ConfigError: as `set_tool`.
    """
    found = next((s for s in all_tool_settings(config.load()) if s.name == name), None)
    if found is None:
        msg = f"no tool is called {name!r}"
        raise config.ConfigError(msg)
    moved = found.following() if by > 0 else found.preceding()
    return set_tool(name, moved, source="chat")


def cmd_tools(args: argparse.Namespace) -> int:
    """List the tools and their settings, or set one."""
    cfg = load_config()
    if args.name is not None and args.setting is None:
        print("say how to set it: on, ask, key, off or default", file=sys.stderr)
        return 2
    if args.name is not None:
        try:
            now = set_tool(
                args.name, None if args.setting == "default" else TOOL_WORDS[args.setting]
            )
        except config.ConfigError as exc:
            print(f"jarvis: {exc}", file=sys.stderr)
            return 2
        restarted = restart_if_running()
        print(f"{now.name}: {now.label}")
        return 0 if restarted else 1
    rows = all_tool_settings(cfg)
    width = max(len(s.name) for s in rows)
    label = max(len(s.label) for s in rows)
    for s in rows:
        mark = "" if s.state is s.shipped else " *"
        print(f"{s.name:<{width}}  {s.label + mark:<{label + 2}}  {s.summary}")
    print("* set in your config; `jarvis tools NAME default` puts it back")
    return 0


def cmd_pc_audio(args: argparse.Namespace) -> int:
    """Show or set whether Jarvis takes requests heard in PC audio, and from which apps."""
    cfg = load_config()
    if args.state is None and args.apps is None and not args.all_output and not args.authority:
        print(f"pc audio: {pc_audio_summary(cfg.audio)}")
        return 0
    update: dict[str, object] = {}
    if args.state is not None:
        update["listen_to_pc"] = args.state == "on"
    if args.apps is not None:
        update["pc_audio_apps"] = args.apps
    elif args.all_output:
        update["pc_audio_apps"] = []
    new = cfg.model_copy(update={"audio": cfg.audio.model_copy(update=update)})
    if update:
        config.save(config.Config.model_validate(new.model_dump()), base=cfg)
    if args.authority is not None:
        granted = args.authority == "on"
        try:
            save_authority(new.audio, paths.audio_authority_file(), granted=granted)
        except OSError as exc:
            print(f"jarvis: could not save PC audio authority: {exc}", file=sys.stderr)
            return 1
        AuditLog(paths.audit_file(), privacy=new.privacy).record(
            "pc_audio_authority", granted=granted, source=new.audio.pc_audio_source, via="cli"
        )
    print(f"pc audio: {pc_audio_summary(new.audio)}")
    return 0 if restart_if_running() else 1


def cmd_wake(args: argparse.Namespace) -> int:
    """Show or set which wake word model Jarvis listens with: LiveKit's or an Azure keyword."""
    cfg = load_config()
    update: dict[str, object] = {}
    if args.engine is not None:
        update["wake_engine"] = args.engine
    if args.model is not None:
        update["azure_keyword_model"] = str(Path(args.model).expanduser().resolve())
    if args.words is not None:
        update["wake_words"] = args.words
    if not update:
        print(f"wake word: {_wake_summary(cfg.audio)}")
        _print_wake_models(cfg)
        return 0
    new = cfg.model_copy(update={"audio": cfg.audio.model_copy(update=update)})
    try:
        new = config.Config.model_validate(new.model_dump())
    except ValueError as exc:
        print(f"jarvis: wake value refused: {exc}", file=sys.stderr)
        return 2
    config.save(new, base=cfg)
    print(f"wake word: {_wake_summary(new.audio)}")
    _print_wake_models(new)
    if new.audio.wake_engine == "azure" and not Path(new.audio.azure_keyword_model).is_file():
        print(
            "no Azure keyword model file found: Jarvis listens with LiveKit's until "
            "`jarvis wake azure --model FILE` names one"
        )
    return 0 if restart_if_running() else 1


def _wake_summary(audio: config.AudioConfig) -> str:
    if audio.wake_engine == "azure":
        return f"Azure keyword model {audio.azure_keyword_model or '(not set)'}"
    own = "".join(
        f"; {name} {audio.wake_thresholds[name]}"
        for name in audio.wake_words
        if name in audio.wake_thresholds
    )
    return f"LiveKit {', '.join(audio.wake_words)} (threshold {audio.wake_threshold}{own})"


def _print_wake_models(cfg: config.Config) -> None:
    """List each LiveKit wake word model: on or off, and any that is on but has no file."""
    folder = cfg.data_dir / WAKE_DIR
    found = sorted(
        path.stem
        for path in folder.glob(f"*{WAKE_SUFFIX}")
        if path.is_file() and re.fullmatch(config.WAKE_WORD_PATTERN, path.stem)
    )
    for name in sorted({*found, *cfg.audio.wake_words}):
        state = "on" if name in cfg.audio.wake_words else "off"
        own = cfg.audio.wake_thresholds.get(name)
        threshold = "" if own is None else f" (threshold {own})"
        missing = "" if name in found else f" (no file {folder / name}{WAKE_SUFFIX})"
        print(f"  {state:3} {name}{threshold}{missing}")
