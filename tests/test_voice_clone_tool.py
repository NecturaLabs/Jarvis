"""`tools/voice_clone.py` and `tools/get_speech_tools.py`: what they refuse, fetch and leave."""

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import get_speech_tools
import httpx
import numpy as np
import pytest
import voice_clone
from get_singer import Download, DownloadError

from jarvis import config, paths
from jarvis.secretfile import write_private
from jarvis_host.audio.clean import CLEANER_MODEL
from jarvis_host.cloning.fit import Report
from jarvis_host.cloning.judges import FILES, JUDGES, Quality

if TYPE_CHECKING:
    from collections.abc import Callable

BODY = b"the pinned release"


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setattr(config, "load", lambda: config.Config(data_dir=folder))
    return folder


@pytest.mark.parametrize("name", ["../me", "Me", "", "a/b", "-x", "x" * 41])
def test_a_voice_name_is_never_a_path(
    data_dir: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    assert voice_clone.main(["build", "--mic", "--", name]) == 1
    assert "is no name for a voice" in capsys.readouterr().err
    assert not list(data_dir.iterdir())


def test_missing_models_are_named_with_what_fetches_them(
    data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert voice_clone.main(["build", "me", "--mic"]) == 1

    said = capsys.readouterr().err
    assert CLEANER_MODEL in said
    assert "tools/get_speech_tools.py" in said
    assert not list(data_dir.iterdir())


def test_pockettts_build_reports_missing_models(
    data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert voice_clone.main(["build", "me", "--engine", "pockettts", "--mic"]) == 1

    said = capsys.readouterr().err
    assert "mimi_encoder.onnx" in said
    assert "tools/get_speech_tools.py" in said
    assert not list(data_dir.iterdir())


@pytest.mark.parametrize(("engine", "file"), [("bluetts", "me.json"), ("pockettts", "me.npz")])
@pytest.mark.parametrize("away", [False, True], ids=["a-voice", "a-link-to-a-drive-that-is-away"])
def test_a_voice_of_that_name_is_never_replaced(
    data_dir: Path, capsys: pytest.CaptureFixture[str], engine: str, file: str, *, away: bool
) -> None:
    voice = data_dir / voice_clone.CLONED / file
    voice.parent.mkdir(parents=True)
    if away:
        voice.symlink_to(data_dir / "away" / file)
    else:
        voice.write_bytes(b"somebody's")

    assert voice_clone.main(["build", "me", "--engine", engine, "--mic"]) == 1

    assert "voice already exists: me" in capsys.readouterr().err
    assert voice.is_symlink() if away else voice.read_bytes() == b"somebody's"


def test_a_voice_never_made_cannot_speak(
    data_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for file in FILES:
        (data_dir / JUDGES).mkdir(parents=True, exist_ok=True)
        (data_dir / JUDGES / file).touch()

    assert voice_clone.main(["say", "me", "Hello.", "--out", str(tmp_path / "x.wav")]) == 1
    assert "no voice is called me" in capsys.readouterr().err
    assert not (tmp_path / "x.wav").exists()


def _part(name: str) -> Download:
    digest = hashlib.sha256(BODY).hexdigest()
    return Download(f"https://example.invalid/{name}", len(BODY), digest, name)


@pytest.fixture
def client() -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=BODY))
    )


def _exporter(code: int, *, writes: bool) -> Callable[..., subprocess.CompletedProcess[bytes]]:
    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        folder, made = Path(command[-2]), Path(command[-1])
        assert (folder / "weights.pt").read_bytes() == BODY
        if writes:
            made.write_bytes(b"onnx")
        return subprocess.CompletedProcess(command, code)

    return run


def test_a_checkpoint_becomes_one_model_file_and_leaves_nothing_else(
    tmp_path: Path, client: httpx.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_speech_tools.subprocess, "run", _exporter(0, writes=True))
    target = tmp_path / "clean" / "model.onnx"

    get_speech_tools.export("cleaner", (_part("weights.pt"), _part("net.py")), target, client)
    assert target.read_bytes() == b"onnx"
    assert list(target.parent.iterdir()) == [target]

    target.write_bytes(b"already there")
    get_speech_tools.export("cleaner", (_part("weights.pt"),), target, client)
    assert target.read_bytes() == b"already there"


def test_a_link_where_an_exported_model_goes_is_never_replaced(
    tmp_path: Path, client: httpx.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_speech_tools.subprocess, "run", _exporter(0, writes=True))
    target = tmp_path / "model.onnx"
    target.symlink_to(tmp_path / "away" / "model.onnx")

    with pytest.raises(DownloadError, match="is there already"):
        get_speech_tools.export("cleaner", (_part("weights.pt"),), target, client)

    assert target.is_symlink()


def test_a_model_put_there_during_an_export_is_kept(
    tmp_path: Path, client: httpx.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "model.onnx"
    export = _exporter(0, writes=True)

    def meanwhile(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        target.write_bytes(b"somebody's")
        return export(command)

    monkeypatch.setattr(get_speech_tools.subprocess, "run", meanwhile)

    with pytest.raises(DownloadError, match="is there already"):
        get_speech_tools.export("cleaner", (_part("weights.pt"),), target, client)

    assert target.read_bytes() == b"somebody's"


@pytest.mark.parametrize(("code", "writes"), [(1, True), (0, False)])
def test_a_failed_export_puts_nothing_in_place(
    tmp_path: Path,
    client: httpx.Client,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    writes: bool,
) -> None:
    monkeypatch.setattr(get_speech_tools.subprocess, "run", _exporter(code, writes=writes))
    target = tmp_path / "clean" / "model.onnx"

    with pytest.raises(DownloadError, match="could not turn cleaner"):
        get_speech_tools.export("cleaner", (_part("weights.pt"),), target, client)

    assert not list(target.parent.iterdir())


def test_every_download_names_a_pinned_revision() -> None:
    items = [*get_speech_tools.CLEANER_PARTS, *get_speech_tools.NATURAL_PARTS]
    items += [item for group in get_speech_tools.READY.values() for item in group]

    for item in items:
        assert item.url.startswith("https://")
        assert len(item.sha256) == 64
        assert not any(part in item.url for part in ("/main/", "/master/", "/latest/"))


def test_clone_and_installer_use_host_storage(monkeypatch: pytest.MonkeyPatch) -> None:

    seen: list[str] = []
    monkeypatch.setattr(voice_clone, "rank", lambda *_: seen.append(paths.state_dir().name))
    monkeypatch.setattr(
        get_speech_tools, "install", lambda *_a, **_kw: seen.append(paths.state_dir().name)
    )
    assert voice_clone.main(["rank", "--mic"]) == 0
    paths.select_app(paths.USER_APP)
    assert get_speech_tools.main([]) == 0
    assert seen == [paths.HOST_APP, paths.HOST_APP]


def test_best_blue_voice_never_encodes_held_clips(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    clips = [
        voice_clone.recordings.Clip(Path(str(i)), np.ones(32000, np.float32), 16000)
        for i in range(12)
    ]
    heard, held = clips[:9], clips[9:]
    encoded: list[Path] = []
    style = voice_clone.Style(np.ones((1, 2, 4), np.float32), np.ones((1, 2), np.float32))

    def encode(used: list[voice_clone.recordings.Clip]) -> voice_clone.Style:
        encoded.extend(c.path for c in used)
        return style

    trial = SimpleNamespace(heard=heard, held=held, mark=lambda _: voice_clone.Mark(1, 1, 4))
    judge = SimpleNamespace(together=lambda _: np.ones(1))
    monkeypatch.setattr(voice_clone, "_needs", lambda *_: None)
    monkeypatch.setattr(voice_clone, "Encoder", lambda _: SimpleNamespace(who=None, voice=encode))
    monkeypatch.setattr(voice_clone, "Judges", lambda _: SimpleNamespace(match=[judge, judge]))
    monkeypatch.setattr(voice_clone, "_given", lambda _: [])
    monkeypatch.setattr(voice_clone, "_load_clips", lambda *_a, **_kw: clips)
    monkeypatch.setattr(voice_clone.recordings, "of_one_speaker", lambda *_a, **_kw: (clips, None))
    monkeypatch.setattr(voice_clone, "_speaker_sims", lambda *_: [])
    monkeypatch.setattr(voice_clone, "split", lambda *_a, **_kw: trial)
    monkeypatch.setattr(voice_clone, "pick", lambda *_: heard)
    monkeypatch.setattr(voice_clone, "calibrate_gain_db", lambda *_: 0.0)
    assert voice_clone.main(["build", "demo", "--no-clean", "--best"]) == 0
    assert (data_dir / "voices/cloned/demo.json").is_file()
    assert encoded == [c.path for c in heard]


@pytest.mark.parametrize(
    "flags", [["--fit"], ["--check-words"], ["--prompt-seconds", "nan"], ["--prompt-seconds", "-1"]]
)
def test_pocket_refuses_unsupported_build_settings(
    flags: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[bool] = []
    monkeypatch.setattr(voice_clone, "_build_pocket", lambda *_: called.append(True))
    assert voice_clone.main(["build", "demo", "--engine", "pockettts", *flags]) == 1
    assert not called


@pytest.fixture
def ranked_inputs(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    seen: list[Path] = []

    def quality(clip: voice_clone.recordings.Clip) -> Quality:
        seen.append(clip.path)
        return Quality(4, 4, 4, 4, 0, 7000)

    (data_dir / JUDGES).mkdir(parents=True)
    for name in FILES:
        (data_dir / JUDGES / name).touch()
    monkeypatch.setattr(voice_clone, "Judges", lambda _: SimpleNamespace(quality=quality))
    return seen


def test_clone_input_deduplicates_paths_and_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ranked_inputs: list[Path]
) -> None:
    wav = tmp_path / "a.wav"
    voice_clone.recordings.write_wav(wav, np.full(32000, 500, np.int16), 16000)
    monkeypatch.setattr(voice_clone.recordings, "from_library", lambda *_: [wav])
    assert voice_clone.main(["rank", str(wav), "--mic"]) == 0
    assert ranked_inputs == [wav]


@pytest.mark.parametrize("engine", ["bluetts", "pockettts"])
def test_eval_and_say_apply_saved_gain(
    engine: str, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis_host import pockettts

    gain = -5.0
    seen: list[object] = []

    def synth(*_args: object, **options: object) -> object:
        seen.append(options.get("gain_db"))
        return lambda *_: np.ones(24000, np.float32)

    name = "demo.npz" if engine == "pockettts" else "demo.json"
    voice = data_dir / "voices" / "cloned" / name
    voice.parent.mkdir(parents=True, mode=0o700)
    if engine == "pockettts":
        pockettts.save_voice_npz(voice, np.ones((1, 3, 8), np.float32), {"gain_db": gain})
    else:
        style = voice_clone.Style(np.ones((1, 2, 4), np.float32), np.ones((1, 2), np.float32))
        write_private(voice, json.dumps(style.payload() | {"gain_db": gain, "speaker": [1.0]}))

    monkeypatch.setattr(voice_clone, "speaker", synth)
    monkeypatch.setattr(voice_clone, "pocket_speaker", synth)
    monkeypatch.setattr(voice_clone, "_needs", lambda *_: None)
    monkeypatch.setattr(
        voice_clone, "Judges", lambda _: SimpleNamespace(match=[lambda _: np.ones(1), None])
    )
    clip = voice_clone.recordings.Clip(tmp_path / "a.wav", np.ones(32000, np.float32), 16000)
    monkeypatch.setattr(voice_clone, "_load_clips", lambda *_a, **_kw: [clip])
    monkeypatch.setattr(voice_clone.recordings, "of_one_speaker", lambda *_a, **_kw: ([clip], None))
    monkeypatch.setattr(
        voice_clone, "evaluate", lambda *_a, **_kw: Report(1, 1, 4, -22, 0, None, 1, 1)
    )
    assert (
        voice_clone.main(
            [
                "say",
                "demo",
                "Hello.",
                "--out",
                str(tmp_path / "demo.wav"),
                "--takes",
                "1",
                "--unchecked",
            ]
        )
        == 0
    )
    assert voice_clone.main(["eval", "demo", str(clip.path), "--unchecked"]) == 0
    assert seen == [gain, gain]


@pytest.mark.parametrize("split", [True, False])
def test_padding_does_not_make_a_brief_sound_eligible(
    tmp_path: Path, ranked_inputs: list[Path], *, split: bool
) -> None:
    path = tmp_path / "padded.wav"
    samples = np.zeros(48000, np.int16)
    samples[16000:19200] = 500
    voice_clone.recordings.write_wav(path, samples, 16000)
    flags = ["--split"] if split else []
    assert voice_clone.main(["rank", str(path), *flags]) == 0
    assert not ranked_inputs


def test_eval_rejects_zero_runs(data_dir: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        voice_clone.main(["eval", "demo", str(data_dir), "--runs", "0"])
    assert exc.value.code == 2


def test_eval_accepts_multiple_runs(data_dir: Path) -> None:
    assert voice_clone.main(["eval", "demo", str(data_dir), "--runs", "3"]) == 1


def test_exact_prompt_reaches_the_encoder_unchanged_and_cannot_be_its_own_eval(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis_host import pockettts

    source = tmp_path / "prepared.wav"
    samples = np.full(16000 * 3, 1000, np.int16)
    voice_clone.recordings.write_wav(source, samples, 16000)
    seen: list[np.ndarray] = []

    def encode(audio: np.ndarray, rate: int) -> np.ndarray:
        assert rate == 16000
        seen.append(audio)
        return np.ones((1, 3, 8), np.float32)

    judge = SimpleNamespace(together=lambda _: np.ones(1))
    monkeypatch.setattr(voice_clone, "_needs", lambda *_: None)
    monkeypatch.setattr(voice_clone, "Judges", lambda _: SimpleNamespace(match=[judge, judge]))
    monkeypatch.setattr(voice_clone, "PocketEncoder", lambda _: SimpleNamespace(encode_wav=encode))
    monkeypatch.setattr(voice_clone, "calibrate_gain_db", lambda *_a, **_kw: 0.0)
    assert (
        voice_clone.main(
            ["build", "prepared", str(source), "--engine", "pockettts", "--exact-prompt"]
        )
        == 0
    )
    np.testing.assert_array_equal(seen[0], samples.astype(np.float32) / 32768)
    _, meta = pockettts.load_voice_npz(data_dir / "voices/cloned/prepared.npz")
    assert meta["prompt_seconds"] == 3
    assert str(source) not in json.dumps(meta)
    copy = tmp_path / "copy.wav"
    copy.write_bytes(source.read_bytes())
    assert voice_clone.main(["eval", "prepared", str(copy), "--unchecked"]) == 1


@pytest.mark.parametrize("keep", ["-1", "nan", "1.1"])
def test_cleaning_rejects_invalid_dry_mix(keep: str, data_dir: Path) -> None:
    assert voice_clone.main(["build", "demo", str(data_dir), "--clean-keep", keep]) == 1


def test_bad_fingerprints_fail_before_judging(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis_host import pockettts

    wav = tmp_path / "ref.wav"
    voice_clone.recordings.write_wav(wav, np.ones(32000, np.int16), 16000)
    path = data_dir / "voices/cloned/bad.npz"
    path.parent.mkdir(parents=True)
    pockettts.save_voice_npz(path, np.ones((1, 3, 8), np.float32), {"source_sha256": 5})
    monkeypatch.setattr(voice_clone, "_needs", lambda *_: None)
    monkeypatch.setattr(voice_clone, "Judges", lambda _: object())
    assert voice_clone.main(["eval", "bad", str(wav), "--unchecked"]) == 1


@pytest.mark.parametrize("engine", ["bluetts", "pockettts"])
def test_speech_only_names_missing_detector(
    data_dir: Path, capsys: pytest.CaptureFixture[str], engine: str
) -> None:
    assert voice_clone.main(["build", "demo", "--mic", "--engine", engine, "--speech-only"]) == 1
    assert str(data_dir / "vad/silero_vad.onnx") in capsys.readouterr().err


def test_exact_prompt_refuses_speech_mask(
    data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = data_dir / "prepared.wav"
    path.touch()
    args = ["build", "demo", str(path), "--engine", "pockettts", "--exact-prompt", "--speech-only"]
    assert voice_clone.main(args) == 1
    assert "without selection or processing" in capsys.readouterr().err


def test_tune_keeps_the_source_archive_and_tracks_references(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis_host import pockettts

    source = data_dir / "voices/cloned/demo.npz"
    source.parent.mkdir(parents=True, mode=0o700)
    embeddings = np.ones((1, 3, 8), np.float32)
    meta = {"gain_db": -3.0, "source_sha256": ["a" * 64]}
    pockettts.save_voice_npz(source, embeddings, meta)
    original = source.read_bytes()
    t = np.arange(2 * 24000) / 24000
    samples = (0.1 * np.sin(t * 1200)).astype(np.float32)
    monkeypatch.setattr(voice_clone, "pocket_speaker", lambda *_a, **_kw: lambda *_args: samples)
    checksums = []
    for n in range(3):
        pcm = np.rint((samples + 0.1 * np.sin(t * (18000 + n))) * 32767).astype(np.int16)
        wav = tmp_path / f"clip{n}.wav"
        voice_clone.recordings.write_wav(wav, pcm, 24000)
        checksums.append(hashlib.sha256(wav.read_bytes()).hexdigest())
    args = ["tune", "demo", "clear", *(str(tmp_path / f"clip{i}.wav") for i in range(3))]
    assert voice_clone.main([*args, "--pause-ms", "240"]) == 0
    path = source.with_name("clear.npz")
    result, info = pockettts.load_voice_npz(path)
    np.testing.assert_array_equal(result, embeddings)
    assert source.read_bytes() == original
    assert info["pause_ms"] == 240
    assert info["gain_db"] == meta["gain_db"]
    assert info["source_sha256"] == ["a" * 64, *checksums]
    assert len(info["tone_db"]) == 13
    assert str(tmp_path) not in json.dumps(info)
    assert voice_clone.main(args) == 1
    assert voice_clone.main(["tune", "demo", "new", str(wav), str(wav), str(wav)]) == 1
