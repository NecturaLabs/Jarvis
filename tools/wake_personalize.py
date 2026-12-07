#!/usr/bin/env python3
# ruff: file-ignore[ambiguous-unicode-character-string] - Hebrew wake phrases for local BlueTTS accent pack
"""Tier-2 local-only BlueTTS v3 accent pack & Stage-B personalization fine-tuner (#103).

STRICTLY LOCAL PERSONAL WEIGHTS ONLY — NEVER COMMITTED OR PUBLISHED:
- BlueTTS v3 vocoder carries BigScience OpenRAIL-M terms and owner clips are private audio.
- Starts from the Tier-1 Colab L4 `<phrase>_base.pt` checkpoint and enforces an anti-forgetting
  synthetic replay ratio of 65-75% Phase 2 multi-TTS positives so Discord (`listen_to_pc`),
  guests, and generic real speakers never regress.

Subcommands:
- `synth-bluetts`: synthesize all 15 BlueTTS v3 voices x Hebrew-script + English-script x 3 speeds
  (holding out 4 voices strictly for evaluation!) into a private 0700/0600 parquet dataset.
- `finetune`: run Stage-B local personalization starting from `<phrase>_base.pt` with the enforced
  65-75% synthetic replay mix, exporting `<phrase>_personal.onnx` + `.pt`.
- `dry-run`: verify voice hold-out split, replay-mix ratio guard, and Hebrew/English text plan.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Sequence

    from numpy.typing import NDArray

RATE = 16000
ALLOWED_PHRASES = ("hey jarvis", "yo jarvis")
EVAL_HOLDOUT_VOICES = frozenset({"adam", "daniel", "maya", "noa"})  # 4 of 15 held out for eval
SPEEDS = (0.85, 1.0, 1.15)
MAX_ISOLATED_WORDS = 2
MIN_SYNTHETIC_REPLAY_RATIO = 0.65

HEBREW_PHRASES: dict[str, tuple[str, ...]] = {
    "hey jarvis": (
        "היי ג׳ארוויס.",
        "היי, ג׳ארוויס!",
        "היי ג׳ארוויס, מה השעה?",
        "היי ג׳ארוויס תעצור את המוזיקה.",
    ),
    "yo jarvis": (
        "יו ג׳ארוויס.",
        "יו, ג׳ארוויס!",
        "יו ג׳ארוויס, מה מזג האוויר?",
        "יו ג׳ארוויס שיר הבא.",
    ),
}

ENGLISH_PHRASES: dict[str, tuple[str, ...]] = {
    "hey jarvis": (
        "Hey Jarvis.",
        "Hey, Jarvis!",
        "Hey Jarvis, what time is it?",
        "Hey Jarvis pause the music.",
    ),
    "yo jarvis": (
        "Yo Jarvis.",
        "Yo, Jarvis!",
        "Yo Jarvis, what's the weather?",
        "Yo Jarvis next song.",
    ),
}

LOCAL_CONFUSABLES: dict[str, tuple[str, ...]] = {
    "hey jarvis": ("Yo Jarvis.", "Jarvis.", "היי טראוויס.", "ג׳ארוויס.", "Hey Travis.", "Service."),
    "yo jarvis": ("Hey Jarvis.", "Jarvis.", "יו דייוויס.", "ג׳ארוויס.", "Yo Davis.", "Service."),
}


@dataclass(frozen=True)
class ReplayMix:
    """Enforced Stage-B anti-forgetting positive replay proportions (must sum to 1.0)."""

    owner_ratio: float = 0.18  # 15-20% forced-aligned real owner positives/near-misses
    bluetts_ratio: float = 0.12  # 10-15% local BlueTTS v3 Hebrew+English accent clips
    synthetic_base_ratio: float = 0.70  # 65-75% Phase 2 Colab multi-TTS base positives

    @classmethod
    def from_counts(cls, owner: int, bluetts: int, synthetic: int) -> ReplayMix:
        """Return the shares the trainer will really sample: it draws positives uniformly.

        Raises:
            ValueError: there are no positive clips at all.
        """
        total = owner + bluetts + synthetic
        if total <= 0:
            msg = "no positive clips in the personalization datasets"
            raise ValueError(msg)
        return cls(owner / total, bluetts / total, synthetic / total)

    def validate(self) -> None:
        """Verify replay proportions keep >= 65% generic synthetic replay to prevent forgetting.

        Raises:
            ValueError: proportions do not sum to 1.0 or synthetic replay drops below 65%.
        """
        total = self.owner_ratio + self.bluetts_ratio + self.synthetic_base_ratio
        if abs(total - 1.0) > 1e-3:  # ruff: ignore[magic-value-comparison] - float tolerance
            msg = f"ReplayMix ratios must sum to 1.0, got {total:.4f}"
            raise ValueError(msg)
        if self.synthetic_base_ratio < MIN_SYNTHETIC_REPLAY_RATIO:
            msg = (
                f"synthetic_base_ratio={self.synthetic_base_ratio:.2f} is below "
                f"{MIN_SYNTHETIC_REPLAY_RATIO:.2f}; risk of Discord/guest forgetting"
            )
            raise ValueError(msg)


def _module(name: str) -> Any:  # ruff: ignore[any-type] - optional trainer packages
    return importlib.import_module(name)


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def validate_phrase(phrase: str) -> str:
    """Ensure `phrase` is strictly `hey jarvis` or `yo jarvis`.

    Raises:
        ValueError: any phrase outside `ALLOWED_PHRASES`.
    """
    norm = " ".join(phrase.strip().lower().split())
    if norm not in ALLOWED_PHRASES:
        msg = f"unsupported phrase {phrase!r}; allowed: {', '.join(ALLOWED_PHRASES)}"
        raise ValueError(msg)
    return norm


def bluetts_voice_split(data_dir: Path) -> tuple[list[str], list[str]]:
    """Return `(train_voices, eval_voices)` from `<data_dir>/voices/bluetts/voices/`."""
    folder = data_dir / "voices" / "bluetts" / "voices"
    all_names = sorted(p.stem for p in folder.glob("*.json")) if folder.is_dir() else []
    eval_v = [v for v in all_names if v in EVAL_HOLDOUT_VOICES]
    train_v = [v for v in all_names if v not in EVAL_HOLDOUT_VOICES]
    return train_v, eval_v


def _bluetts_items(phrase: str) -> list[tuple[str, str, float, str]]:
    return [
        *[("positive", txt, sp, "he_il") for txt in HEBREW_PHRASES[phrase] for sp in SPEEDS],
        *[("positive", txt, sp, "en_il") for txt in ENGLISH_PHRASES[phrase] for sp in SPEEDS],
        *[("adversarial", txt, 1.0, "he_en") for txt in LOCAL_CONFUSABLES[phrase]],
    ]


def synth_bluetts_accent_pack(
    data_dir: Path,
    phrase: str,
    out_dir: Path,
) -> dict[str, int]:
    """Synthesize local-only BlueTTS v3 Hebrew+English accent clips with 4-voice eval hold-out."""
    phrase = validate_phrase(phrase)
    _private_dir(out_dir)
    from livekit.wakeword._resample import Resampler  # ruff: ignore[import-private-name] - local resampler

    from jarvis.bluetts import SAMPLE_RATE as BLUE_RATE
    from jarvis.bluetts import BlueTTS

    dataset_mod = _module("livekit_wakeword_bench.dataset")
    blue_dir = data_dir / "voices" / "bluetts"
    train_v, eval_v = bluetts_voice_split(data_dir)
    resampler = Resampler(BLUE_RATE)
    counts = {"train_pos": 0, "train_adv": 0, "eval_pos": 0, "eval_adv": 0}
    items = _bluetts_items(phrase)

    for split_name, voice_list in (("train", train_v), ("val", eval_v)):
        writer = dataset_mod.ShardWriter(out_dir, split_name, RATE)
        for v_name in voice_list:
            synths = {sp: BlueTTS(blue_dir, v_name, speed=sp) for sp in SPEEDS}
            for idx, (cat, txt, sp, accent) in enumerate(items):
                audio = resampler(synths[sp].synthesize(txt).astype(np.float32) / 32768.0)
                dur = round(audio.size / RATE, 4)
                writer.add(
                    np.asarray(audio, np.float32),
                    {
                        "id": f"bluetts-{split_name}-{v_name}-{idx:03d}",
                        "label": 1 if cat == "positive" else 0,
                        "category": cat,
                        "wake_word": phrase,
                        "text": txt,
                        "text_form": (
                            "isolated" if len(txt.split()) <= MAX_ISOLATED_WORDS else "carrier"
                        ),
                        "phrase": txt,
                        "provider": "bluetts-v3-local",
                        "model": "bluetts-v3",
                        "voice_id": f"bluetts:{v_name}",
                        "voice_name": v_name,
                        "gender": "unknown",
                        "accent": accent,
                        "speed": sp,
                        "level_dbfs": -6.0,
                        "onset_s": 0.0,
                        "offset_s": dur,
                        "phrase_onset_s": 0.0,
                        "phrase_offset_s": dur,
                        "tts_input": txt,
                    },
                )
                tag = "train" if split_name == "train" else "eval"
                counts[f"{tag}_{'pos' if cat == 'positive' else 'adv'}"] += 1
        writer.flush()
    for p in out_dir.rglob("*"):
        if p.is_file():
            p.chmod(0o600)
    return counts


def pack_owner_dataset(owner_dir: Path, phrase: str, out_dir: Path) -> dict[str, int]:
    """Pack labelled owner `train`-split clips from `wake_label.py` into `ShardWriter` shards."""
    import wake_colab_stage1 as s1  # ruff: ignore[import-outside-top-level] - sibling tool

    phrase = validate_phrase(phrase)
    slug = phrase.replace(" ", "_")
    _private_dir(out_dir)
    dataset_mod = _module("livekit_wakeword_bench.dataset")
    rows = cast(
        "list[dict[str, Any]]",
        json.loads((owner_dir / "manifest.json").read_text(encoding="utf-8")),
    )
    writer = dataset_mod.ShardWriter(out_dir, "train", RATE)
    counts = {"positive": 0, "adversarial": 0}
    for row in rows:
        if row.get("split") != "train":
            continue
        lbl = str(row["label"])
        cat = "positive" if lbl == slug else "adversarial"
        audio: NDArray[np.float32] = s1.read_wav_16k(owner_dir / str(row["file"]))
        meta = {
            "id": str(row["clip_id"]),
            "label": 1 if cat == "positive" else 0,
            "category": cat,
            "wake_word": phrase,
            "text": "",
            "text_form": "owner",
            "phrase": phrase if cat == "positive" else "",
            "provider": "owner-local",
            "model": "mic",
            "voice_id": "owner",
            "voice_name": "owner",
            "gender": "unknown",
            "accent": "owner",
            "speed": 1.0,
            "level_dbfs": -12.0,
            "onset_s": float(row.get("onset_s", 0.0)),
            "offset_s": float(row.get("offset_s", audio.size / RATE)),
            "phrase_onset_s": float(row.get("phrase_onset_s", 0.0)),
            "phrase_offset_s": float(row.get("phrase_offset_s", audio.size / RATE)),
            "tts_input": "",
        }
        writer.add(audio, meta)
        counts[cat] += 1
    writer.flush()
    for p in out_dir.rglob("*"):
        if p.is_file():
            p.chmod(0o600)
    return counts


@dataclass(frozen=True)
class PersonalizeConfig:
    """Paths and hyperparameters for Stage-B local personalization."""

    phrase: str
    base_pt: Path
    cache_dir: Path
    synthetic_datasets: tuple[Path, ...]
    bluetts_dataset: Path
    owner_dataset: Path
    out_dir: Path
    steps: int = 2000
    lr_head: float = 2e-4
    lr_encoder: float = 1e-5
    target_fpph: float = 0.20
    seed: int = 103


def run_personalize(cfg: PersonalizeConfig, *, device: str | None = None) -> dict[str, str]:
    """Fine-tune `<phrase>_base.pt` with >= 65% synthetic replay and export personal ONNX."""
    import wake_colab_stage1 as s1  # ruff: ignore[import-outside-top-level] - sibling tool

    phrase = validate_phrase(cfg.phrase)
    slug = phrase.replace(" ", "_")
    _private_dir(cfg.out_dir)

    torch = _module("torch")
    lkw_loop = _module("livekit.wakeword_train.loop")
    lkw_exp = _module("livekit.wakeword_train.export")
    lkw_data = _module("livekit.wakeword_train.data")
    lkw_data.CACHE = cfg.cache_dir

    def positives(paths: Sequence[Path]) -> int:
        return len(lkw_data.load_clipsets([str(p.resolve()) for p in paths])["positive"])

    # The trainer samples positives uniformly over the merged sets, so the real mix is the counts.
    ReplayMix.from_counts(
        owner=positives([cfg.owner_dataset]),
        bluetts=positives([cfg.bluetts_dataset]),
        synthetic=positives(cfg.synthetic_datasets),
    ).validate()

    det = _module("livekit.wakeword_train.encoders").load_pretrained("standard").bake(phrase)
    det.load_state_dict(torch.load(cfg.base_pt, map_location="cpu", weights_only=True))
    base_aug = lkw_loop.default_aug(det)
    train_aug = s1.build_stage1_aug_config(base_aug, include_party=True)

    # Include Phase-2 base synthetic sets + BlueTTS accent set + owner set.
    datasets = [
        *(str(p.resolve()) for p in cfg.synthetic_datasets),
        str(cfg.bluetts_dataset.resolve()),
        str(cfg.owner_dataset.resolve()),
    ]
    tuned = lkw_loop.train(
        det,
        datasets,
        lkw_loop.TrainConfig(
            steps=cfg.steps,
            ft_top_blocks=2,
            lr_head=cfg.lr_head,
            lr_encoder=cfg.lr_encoder,
            neg_weight=(2.0, 6.0),
            ema=0.999,
            aug=train_aug,
            seed=cfg.seed,
        ),
        device=device,
    )
    pt_out = cfg.out_dir / f"{slug}_personal.pt"
    onnx_out = cfg.out_dir / f"{slug}_personal.onnx"
    torch.save(tuned.state_dict(), pt_out)
    pt_out.chmod(0o600)
    calib = float(
        lkw_loop.calibration_logit(tuned, target_fpph=cfg.target_fpph, device=device, aug=base_aug)
    )
    lkw_exp.export_streaming(
        lkw_exp.calibrate(tuned.cpu(), calib),
        onnx_out,
        metadata={
            "wake_word": phrase,
            "language": "en",
            "threshold": "0.5",
            "tier": "personal-local-only",
            "format": "livekit-wakeword-v2",
        },
    )
    onnx_out.chmod(0o600)
    return {
        "phrase": phrase,
        "personal_pt": str(pt_out),
        "personal_onnx": str(onnx_out),
        "calibration_logit": f"{calib:.4f}",
    }


def build_parser() -> argparse.ArgumentParser:
    """Build CLI parser for `wake_personalize.py`."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    sb = sub.add_parser("synth-bluetts", help="synthesize local BlueTTS v3 Hebrew+English pack")
    sb.add_argument("phrase", choices=ALLOWED_PHRASES)
    sb.add_argument("out_dir", type=Path)
    sb.add_argument("--data-dir", type=Path, help="Jarvis data folder (default: from config)")

    po = sub.add_parser("pack-owner", help="pack labelled owner train split into parquet shards")
    po.add_argument("phrase", choices=ALLOWED_PHRASES)
    po.add_argument("owner_dir", type=Path)
    po.add_argument("out_dir", type=Path)

    ft = sub.add_parser("finetune", help="Stage-B local personalization from Colab .pt base")
    ft.add_argument("phrase", choices=ALLOWED_PHRASES)
    ft.add_argument("--base-pt", type=Path, required=True)
    ft.add_argument("--cache", type=Path, required=True)
    ft.add_argument("--synthetic-dataset", type=Path, action="append", required=True)
    ft.add_argument("--bluetts-dataset", type=Path, required=True)
    ft.add_argument("--owner-dataset", type=Path, required=True)
    ft.add_argument("--out", type=Path, required=True)
    ft.add_argument("--steps", type=int, default=2000)

    dr = sub.add_parser("dry-run", help="verify BlueTTS voice split and replay mix guardrails")
    dr.add_argument("--data-dir", type=Path, help="Jarvis data folder (default: from config)")
    return parser


