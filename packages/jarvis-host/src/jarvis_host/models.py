"""The model files Jarvis loads and the upstream releases their sha256 digests are pinned to.

`jarvisctl doctor` hashes each file it locates and looks the digest up here. A digest is listed only
when it was confirmed against the upstream release itself; a file that matches nothing is not an
error (a newer release, a different build), only a note. A release `tools/get_models.py`
fetches also names its size and where it goes in `data_dir`; the tool holds where it is published.
"""

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

CHUNK_SIZE = 1 << 20


@dataclass(frozen=True, slots=True)
class KnownModel:
    """One file of one upstream release."""

    role: str  # which file it is: wake, vad, kokoro-model, kokoro-voices, vision, soulx-*
    project: str
    version: str  # the release's version or tag
    sha256: str
    licence: str  # SPDX identifier
    size: int = 0  # its size in bytes, for a release `tools/get_models.py` fetches
    file: str = ""  # where it goes under `data_dir`, for a release that tool fetches
    url: str = ""  # set by that tool from its own table (`get_models.URLS`), never here


@dataclass(frozen=True, slots=True)
class Verdict:
    """The digest of a local file and the release it matches, if any."""

    digest: str
    known: KnownModel | None


KNOWN_MODELS: tuple[KnownModel, ...] = (
    KnownModel(
        role="wake",
        project="LiveKit hey_jarvis",
        version="2.1.3",
        sha256="8b554c50809888ac14f67fa21acc3bd85e58f5678ee4f2be5d0041f9a2e62843",
        licence="Apache-2.0",
        size=7_406_177,
        file="wake/hey_jarvis.onnx",
    ),
    KnownModel(
        role="vad",
        project="Silero VAD",
        version="6.2.3",
        sha256=contract.LIMITS["speech_detector"]["sha256"],
        licence="MIT",
        size=2_327_524,
        file="vad/silero_vad.onnx",
    ),
    KnownModel(
        role="kokoro-model",
        project="Kokoro ONNX (kokoro-onnx release kokoro-v1.0.onnx)",
        version="model-files-v1.1",
        sha256="beb0d1848dee9a49da392cc3df26958d46cfa35d321edf434f52949153f0df3a",
        licence="Apache-2.0",
        size=325_505_369,
        file="voices/kokoro/kokoro-v1.0.onnx",
    ),
    KnownModel(
        role="kokoro-voices",
        project="Kokoro ONNX (kokoro-onnx release voices-v1.0.bin)",
        version="model-files-v1.1",
        sha256="bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
        licence="Apache-2.0",
        size=28_214_398,
        file="voices/kokoro/voices-v1.0.bin",
    ),
    KnownModel(
        role="bluetts-duration",
        project=(
            "BlueTTS v3 duration predictor (notmax123/BlueV3-onnx duration_predictor_style.onnx)"
        ),
        version="e9fbcd90b01e0f265c176ce00533bb14fc329944",
        sha256="46197a2c10f06e151adc6dd109082889e6aaf903c46ce25d798eebaa7b07e313",
        licence="MIT",
        size=1_524_267,
        file="voices/bluetts/duration_predictor_style.onnx",
    ),
    KnownModel(
        role="bluetts-text-encoder",
        project="BlueTTS v3 text encoder (notmax123/BlueV3-onnx text_encoder.onnx)",
        version="e9fbcd90b01e0f265c176ce00533bb14fc329944",
        sha256="9dd84651a48048dce980d9d54c11fd3c04170602fb4f9e66957c08eeee2e55ba",
        licence="MIT",
        size=27_951_369,
        file="voices/bluetts/text_encoder.onnx",
    ),
    KnownModel(
        role="bluetts-flow",
        project="BlueTTS v3 flow estimator (notmax123/BlueV3-onnx vector_estimator.int8.onnx)",
        version="e9fbcd90b01e0f265c176ce00533bb14fc329944",
        sha256="0f9ac63e1e501a1b4996d508b2c3b1aeb5d4ff4b4e91aa5e46fdbe9dc967f61e",
        licence="MIT",
        size=66_080_072,
        file="voices/bluetts/vector_estimator.int8.onnx",
    ),
    KnownModel(
        role="bluetts-vocoder",
        project=(
            "BlueTTS v3 vocoder (notmax123/BlueV3-onnx vocoder.onnx, fine-tuned from Supertonic-3)"
        ),
        version="e9fbcd90b01e0f265c176ce00533bb14fc329944",
        sha256="054a700e9ef17d43de203212dca335fa2cd000cd9ca7701df49fcc544b49ccbe",
        licence="LicenseRef-BigScience-OpenRAIL-M",
        size=101_428_551,
        file="voices/bluetts/vocoder.onnx",
    ),
    KnownModel(
        role="bluetts-renikud",
        project="RenikudPlus Hebrew G2P (notmax123/RenikudPlus model_int8.onnx)",
        version="679c56ca449d41873fb8ff7711ddf7563d28198f",
        sha256="0337468fad56eadf5ecc7becfdf21648a4d668de41de5bc27e860141b5afcadd",
        licence="Apache-2.0",
        size=311_605_741,
        file="voices/bluetts/renikud_int8.onnx",
    ),
    KnownModel(
        role="pockettts-text-cond",
        project=(
            "Pocket TTS text conditioner "
            "(KevinAHM/pocket-tts-onnx english_2026-04 text_conditioner.onnx)"
        ),
        version="58a6d00cf13d239b6748cb0769f35c580a8f606c",
        sha256="4ecee995fb69f85c7a7493d11f7b5ee15d9950facc7ab3f5c9c49ef1e03847bb",
        licence="CC-BY-4.0",
        size=16_388_344,
        file="voices/pockettts/text_conditioner.onnx",
    ),
    KnownModel(
        role="pockettts-flow-main",
        project=(
            "Pocket TTS Flow-LM transformer "
            "(KevinAHM/pocket-tts-onnx english_2026-04 flow_lm_main_int8.onnx)"
        ),
        version="58a6d00cf13d239b6748cb0769f35c580a8f606c",
        sha256="f9bd8106b79a0192c1c43399ab938fb24900a95c1c599870d75a884e99000116",
        licence="CC-BY-4.0",
        size=76_341_079,
        file="voices/pockettts/flow_lm_main_int8.onnx",
    ),
    KnownModel(
        role="pockettts-flow-net",
        project=(
            "Pocket TTS flow matching head "
            "(KevinAHM/pocket-tts-onnx english_2026-04 flow_lm_flow.onnx)"
        ),
        version="58a6d00cf13d239b6748cb0769f35c580a8f606c",
        sha256="085d239f68897e28fb06e95c743738ad8b8c092ee6dc55f5491313e81ff08062",
        licence="CC-BY-4.0",
        size=39_097_095,
        file="voices/pockettts/flow_lm_flow.onnx",
    ),
    KnownModel(
        role="pockettts-mimi-decoder",
        project=(
            "Pocket TTS Mimi 24 kHz decoder "
            "(KevinAHM/pocket-tts-onnx english_2026-04 mimi_decoder.onnx)"
        ),
        version="58a6d00cf13d239b6748cb0769f35c580a8f606c",
        sha256="86f038caa02a96a0ff9c25526a0ff43a4906c418197ed72d3e30f720ac7ce802",
        licence="CC-BY-4.0",
        size=41_471_926,
        file="voices/pockettts/mimi_decoder.onnx",
    ),
    KnownModel(
        role="pockettts-mimi-encoder",
        project=(
            "Pocket TTS Mimi reference encoder "
            "(KevinAHM/pocket-tts-onnx english_2026-04 mimi_encoder.onnx)"
        ),
        version="58a6d00cf13d239b6748cb0769f35c580a8f606c",
        sha256="853e2ca623b8782d94c3745ec6133bfdff7ce33d9b11128bd29ea03f28d76e3d",
        licence="CC-BY-4.0",
        size=39_768_446,
        file="voices/pockettts/mimi_encoder.onnx",
    ),
    KnownModel(
        role="vision",
        project="Qwen4-35B-A3B picture reader (unsloth/Qwen4-35B-A3B-GGUF mmproj-BF16.gguf)",
        version="85a51187d937d87d799be9a10fa30732ee31432c",
        sha256="db3ccef727493272bd338ca87a3e186caaf5fe442118de1c561f7e07ac15a70e",
        licence="Apache-2.0",
    ),
    KnownModel(
        role="vision",
        project="Qwen3.6-35B-A3B picture reader (unsloth/Qwen3.6-35B-A3B-MTP-GGUF mmproj-F16.gguf)",
        version="5bc3e238d916f48a861bac2f8a1990a0e9b7e98d",
        sha256="71f3cbc1f7cc0f30d09d41cfa924c0060827ebc33bf15ace7e86661e856f0160",
        licence="Apache-2.0",
    ),
    KnownModel(
        role="vision",
        project=(
            "Qwen3.8-Flash-Next picture reader "
            "(ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF mmproj-Qwen3.8-Flash-Next-BF16.gguf)"
        ),
        version="ed59f92082b1e93c0e96d60a8b11aab089b52f09",
        sha256="b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0",
        # The quantiser's card says apache-2.0; the weights are Qwen's, under its own licence.
        licence="LicenseRef-Qwen-Community-License-1.0",
    ),
    KnownModel(
        role="vision",
        project="Inkling 2 Mini picture reader (strata-engine/Inkling-2-Mini-Strata)",
        version="04996a1e2c45009b6a04f2af126cb6bdb2ba3587",
        sha256="6589eff47f9c20bc3a032faa3d449f10bf4f04a84cc6b2ee8a44d51d2b6fc677",
        licence="Apache-2.0",
    ),
    KnownModel(
        role="soulx-model",
        project="SoulX-Singer (audio-cpp/SoulX-Singer-GGUF soulx-singer-q8_0.gguf)",
        version="ded36295f789661e590e4bf6ad49a25470cf830d",
        sha256="c146c09427f88202db37a71869cdd498e6c0e92fa2cd08065bd5c2f735eb82fd",
        licence="Apache-2.0",
    ),
    KnownModel(
        role="soulx-binary",
        project="audio.cpp audiocpp_cli (audio-v0.9.6-bin-ubuntu-x64-vulkan-portable.tar.gz)",
        version="v0.9.6",
        sha256="36c4a51f9b4019c7d22d5687ad4106d83e51c59a98d12bb3cb3fb8082ec3e539",
        licence="Apache-2.0",
    ),
)


