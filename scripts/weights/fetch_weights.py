"""Download model weights from S3 and verify them against a pinned manifest.

Runs as the init container of a vLLM pod. The serving container then loads
the model from a local directory and never talks to the Hugging Face Hub.

The chain of trust is one value in git: the SHA-256 of the manifest. The
manifest lists every file of one model revision with its size and SHA-256.
This script

1. downloads the manifest and compares its digest with the pinned one,
2. empties the destination, then downloads exactly the files the manifest
   lists, hashing each as it arrives,
3. exits non-zero on the first difference and empties the destination again.

A wrong digest, a missing or extra byte, or a file name that would leave the
destination directory all stop the pod before the model server starts.

    fetch_weights.py --bucket B --prefix models/qwen25-1.5b/<revision> \
        --manifest-sha256 <64 hex> --dest /models/qwen25-1.5b
"""

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
# A manifest is a few kilobytes. Refuse to read more before the digest check.
MANIFEST_MAX_BYTES = 1024 * 1024
CHUNK_BYTES = 8 * 1024 * 1024
PARTIAL_SUFFIX = ".partial"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REVISION_RE = re.compile(r"^[0-9a-f]{40}$")


class VerificationError(Exception):
    """The staged weights are not what the pinned manifest says they are."""


class ObjectStore(Protocol):
    """The one S3 call this script needs."""

    def chunks(self, key: str) -> Iterable[bytes]: ...


class S3Store:
    """An S3 bucket, with credentials from the pod's service account (IRSA)."""

    def __init__(self, bucket: str) -> None:
        import boto3  # only in the image; the tests use a fake store

        self._bucket = bucket
        self._client: Any = boto3.client("s3")

    def chunks(self, key: str) -> Iterable[bytes]:
        body = self._client.get_object(Bucket=self._bucket, Key=key)["Body"]
        yield from body.iter_chunks(chunk_size=CHUNK_BYTES)


def canonical_manifest(model: str, revision: str, files: list[dict[str, Any]]) -> bytes:
    """The manifest as bytes. Sorted and without a timestamp, so staging the
    same revision twice gives the same bytes and the same digest."""
    document = {
        "version": MANIFEST_VERSION,
        "model": model,
        "revision": revision,
        "files": sorted(
            ({"path": f["path"], "size": f["size"], "sha256": f["sha256"]} for f in files),
            key=lambda f: f["path"],
        ),
    }
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()


def safe_relative_path(path: object) -> PurePosixPath:
    """A manifest path as a relative path that stays inside the destination."""
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
        raise VerificationError(f"manifest lists an unusable file name: {path!r}")
    relative = PurePosixPath(path)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
        raise VerificationError(f"manifest lists a path outside the model directory: {path!r}")
    if str(relative) != path:
        raise VerificationError(f"manifest lists a path that is not in normal form: {path!r}")
    if path.endswith(PARTIAL_SUFFIX):
        # Downloads use this suffix until they are verified; a real file with
        # it could be overwritten or removed by its neighbour's download.
        raise VerificationError(f"manifest lists a file ending in {PARTIAL_SUFFIX}: {path!r}")
    return relative


def parse_manifest(raw: bytes, pinned_sha256: str) -> dict[str, Any]:
    """Check the manifest's digest against the pin, then its shape."""
    actual = hashlib.sha256(raw).hexdigest()
    if actual != pinned_sha256:
        raise VerificationError(
            f"manifest digest is {actual}, the pinned digest is {pinned_sha256}"
        )
    try:
        manifest = json.loads(raw)
    except ValueError as error:
        raise VerificationError(f"manifest is not JSON: {error}") from error
    if not isinstance(manifest, dict):
        raise VerificationError("manifest is not a JSON object")
    version = manifest.get("version")
    if type(version) is not int or version != MANIFEST_VERSION:
        raise VerificationError(f"manifest is not version {MANIFEST_VERSION}")
    if not isinstance(manifest.get("model"), str) or not manifest["model"]:
        raise VerificationError("manifest names no model")
    revision = manifest.get("revision")
    if not isinstance(revision, str) or not REVISION_RE.match(revision):
        raise VerificationError("manifest has no 40-character revision")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise VerificationError("manifest lists no files")
    seen: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise VerificationError("manifest has a file entry that is not an object")
        relative = str(safe_relative_path(entry.get("path")))
        if relative in seen:
            raise VerificationError(f"manifest lists {relative} twice")
        seen.add(relative)
        size, digest = entry.get("size"), entry.get("sha256")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise VerificationError(f"manifest has no valid size for {relative}")
        if not isinstance(digest, str) or not SHA256_RE.match(digest):
            raise VerificationError(f"manifest has no valid sha256 for {relative}")
    return manifest


