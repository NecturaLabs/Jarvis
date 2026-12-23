"""`tools/get_singer.py`: each download is checked before it is kept, and unpacked safely."""

import hashlib
import io
import re
import tarfile
from typing import TYPE_CHECKING

import get_singer
import httpx
import pytest
from get_singer import Download, DownloadError, fetch, unpack

from jarvis_host import models
from jarvis_host.sing import soulx

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

BODY = b"the pinned release"
REAL_CLIENT = httpx.Client  # a test replaces `httpx.Client`; this stays the real one


def _client(body: bytes = BODY, status: int = 200) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(status, content=body))
    )


def _item(body: bytes = BODY) -> Download:
    return Download(
        "https://example.invalid/file", len(body), hashlib.sha256(body).hexdigest(), "file"
    )


def test_a_file_that_matches_its_pin_is_kept(tmp_path: Path) -> None:
    with _client() as client:
        path = fetch(_item(), tmp_path, client)

    assert path.read_bytes() == BODY
    assert [p.name for p in tmp_path.iterdir()] == ["file"]


@pytest.mark.parametrize(
    "served",
    [b"something else", BODY + b" and more", BODY[:-1]],
    ids=["digest", "longer", "shorter"],
)
def test_a_file_that_is_not_the_pinned_release_is_refused_and_not_kept(
    tmp_path: Path, served: bytes
) -> None:
    with _client(served) as client, pytest.raises(DownloadError):
        fetch(_item(), tmp_path, client)

    assert not list(tmp_path.iterdir())


def test_a_server_error_is_a_download_error_and_nothing_is_kept(tmp_path: Path) -> None:
    with _client(status=404) as client, pytest.raises(DownloadError, match="could not download"):
        fetch(_item(), tmp_path, client)

    assert not list(tmp_path.iterdir())


def _archive(tmp_path: Path, members: dict[str, bytes], links: tuple[str, ...] = ()) -> Path:
    path = tmp_path / "audiocpp.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name in links:
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tar.addfile(info)
    return path


def _pin_bundle(monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]) -> None:
    """Pin `files` as the runner bundle of the release."""
    monkeypatch.setattr(
        models,
        "SOULX_RUNNER",
        tuple(
            models.RunnerFile(n, len(d), hashlib.sha256(d).hexdigest()) for n, d in files.items()
        ),
    )


RELEASE = {f"./{soulx.BINARY}": b"runner", "./libggml-vulkan.so": b"lib", "./LICENSE": b"licence"}


def _pin_release(monkeypatch: pytest.MonkeyPatch) -> None:
    _pin_bundle(monkeypatch, {n.removeprefix("./"): d for n, d in RELEASE.items()})


def test_only_the_runner_its_libraries_and_licence_are_unpacked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_release(monkeypatch)
    archive = _archive(
        tmp_path,
        {
            f"./{soulx.BINARY}": b"runner",
            "./libggml-vulkan.so": b"lib",
            "./LICENSE": b"licence",
            "./tools/convert.py": b"not needed",
            "./model_specs/soulx_singer.json": b"{}",
            "../escape": b"outside",
        },
        links=("./libggml.so.0",),
    )
    folder = tmp_path / "out"

    taken = unpack(archive, folder)

    assert taken == ["LICENSE", soulx.BINARY, "libggml-vulkan.so"]
    assert sorted(p.name for p in folder.iterdir()) == sorted(taken)
    assert (folder / soulx.BINARY).stat().st_mode & 0o111
    assert not (tmp_path / "escape").exists()


def test_an_archive_without_the_runner_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_release(monkeypatch)

    with pytest.raises(DownloadError, match="holds no"):
        unpack(_archive(tmp_path, {"./LICENSE": b"licence"}), tmp_path / "out")


def _old_runner(folder: Path, files: dict[str, bytes]) -> dict[str, bytes]:
    """Put `files` in `folder`, where the runner goes; return them."""
    folder.mkdir(parents=True)
    for name, data in files.items():
        (folder / name).write_bytes(data)
    return files


