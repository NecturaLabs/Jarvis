#!/usr/bin/env python3
"""Colab L4 Stage-2 bidirectional acoustic verifier (S2-A) trainer & INT8 ONNX exporter.

Strict scope: 2-phrase non-streaming bidirectional verifier for `hey_jarvis` and `yo_jarvis`,
plus a 3rd auxiliary class (`singing_or_music`) so Stage-2 learns to suppress sung/musical false
triggers that fool streaming Stage-1 models.

ONNX contract (`format=jarvis-wake-verifier-v1`):
- Input `audio`: float32 `[1, 32000]` (2.0 s @ 16 kHz in [-1, 1])
- Output `probs`: float32 `[1, 3]` = `[P(hey_jarvis), P(yo_jarvis), P(singing_or_music)]`
- Metadata: `format=jarvis-wake-verifier-v1`, `phrases=hey_jarvis,yo_jarvis`, `sample_rate=16000`
- Runtime budget: <= 60 ms p95 on 1 CPU thread, 0% idle CPU, 0 GPU/VRAM, zero new dependencies.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import onnxruntime as ort

if TYPE_CHECKING:
    from collections.abc import Sequence

    from numpy.typing import NDArray

RATE = 16000
WINDOW_S = 2.0
WINDOW_SAMPLES = int(RATE * WINDOW_S)  # 32000
N_MELS = 64
N_FFT = 400
HOP_LENGTH = 160  # 10 ms -> 201 frames for 2.0 s
VERIFIER_FORMAT = "jarvis-wake-verifier-v1"
VERIFIER_PHRASES = "hey_jarvis,yo_jarvis"
NUM_CLASSES = 3  # [hey_jarvis, yo_jarvis, singing_or_music]
LABEL_HEY = 0
LABEL_YO = 1
LABEL_SINGING = 2


@dataclass(frozen=True)
class VerifierConfig:
    """Architecture and training hyperparameters for S2-A bidirectional verifier."""

    d_model: int = 160
    n_heads: int = 4
    n_layers: int = 4
    conv_kernel: int = 9
    dropout: float = 0.1
    epochs: int = 20
    batch_size: int = 64
    lr: float = 3e-4
    seed: int = 42


def _module(name: str) -> Any:  # ruff: ignore[any-type] - optional Colab/training packages
    return importlib.import_module(name)


def _hz_to_mel(hz: NDArray[np.float32]) -> NDArray[np.float32]:
    return np.asarray(2595.0 * np.log10(1.0 + hz / 700.0), dtype=np.float32)


def _mel_to_hz(mel: NDArray[np.float32]) -> NDArray[np.float32]:
    return np.asarray(700.0 * (10.0 ** (mel / 2595.0) - 1.0), dtype=np.float32)


def mel_filterbank(
    sr: int = RATE,
    n_fft: int = N_FFT,
    n_mels: int = N_MELS,
    fmin: float = 50.0,
    fmax: float = 7600.0,
) -> NDArray[np.float32]:
    """Compute a triangular Slaney-style mel filterbank `[n_fft // 2 + 1, n_mels]` in pure NumPy."""
    n_bins = n_fft // 2 + 1
    freqs = np.linspace(0.0, sr / 2.0, n_bins, dtype=np.float32)
    m_min, m_max = _hz_to_mel(np.array([fmin, fmax], dtype=np.float32))
    mel_pts = np.linspace(float(m_min), float(m_max), n_mels + 2, dtype=np.float32)
    hz_pts = _mel_to_hz(mel_pts)
    fb = np.zeros((n_bins, n_mels), dtype=np.float32)
    for m in range(n_mels):
        left, center, right = float(hz_pts[m]), float(hz_pts[m + 1]), float(hz_pts[m + 2])
        up = (freqs - left) / max(center - left, 1e-6)
        down = (right - freqs) / max(right - center, 1e-6)
        fb[:, m] = np.maximum(0.0, np.minimum(up, down))
    return fb


def build_verifier_module(cfg: VerifierConfig | None = None) -> Any:  # ruff: ignore[any-type] - torch.nn.Module
    """Build the PyTorch S2-A non-streaming bidirectional Conformer-lite verifier.

    Takes raw `audio [B, 32000]` float32 and returns `probs [B, 3]` post-sigmoid so the exported
    ONNX graph needs zero external audio/mel libraries at runtime.
    """
    torch = _module("torch")
    nn = _module("torch.nn")
    c = cfg or VerifierConfig()
    fb = mel_filterbank()

    class _LogMelFrontend(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            # Fixed DFT real/imag basis implemented via Conv1d so ONNX export uses pure standard ops
            # (zero STFT/Complex ops, 100% compatible with INT8 quantization and ORT CPU).
            window = np.hanning(N_FFT).astype(np.float32)
            t = np.arange(N_FFT, dtype=np.float32)
            k = np.arange(N_FFT // 2 + 1, dtype=np.float32)[:, None]
            angle = 2.0 * math.pi * k * t[None, :] / N_FFT
            cos_w = (np.cos(angle) * window[None, :])[:, None, :]
            sin_w = (np.sin(angle) * window[None, :])[:, None, :]
            self.register_buffer("cos_w", torch.from_numpy(cos_w))
            self.register_buffer("sin_w", torch.from_numpy(sin_w))
            self.register_buffer("mel_fb", torch.from_numpy(fb))

        def forward(self, audio: Any) -> Any:  # ruff: ignore[any-type] - torch Tensor
            x = audio.unsqueeze(1)  # [B, 1, 32000]
            re = nn.functional.conv1d(x, self.cos_w, stride=HOP_LENGTH, padding=N_FFT // 2)
            im = nn.functional.conv1d(x, self.sin_w, stride=HOP_LENGTH, padding=N_FFT // 2)
            power = re * re + im * im  # [B, F, T]
            mel = torch.matmul(power.transpose(1, 2), self.mel_fb)  # [B, T, M]
            log_mel = torch.log(torch.clamp(mel, min=1e-6))
            mean = log_mel.mean(dim=1, keepdim=True)
            std = log_mel.std(dim=1, keepdim=True) + 1e-5
            return (log_mel - mean) / std

    class _BiConformerBlock(nn.Module):
        def __init__(self, d: int, heads: int, kernel: int, drop: float) -> None:
            super().__init__()
            self.norm_attn = nn.LayerNorm(d)
            self.attn = nn.MultiheadAttention(d, heads, dropout=drop, batch_first=True)
            self.norm_conv = nn.LayerNorm(d)
            self.pw1 = nn.Conv1d(d, d * 2, kernel_size=1)
            self.dw = nn.Conv1d(d, d, kernel_size=kernel, padding=kernel // 2, groups=d)
            self.conv_norm = nn.GroupNorm(1, d)
            self.pw2 = nn.Conv1d(d, d, kernel_size=1)
            self.norm_ff = nn.LayerNorm(d)
            self.ff = nn.Sequential(
                nn.Linear(d, d * 2), nn.SiLU(), nn.Dropout(drop), nn.Linear(d * 2, d)
            )
            self.drop = nn.Dropout(drop)

        def forward(self, x: Any) -> Any:  # ruff: ignore[any-type] - torch Tensor
            h = self.norm_attn(x)
            attn_out, _ = self.attn(h, h, h, need_weights=False)
            x1 = x + self.drop(attn_out)
            hc = self.norm_conv(x1).transpose(1, 2)
            hc = nn.functional.glu(self.pw1(hc), dim=1)
            hc = self.pw2(nn.functional.silu(self.conv_norm(self.dw(hc))))
            x2 = x1 + self.drop(hc.transpose(1, 2))
            return x2 + self.drop(self.ff(self.norm_ff(x2)))

    class _WakeVerifierNet(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.frontend = _LogMelFrontend()
            # 2x strided depthwise-separable temporal subsampling: 201 -> 51 frames.
            self.sub = nn.Sequential(
                nn.Conv1d(N_MELS, c.d_model, kernel_size=5, stride=2, padding=2),
                nn.SiLU(),
                nn.Conv1d(c.d_model, c.d_model, kernel_size=5, stride=2, padding=2),
                nn.SiLU(),
            )
            self.blocks = nn.ModuleList(
                [
                    _BiConformerBlock(c.d_model, c.n_heads, c.conv_kernel, c.dropout)
                    for _ in range(c.n_layers)
                ]
            )
            self.out_norm = nn.LayerNorm(c.d_model)
            self.pool_attn = nn.Linear(c.d_model, 1)
            self.head = nn.Linear(c.d_model * 2, NUM_CLASSES)

        def forward_logits(self, audio: Any) -> Any:  # ruff: ignore[any-type] - torch Tensor
            x = self.frontend(audio).transpose(1, 2)  # [B, M, T]
            x = self.sub(x).transpose(1, 2)  # [B, T/4, D]
            for blk in self.blocks:
                x = blk(x)
            x = self.out_norm(x)
            w = torch.softmax(self.pool_attn(x), dim=1)
            mean = (w * x).sum(dim=1)
            var = (w * (x - mean.unsqueeze(1)) ** 2).sum(dim=1)
            std = torch.sqrt(torch.clamp(var, min=1e-6))
            return self.head(torch.cat([mean, std], dim=-1))

        def forward(self, audio: Any) -> Any:  # ruff: ignore[any-type] - torch Tensor
            return torch.sigmoid(self.forward_logits(audio))

    return _WakeVerifierNet()


def export_verifier_onnx(
    model: Any,  # ruff: ignore[any-type] - torch.nn.Module
    out_fp32: Path,
    *,
    out_int8: Path | None = None,
) -> dict[str, str]:
    """Export `model` to FP32 ONNX (with `jarvis-wake-verifier-v1` metadata) and optional INT8."""
    torch = _module("torch")
    onnx = _module("onnx")
    out_fp32.parent.mkdir(parents=True, exist_ok=True)
    model.eval().cpu()
    dummy = torch.zeros(1, WINDOW_SAMPLES, dtype=torch.float32)
    torch.onnx.export(
        model,
        (dummy,),
        str(out_fp32),
        input_names=["audio"],
        output_names=["probs"],
        opset_version=17,
        dynamo=False,
    )
    proto = onnx.load(str(out_fp32))
    meta = {
        "format": VERIFIER_FORMAT,
        "phrases": VERIFIER_PHRASES,
        "sample_rate": str(RATE),
        "window_samples": str(WINDOW_SAMPLES),
    }
    for k, v in meta.items():
        entry = proto.metadata_props.add()
        entry.key = k
        entry.value = v
    onnx.save(proto, str(out_fp32))
    out: dict[str, str] = {"fp32": str(out_fp32)}
    if out_int8 is not None:
        quant = _module("onnxruntime.quantization")
        quant.quantize_dynamic(
            str(out_fp32),
            str(out_int8),
            weight_type=quant.QuantType.QUInt8,
        )
        out["int8"] = str(out_int8)
    return out


def verify_onnx_contract(onnx_path: Path, *, runs: int = 30) -> dict[str, Any]:
    """Verify ONNX input/output contract, metadata, and measure 1-thread CPU latency (p50/p95).

    Raises:
        RuntimeError: the model violates the `jarvis-wake-verifier-v1` contract.
    """
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    sess = ort.InferenceSession(
        str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"]
    )
    meta = dict(sess.get_modelmeta().custom_metadata_map)
    if meta.get("format") != VERIFIER_FORMAT:
        msg = f"{onnx_path}: expected format={VERIFIER_FORMAT}, got {meta.get('format')!r}"
        raise RuntimeError(msg)
    in0 = sess.get_inputs()[0]
    out0 = sess.get_outputs()[0]
    if in0.name != "audio" or out0.name != "probs":
        msg = f"{onnx_path}: expected audio->probs, got {in0.name}->{out0.name}"
        raise RuntimeError(msg)
    rng = np.random.default_rng(0)
    sample = (rng.standard_normal((1, WINDOW_SAMPLES)) * 0.05).astype(np.float32)
    for _ in range(5):
        probs = np.asarray(sess.run(None, {"audio": sample})[0], dtype=np.float32)
    if probs.shape != (1, NUM_CLASSES) or not np.all((probs >= 0.0) & (probs <= 1.0)):
        msg = f"{onnx_path}: invalid probs output shape={probs.shape}"
        raise RuntimeError(msg)
    times_ms: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        sess.run(None, {"audio": sample})
        times_ms.append((time.perf_counter() - t0) * 1000.0)
    p50, p95 = (float(v) for v in np.percentile(times_ms, [50, 95]))
    return {
        "ok": True,
        "path": str(onnx_path),
        "size_mb": round(onnx_path.stat().st_size / 1e6, 2),
        "metadata": meta,
        "p50_ms": round(p50, 2),
        "p95_ms": round(p95, 2),
        "max_ms": round(float(max(times_ms)), 2),
    }


def extract_verifier_window(
    audio: NDArray[np.float32],
    trigger_sample: int,
    *,
    post_s: float = 0.4,
) -> NDArray[np.float32]:
    """Extract a 2.0 s window `[t_trigger - (2.0 - post_s), t_trigger + post_s]` (zero-padded)."""
    end = trigger_sample + int(post_s * RATE)
    start = end - WINDOW_SAMPLES
    out = np.zeros(WINDOW_SAMPLES, dtype=np.float32)
    src_lo = max(0, start)
    src_hi = min(audio.size, end)
    if src_hi > src_lo:
        dst_lo = src_lo - start
        out[dst_lo : dst_lo + (src_hi - src_lo)] = audio[src_lo:src_hi]
    return out


def build_parser() -> argparse.ArgumentParser:
    """Build CLI parser for Stage-2 verifier helper."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    dr = sub.add_parser("dry-run", help="build S2-A net, export FP32+INT8 ONNX, benchmark CPU")
    dr.add_argument("out_dir", type=Path)
    vr = sub.add_parser("verify", help="verify an exported Stage-2 ONNX verifier contract & speed")
    vr.add_argument("onnx_path", type=Path)
    vr.add_argument("--runs", type=int, default=50)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run a Stage-2 verifier helper command."""
    args = build_parser().parse_args(argv)
    if args.command == "verify":
        print(json.dumps(verify_onnx_contract(args.onnx_path, runs=args.runs), indent=2))
        return 0
    model = build_verifier_module(VerifierConfig())
    exported = export_verifier_onnx(
        model,
        args.out_dir / "wake_verifier_fp32.onnx",
        out_int8=args.out_dir / "wake_verifier_int8.onnx",
    )
    report: dict[str, Any] = {"exported": exported}
    for kind, path in exported.items():
        report[kind] = verify_onnx_contract(Path(path), runs=30)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