@dataclass(frozen=True, slots=True)
class RunnerFile:
    """One file of SoulX-Singer's runner bundle: its name in the bundle, its size and sha256."""

    name: str
    size: int
    sha256: str


# SoulX-Singer's model, `soulx-singer-q8_0.gguf` (the `soulx-model` release above), in bytes.
SOULX_MODEL_BYTES = 1_173_681_632
# Every file `tools/get_singer.py` takes from the audio.cpp v0.9.6 release
# audio-v0.9.6-bin-ubuntu-x64-vulkan-portable.tar.gz (the `soulx-binary` release above): the runner,
# its libraries and its licence, each read from the archive itself. Jarvis starts the runner only
# while all of them are in place as these files (`jarvis_host.sing.soulx.verify`).
SOULX_RUNNER: tuple[RunnerFile, ...] = (
    RunnerFile(
        "LICENSE", 10_276, "8f0b762d062e1ec79a3e73189b29474051c0e957973f43146aefeb03f2e11581"
    ),
    RunnerFile(
        "audiocpp_cli",
        61_448_664,
        "36c4a51f9b4019c7d22d5687ad4106d83e51c59a98d12bb3cb3fb8082ec3e539",
    ),
    RunnerFile(
        "libggml-base.so",
        975_744,
        "24c3392b3d61ece3829b0889e98220f59ec83a6550661b9b524386880c12e7e8",
    ),
    RunnerFile(
        "libggml-base.so.0",
        975_744,
        "24c3392b3d61ece3829b0889e98220f59ec83a6550661b9b524386880c12e7e8",
    ),
    RunnerFile(
        "libggml-base.so.0.12.0",
        975_744,
        "24c3392b3d61ece3829b0889e98220f59ec83a6550661b9b524386880c12e7e8",
    ),
    RunnerFile(
        "libggml-cpu-alderlake.so",
        1_219_248,
        "46e3646b4c6985cb810751cbdc489745b2112ffa88ebca0a411cfad9bff5e754",
    ),
    RunnerFile(
        "libggml-cpu-cannonlake.so",
        1_462_600,
        "3ed77fb1d797dd0c0d4c737f89af1d64401cd584c9003e88da416d3c98e41818",
    ),
    RunnerFile(
        "libggml-cpu-cascadelake.so",
        1_462_600,
        "f5b3d1b6202d4b5fc2ad4619fe5d2376c486240cb84cc7fd33d34cd58d266e65",
    ),
    RunnerFile(
        "libggml-cpu-cooperlake.so",
        1_462_760,
        "e23fd91802c33d574cdeb1fa121db46a0cb51f5c9cf227747aa342f75458f41a",
    ),
    RunnerFile(
        "libggml-cpu-haswell.so",
        1_219_248,
        "000c3e7664a0b4b80d15d93163c38de45e369bb14b27e8643483a1d620e00e5b",
    ),
    RunnerFile(
        "libggml-cpu-icelake.so",
        1_458_504,
        "6404a7e272868eb26cc9d4ee6e774341208cb8a61f095e8848f50b8b77e29537",
    ),
    RunnerFile(
        "libggml-cpu-ivybridge.so",
        1_219_248,
        "b66b113044cce04edb4d8672de31bbedb1b49352e44226fa583d6ab0c145812e",
    ),
    RunnerFile(
        "libggml-cpu-piledriver.so",
        1_219_248,
        "925305498dba809b401d34cb2547417f8a060dee122779c4910bf2bf84f3c425",
    ),
    RunnerFile(
        "libggml-cpu-sandybridge.so",
        1_219_248,
        "28751df2dd0f8ee6f2aad5a51ce235d3fd909493b467cec714e7bf94c872ab52",
    ),
    RunnerFile(
        "libggml-cpu-sapphirerapids.so",
        1_728_880,
        "c4ab584a306c1bcca3e2ef3aaa2bb461f26deca6767005ee7d6d9ad074059033",
    ),
    RunnerFile(
        "libggml-cpu-skylakex.so",
        1_466_696,
        "f76e89b29dcbeab3f7178281a70d952d96a6faea384e1ff74df1b7af84f76ed0",
    ),
    RunnerFile(
        "libggml-cpu-sse42.so",
        1_219_248,
        "32948736d6f514fae6547ccd6ad28d8343301151f88d7eedec910347f0625c9f",
    ),
    RunnerFile(
        "libggml-cpu-x64.so",
        1_219_248,
        "7d393d49551cd0f84a9cbc438d5c7bd7e25d9c8f7a4031273f176ccfaf0bddd3",
    ),
    RunnerFile(
        "libggml-cpu-zen4.so",
        1_462_760,
        "354304031925cca21592bcba3dedf29de742ee2cfce60a2628224d74ed8ec93e",
    ),
    RunnerFile(
        "libggml-vulkan.so",
        58_745_304,
        "aa659976c21136668ab65363b61bcc85cd7b97848c8303f47df2cdd50f64a3c7",
    ),
    RunnerFile(
        "libggml.so", 63_288, "c49d529d031df33c2b015c7e69c28da38cfefff35e762f0822126579b6446e87"
    ),
    RunnerFile(
        "libggml.so.0", 63_288, "c49d529d031df33c2b015c7e69c28da38cfefff35e762f0822126579b6446e87"
    ),
    RunnerFile(
        "libggml.so.0.12.0",
        63_288,
        "c49d529d031df33c2b015c7e69c28da38cfefff35e762f0822126579b6446e87",
    ),
)


def sha256_file(path: Path, chunk_size: int = CHUNK_SIZE) -> str:
    """Return the file's sha256 as lowercase hex, reading it in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def verify(role: str, path: Path, table: Sequence[KnownModel] | None = None) -> Verdict:
    """Hash `path` and return the release of that role it matches (None: not a known release)."""
    digest = sha256_file(path)
    known = next(
        (
            m
            for m in (KNOWN_MODELS if table is None else table)
            if m.role == role and m.sha256 == digest
        ),
        None,
    )
    return Verdict(digest, known)
