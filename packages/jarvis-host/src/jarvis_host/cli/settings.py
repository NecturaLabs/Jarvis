"""The settings commands: `jarvisctl speed`, `voice`, `tools`, `pc-audio`, `wake` and `language`."""

import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import cliout, config, contract, paths
from jarvis.audit import AuditLog
from jarvis_host import control, languages, mutes, voices
from jarvis_host.app import spotify_operations
from jarvis_host.cli.common import WAKE_DIR, WAKE_SUFFIX, load_config
from jarvis_host.cli.units import restart_if_running
from jarvis_host.pc.hearing import save_authority, saved_authority
from jarvis_host.toolswitch import WORDS as TOOL_WORDS
from jarvis_host.toolswitch import ToolSetting, tool_settings, with_class

if TYPE_CHECKING:
    import argparse

    from jarvis.policy import OpClass


# What is said of a setting, by name.
_SHOWN: dict[str, str] = contract.jarvisctl()["shown"]["said"]


def _wrong(why: object) -> None:
    print(_SHOWN["error"].format(why=why), file=sys.stderr)


def pc_audio_summary(audio: config.AudioConfig) -> str:
    """Return one line on PC audio: on or off, which apps, and whether callers have authority."""
    said: dict[str, str] = contract.jarvisctl()["overview"]["said"]
    try:
        granted = saved_authority(audio, paths.audio_authority_file())
    except OSError, ValueError, RecursionError:
        granted = False
    if not audio.listen_to_pc:
        return said["audio_off_granted" if granted else "audio_off"]
    apps = ", ".join(audio.pc_audio_apps) or said["all_audio"]
    return said["audio_on_granted" if granted else "audio_on"].format(apps=apps)


def cmd_speed(args: argparse.Namespace) -> int:
    """Show or set how fast Jarvis speaks."""
    cfg = load_config()
    if args.value is not None:
        audio = cfg.audio.model_copy(update={"speech_speed": args.value})
        before, cfg = cfg, cfg.model_copy(update={"audio": audio})
        config.save(cfg, base=before)
        print(_SHOWN["speed"].format(speed=f"{cfg.audio.speech_speed:g}"))
        return _applied_speech()
    print(_SHOWN["speed"].format(speed=f"{cfg.audio.speech_speed:g}"))
    return 0


def cmd_voice(args: argparse.Namespace) -> int:
    """List the voices with what each sounds like, or switch to one."""
    cfg = load_config()
    if args.name is not None:
        chosen = voices.find(args.name, cfg.audio.rvc, cfg.audio.bluetts, cfg.audio.pockettts)
        if chosen is None:
            _wrong(_SHOWN["voice_unknown"].format(name=repr(args.name)))
            return 2
        config.save(voices.with_voice(cfg, chosen.setting), base=cfg)
        print(_SHOWN["voice_chosen"].format(name=chosen.choice, summary=chosen.summary))
        return _applied_speech()
    current = cfg.audio.voice
    print(_SHOWN["voice"].format(name=current.removeprefix(voices.KOKORO)))
    default = {
        voices.DEFAULT_FEMALE: _SHOWN["voice_female"],
        voices.DEFAULT_MALE: _SHOWN["voice_male"],
    }
    for v in voices.VOICES:
        print(_voice_line("voice_listed", v, current, about=v.about + default.get(v.id, "")))
    for v in (
        *voices.BLUETTS_VOICES,
        *voices.custom_bluetts_voices(cfg.audio.bluetts),
        *voices.custom_pockettts_voices(cfg.audio.pockettts),
    ):
        print(_voice_line("voice_of_engine", v, current, about=v.about))
    for v in voices.rvc_voices(cfg.audio.rvc):
        base = cfg.audio.rvc.voices[v.id].base.removeprefix(voices.KOKORO)
        about = _SHOWN["voice_rvc_about"].format(about=v.about) if v.about else ""
        about = _SHOWN["voice_converts"].format(about=about, base=base)
        bare = replace(v, accent=_SHOWN["voice_rvc"], gender="", grade="")
        print(_voice_line("voice_listed", bare, current, about=about))
    print(_SHOWN["voice_grades"])
    return 0


def _voice_line(line: str, voice: voices.Voice, current: str, *, about: str) -> str:
    """Return a voice as the list shows it, with a mark on the one in use."""
    return _SHOWN[line].format(
        mark="*" if voice.setting == current else " ",
        name=voice.choice,
        accent=voice.accent,
        gender=voice.gender,
        grade=voice.grade,
        about=about,
    )


def _apply_saved(command: str, setting: str, *, timeout: float = 10.0) -> None:
    """Ask the voice service to take a saved setting, retaining it on failure.

    Raises:
        ConfigError: The running voice service did not accept the change.
    """
    reply = control.send(command, timeout=timeout)
    if reply is not None and reply.get("ok") is not True:
        msg = _SHOWN["not_applied"].format(setting=setting, why=reply.get("error"))
        raise config.ConfigError(msg)


