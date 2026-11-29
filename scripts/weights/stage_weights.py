"""Stage one pinned model revision in S3, with the manifest the pods verify.

Run from a laptop during a session, with the Hub reachable and AWS
credentials that may write to the weights bucket:

    uv run --with huggingface_hub --with boto3 python scripts/weights/stage_weights.py \
        --repo Qwen/Qwen2.5-1.5B-Instruct \
        --revision 989aa7980e4cf806f80c7fef2b1adb7bc71aa306 \
        --name qwen25-1.5b --bucket <weights bucket>

What it does:

1. lists the files of that exact commit on the Hub and downloads them,
2. hashes every file and compares it with what the Hub publishes for that
   commit: the SHA-256 of the large (LFS) files, the git object id of the
   small ones. A file that differs is refused,
3. writes manifest.json: path, size and SHA-256 of every file, in a fixed
   order and without a timestamp, so anyone who stages the same revision
   gets the same manifest and the same digest,
4. uploads the files, then the manifest, under models/<name>/<revision>/,
5. prints the manifest's SHA-256. That value goes into the InferenceService
   (the init container's --manifest-sha256) through a reviewed commit: it is
   what the pods trust, not the bucket.

--dry-run stops before the upload and needs no AWS credentials.

--manifest-only computes the same manifest digest in seconds, to pin it or
to check a pin someone else proposed: it downloads the small files and takes
the SHA-256 of the large ones from the Hub's metadata for that commit,
without downloading them. It uploads nothing.
"""

import argparse
import hashlib
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from fetch_weights import (
    CHUNK_BYTES,
    MANIFEST_NAME,
    REVISION_RE,
    VerificationError,
    canonical_manifest,
    safe_relative_path,
)

# Not part of the model: git plumbing for the Hub repository.
SKIPPED = {".gitattributes"}
# The short name becomes part of the S3 key.
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def git_blob_sha1(path: Path) -> str:
    """The git object id of a file: what the Hub publishes for a small file."""
    digest = hashlib.sha1(f"blob {path.stat().st_size}\0".encode(), usedforsecurity=False)
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def build_entries(
    workdir: Path, published: dict[str, dict[str, Any]], *, metadata_for_missing: bool = False
) -> list[dict[str, Any]]:
    """Path, size and SHA-256 of every downloaded file.

    published is what the Hub says about each file of the commit: its size,
    and either `sha256` (large files, stored with LFS) or `git_sha1` (small
    files, stored in git). Every download is checked against it. One that
    differs, or a file the Hub publishes no digest for, is refused: either the
    transfer was altered or the files are not the revision asked for.

    The SHA-1 comparison ties a small file to the commit; it is not what the
    pods rely on. They verify the SHA-256 computed here.

    metadata_for_missing (--manifest-only): a large file that was not
    downloaded is listed with the size and SHA-256 the Hub publishes. That
    gives the same manifest as a full staging, because a full staging refuses
    any large file that differs from those values.
    """
    entries = []
    for name in sorted(published):
        relative = safe_relative_path(name)
        if name == MANIFEST_NAME:
            raise VerificationError(
                f"the revision has its own {MANIFEST_NAME}; it would be overwritten"
            )
        path = workdir.joinpath(*relative.parts)
        expected = published[name]
        if metadata_for_missing and not path.exists():
            if not expected.get("sha256") or expected.get("size") is None:
                raise VerificationError(
                    f"{name} was not downloaded and the Hub publishes no sha256 and size for it"
                )
            entries.append({"path": name, "size": expected["size"], "sha256": expected["sha256"]})
            continue
        size = path.stat().st_size
        if expected.get("size") is not None and expected["size"] != size:
            raise VerificationError(f"{name} is {size} bytes, the Hub publishes {expected['size']}")
        digest = sha256_file(path)
        if expected.get("sha256"):
            if expected["sha256"] != digest:
                raise VerificationError(
                    f"{name} has sha256 {digest}, the Hub publishes {expected['sha256']} for this revision"
                )
        elif expected.get("git_sha1"):
            actual = git_blob_sha1(path)
            if expected["git_sha1"] != actual:
                raise VerificationError(
                    f"{name} has git blob id {actual}, the Hub publishes {expected['git_sha1']} for this revision"
                )
        else:
            raise VerificationError(f"the Hub publishes no digest for {name}; refusing to stage it")
        entries.append({"path": name, "size": size, "sha256": digest})
    if not entries:
        raise VerificationError("the revision has no files to stage")
    return entries


