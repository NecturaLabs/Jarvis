"""Get the models that clean speech and clone voices into Jarvis's data folder, checked.

Run it yourself, once: `uv run tools/get_speech_tools.py` (or `--data-dir PATH`). The cleaner
(`--only clean`, 0.2 GB) turns noise down before speech is transcribed (`audio.clean_speech`);
the rest (0.6 GB) is for `tools/voice_clone.py` (ADR 0059). Every file is fetched from its pinned
upstream revision over HTTPS and kept only once its size and sha256 match. Two come as PyTorch
checkpoints: `tools/export_speech_models.py` turns them into the ONNX files Jarvis runs, with
PyTorch in an environment of its own (about 1 GB, made by uv from the script's lock file, whose
hashes it checks), so Jarvis itself never needs it.
"""

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
from get_singer import TIMEOUT_S, Download, DownloadError, fetch, refuse_other

from jarvis import config
from jarvis_host import paths as host_paths
from jarvis_host.audio.clean import CLEANER_MODEL
from jarvis_host.cloning.judges import JUDGES, NATURAL
from jarvis_host.cloning.voice import ENCODER

EXPORT = Path(__file__).with_name("export_speech_models.py")
HUB = "https://huggingface.co/"
CLEARVOICE = (
    "https://raw.githubusercontent.com/modelscope/ClearerVoice-Studio/"
    "6b3774dc79c46ae8bed2a4fa5f706f0ac8c75c61/clearvoice/clearvoice/models/mossformer2_se/"
)
SPEECHMOS = (
    "https://raw.githubusercontent.com/tarepan/SpeechMOS/"
    "ed25eacbfa42b99156c36ebec67a733b5dbb9b79/speechmos/utmos22/"
)

# What the export reads, per model it makes: the checkpoint, and the source that defines the model.
CLEANER_PARTS = (
    Download(
        HUB + "alibabasglab/MossFormer2_SE_48K/resolve/eff8c97925c8bec812af707814b3e5d777fd4503/"
        "last_best_checkpoint.pt",
        221_552_019,
        "03692b9f773bbd6bb43b9c5a41f96b1e28affd66e13796b7bec66ad3d8b227c6",
        "weights.pt",
    ),
    Download(
        CLEARVOICE + "mossformer2.py",
        19_471,
        "528b7d6078c8ac99806a2baefe2dc707a2d9ddc6595abe95e4084b92b397b94b",
        "mossformer2.py",
    ),
    Download(
        CLEARVOICE + "mossformer2_block.py",
        26_778,
        "8b4f1714156365d9f1e5d96f750793f47d92f51c14d0afd00d43055cd78bdee7",
        "mossformer2_block.py",
    ),
    Download(
        CLEARVOICE + "conv_module.py",
        14_016,
        "cd16d84a55ed22a234d91871d685a7ae97fa3fbca3f0d94bd065ce0b4c9a1180",
        "conv_module.py",
    ),
    Download(
        CLEARVOICE + "fsmn.py",
        10_621,
        "62c376b2708ac1c59853c13cbe9acb7ea011082c39f1a42e1af0f8213a00bb76",
        "fsmn.py",
    ),
    Download(
        CLEARVOICE + "layer_norm.py",
        4_075,
        "d28fea41b3c5a2dd8bb7a1a8c1c97492fcc7eb88cc7b46283fc21e4dbf19f062",
        "layer_norm.py",
    ),
)
NATURAL_PARTS = (
    Download(
        "https://github.com/tarepan/SpeechMOS/releases/download/v1.0.0/"
        "utmos22_strong_step7459_v1.pt",
        411_179_119,
        "38aa51ab79e2a4e09a1449758a4b37e9cbb2e8235a49662a732d33a9ba1e9bff",
        "weights.pt",
    ),
    Download(
        SPEECHMOS + "fairseq_alt.py",
        8_898,
        "a554d47bebef0eb764a048d58dbb7e1e1fca316d627c571add54faa42fe5f45b",
        "fairseq_alt.py",
    ),
    Download(
        SPEECHMOS + "strong/model.py",
        2_371,
        "bffb8eba14e74e4f228684280cbd295ecffbfcd0414a5a460ca55c94f2f0a0e4",
        "model.py",
    ),
)

POCKETTTS = "voices/pockettts"
POCKETTTS_BASE = (
    HUB + "KevinAHM/pocket-tts-onnx/resolve/"
    "58a6d00cf13d239b6748cb0769f35c580a8f606c/onnx/english_2026-04/"
)