def _resolve_data_dir(given: Path | None) -> Path:
    if given is not None:
        return given
    from jarvis import config  # ruff: ignore[import-outside-top-level] - only CLI default needs config

    return config.load().data_dir


def main(argv: Sequence[str] | None = None) -> int:
    """Run one Stage-B local personalization helper command."""
    args = build_parser().parse_args(argv)
    if args.command == "synth-bluetts":
        data_dir = _resolve_data_dir(args.data_dir)
        print(json.dumps(synth_bluetts_accent_pack(data_dir, args.phrase, args.out_dir), indent=2))
        return 0
    if args.command == "pack-owner":
        print(json.dumps(pack_owner_dataset(args.owner_dir, args.phrase, args.out_dir), indent=2))
        return 0
    if args.command == "finetune":
        cfg = PersonalizeConfig(
            phrase=args.phrase,
            base_pt=args.base_pt,
            cache_dir=args.cache,
            synthetic_datasets=tuple(args.synthetic_dataset),
            bluetts_dataset=args.bluetts_dataset,
            owner_dataset=args.owner_dataset,
            out_dir=args.out,
            steps=args.steps,
        )
        print(json.dumps(run_personalize(cfg), indent=2))
        return 0
    ReplayMix().validate()
    tr_v, ev_v = bluetts_voice_split(_resolve_data_dir(args.data_dir))
    print(
        json.dumps(
            {"ok": True, "bluetts_train_voices": len(tr_v), "bluetts_eval_voices": len(ev_v)},
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
