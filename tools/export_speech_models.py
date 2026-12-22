#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12,<3.15"
# dependencies = [
#   "torch==2.11.0", "torchaudio==2.11.0", "onnx==1.21.0", "onnxruntime==1.32.0", "numpy==2.5.5",
#   "einops==0.8.2", "rotary-embedding-torch==0.9.2", "torchinfo==1.8.0",
# ]
# [[tool.uv.index]]
# name = "pytorch-cpu"
# url = "https://download.pytorch.org/whl/cpu"
# explicit = true
# [tool.uv.sources]
# torch = { index = "pytorch-cpu" }
# torchaudio = { index = "pytorch-cpu" }
# ///
"""Turn one PyTorch checkpoint into the ONNX file Jarvis runs, and check both say the same.

`tools/get_speech_tools.py` runs this, in an environment of its own:
`export_speech_models.py cleaner|natural <folder> <out.onnx>`. The folder holds `weights.pt` and
the source files that define the model, each already checked against its pinned sha256.
"""

import argparse
import importlib
import os
import sys
import warnings
from pathlib import Path

os.environ["ORT_DISABLE_TELEMETRY"] = "1"  # read as ONNX Runtime loads (`jarvis_host`)

import numpy as np
import onnxruntime as ort
import torch
from torch import nn
from torch.nn import functional

CLOSE = 0.01  # the furthest the two may be apart; masks and marks are around 1


def _package(folder: Path, name: str) -> None:
    """Have the upstream files import each other as the package they came from."""
    (folder / "__init__.py").touch()
    sys.path.insert(0, str(folder.parent))
    sys.modules[name] = importlib.import_module(folder.name)


class _Cleaner(nn.Module):
    """MossFormer2's mask network, its bands and frequencies in the order Jarvis gives them."""

    def __init__(self, folder: Path) -> None:
        super().__init__()
        source = importlib.import_module(f"{folder.name}.mossformer2")
        self.net = source.MossFormer_MaskNet(
            in_channels=180, out_channels=512, out_channels_final=961
        )
        saved = torch.load(folder / "weights.pt", map_location="cpu", weights_only=True)
        saved = saved.get("model", saved)
        kept = {}
        for name in self.net.state_dict():
            kept[name] = next(v for k, v in saved.items() if k == name or k.endswith(f".{name}"))
        self.net.load_state_dict(kept)

    def forward(self, bands: torch.Tensor) -> torch.Tensor:
        return self.net(bands.transpose(1, 2))


def _encode(self: nn.Module, x: torch.Tensor) -> torch.Tensor:
    """Run the encoder as upstream does, with the padding worked out inside the graph.

    Upstream works it out in Python, which would fix it at the length of the example.
    """
    x = self.layer_norm(x + self.pos_conv(x.transpose(1, 2)).transpose(1, 2))
    length = x.size(1)
    x = functional.pad(x, (0, 0, 0, (-length) % self.required_seq_len_multiple))
    beyond = torch.arange(x.size(1))[None] >= length
    x = x.transpose(0, 1)
    for layer in self.layers:
        x = layer(x, beyond)
    return x.transpose(0, 1)[:, :length]


class _Natural(nn.Module):
    """UTMOS, for 16 kHz sound."""

    def __init__(self, folder: Path) -> None:
        super().__init__()
        encoders = importlib.import_module(f"{folder.name}.fairseq_alt")
        strong = folder / "model.py"  # it lived one folder down
        strong.write_text(
            strong.read_text(encoding="utf-8").replace("from ..fairseq_alt", "from .fairseq_alt"),
            encoding="utf-8",
        )
        self.net = importlib.import_module(f"{folder.name}.model").UTMOS22Strong()
        self.net.load_state_dict(
            torch.load(folder / "weights.pt", map_location="cpu", weights_only=True)
        )
        for kind in vars(encoders).values():
            if isinstance(kind, type) and hasattr(kind, "build_encoder_layer"):
                self.upstream, kind.forward = (kind, kind.forward), _encode

    def forward(self, wave: torch.Tensor) -> torch.Tensor:
        return self.net(wave, 16000)


def _agree(plain: list[np.ndarray], made: Path, name: str, tests: list[torch.Tensor]) -> bool:
    session = ort.InferenceSession(str(made), providers=["CPUExecutionProvider"])
    for expected, test in zip(plain, tests, strict=True):
        got = session.run(None, {name: test.numpy()})[0]
        apart = float(np.abs(expected - got).max())
        print(f"{tuple(test.shape)}: at most {apart:.1e} apart")
        if expected.shape != got.shape or apart > CLOSE:
            return False
    return True


def main() -> int:
    """Export the model; 0 when the ONNX file says what PyTorch says."""
    warnings.filterwarnings("ignore")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", choices=("cleaner", "natural"))
    parser.add_argument("folder", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    folder = args.folder.resolve()
    renamed = folder.with_name("upstream_" + folder.name.strip(".").replace("-", "_"))
    folder.rename(renamed)  # a module's name
    try:
        _package(renamed, "upstream")
        torch.manual_seed(0)
        out = renamed / args.out.name
        if args.model == "cleaner":
            model, names, along = _Cleaner(renamed).eval(), ("fbank", "mask"), "frames"
            tests = [torch.randn(1, frames, 180) for frames in (60, 321, 1250)]
        else:
            model, names, along = _Natural(renamed).eval(), ("wave", "score"), "samples"
            tests = [torch.randn(1, count) * 0.1 for count in (16000, 32000, 70001)]
        with torch.no_grad():
            plain = _upstream(model, tests)
            axes = {names[0]: {1: along}} | ({names[1]: {1: along}} if along == "frames" else {})
            torch.onnx.export(
                model, (tests[1],), str(out), input_names=[names[0]], output_names=[names[1]],
                dynamic_axes=axes, opset_version=17, dynamo=False,
            )  # fmt: skip
        return 0 if _agree(plain, out, names[0], tests) else 1
    finally:
        renamed.rename(folder)


def _upstream(model: nn.Module, tests: list[torch.Tensor]) -> list[np.ndarray]:
    """Return what the model says as upstream wrote it."""
    if not isinstance(model, _Natural):
        return [model(test).numpy() for test in tests]
    kind, forward = model.upstream
    kind.forward = forward
    said = [model(test).numpy() for test in tests]
    kind.forward = _encode
    return said


if __name__ == "__main__":
    sys.exit(main())