def apply_speech() -> None:
    """Apply the saved voice and speech speed, allowing for a cold voice model load."""
    _apply_saved(control.RELOAD_SPEECH, _SHOWN["speech_changed"], timeout=180.0)


def _applied_speech() -> int:
    try:
        apply_speech()
    except config.ConfigError as exc:
        _wrong(exc)
        return 1
    return 0


def all_tool_settings(cfg: config.Config) -> list[ToolSetting]:
    """Return every tool's setting under this config."""
    return tool_settings(cfg, spotify_operations(cfg))


def set_tool(name: str, cls: OpClass | None, *, source: str = "cli") -> ToolSetting:
    """Set one tool's class in the config on disk (None: as shipped) and audit it.

    `source` says where the change came from in the audit log. The caller restarts the voice
    service: `jarvisctl tools` at once, the chat once, when its settings close.

    Returns the tool's new setting.

    Raises:
        ConfigError: no tool has that name, or it does not allow that class.
    """
    cfg = config.load()
    found = next((s for s in all_tool_settings(cfg) if s.name == name), None)
    if found is None:
        msg = _SHOWN["tool_unknown"].format(name=repr(name))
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

    The settings are on and off.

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
        print(_SHOWN["tool_how"], file=sys.stderr)
        return 2
    if args.name is not None:
        try:
            now = set_tool(
                args.name, None if args.setting == "default" else TOOL_WORDS[args.setting]
            )
        except config.ConfigError as exc:
            _wrong(exc)
            return 2
        restarted = restart_if_running()
        print(_SHOWN["tool_set"].format(name=now.name, label=now.label))
        return 0 if restarted else 1
    rows = all_tool_settings(cfg)
    width = max(len(s.name) for s in rows)
    label = max(len(s.label) for s in rows)
    for s in rows:
        said = s.label if s.state is s.shipped else _SHOWN["tool_changed"].format(label=s.label)
        about = {"name": f"{s.name:<{width}}", "label": f"{said:<{label + 2}}"}
        print(_SHOWN["tool_listed"].format(**about, summary=s.summary))
    print(_SHOWN["tools_note"])
    return 0


def apply_pc_audio() -> None:
    """Ask the voice service to take the saved listening switch."""
    _apply_saved(control.RELOAD_PC_AUDIO, _SHOWN["pc_audio_changed"])


def _unmute_pc() -> None:
    """Lift a PC mute in the running service, or in its saved state while stopped.

    Raises:
        OSError: The mute could not be lifted.
    """
    reply = control.send("unmute_pc")
    if reply is None:
        kept = mutes.read()
        if kept.pc:
            mutes.save(mutes.Saved(mic=kept.mic))
    elif reply.get("ok") is not True:
        msg = str(reply.get("error") or _SHOWN["mute_refused"])
        raise OSError(msg)


def _lift_pc_mute() -> bool:
    """Lift any PC mute when explicitly turning PC audio on."""
    try:
        _unmute_pc()
    except OSError as exc:
        _wrong(_SHOWN["mute_stays"].format(why=exc))
        return False
    return True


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
    if args.state == "on" and not _lift_pc_mute():
        return 1
    if args.authority is not None and not _set_authority(new, args.authority):
        return 1
    print(f"pc audio: {pc_audio_summary(new.audio)}")
    if args.apps is not None or args.all_output or args.authority is not None:
        return 0 if restart_if_running() else 1
    try:
        apply_pc_audio()
    except config.ConfigError as exc:
        _wrong(exc)
        return 1
    return 0


def _set_authority(new: config.Config, authority: str) -> bool:
    """Keep and audit the requested PC-audio authority setting."""
    granted = authority == "on"
    try:
        save_authority(new.audio, paths.audio_authority_file(), granted=granted)
    except OSError as exc:
        _wrong(_SHOWN["authority_not_saved"].format(why=exc))
        return False
    AuditLog(paths.audit_file(), privacy=new.privacy).record(
        "pc_audio_authority", granted=granted, source=new.audio.pc_audio_source, via="cli"
    )
    return True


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
        print(_SHOWN["wake"].format(summary=_wake_summary(cfg.audio)))
        _print_wake_models(cfg)
        return 0
    new = cfg.model_copy(update={"audio": cfg.audio.model_copy(update=update)})
    try:
        new = config.Config.model_validate(new.model_dump())
    except ValueError as exc:
        print(f"jarvis: wake value refused: {exc}", file=sys.stderr)
        return 2
    config.save(new, base=cfg)
    print(_SHOWN["wake"].format(summary=_wake_summary(new.audio)))
    _print_wake_models(new)
    if new.audio.wake_engine == "azure" and not Path(new.audio.azure_keyword_model).is_file():
        print(_SHOWN["azure_no_file"])
    return 0 if restart_if_running() else 1