def read_manifest(store: ObjectStore, prefix: str, pinned_sha256: str) -> dict[str, Any]:
    raw = b""
    for chunk in store.chunks(f"{prefix}/{MANIFEST_NAME}"):
        raw += chunk
        if len(raw) > MANIFEST_MAX_BYTES:
            raise VerificationError(f"manifest is larger than {MANIFEST_MAX_BYTES} bytes")
    return parse_manifest(raw, pinned_sha256)


def fetch_file(store: ObjectStore, prefix: str, entry: dict[str, Any], dest: Path) -> None:
    """Download one file to a temporary name, hash it on the way, and give it
    its real name only if size and digest match."""
    relative = safe_relative_path(entry["path"])
    target = dest.joinpath(*relative.parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + PARTIAL_SUFFIX)
    digest = hashlib.sha256()
    size = 0
    try:
        with partial.open("wb") as handle:
            for chunk in store.chunks(f"{prefix}/{relative}"):
                size += len(chunk)
                if size > entry["size"]:
                    raise VerificationError(
                        f"{relative} is larger than the {entry['size']} bytes in the manifest"
                    )
                digest.update(chunk)
                handle.write(chunk)
        if size != entry["size"]:
            raise VerificationError(
                f"{relative} is {size} bytes, the manifest says {entry['size']}"
            )
        if digest.hexdigest() != entry["sha256"]:
            raise VerificationError(
                f"{relative} has sha256 {digest.hexdigest()}, the manifest says {entry['sha256']}"
            )
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


def clear(directory: Path) -> None:
    """Remove everything inside a directory, without following symlinks."""
    for child in directory.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def fetch_all(store: ObjectStore, prefix: str, pinned_sha256: str, dest: Path) -> dict[str, Any]:
    """Fetch and verify every file of the manifest into dest.

    dest belongs to this script. Whatever is in it is removed first, so a
    second run (the kubelet restarts init containers, and an emptyDir outlives
    them) starts clean and cannot inherit a file from an earlier attempt. On
    any failure it is emptied again, so the model server cannot start on a
    partly verified directory. A process killed outright cannot clean up; the
    next run does.
    """
    manifest = read_manifest(store, prefix, pinned_sha256)
    dest.mkdir(parents=True, exist_ok=True)
    clear(dest)
    try:
        for entry in manifest["files"]:
            fetch_file(store, prefix, entry, dest)
            print(f"verified {entry['path']} ({entry['size']} bytes)", flush=True)
    except BaseException:
        clear(dest)
        raise
    return manifest


def sha256_argument(value: str) -> str:
    if not SHA256_RE.match(value):
        raise argparse.ArgumentTypeError("expected 64 lowercase hex characters")
    return value


def prefix_argument(value: str) -> str:
    prefix = value.strip("/")
    if not prefix:
        raise argparse.ArgumentTypeError("expected a non-empty key prefix")
    return prefix


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--bucket", required=True)
    parser.add_argument(
        "--prefix", required=True, type=prefix_argument, help="key prefix of one model revision"
    )
    parser.add_argument(
        "--manifest-sha256",
        required=True,
        type=sha256_argument,
        help="the pinned digest of manifest.json",
    )
    parser.add_argument("--dest", required=True, type=Path, help="empty directory to fill")
    args = parser.parse_args()

    started = time.monotonic()
    try:
        manifest = fetch_all(S3Store(args.bucket), args.prefix, args.manifest_sha256, args.dest)
    except VerificationError as error:
        sys.exit(f"weights verification failed: {error}")
    except Exception as error:  # S3 said no, or the volume is full: fail closed, say why
        sys.exit(f"weights fetch failed: {type(error).__name__}: {error}")
    total = sum(entry["size"] for entry in manifest["files"])
    print(
        f"{manifest['model']} at {manifest['revision']}: {len(manifest['files'])} files, "
        f"{total} bytes verified in {time.monotonic() - started:.1f} s",
        flush=True,
    )


if __name__ == "__main__":
    main()