def published_metadata(sibling: Any) -> dict[str, Any]:
    """Size and digest the Hub publishes for one file of the commit."""
    lfs = getattr(sibling, "lfs", None)
    if lfs is not None:
        sha256 = lfs["sha256"] if isinstance(lfs, dict) else getattr(lfs, "sha256", None)
        return {"size": getattr(sibling, "size", None), "sha256": str(sha256) if sha256 else None}
    blob_id = getattr(sibling, "blob_id", None)
    return {"size": getattr(sibling, "size", None), "git_sha1": str(blob_id) if blob_id else None}


def name_argument(value: str) -> str:
    if not NAME_RE.match(value):
        raise argparse.ArgumentTypeError("expected lowercase letters, digits, dots and hyphens")
    return value


def revision_argument(value: str) -> str:
    if not REVISION_RE.match(value):
        raise argparse.ArgumentTypeError(
            "expected a full 40-character commit SHA, not a branch or tag"
        )
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--repo", required=True, help="Hub repository, e.g. Qwen/Qwen2.5-1.5B-Instruct"
    )
    parser.add_argument("--revision", required=True, type=revision_argument)
    parser.add_argument(
        "--name", required=True, type=name_argument, help="short name used in the S3 prefix"
    )
    parser.add_argument("--bucket", help="weights bucket (not needed with --dry-run)")
    parser.add_argument(
        "--workdir", type=Path, help="where to download to (default: a new temporary directory)"
    )
    parser.add_argument("--dry-run", action="store_true", help="build the manifest, upload nothing")
    parser.add_argument(
        "--manifest-only",
        action="store_true",
        help="print the manifest digest without downloading the large files; uploads nothing",
    )
    args = parser.parse_args()
    upload = not (args.dry_run or args.manifest_only)
    if upload and not args.bucket:
        parser.error("--bucket is required unless --dry-run or --manifest-only is given")

    from huggingface_hub import HfApi, hf_hub_download  # laptop only

    # A new directory every time, and force_download below: a file left by an
    # earlier run, or a cached copy, must not stand in for the Hub's bytes.
    base = args.workdir or Path(tempfile.mkdtemp(prefix="weights-staging-"))
    workdir = base / args.name / args.revision
    if workdir.exists():
        sys.exit(f"{workdir} already exists; remove it or pass another --workdir")
    workdir.mkdir(parents=True)
    info = HfApi().model_info(args.repo, revision=args.revision, files_metadata=True)
    if info.sha != args.revision:
        sys.exit(f"the Hub resolved {args.revision} to {info.sha}; refusing to stage")
    siblings = [s for s in info.siblings or [] if s.rfilename not in SKIPPED]
    published = {s.rfilename: published_metadata(s) for s in siblings}
    for sibling in siblings:
        if args.manifest_only and published[sibling.rfilename].get("sha256"):
            continue  # a large file: its digest comes from the Hub's metadata
        print(f"downloading {sibling.rfilename}", flush=True)
        hf_hub_download(
            args.repo,
            sibling.rfilename,
            revision=args.revision,
            local_dir=workdir,
            force_download=True,
        )

    try:
        entries = build_entries(workdir, published, metadata_for_missing=args.manifest_only)
    except VerificationError as error:
        sys.exit(f"staging refused: {error}")
    manifest = canonical_manifest(args.repo, args.revision, entries)
    manifest_sha256 = hashlib.sha256(manifest).hexdigest()
    (workdir / MANIFEST_NAME).write_bytes(manifest)
    prefix = f"models/{args.name}/{args.revision}"
    total = sum(entry["size"] for entry in entries)
    print(f"{len(entries)} files, {total} bytes, each checked against what the Hub publishes")
    print(f"downloaded to {workdir}")

    if not upload:
        print("nothing uploaded")
    else:
        import boto3

        client = boto3.client("s3")
        for entry in entries:
            print(f"uploading {entry['path']}", flush=True)
            client.upload_file(
                str(workdir.joinpath(*safe_relative_path(entry["path"]).parts)),
                args.bucket,
                f"{prefix}/{entry['path']}",
            )
        # Last, so a pod never finds a manifest whose files are still arriving.
        client.put_object(Bucket=args.bucket, Key=f"{prefix}/{MANIFEST_NAME}", Body=manifest)
        print(f"staged at s3://{args.bucket}/{prefix}/")

    print(f"prefix:          {prefix}")
    print(f"manifest sha256: {manifest_sha256}")


if __name__ == "__main__":
    main()