@pytest.mark.parametrize(
    "members",
    [
        {n: d for n, d in RELEASE.items() if n != "./libggml-vulkan.so"},
        {**RELEASE, "./libggml-vulkan.so": b"another build"},
    ],
    ids=["a-library-missing", "a-library-of-another-build"],
)
def test_an_archive_that_is_not_the_whole_pinned_bundle_leaves_the_old_runner_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, members: dict[str, bytes]
) -> None:
    _pin_release(monkeypatch)
    sing = tmp_path / "sing"
    old = _old_runner(sing / "audiocpp", {"LICENSE": b"licence"})

    with pytest.raises(DownloadError):
        unpack(_archive(tmp_path, members), sing / "audiocpp")

    assert {p.name: p.read_bytes() for p in (sing / "audiocpp").iterdir()} == old
    assert [p.name for p in sing.iterdir()] == ["audiocpp"]  # no half-made folder is left


def test_a_runner_with_files_missing_is_made_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_release(monkeypatch)
    sing = tmp_path / "sing"
    _old_runner(sing / "audiocpp", {"LICENSE": b"licence", soulx.BINARY: b"runner"})

    unpack(_archive(tmp_path, RELEASE), sing / "audiocpp")

    held = {p.name: p.read_bytes() for p in (sing / "audiocpp").iterdir()}
    assert held == {n.removeprefix("./"): d for n, d in RELEASE.items()}
    assert [p.name for p in sing.iterdir()] == ["audiocpp"]
    assert get_singer.runner_in_place(sing / "audiocpp" / soulx.BINARY)


@pytest.mark.parametrize("name", ["my-model.gguf", "libggml-old.so", soulx.BINARY])
def test_a_folder_with_a_file_that_is_not_the_releases_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _pin_release(monkeypatch)
    sing = tmp_path / "sing"
    old = _old_runner(sing / "audiocpp", {"LICENSE": b"licence", name: b"somebody's"})

    with pytest.raises(DownloadError, match=re.escape(str(sing / "audiocpp" / name))):
        unpack(_archive(tmp_path, RELEASE), sing / "audiocpp")

    assert {p.name: p.read_bytes() for p in (sing / "audiocpp").iterdir()} == old
    assert [p.name for p in sing.iterdir()] == ["audiocpp"]


def test_a_file_or_a_link_where_the_runner_goes_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_release(monkeypatch)
    elsewhere = tmp_path / "elsewhere"
    _old_runner(elsewhere, {"LICENSE": b"licence"})
    linked, file = tmp_path / "sing" / "linked", tmp_path / "sing" / "file"
    file.parent.mkdir()
    linked.symlink_to(elsewhere)
    file.write_bytes(b"somebody's")

    for place in (linked, file):
        with pytest.raises(DownloadError, match="is there already"):
            unpack(_archive(tmp_path, RELEASE), place)

    assert linked.is_symlink()
    assert [p.name for p in elsewhere.iterdir()] == ["LICENSE"]
    assert file.read_bytes() == b"somebody's"


def _refusing() -> httpx.Client:
    """A client that fails the test when anything is fetched."""

    def refuse(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"fetched {request.url}")

    return REAL_CLIENT(transport=httpx.MockTransport(refuse))


def test_a_file_already_in_place_with_the_right_sha256_is_not_downloaded_again(
    tmp_path: Path,
) -> None:
    (tmp_path / "file").write_bytes(BODY)

    with _refusing() as client:
        path = fetch(_item(), tmp_path, client)

    assert path == tmp_path / "file"
    assert [p.name for p in tmp_path.iterdir()] == ["file"]


@pytest.mark.parametrize("held", [b"something else", BODY + b" and more"], ids=["digest", "size"])
def test_a_file_in_place_that_is_not_the_pinned_release_is_never_replaced(
    tmp_path: Path, held: bytes
) -> None:
    (tmp_path / "file").write_bytes(held)

    with _refusing() as client, pytest.raises(DownloadError, match="is there already"):
        fetch(_item(), tmp_path, client)

    assert (tmp_path / "file").read_bytes() == held
    assert [p.name for p in tmp_path.iterdir()] == ["file"]


def test_a_link_to_a_drive_that_is_away_is_never_replaced(tmp_path: Path) -> None:
    (tmp_path / "file").symlink_to(tmp_path / "away" / "file")

    with _refusing() as client, pytest.raises(DownloadError, match="is there already"):
        fetch(_item(), tmp_path, client)

    assert (tmp_path / "file").is_symlink()


def test_a_file_put_there_during_the_download_is_kept(tmp_path: Path) -> None:
    def meanwhile(_request: httpx.Request) -> httpx.Response:
        (tmp_path / "file").write_bytes(b"somebody's")
        return httpx.Response(200, content=BODY)

    with (
        httpx.Client(transport=httpx.MockTransport(meanwhile)) as client,
        pytest.raises(DownloadError, match="is there already"),
    ):
        fetch(_item(), tmp_path, client)

    assert (tmp_path / "file").read_bytes() == b"somebody's"
    assert [p.name for p in tmp_path.iterdir()] == ["file"]