# What is an ONNX file already, by where it goes under `data_dir`.
READY = {
    JUDGES: (
        Download(
            "https://github.com/microsoft/DNS-Challenge/raw/"
            "591184a9fcb2cbdec02520fed81a32bbbf9d73ff/DNSMOS/DNSMOS/sig_bak_ovr.onnx",
            1_157_965,
            "269fbebdb513aa23cddfbb593542ecc540284a91849ac50516870e1ac78f6edd",
            "dnsmos.onnx",
        ),
        Download(
            HUB + "FunAudioLLM/CosyVoice2-0.5B/resolve/eec1ae6c79877dbd9379285cf8789c9e0879293d/"
            "campplus.onnx",
            28_303_423,
            "a6ac6a63997761ae2997373e2ee1c47040854b4b759ea41ec48e4e42df0f4d73",
            "campplus.onnx",
        ),
        Download(
            HUB + "Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/"
            "f0c48c298fd835726c27956a5d617bad7115627e/voxceleb_resnet34_LM.onnx",
            26_530_309,
            "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068",
            "resnet34.onnx",
        ),
        Download(
            HUB + "Wespeaker/wespeaker-ecapa-tdnn512-LM/resolve/"
            "a2f3dcb1c8702caccc7a55ceb57f5e8d1842112b/voxceleb_ECAPA512_LM.onnx",
            24_861_931,
            "d71b85d9b48058ef68004f04f1b78acebefb9dfcf542e19b976a12a5ad1f10b0",
            "ecapa512.onnx",
        ),
    ),
    "voices/bluetts": (
        Download(
            HUB + "notmax123/BlueV3-onnx/resolve/e9fbcd90b01e0f265c176ce00533bb14fc329944/"
            f"onnx/{ENCODER}",
            135_735_177,
            "11c0ddffa7187dd01aebf2099e2da8d32d2176bcddfd4b3b42c1f55f7cc32812",
            ENCODER,
        ),
    ),
    POCKETTTS: (
        Download(
            POCKETTTS_BASE + "bundle.json",
            24_381,
            "bab643150f437f37df080a710520ff39ed9ebd9a339f8ebdc739f7eddfc28b3f",
            "bundle.json",
        ),
        Download(
            POCKETTTS_BASE + "bos_before_voice.npy",
            4_224,
            "f46edf4f7007b7ba4ea58831f49d003e59e167b4641c44bb3addfe9231a780b1",
            "bos_before_voice.npy",
        ),
        Download(
            POCKETTTS_BASE + "tokenizer.model",
            59_339,
            "d461765ae179566678c93091c5fa6f2984c31bbe990bf1aa62d92c64d91bc3f6",
            "tokenizer.model",
        ),
        Download(
            POCKETTTS_BASE + "text_conditioner.onnx",
            16_388_344,
            "4ecee995fb69f85c7a7493d11f7b5ee15d9950facc7ab3f5c9c49ef1e03847bb",
            "text_conditioner.onnx",
        ),
        Download(
            POCKETTTS_BASE + "flow_lm_main_int8.onnx",
            76_341_079,
            "f9bd8106b79a0192c1c43399ab938fb24900a95c1c599870d75a884e99000116",
            "flow_lm_main_int8.onnx",
        ),
        Download(
            POCKETTTS_BASE + "flow_lm_flow.onnx",
            39_097_095,
            "085d239f68897e28fb06e95c743738ad8b8c092ee6dc55f5491313e81ff08062",
            "flow_lm_flow.onnx",
        ),
        Download(
            POCKETTTS_BASE + "mimi_decoder.onnx",
            41_471_926,
            "86f038caa02a96a0ff9c25526a0ff43a4906c418197ed72d3e30f720ac7ce802",
            "mimi_decoder.onnx",
        ),
        Download(
            POCKETTTS_BASE + "mimi_encoder.onnx",
            39_768_446,
            "853e2ca623b8782d94c3745ec6133bfdff7ce33d9b11128bd29ea03f28d76e3d",
            "mimi_encoder.onnx",
        ),
    ),
}


def export(model: str, parts: tuple[Download, ...], target: Path, client: httpx.Client) -> None:
    """Make `target` from the checkpoint and source in `parts`; one already there is kept.

    Raises:
        DownloadError: a part is not its pinned release, the export failed, or something that is
            no file has the name.
    """
    if target.is_file():
        print(f"{target.name} is already in place")
        return
    refuse_other(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".export-") as name:
        folder = Path(name)
        for part in parts:
            fetch(part, folder, client)
        made = folder / target.name
        command = [
            "uv",
            "run",
            "--quiet",
            "--locked",
            "--script",
            str(EXPORT),
            model,
            str(folder),
            str(made),
        ]
        if subprocess.run(command, check=False).returncode != 0 or not made.is_file():
            msg = f"could not turn {model} into {target.name}"
            raise DownloadError(msg)
        refuse_other(target)  # the export took a while
        made.replace(target)
    print(f"made {target}")


def install(data_dir: Path, *, only: str | None = None, only_clean: bool = False) -> None:
    """Put every model in place under `data_dir`; `only` selects a single group.

    A file that could not be fetched or is not its release raises `DownloadError`, one that
    could not be written an OSError.
    """
    if only_clean:
        only = "clean"
    with httpx.Client(follow_redirects=True, timeout=TIMEOUT_S) as client:
        if only == "pockettts":
            (data_dir / POCKETTTS).mkdir(parents=True, exist_ok=True)
            for item in READY[POCKETTTS]:
                fetch(item, data_dir / POCKETTTS, client)
            return
        export("cleaner", CLEANER_PARTS, data_dir / CLEANER_MODEL, client)
        if only == "clean":
            return
        for where, items in READY.items():
            (data_dir / where).mkdir(parents=True, exist_ok=True)
            for item in items:
                fetch(item, data_dir / where, client)
        export("natural", NATURAL_PARTS, data_dir / JUDGES / NATURAL, client)


def main(argv: list[str] | None = None) -> int:
    """Get the models; 0 when they are all in place."""
    parser = argparse.ArgumentParser(description="Get Jarvis's speech cleaning and cloning models.")
    parser.add_argument("--data-dir", type=Path, default=None, help="Jarvis's data folder")
    parser.add_argument(
        "--only", choices=("clean", "pockettts"), help="fetch only the cleaner or Pocket TTS bundle"
    )
    args = parser.parse_args(argv)
    host_paths.activate()
    try:
        install(args.data_dir or config.load().data_dir, only=args.only)
    except (DownloadError, OSError) as exc:
        print(f"get_speech_tools: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
