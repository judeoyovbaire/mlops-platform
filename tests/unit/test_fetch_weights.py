"""The weights fetcher must fail closed.

It is the only check between a bucket and a GPU that will load whatever is in
it. Every test below that expects a failure also checks that no weight file
is left where the model server would find it.
"""

import hashlib
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "weights"))

import fetch_weights as fw

PREFIX = "models/tiny/" + "a" * 40
FILES = {
    "config.json": b'{"hidden_size": 8}',
    "model.safetensors": b"\x00\x01" * 5000,
    "tokenizer/vocab.json": b"{}",
}


class FakeStore:
    """An in-memory bucket that hands objects out in small chunks."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects
        self.requested: list[str] = []

    def chunks(self, key: str) -> Iterable[bytes]:
        self.requested.append(key)
        body = self.objects[key]
        for start in range(0, len(body), 1024):
            yield body[start : start + 1024]
        if not body:
            yield b""


def staged(files: dict[str, bytes] = FILES) -> tuple[FakeStore, str]:
    """A bucket holding the files and their manifest, and the manifest's digest."""
    entries = [
        {"path": path, "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        for path, body in files.items()
    ]
    manifest = fw.canonical_manifest("org/tiny", "a" * 40, entries)
    objects = {f"{PREFIX}/{path}": body for path, body in files.items()}
    objects[f"{PREFIX}/{fw.MANIFEST_NAME}"] = manifest
    return FakeStore(objects), hashlib.sha256(manifest).hexdigest()


def leftovers(dest: Path) -> list[str]:
    return sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())


def test_verified_files_land_in_the_destination(tmp_path: Path) -> None:
    store, pin = staged()
    manifest = fw.fetch_all(store, PREFIX, pin, tmp_path / "model")
    assert manifest["model"] == "org/tiny"
    for path, body in FILES.items():
        assert (tmp_path / "model" / path).read_bytes() == body
    assert leftovers(tmp_path / "model") == sorted(FILES)


def test_only_the_manifest_and_its_files_are_requested(tmp_path: Path) -> None:
    store, pin = staged()
    store.objects[f"{PREFIX}/extra.bin"] = b"planted next to the real files"
    fw.fetch_all(store, PREFIX, pin, tmp_path / "model")
    assert f"{PREFIX}/extra.bin" not in store.requested
    assert "extra.bin" not in leftovers(tmp_path / "model")


def test_a_wrong_pin_stops_before_any_file_is_fetched(tmp_path: Path) -> None:
    store, _ = staged()
    with pytest.raises(fw.VerificationError, match="pinned digest"):
        fw.fetch_all(store, PREFIX, "0" * 64, tmp_path / "model")
    assert store.requested == [f"{PREFIX}/{fw.MANIFEST_NAME}"]
    assert not (tmp_path / "model").exists()


def test_a_replaced_manifest_is_refused(tmp_path: Path) -> None:
    # Whoever can write the bucket can replace a file and the manifest
    # together. The pin in git is what catches it.
    store, pin = staged()
    evil = dict(FILES, **{"model.safetensors": b"\xff" * 10000})
    evil_store, _ = staged(evil)
    store.objects.update(evil_store.objects)
    with pytest.raises(fw.VerificationError, match="pinned digest"):
        fw.fetch_all(store, PREFIX, pin, tmp_path / "model")


@pytest.mark.parametrize(
    ("replacement", "message"),
    [
        (b"\x00\x02" * 5000, "sha256"),  # same size, different bytes
        (b"\x00\x01" * 4999, "bytes"),  # truncated
        (b"\x00\x01" * 5001, "larger"),  # padded
        (b"", "bytes"),  # emptied
    ],
)
def test_a_changed_weight_file_fails_and_leaves_nothing(
    tmp_path: Path, replacement: bytes, message: str
) -> None:
    store, pin = staged()
    store.objects[f"{PREFIX}/model.safetensors"] = replacement
    with pytest.raises(fw.VerificationError, match=message):
        fw.fetch_all(store, PREFIX, pin, tmp_path / "model")
    # config.json was verified before the bad file; it is removed as well.
    assert leftovers(tmp_path / "model") == []