def test_an_interrupted_download_leaves_no_part_file(tmp_path: Path) -> None:
    def interrupt(_request: httpx.Request) -> httpx.Response:
        raise KeyboardInterrupt

    with (
        httpx.Client(transport=httpx.MockTransport(interrupt)) as client,
        pytest.raises(KeyboardInterrupt),
    ):
        fetch(_item(), tmp_path, client)

    assert not list(tmp_path.iterdir())


def _runner(
    folder: Path, binary: bytes = b"runner", libs: tuple[str, ...] = ("libggml.so",)
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name in libs:
        (folder / name).write_bytes(b"lib")
    (folder / soulx.BINARY).write_bytes(binary)
    (folder / soulx.BINARY).chmod(0o755)
    return folder / soulx.BINARY


def test_a_runner_in_place_with_its_libraries_and_the_pinned_hash_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_bundle(monkeypatch, {soulx.BINARY: b"runner", "libggml.so": b"lib"})

    assert get_singer.runner_in_place(_runner(tmp_path))


def _other_build(folder: Path) -> Path:
    return _runner(folder, b"another")


def _no_libraries(folder: Path) -> Path:
    return _runner(folder, libs=())


def _one_library(folder: Path) -> Path:
    return _runner(folder, libs=("libggml.so",))  # one of the two pinned libraries


def _linked(folder: Path) -> Path:
    binary = _runner(folder)
    binary.rename(folder / "real")
    binary.symlink_to(folder / "real")
    return binary


@pytest.mark.parametrize(
    "made",
    [_other_build, _no_libraries, _one_library, _linked],
    ids=["other-build", "no-libraries", "a-library-missing", "linked"],
)
def test_a_runner_that_is_not_the_whole_pinned_bundle_is_fetched_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, made: Callable[[Path], Path]
) -> None:
    _pin_bundle(
        monkeypatch, {soulx.BINARY: b"runner", "libggml.so": b"lib", "libggml-base.so": b"lib"}
    )

    assert not get_singer.runner_in_place(made(tmp_path))


def test_no_runner_is_not_in_place(tmp_path: Path) -> None:
    assert not get_singer.runner_in_place(tmp_path / soulx.BINARY)


def test_an_install_with_everything_in_place_downloads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = soulx.files(tmp_path).model.parent
    folder.mkdir(parents=True)
    _runner(folder / "audiocpp")
    _pin_bundle(monkeypatch, {soulx.BINARY: b"runner", "libggml.so": b"lib"})
    files = tuple(
        Download(f"https://example.invalid/{n}", len(BODY), hashlib.sha256(BODY).hexdigest(), n)
        for n in ("a", "b")
    )
    for item in files:
        (folder / item.name).write_bytes(BODY)
    monkeypatch.setattr(get_singer, "MODEL_FILES", files)

    def refusing_client(**_options: object) -> httpx.Client:
        return _refusing()

    monkeypatch.setattr(get_singer.httpx, "Client", refusing_client)

    done = get_singer.install(tmp_path)

    assert "already" in done


def test_an_install_leaves_what_lies_beside_its_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = soulx.files(tmp_path).model.parent
    folder.mkdir(parents=True)
    _pin_release(monkeypatch)
    archive = _archive(tmp_path, RELEASE).read_bytes()
    (folder / "audiocpp.tar.gz").write_bytes(archive)
    (folder / "mine.gguf").write_bytes(b"somebody's")
    monkeypatch.setattr(get_singer, "MODEL_FILES", ())
    monkeypatch.setattr(
        get_singer,
        "RUNNER",
        Download(
            "https://example.invalid/a",
            len(archive),
            hashlib.sha256(archive).hexdigest(),
            "audiocpp.tar.gz",
        ),
    )
    monkeypatch.setattr(
        get_singer.httpx,
        "Client",
        lambda **_options: REAL_CLIENT(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=archive))
        ),
    )

    get_singer.install(tmp_path)

    assert sorted(p.name for p in folder.iterdir()) == ["audiocpp", "audiocpp.tar.gz", "mine.gguf"]
    assert (folder / "audiocpp.tar.gz").read_bytes() == archive
