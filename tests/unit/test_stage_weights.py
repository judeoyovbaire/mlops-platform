"""Staging must refuse a download that differs from what the Hub publishes,
and must produce a manifest the fetcher accepts."""

import argparse
import hashlib
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "weights"))

import fetch_weights as fw
import stage_weights as sw


def git_id(body: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(body) + body, usedforsecurity=False).hexdigest()


def lfs(body: bytes) -> dict[str, Any]:
    return {"size": len(body), "sha256": hashlib.sha256(body).hexdigest()}


def small(body: bytes) -> dict[str, Any]:
    return {"size": len(body), "git_sha1": git_id(body)}


def write(workdir: Path, files: dict[str, bytes]) -> None:
    for name, body in files.items():
        path = workdir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


FILES = {"model.safetensors": b"w" * 100, "config.json": b"{}", "sub/vocab.json": b"[]"}
PUBLISHED = {
    "model.safetensors": lfs(FILES["model.safetensors"]),
    "config.json": small(FILES["config.json"]),
    "sub/vocab.json": small(FILES["sub/vocab.json"]),
}


GIT_EMPTY = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"  # pragma: allowlist secret
GIT_HELLO = "ce013625030ba8dba906f756967f9e9ca394464a"  # pragma: allowlist secret


def test_git_blob_id_matches_git(tmp_path: Path) -> None:
    # `git hash-object` of an empty file and of "hello\n": fixed, well-known ids.
    (tmp_path / "empty").write_bytes(b"")
    (tmp_path / "hello").write_bytes(b"hello\n")
    assert sw.git_blob_sha1(tmp_path / "empty") == GIT_EMPTY
    assert sw.git_blob_sha1(tmp_path / "hello") == GIT_HELLO


def test_entries_carry_size_and_sha256_in_path_order(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    entries = sw.build_entries(tmp_path, PUBLISHED)
    assert [e["path"] for e in entries] == sorted(FILES)
    for entry in entries:
        body = FILES[entry["path"]]
        assert entry == {
            "path": entry["path"],
            "size": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
        }


def test_a_large_file_that_differs_from_the_hub_digest_is_refused(tmp_path: Path) -> None:
    write(tmp_path, dict(FILES, **{"model.safetensors": b"x" * 100}))
    with pytest.raises(fw.VerificationError, match="model.safetensors has sha256"):
        sw.build_entries(tmp_path, PUBLISHED)


def test_a_small_file_that_differs_from_the_commit_is_refused(tmp_path: Path) -> None:
    # config.json and the tokenizer files are not in LFS; the chat template
    # lives in one of them. Same size, different bytes.
    write(tmp_path, dict(FILES, **{"config.json": b"[]"}))
    with pytest.raises(fw.VerificationError, match="config.json has git blob id"):
        sw.build_entries(tmp_path, PUBLISHED)


def test_a_file_of_the_wrong_size_is_refused(tmp_path: Path) -> None:
    write(tmp_path, dict(FILES, **{"sub/vocab.json": b"[ ]"}))
    with pytest.raises(fw.VerificationError, match="bytes, the Hub publishes"):
        sw.build_entries(tmp_path, PUBLISHED)


def test_manifest_only_gives_the_same_manifest_as_a_full_staging(tmp_path: Path) -> None:
    full, light = tmp_path / "full", tmp_path / "light"
    write(full, FILES)
    write(light, {k: v for k, v in FILES.items() if k != "model.safetensors"})
    everything = sw.build_entries(full, PUBLISHED)
    without_weights = sw.build_entries(light, PUBLISHED, metadata_for_missing=True)
    assert without_weights == everything
    assert fw.canonical_manifest("org/m", "b" * 40, without_weights) == fw.canonical_manifest(
        "org/m", "b" * 40, everything
    )


def test_manifest_only_still_checks_the_small_files(tmp_path: Path) -> None:
    write(tmp_path, {"config.json": b"[]", "sub/vocab.json": b"[]"})
    with pytest.raises(fw.VerificationError, match="config.json has git blob id"):
        sw.build_entries(tmp_path, PUBLISHED, metadata_for_missing=True)


def test_manifest_only_cannot_skip_a_small_file(tmp_path: Path) -> None:
    write(tmp_path, {"config.json": b"{}"})  # sub/vocab.json is missing
    with pytest.raises(fw.VerificationError, match="publishes no sha256 and size"):
        sw.build_entries(tmp_path, PUBLISHED, metadata_for_missing=True)


def test_a_full_staging_needs_every_file_on_disk(tmp_path: Path) -> None:
    write(tmp_path, {k: v for k, v in FILES.items() if k != "model.safetensors"})
    with pytest.raises(FileNotFoundError):
        sw.build_entries(tmp_path, PUBLISHED)


def test_a_file_the_hub_publishes_no_digest_for_is_refused(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    published = dict(PUBLISHED, **{"config.json": {"size": 2, "git_sha1": None}})
    with pytest.raises(fw.VerificationError, match="no digest"):
        sw.build_entries(tmp_path, published)


def test_a_repository_file_named_like_the_manifest_is_refused(tmp_path: Path) -> None:
    write(tmp_path, {fw.MANIFEST_NAME: b"{}"})
    with pytest.raises(fw.VerificationError, match="overwritten"):
        sw.build_entries(tmp_path, {fw.MANIFEST_NAME: small(b"{}")})


def test_an_empty_revision_is_refused(tmp_path: Path) -> None:
    with pytest.raises(fw.VerificationError, match="no files"):
        sw.build_entries(tmp_path, {})


def test_the_staged_manifest_is_one_the_fetcher_accepts(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    manifest = fw.canonical_manifest("org/m", "b" * 40, sw.build_entries(tmp_path, PUBLISHED))
    parsed = fw.parse_manifest(manifest, hashlib.sha256(manifest).hexdigest())
    assert [f["path"] for f in parsed["files"]] == sorted(FILES)


def test_published_metadata_reads_what_the_hub_client_returns() -> None:
    plain = SimpleNamespace(rfilename="config.json", size=2, blob_id="abc", lfs=None)
    assert sw.published_metadata(plain) == {"size": 2, "git_sha1": "abc"}
    as_dict = SimpleNamespace(size=9, blob_id="pointer", lfs={"sha256": "ab", "size": 9})
    assert sw.published_metadata(as_dict) == {"size": 9, "sha256": "ab"}
    as_object = SimpleNamespace(size=9, blob_id="pointer", lfs=SimpleNamespace(sha256="cd"))
    assert sw.published_metadata(as_object) == {"size": 9, "sha256": "cd"}
    assert sw.published_metadata(SimpleNamespace()) == {"size": None, "git_sha1": None}


def test_only_a_full_commit_sha_is_a_revision() -> None:
    assert sw.revision_argument("a" * 40) == "a" * 40
    for value in ("main", "v1.0", "a" * 39, "A" * 40):
        with pytest.raises(argparse.ArgumentTypeError):
            sw.revision_argument(value)


def test_the_short_name_cannot_change_the_key_layout() -> None:
    assert sw.name_argument("qwen25-1.5b") == "qwen25-1.5b"
    for value in ("", "a/b", "..", "../x", "Upper", ".hidden", "a b"):
        with pytest.raises(argparse.ArgumentTypeError):
            sw.name_argument(value)