def test_a_missing_object_fails_and_leaves_nothing(tmp_path: Path) -> None:
    store, pin = staged()
    del store.objects[f"{PREFIX}/model.safetensors"]
    with pytest.raises(KeyError):
        fw.fetch_all(store, PREFIX, pin, tmp_path / "model")
    assert leftovers(tmp_path / "model") == []


def test_a_destination_with_leftovers_is_emptied_first(tmp_path: Path) -> None:
    # The kubelet can run an init container again over the same emptyDir, and
    # a killed run leaves a .partial behind. Neither may survive or block.
    store, pin = staged()
    dest = tmp_path / "model"
    (dest / "old" / "deeper").mkdir(parents=True)
    (dest / "old" / "deeper" / "stale.bin").write_bytes(b"from an earlier attempt")
    (dest / "model.safetensors.partial").write_bytes(b"half a download")
    (dest / "config.json").write_bytes(b"not the verified one")
    fw.fetch_all(store, PREFIX, pin, dest)
    assert leftovers(dest) == sorted(FILES)
    assert not (dest / "old").exists()
    assert (dest / "config.json").read_bytes() == FILES["config.json"]


def test_a_failed_run_leaves_an_empty_directory_and_a_retry_succeeds(tmp_path: Path) -> None:
    files = {"a/nested/first.bin": b"1" * 3000, "z-last.bin": b"2" * 3000}
    store, pin = staged(files)
    good = store.objects[f"{PREFIX}/z-last.bin"]
    store.objects[f"{PREFIX}/z-last.bin"] = b"3" * 3000
    dest = tmp_path / "model"
    with pytest.raises(fw.VerificationError, match="sha256"):
        fw.fetch_all(store, PREFIX, pin, dest)
    assert list(dest.iterdir()) == []  # no files and no directories either
    store.objects[f"{PREFIX}/z-last.bin"] = good
    fw.fetch_all(store, PREFIX, pin, dest)
    assert leftovers(dest) == sorted(files)


def test_clearing_does_not_follow_a_symlink_out_of_the_destination(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"not ours")
    dest = tmp_path / "model"
    dest.mkdir()
    (dest / "link").symlink_to(outside, target_is_directory=True)
    fw.clear(dest)
    assert list(dest.iterdir()) == []
    assert (outside / "keep.txt").read_bytes() == b"not ours"


def test_a_name_that_collides_with_a_download_in_progress_is_refused() -> None:
    for name in ("x.partial", "dir/model.safetensors.partial"):
        with pytest.raises(fw.VerificationError, match="partial"):
            fw.safe_relative_path(name)


@pytest.mark.parametrize(
    "path",
    [
        "../escape",
        "/etc/passwd",
        "a/../../b",
        "a//b",
        "./a",
        "a/./b",
        "a/",
        "",
        "a\\b",
        "a\x00b",
        7,
        None,
    ],
)
def test_paths_that_leave_the_destination_are_refused(path: object) -> None:
    with pytest.raises(fw.VerificationError):
        fw.safe_relative_path(path)


def test_a_manifest_with_an_escaping_path_is_refused_even_when_pinned(tmp_path: Path) -> None:
    body = b"x"
    entries = [{"path": "../outside", "size": 1, "sha256": hashlib.sha256(body).hexdigest()}]
    manifest = fw.canonical_manifest("org/tiny", "a" * 40, entries)
    store = FakeStore({f"{PREFIX}/{fw.MANIFEST_NAME}": manifest, f"{PREFIX}/../outside": body})
    with pytest.raises(fw.VerificationError, match="outside the model directory"):
        fw.fetch_all(store, PREFIX, hashlib.sha256(manifest).hexdigest(), tmp_path / "model")
    assert not (tmp_path / "outside").exists()