def _wake_summary(audio: config.AudioConfig) -> str:
    if audio.wake_engine == "azure":
        return _SHOWN["azure"].format(model=audio.azure_keyword_model or _SHOWN["azure_not_set"])
    own = "".join(
        _SHOWN["livekit_own"].format(name=name, threshold=audio.wake_thresholds[name])
        for name in audio.wake_words
        if name in audio.wake_thresholds
    )
    words = ", ".join(audio.wake_words)
    return _SHOWN["livekit"].format(words=words, threshold=audio.wake_threshold, own=own)


def _print_wake_models(cfg: config.Config) -> None:
    """List each LiveKit wake word model: on or off, and any that is on but has no file."""
    folder = cfg.data_dir / WAKE_DIR
    found = sorted(
        path.stem
        for path in folder.glob(f"*{WAKE_SUFFIX}")
        if path.is_file() and re.fullmatch(config.WAKE_WORD_PATTERN, path.stem)
    )
    for name in sorted({*found, *cfg.audio.wake_words}):
        line = _SHOWN["wake_on" if name in cfg.audio.wake_words else "wake_off"]
        own = cfg.audio.wake_thresholds.get(name)
        threshold = "" if own is None else _SHOWN["wake_own"].format(threshold=own)
        file = f"{folder / name}{WAKE_SUFFIX}"
        missing = "" if name in found else _SHOWN["wake_no_file"].format(file=file)
        print(line.format(name=name, threshold=threshold, missing=missing))


def cmd_language(args: argparse.Namespace) -> int:
    """List the languages Jarvis hears and speaks, or add or remove one it hears."""
    cfg = load_config()
    if args.action != "list" and not args.code:
        _wrong(_SHOWN["language_which"].format(action=args.action))
        return 2
    code = languages.heard_code(args.code or "")
    if args.action == "list":
        args.language_answer = _language_answer(cfg.audio)
        _print_languages(cfg.audio)
        return 0
    try:
        heard = (
            languages.added(cfg.audio, code)
            if args.action == "add"
            else languages.removed(cfg.audio, code)
        )
    except languages.LanguageError as exc:
        _wrong(exc)
        return 2
    changed = heard != cfg.audio.transcribe_languages
    new = cfg
    if changed:
        new = cfg.model_copy(
            update={"audio": cfg.audio.model_copy(update={"transcribe_languages": heard})}
        )
        new = config.Config.model_validate(new.model_dump())
        config.save(new, base=cfg)
        AuditLog(paths.audit_file(), privacy=cfg.privacy).record(
            "setting_changed",
            setting="audio.transcribe_languages",
            was=cfg.audio.transcribe_languages,
            to=heard,
            source="cli",
        )
    args.language_answer = _language_answer(new.audio) | {"changed": changed}
    _print_change(args.action, code, new.audio, changed=changed)
    return 0 if not changed or restart_if_running() else 1


def _language_answer(audio: config.AudioConfig) -> dict[str, object]:
    found = languages.engine(audio)
    return {
        "heard": [
            {"code": code, "name": languages.name_of(code), "engine_hears": found.hears(code)}
            for code in audio.transcribe_languages
        ],
        "spoken": [{"code": code, "name": name} for code, name in languages.spoken(audio).items()],
        "engine": {
            "engine": found.engine or "whisper",
            "model": found.model,
            "languages": None if found.codes is None else sorted(found.codes),
            "source": found.why,
        },
    }


def _print_languages(audio: config.AudioConfig) -> None:
    found = languages.engine(audio)
    print(_SHOWN["heard"].format(engine=found.shown))
    for code in audio.transcribe_languages:
        line = _SHOWN["heard_one"].format(code=code, name=languages.name_of(code))
        if found.hears(code) is False:
            line += _SHOWN["heard_not"].format(why=found.why)
        print(line)
    if found.codes is None:
        print(cliout.note(_SHOWN["heard_unknown"].format(why=found.why)))
    elif more := len(found.codes - set(audio.transcribe_languages)):
        print(_SHOWN["heard_more"].format(more=more))
    spoken = languages.spoken(audio)
    print(_SHOWN["spoken"].format(names=", ".join(spoken.values())))
    print(_SHOWN["spoken_asked" if len(spoken) > 1 else "spoken_piper"])


def _print_change(action: str, code: str, audio: config.AudioConfig, *, changed: bool) -> None:
    name = languages.name_of(code)
    heard = ", ".join(audio.transcribe_languages)
    said = _SHOWN[f"language_{action}" if changed else f"language_{action}_same"]
    print(said.format(name=name, code=code, heard=heard))
    spoken = languages.spoken_code(code, audio)
    if spoken is None:
        print(_SHOWN["language_no_voice"].format(name=name))
    else:
        print(_SHOWN["language_voice"].format(name=languages.spoken(audio)[spoken]))
