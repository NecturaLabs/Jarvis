#!/usr/bin/env python3
"""Make a BlueTTS voice from recordings of a person who agreed to it, and speak with it (ADR 0059).

    uv run python tools/voice_clone.py build me --mic
    uv run python tools/voice_clone.py build sam ~/recordings/sam --best --fit
    uv run python tools/voice_clone.py say me "First sentence." "Second one." --out ~/me.wav
    uv run python tools/voice_clone.py rank ~/recordings/sam

`build` takes 16-bit WAV files and folders of them, or what Jarvis's voice library holds of the
microphone (`--mic`) or of PC audio (`--pc`). Background noise is removed, pauses are kept inside
each utterance by default (preserving natural cadence for the reference encoder), and only the
person the speaker models agree on is kept. `--best` first finds the share of the recordings that
makes the closest voice, `--fit` then searches around it with two-stage CMA-ES (on-manifold
acoustic-tangent search followed by per-token and duration-style refinement). `say` speaks each
sentence `--takes` times, has Jarvis's speech to text listen, and keeps the take without wrong
words that sounds most like the person. It plays nothing.

Voices are kept in `<data_dir>/voices/cloned/`, readable only by you, and are in none of Jarvis's
lists of voices. Recordings stay on this PC; what `say` made goes to `audio.speech_server` when
that is set. Clone only a person who agreed: BlueTTS's vocoder licence forbids anything else.
`tools/get_speech_tools.py` fetches the models. Exit status: 0 done, 1 not.
"""

import argparse
import json
import logging
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from jarvis import config, paths
from jarvis.secretfile import private_folder, read_private, write_private
from jarvis_host.audio.clean import CLEANER_MODEL, Cleaner
from jarvis_host.cli.run import transcribers
from jarvis_host.cloning import recordings
from jarvis_host.cloning.fit import (
    HEARD,
    HELD,
    LEAST,
    Mark,
    calibrate_gain_db,
    evaluate,
    fit,
    pick,
    split,
)
from jarvis_host.cloning.judges import (
    FILES,
    JUDGES,
    Judges,
    ParallelJudges,
    best_first,
    best_first_curated,
    voiced,
)
from jarvis_host.cloning.pocket import (
    MIMI_ENCODER,
    POCKET_RATE,
    PROMPT_S,
    PocketEncoder,
    pick_prompt,
    pocket_speaker,
)
from jarvis_host.cloning.say import TAKES, BatchedSpeaker, Booth, speaker
from jarvis_host.cloning.voice import (
    ENCODER,
    RATE,
    SAME_SPEAKER,
    Encoder,
    Style,
    enough,
    read_style,
)

if TYPE_CHECKING:
    from numpy.typing import NDArray

BLUETTS = "voices/bluetts"
POCKETTTS = "voices/pockettts"
CLONED = "voices/cloned"
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_ACCENTS: dict[str, str] = {"us": "en-us", "gb": "en-gb-x-rp", "british": "en-gb-x-rp"}
_CONSENSUS_THRESHOLDS: tuple[float, ...] = (0.72, 0.68)  # CAM++ and ResNet34 minimum agreement
_MIN_SCHEDULE_LEN = 2


def _espeak_voice(accent: str) -> str:
    chosen = accent.strip().lower()
    return _ACCENTS.get(chosen, chosen)


def _parse_cfg_schedule(raw: str | None) -> list[float] | None:
    if not raw:
        return None
    try:
        vals = [float(part.strip()) for part in raw.split(",") if part.strip()]
    except ValueError as exc:
        msg = f"invalid --cfg-schedule {raw!r}: use comma-separated numbers such as 2.0,3.6"
        raise CloneError(msg) from exc
    if len(vals) < _MIN_SCHEDULE_LEN:
        msg = "--cfg-schedule needs at least two numbers, such as 2.0,3.6"
        raise CloneError(msg)
    return vals


class CloneError(Exception):
    """The voice could not be made or used."""


def _needs(data_dir: Path, *files: str) -> None:
    missing = [file for file in files if not (data_dir / file).is_file()]
    if missing:
        msg = f"not in {data_dir}: {', '.join(missing)} (run tools/get_speech_tools.py)"
        raise CloneError(msg)