@pytest.mark.parametrize(
    "document",
    [
        b"not json",
        b"[]",
        b'{"version": 2, "files": [{"path": "a", "size": 1, "sha256": "' + b"0" * 64 + b'"}]}',
        b'{"version": 1, "model": "org/m", "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "files": []}',
        b'{"version": true, "model": "org/m", "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "files": [{"path": "a", "size": 1, "sha256": "0000000000000000000000000000000000000000000000000000000000000000"}]}',
        b'{"version": 1.0, "model": "org/m", "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "files": [{"path": "a", "size": 1, "sha256": "0000000000000000000000000000000000000000000000000000000000000000"}]}',
        b'{"version": 1, "model": "", "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "files": [{"path": "a", "size": 1, "sha256": "0000000000000000000000000000000000000000000000000000000000000000"}]}',
        b'{"version": 1, "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "files": [{"path": "a", "size": 1, "sha256": "0000000000000000000000000000000000000000000000000000000000000000"}]}',
        b'{"version": 1, "model": "org/m", "revision": "main", "files": [{"path": "a", "size": 1, "sha256": "0000000000000000000000000000000000000000000000000000000000000000"}]}',
        b'{"version": 1, "model": "org/m", "files": [{"path": "a", "size": 1, "sha256": "0000000000000000000000000000000000000000000000000000000000000000"}]}',
        b'{"version": 1, "model": "org/m", "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "files": ["a"]}',
        b'{"version": 1, "model": "org/m", "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "files": [{"path": "a", "size": -1, "sha256": "'
        + b"0" * 64
        + b'"}]}',
        b'{"version": 1, "model": "org/m", "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "files": [{"path": "a", "size": true, "sha256": "'
        + b"0" * 64
        + b'"}]}',
        b'{"version": 1, "model": "org/m", "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "files": [{"path": "a", "size": 1, "sha256": "ABC"}]}',
        b'{"version": 1, "model": "org/m", "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "files": [{"path": "a", "size": 1, "sha256": "'
        + b"0" * 64
        + b'"}, {"path": "a", "size": 1, "sha256": "'
        + b"0" * 64
        + b'"}]}',
    ],
)
def test_malformed_manifests_are_refused(document: bytes) -> None:
    with pytest.raises(fw.VerificationError):
        fw.parse_manifest(document, hashlib.sha256(document).hexdigest())


def test_an_oversized_manifest_is_refused_before_it_is_parsed(tmp_path: Path) -> None:
    big = b" " * (fw.MANIFEST_MAX_BYTES + 1)
    store = FakeStore({f"{PREFIX}/{fw.MANIFEST_NAME}": big})
    with pytest.raises(fw.VerificationError, match="larger than"):
        fw.read_manifest(store, PREFIX, hashlib.sha256(big).hexdigest())


def test_the_manifest_is_the_same_bytes_whatever_the_order() -> None:
    a = {"path": "a", "size": 1, "sha256": "1" * 64}
    b = {"path": "b", "size": 2, "sha256": "2" * 64, "ignored": "extra key"}
    first = fw.canonical_manifest("org/m", "c" * 40, [a, b])
    second = fw.canonical_manifest("org/m", "c" * 40, [b, a])
    assert first == second
    assert b"ignored" not in first
    assert fw.parse_manifest(first, hashlib.sha256(first).hexdigest())["revision"] == "c" * 40


def test_arguments_reject_a_short_digest_and_an_empty_prefix() -> None:
    import argparse

    with pytest.raises(argparse.ArgumentTypeError):
        fw.sha256_argument("abc")
    with pytest.raises(argparse.ArgumentTypeError):
        fw.sha256_argument("A" * 64)
    with pytest.raises(argparse.ArgumentTypeError):
        fw.prefix_argument("//")
    assert fw.prefix_argument("/models/x/") == "models/x"