def _voice_file(data_dir: Path, name: str, engine: str = "bluetts") -> Path:
    if not _NAME.fullmatch(name):
        msg = f"{name!r} is no name for a voice: use a to z, 0 to 9 and dashes"
        raise CloneError(msg)
    suffix = ".npz" if engine == "pockettts" else ".json"
    return data_dir / CLONED / f"{name}{suffix}"


def _resolve_voice(data_dir: Path, name: str, engine: str | None) -> tuple[Path, str]:
    if engine is not None:
        return _voice_file(data_dir, name, engine), engine
    blue = _voice_file(data_dir, name, "bluetts")
    pocket = _voice_file(data_dir, name, "pockettts")
    if pocket.is_file() and not blue.is_file():
        return pocket, "pockettts"
    return blue, "bluetts"


def _given(args: argparse.Namespace) -> list[Path]:
    library = (
        paths.live_state_dir() / "voice-library",
        paths.sandbox_state_dir() / "voice-library",
    )
    files = recordings.find(args.recordings)
    for source in ("mic", "pc"):
        if getattr(args, source):
            files += recordings.from_library(library, source)
    if not files:
        msg = "no recordings were given or found"
        raise CloneError(msg)
    return files


def _load_clips(
    files: list[Path],
    cleaner: Cleaner | None,
    *,
    do_split: bool,
    strip_pauses: bool = False,
) -> list[recordings.Clip]:
    if not do_split:
        return [
            recordings.ready(
                file, cleaner, strip_pauses=strip_pauses, level_db=recordings.REF_LEVEL_DB
            )
            for file in files
        ]
    out: list[recordings.Clip] = []
    for file in files:
        out.extend(
            recordings.ready_split(
                file, cleaner, strip_pauses=strip_pauses, level_db=recordings.REF_LEVEL_DB
            )
        )
    return out


def _speaker_sims(clips: list[recordings.Clip], judges: Judges) -> list[float]:
    if not clips:
        return []
    audio = [voiced(c.samples, c.rate) for c in clips]
    all_sims = []
    for model in judges.match:
        vecs = np.stack([model(a) for a in audio])
        med = np.median(vecs, axis=0)
        med /= np.linalg.norm(med)
        all_sims.append(vecs @ med)
    return [float(x) for x in np.mean(all_sims, axis=0)]


def _saved_voice(  # ruff: ignore[too-many-parameters] - style, speaker, calibration and CLI options
    style: Style,
    used: list[recordings.Clip],
    real: NDArray[np.float32],
    args: argparse.Namespace,
    *,
    gain_db: float,
    mark: Mark | None,
    cfg_schedule: list[float] | None,
) -> dict[str, object]:
    about: dict[str, object] = {
        "recordings": len(used),
        "seconds": round(recordings.total_seconds(used)),
    }
    if mark is not None:
        about["likeness"] = round(mark.match, 4)
        about["referee"] = round(mark.referee, 4)
        about["natural"] = round(mark.natural, 3)
    saved: dict[str, object] = style.payload() | {
        "gain_db": gain_db,
        "metadata": about,
        "speaker": real.tolist(),
    }
    if espeak_voice := _espeak_voice(args.accent):
        saved["espeak_voice"] = espeak_voice
    if args.steps is not None:
        saved["total_step"] = args.steps
    if args.cfg is not None:
        saved["cfg_scale"] = args.cfg
    if cfg_schedule is not None:
        saved["cfg_schedule"] = cfg_schedule
    if args.sway is not None:
        saved["sway"] = args.sway
    if args.speed_scale is not None:
        saved["speed_scale"] = {"en": args.speed_scale}
    return saved


def _build_pocket(args: argparse.Namespace, data_dir: Path) -> None:  # ruff: ignore[too-many-locals]
    """Make a Pocket TTS `.npz` voice from recordings and save it.

    Raises:
        CloneError: Required models or usable single-speaker recordings are missing.
    """
    from jarvis_host import pockettts

    target = _voice_file(data_dir, args.name, "pockettts")
    _needs(
        data_dir,
        f"{POCKETTTS}/{MIMI_ENCODER}",
        *(f"{POCKETTTS}/{file}" for file in pockettts.MODEL_FILES),
        *(() if args.no_clean else (CLEANER_MODEL,)),
        *(f"{JUDGES}/{file}" for file in FILES),
    )
    cleaner = None if args.no_clean else Cleaner(data_dir / CLEANER_MODEL)
    encoder, judges = PocketEncoder(data_dir / POCKETTTS), Judges(data_dir / JUDGES)
    files = _given(args)
    loaded = _load_clips(files, cleaner, do_split=args.split, strip_pauses=args.strip_pauses)
    clips, _ = recordings.of_one_speaker(
        loaded,
        lambda c: judges.match[0](voiced(c.samples, c.rate)),
        _CONSENSUS_THRESHOLDS[0],
        extra=[(lambda c: judges.match[1](voiced(c.samples, c.rate)), _CONSENSUS_THRESHOLDS[1])],
    )
    print(
        f"{len(files)} recordings, {len(clips)} of one speaker (consensus), "
        f"{recordings.total_seconds(clips):.0f} s of speech"
    )
    if not clips:
        msg = "no usable single-speaker recordings found"
        raise CloneError(msg)
    qualities = [judges.quality(c) for c in clips]
    sims = _speaker_sims(clips, judges)
    order = best_first_curated(qualities, sims, [c.seconds for c in clips])
    ranked = [clips[i] for i in order]
    mark: Mark | None = None
    if args.best and len(ranked) >= LEAST:
        good = np.random.default_rng(3).permutation(len(ranked) // 2)
        out = {int(i) for i in good[: min(HELD, len(ranked) // 4)]}
        heard = [clip for i, clip in enumerate(ranked) if i not in out]
        held = [ranked[i] for i in sorted(out)]
        emb, used, mark = pick_prompt(
            heard,
            held,
            encoder,
            judges,
            data_dir / POCKETTTS,
            prompt_s=args.prompt_seconds,
            temperature=args.temperature,
            lsd_steps=args.lsd_steps,
            precision=args.precision,
        )
    else:
        emb, used = encoder.voice(ranked, max_s=args.prompt_seconds)
    speak_fn = pocket_speaker(
        data_dir / POCKETTTS,
        temperature=args.temperature,
        lsd_steps=args.lsd_steps,
        precision=args.precision,
    )
    gain_db = calibrate_gain_db(speak_fn, emb, rate=POCKET_RATE)
    real = judges.match[0].together(voiced(c.samples, c.rate) for c in ranked[:HEARD])
    meta: dict[str, object] = {
        "recordings": len(used),
        "seconds": round(recordings.total_seconds(used), 2),
        "prompt_frames": int(emb.shape[1]),
        "gain_db": gain_db,
        "temperature": (
            args.temperature if args.temperature is not None else pockettts.DEFAULT_TEMPERATURE
        ),
        "lsd_steps": args.lsd_steps if args.lsd_steps is not None else pockettts.DEFAULT_LSD_STEPS,
        "precision": args.precision if args.precision is not None else pockettts.DEFAULT_PRECISION,
        "speaker": real.tolist(),
    }
    if mark is not None:
        meta["likeness"] = round(mark.match, 4)
        meta["referee"] = round(mark.referee, 4)
        meta["natural"] = round(mark.natural, 3)
    private_folder(target.parent)
    pockettts.save_voice_npz(target, emb, meta)
    print(
        f"wrote {target}, from {len(used)} recordings "
        f"({emb.shape[1]} frames, gain_db={gain_db:+.2f})"
    )


def build(args: argparse.Namespace, data_dir: Path) -> None:  # ruff: ignore[too-many-locals]
    """Make a voice from the recordings and save it."""
    if getattr(args, "engine", "bluetts") == "pockettts":
        _build_pocket(args, data_dir)
        return
    target = _voice_file(data_dir, args.name)
    _needs(
        data_dir,
        f"{BLUETTS}/{ENCODER}",
        *(() if args.no_clean else (CLEANER_MODEL,)),
        *(f"{JUDGES}/{file}" for file in FILES),
    )
    cfg_schedule = _parse_cfg_schedule(args.cfg_schedule)
    cleaner = None if args.no_clean else Cleaner(data_dir / CLEANER_MODEL)
    encoder, judges = Encoder(data_dir / BLUETTS), Judges(data_dir / JUDGES)
    espeak_voice = _espeak_voice(args.accent)
    speed = args.speed_scale if args.speed_scale is not None else 1.0
    speak_fn = speaker(
        data_dir / BLUETTS,
        espeak_voice=espeak_voice,
        steps=args.steps,
        cfg_scale=args.cfg,
        cfg_schedule=cfg_schedule,
        sway=args.sway,
        speed=speed,
    )
    files = _given(args)
    loaded = _load_clips(files, cleaner, do_split=args.split, strip_pauses=args.strip_pauses)
    extra_filter = [
        (lambda c, m=model: m(voiced(c.samples, c.rate)), thr)
        for model, thr in zip(judges.match, _CONSENSUS_THRESHOLDS, strict=True)
    ]
    clips, _ = recordings.of_one_speaker(loaded, encoder.who, SAME_SPEAKER, extra=extra_filter)
    print(
        f"{len(files)} recordings, {len(clips)} of one speaker (consensus), "
        f"{recordings.total_seconds(clips):.0f} s of speech"
    )
    if not enough(clips):
        print("that is little speech: the voice will be less alike", file=sys.stderr)
    trial = (
        split(clips, judges, speak_fn, speaker_sims=_speaker_sims(clips, judges))
        if args.best or args.fit
        else None
    )
    if trial is None:
        if args.best or args.fit:
            print("too few recordings to choose from or fit to: using them all", file=sys.stderr)
        used, style = clips, encoder.voice(clips)
    else:
        used = pick(trial, encoder) if args.best else trial.heard
        hear = (
            transcribers(config.load(), str, settings_file="voxtype-clone.toml")[1]
            if args.fit and args.check_words
            else None
        )
        if args.fit:
            batched = BatchedSpeaker(
                data_dir / BLUETTS,
                espeak_voice=espeak_voice,
                steps=args.steps,
                cfg_scale=args.cfg,
                cfg_schedule=cfg_schedule,
                sway=args.sway or 0.0,
                speed=speed,
            )
            pjudges = ParallelJudges(data_dir / JUDGES)
            try:
                style = fit(
                    trial,
                    encoder,
                    used,
                    rounds=args.rounds,
                    hear=hear,
                    batched_speak=batched,
                    parallel_judges=pjudges,
                    stages=args.stages,
                )
            finally:
                pjudges.close()
        else:
            style = encoder.voice([*used, *trial.held])
    # Kept with the voice, so that `say` knows the person without the recordings.
    real = judges.match[0].together(voiced(c.samples, c.rate) for c in clips[:HEARD])
    gain_db = calibrate_gain_db(speak_fn, style)
    saved = _saved_voice(
        style,
        used,
        real,
        args,
        gain_db=gain_db,
        mark=trial.mark(style) if trial else None,
        cfg_schedule=cfg_schedule,
    )
    private_folder(target.parent)
    write_private(target, json.dumps(saved))
    print(f"wrote {target}, from {len(used)} recordings (gain_db={gain_db:+.2f})")


def say(args: argparse.Namespace, data_dir: Path) -> None:  # ruff: ignore[too-many-locals]
    """Speak each sentence in the voice and write them as one WAV file.

    Raises:
        CloneError: there is no such voice, or a model is missing.
    """
    _needs(data_dir, *(f"{JUDGES}/{file}" for file in FILES))
    voice, engine = _resolve_voice(data_dir, args.name, getattr(args, "engine", None))
    if not voice.is_file():
        msg = f"no voice is called {args.name}: make it with `build {args.name}`"
        raise CloneError(msg)
    judges = Judges(data_dir / JUDGES)
    hear = None
    if not args.unchecked:
        hear = transcribers(config.load(), str, settings_file="voxtype-clone.toml")[1]
    if engine == "pockettts":
        from jarvis_host import pockettts

        emb, meta = pockettts.load_voice_npz(voice)
        real = np.asarray(meta["speaker"], np.float32) if "speaker" in meta else None
        speak_fn = pocket_speaker(
            data_dir / POCKETTTS,
            temperature=(
                args.temperature if args.temperature is not None else meta.get("temperature")
            ),
            lsd_steps=args.lsd_steps if args.lsd_steps is not None else meta.get("lsd_steps"),
            precision=args.precision if args.precision is not None else meta.get("precision"),
            gain_db=meta.get("gain_db"),
        )
        booth = Booth(
            speak_fn,
            (
                (lambda sound: float(judges.match[0](voiced(sound, POCKET_RATE)) @ real))
                if real is not None
                else (lambda _sound: 0.0)
            ),
            hear,
            rate=POCKET_RATE,
        )
        sounds = _speak_sentences(booth, emb, args.text, args.takes)
        out_rate = POCKET_RATE
    else:
        saved = read_private(voice)
        if saved is None:
            msg = f"no voice is called {args.name}: make it with `build {args.name}`"
            raise CloneError(msg)
        parsed = json.loads(saved)
        style_obj = read_style(saved)
        real = np.asarray(parsed["speaker"], np.float32)
        raw_espeak = parsed.get("espeak_voice")
        espeak_voice = _espeak_voice(args.accent) or (
            raw_espeak if isinstance(raw_espeak, str) else ""
        )
        cfg_schedule = _parse_cfg_schedule(args.cfg_schedule) or parsed.get("cfg_schedule")
        speed_map = parsed.get("speed_scale")
        default_speed = (
            float(speed_map.get(args.language, 1.0)) if isinstance(speed_map, dict) else 1.0
        )
        blue_booth = Booth(
            speaker(
                data_dir / BLUETTS,
                args.language,
                espeak_voice=espeak_voice,
                steps=args.steps if args.steps is not None else parsed.get("total_step"),
                cfg_scale=args.cfg if args.cfg is not None else parsed.get("cfg_scale"),
                cfg_schedule=cfg_schedule,
                sway=args.sway if args.sway is not None else parsed.get("sway"),
                speed=args.speed_scale if args.speed_scale is not None else default_speed,
            ),
            lambda sound: float(judges.match[0](voiced(sound, RATE)) @ real),
            hear,
        )
        sounds = _speak_sentences(blue_booth, style_obj, args.text, args.takes)
        out_rate = RATE
    pcm = np.rint(np.clip(np.concatenate(sounds), -1, 1) * 32767).astype(np.int16)
    recordings.write_wav(args.out, pcm, out_rate)
    print(f"wrote {args.out} ({len(pcm) / out_rate:.1f} s)")


def _speak_sentences[V](
    booth: Booth[V], voice_data: V, lines: list[str], takes: int
) -> list[NDArray[np.float32]]:
    sounds = []
    for sentence in lines:
        take = booth.best_take(sentence, voice_data, takes)
        heard = "not checked" if take.wrong is None else f"{take.wrong} wrong words"
        print(f"likeness {take.likeness:.2f}, {heard}: {sentence}")
        sounds.append(take.sound)
    return sounds


def eval_voice(args: argparse.Namespace, data_dir: Path) -> None:  # ruff: ignore[too-many-locals]
    """Measure a built voice in single-take live mode against speaker-filtered reference clips.

    Raises:
        CloneError: there is no such voice, no usable reference recordings, or a model is missing.
    """
    _needs(data_dir, *(f"{JUDGES}/{file}" for file in FILES))
    voice, engine = _resolve_voice(data_dir, args.name, getattr(args, "engine", None))
    if not voice.is_file():
        msg = f"no voice is called {args.name}: make it with `build {args.name}`"
        raise CloneError(msg)
    judges = Judges(data_dir / JUDGES)
    loaded = [
        clip
        for clip in _load_clips(_given(args), None, do_split=args.split, strip_pauses=False)
        if clip.seconds >= recordings.LEAST_S
    ]
    if not loaded:
        msg = "no usable reference recordings found"
        raise CloneError(msg)
    clips, _ = recordings.of_one_speaker(
        loaded,
        lambda c: judges.match[0](voiced(c.samples, c.rate)),
        _CONSENSUS_THRESHOLDS[0],
        extra=[(lambda c: judges.match[1](voiced(c.samples, c.rate)), _CONSENSUS_THRESHOLDS[1])],
    )
    hear = None
    if not args.unchecked:
        hear = transcribers(config.load(), str, settings_file="voxtype-clone.toml")[1]
    if engine == "pockettts":
        from jarvis_host import pockettts

        emb, meta = pockettts.load_voice_npz(voice)
        speak_fn = pocket_speaker(
            data_dir / POCKETTTS,
            temperature=(
                args.temperature if args.temperature is not None else meta.get("temperature")
            ),
            lsd_steps=args.lsd_steps if args.lsd_steps is not None else meta.get("lsd_steps"),
            precision=args.precision if args.precision is not None else meta.get("precision"),
        )
        report = evaluate(emb, speak_fn, judges, clips[:HEARD], hear=hear, rate=POCKET_RATE)
    else:
        saved = read_private(voice)
        if saved is None:
            msg = f"no voice is called {args.name}: make it with `build {args.name}`"
            raise CloneError(msg)
        parsed = json.loads(saved)
        style = read_style(saved)
        raw_espeak = parsed.get("espeak_voice")
        espeak_voice = _espeak_voice(args.accent) or (
            raw_espeak if isinstance(raw_espeak, str) else ""
        )
        cfg_schedule = _parse_cfg_schedule(args.cfg_schedule) or parsed.get("cfg_schedule")
        speed_map = parsed.get("speed_scale")
        default_speed = float(speed_map.get("en", 1.0)) if isinstance(speed_map, dict) else 1.0
        speak_fn = speaker(
            data_dir / BLUETTS,
            espeak_voice=espeak_voice,
            steps=args.steps if args.steps is not None else parsed.get("total_step"),
            cfg_scale=args.cfg if args.cfg is not None else parsed.get("cfg_scale"),
            cfg_schedule=cfg_schedule,
            sway=args.sway if args.sway is not None else parsed.get("sway"),
            speed=args.speed_scale if args.speed_scale is not None else default_speed,
        )
        report = evaluate(style, speak_fn, judges, clips[:HEARD], hear=hear)
    heard = "not checked" if report.wrong is None else f"{report.wrong} wrong words"
    print(
        f"{args.name}: match={report.match:.4f}, referee={report.referee:.4f} "
        f"(utt={report.ref_utt_mean:.4f}), natural={report.natural:.3f} "
        f"(min={report.natural_min:.2f}), F0={report.f0_med:.1f}Hz "
        f"(IQR={report.f0_iqr_st:.2f}st), LTAS={report.ltas_dist:.2f}dB, "
        f"dBFS={report.dbfs:.2f} (gain_db={report.gain_db:+.2f}), {heard}, "
        f"{report.ms_per_sentence:.1f} ms/sent ({report.rtf:.2f}x RT)"
    )


def rank(args: argparse.Namespace, data_dir: Path) -> None:
    """Print the recordings, the best sounding first."""
    _needs(data_dir, *(f"{JUDGES}/{file}" for file in FILES))
    judges = Judges(data_dir / JUDGES)
    clips = _load_clips(_given(args), None, do_split=args.split)
    clips = [clip for clip in clips if clip.seconds >= recordings.LEAST_S]
    marks = [judges.quality(clip) for clip in clips]
    print("speech  background  natural  up to Hz  seconds  recording")
    for i in best_first(marks) if clips else []:
        q, clip = marks[i], clips[i]
        print(
            f"{q.speech:6.2f}  {q.background:10.2f}  {q.natural:7.2f}  {q.top_hz:8.0f}"
            f"  {clip.seconds:7.1f}  {clip.path}"
        )


def _add_inference_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--accent", default="", help="English accent (us, gb, or espeak voice)")
    parser.add_argument("--steps", type=int, default=None, help="BlueTTS flow steps override")
    parser.add_argument("--cfg", type=float, default=None, help="BlueTTS CFG scale override")
    parser.add_argument(
        "--cfg-schedule",
        default=None,
        help="Comma-separated CFG ramp across flow steps (e.g. 2.0,3.6)",
    )
    parser.add_argument(
        "--sway", type=float, default=None, help="Sway sampling coefficient in [-0.9, 0.9]"
    )
    parser.add_argument(
        "--speed-scale", type=float, default=None, help="Per-voice English speed scale (e.g. 0.96)"
    )
    parser.add_argument(
        "--temperature", type=float, default=None, help="Pocket TTS sampling temperature (0 to 2)"
    )
    parser.add_argument(
        "--lsd-steps", type=int, default=None, help="Pocket TTS flow LSD steps (1 to 16)"
    )
    parser.add_argument(
        "--precision",
        choices=("mixed", "int8", "fp32"),
        default=None,
        help="Pocket TTS ONNX precision override",
    )


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(required=True)
    made = sub.add_parser("build", help="make a voice")
    made.add_argument("name")
    made.add_argument(
        "--engine",
        choices=("bluetts", "pockettts"),
        default="bluetts",
        help="target TTS engine (default: bluetts)",
    )
    made.add_argument(
        "--prompt-seconds",
        type=float,
        default=PROMPT_S,
        help=f"Pocket TTS audio prompt length in seconds (default: {PROMPT_S:g})",
    )
    made.add_argument("--best", action="store_true", help="choose the recordings that clone best")
    made.add_argument("--fit", action="store_true", help="search for a closer voice (CMA-ES)")
    made.add_argument("--rounds", type=int, default=50, help="Stage 1 search rounds for --fit")
    made.add_argument(
        "--stages", type=int, choices=(1, 2), default=2, help="1=manifold only, 2=+50-token polish"
    )
    made.add_argument("--check-words", action="store_true", help="reject --fit if WER worsens")
    made.add_argument("--no-clean", action="store_true", help="leave the background noise in")
    made.add_argument(
        "--strip-pauses",
        action="store_true",
        help="cut internal pauses before encoding (default keeps natural cadence)",
    )
    _add_inference_flags(made)
    made.set_defaults(run=build)
    ranked = sub.add_parser("rank", help="list recordings, the best sounding first")
    ranked.set_defaults(run=rank)
    checked = sub.add_parser("eval", help="score a built voice in live single-take mode")
    checked.add_argument("name")
    checked.add_argument(
        "--engine", choices=("bluetts", "pockettts"), default=None, help="engine (auto by file)"
    )
    _add_inference_flags(checked)
    checked.add_argument("--unchecked", action="store_true", help="skip speech-to-text WER check")
    checked.set_defaults(run=eval_voice)
    for command in (made, ranked, checked):
        command.add_argument("recordings", nargs="*", type=Path, help="WAV files or folders")
        command.add_argument("--mic", action="store_true", help="the library's microphone clips")
        command.add_argument("--pc", action="store_true", help="the library's PC audio clips")
        command.add_argument(
            "--split", action="store_true", help="split long recordings on pauses first"
        )
    spoken = sub.add_parser("say", help="speak with a voice")
    spoken.add_argument("name")
    spoken.add_argument("text", nargs="+", help="one sentence each")
    spoken.add_argument("--out", type=Path, required=True)
    spoken.add_argument("--language", default="en")
    spoken.add_argument(
        "--engine", choices=("bluetts", "pockettts"), default=None, help="engine (auto by file)"
    )
    _add_inference_flags(spoken)
    spoken.add_argument("--takes", type=int, default=TAKES)
    spoken.add_argument("--unchecked", action="store_true", help="have nobody listen to the words")
    spoken.set_defaults(run=say)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the command; 0 when it is done."""
    logging.basicConfig(format="%(message)s")
    logging.getLogger("jarvis_host.cloning").setLevel(logging.INFO)
    args = _arguments(argv)
    try:
        args.run(args, config.load().data_dir)
    except (CloneError, OSError, ValueError) as exc:
        print(f"voice_clone: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
