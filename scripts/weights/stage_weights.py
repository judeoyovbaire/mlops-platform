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

--resume picks up a run that stopped, given the same --workdir: a file
already on disk is not downloaded again, and an object already in the bucket
with the manifest's size is not uploaded again. Nothing is trusted because of
it: every file on disk, old or new, is hashed and compared with what the Hub
publishes before anything is uploaded, and the pods verify every object
against the pinned manifest. A file that was cut short is refused; delete it
and run again. An upload interrupted inside one large file starts that file
again: on a slow link, lower --upload-concurrency or stage from CloudShell.

Every upload, resumed or not, uses 4 parallel parts per file (boto3's default
is 10) and retries a failed request up to ten times.

--stream is for a machine with little disk, such as a CI runner: the large
files are downloaded, checked, uploaded and deleted one at a time, so the
disk holds one of them and not the whole revision. The small files are
fetched and checked first, and with them the manifest is known before
anything is uploaded (the large files' entries are what the Hub publishes,
and a large file that differs from them is refused when its turn comes).
The manifest is still uploaded last. Two differences from a full staging:
files staged before a refusal stay in the bucket, and this run uploads no
manifest for them, so a pod that looks for them fails closed; and with
--resume a large object already in the bucket at the published size is not
downloaded, and is hashed by this run only if a copy of it is still on disk.
The pods check it, as they check everything. A large file a stopped run left
on disk is hashed, uploaded if the bucket lacks it, and deleted.

--expect-manifest-sha256 stops the run, before any upload, when the
manifest digest is not the one given: the pin in the InferenceService.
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
        entries.append(verify_file(path, name, expected))
    if not entries:
        raise VerificationError("the revision has no files to stage")
    return entries


def verify_file(path: Path, name: str, expected: dict[str, Any]) -> dict[str, Any]:
    """The manifest entry of one downloaded file, or a refusal.

    The file must have the size and the digest the Hub publishes for it: the
    SHA-256 of a large file, the git object id of a small one.
    """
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
    return {"path": name, "size": size, "sha256": digest}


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


def sha256_argument(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise argparse.ArgumentTypeError("expected 64 lowercase hexadecimal characters")
    return value


def already_staged(client: Any, bucket: str, key: str, size: int) -> bool:
    """True when the bucket holds an object of that size under the key.

    Size only: the pods check the content against the pinned manifest, so a
    wrong object of the right size fails there, closed, and not here.
    """
    try:
        head = client.head_object(Bucket=bucket, Key=key)
    except client.exceptions.ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return False
        raise
    return bool(head.get("ContentLength") == size)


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
    parser.add_argument(
        "--resume",
        action="store_true",
        help="continue a stopped run in the same --workdir: keep files already downloaded "
        "(all are verified again) and skip objects already in the bucket with the right size",
    )
    parser.add_argument(
        "--upload-concurrency",
        type=int,
        default=4,
        help="parallel parts per file during the upload (default 4, where boto3's own "
        "default is 10; use 1 on a slow link)",
    )
    parser.add_argument(
        "--stream",
        action="store_true",
        help="for little disk (a CI runner): download, check, upload and delete the large "
        "files one at a time",
    )
    parser.add_argument(
        "--expect-manifest-sha256",
        type=sha256_argument,
        help="stop before any upload unless the manifest digest is this one (the pinned value)",
    )
    args = parser.parse_args()
    upload = not (args.dry_run or args.manifest_only)
    if args.stream and not upload:
        parser.error(
            "--stream stages to a bucket; it cannot be combined with --dry-run or --manifest-only"
        )
    if upload and not args.bucket:
        parser.error("--bucket is required unless --dry-run or --manifest-only is given")
    if args.resume and not args.workdir:
        parser.error("--resume needs the --workdir of the run it continues")
    if args.upload_concurrency < 1:
        parser.error("--upload-concurrency must be at least 1")

    from huggingface_hub import HfApi, hf_hub_download  # laptop only

    # Without --resume: a new directory every time, and force_download below,
    # so a file left by an earlier run or a cached copy never stands in for
    # the Hub's bytes. With --resume a file on disk is kept, and what makes
    # that safe is the hashing: every file on disk is compared with the Hub's
    # published digests before it is uploaded, whether this run downloaded it
    # or not (build_entries, and verify_file for a file --stream fetches).
    base = args.workdir or Path(tempfile.mkdtemp(prefix="weights-staging-"))
    workdir = base / args.name / args.revision
    if workdir.exists() and not args.resume:
        sys.exit(f"{workdir} already exists; remove it, pass another --workdir, or use --resume")
    workdir.mkdir(parents=True, exist_ok=True)
    # The value --resume needs is the base, not the directory printed at the end.
    resume_hint = f"to continue a stopped run: the same command with --workdir {base} --resume"
    print(resume_hint, flush=True)
    info = HfApi().model_info(args.repo, revision=args.revision, files_metadata=True)
    if info.sha != args.revision:
        sys.exit(f"the Hub resolved {args.revision} to {info.sha}; refusing to stage")
    siblings = [s for s in info.siblings or [] if s.rfilename not in SKIPPED]
    published = {s.rfilename: published_metadata(s) for s in siblings}
    prefix = f"models/{args.name}/{args.revision}"

    def local(name: str) -> Path:
        return Path(workdir, *safe_relative_path(name).parts)

    def download(name: str) -> None:
        # A plain join: an unsafe name is refused by build_entries, with its
        # message, not here.
        if args.resume and workdir.joinpath(*name.split("/")).is_file():
            print(f"kept {name} (verified below)", flush=True)
            return
        print(f"downloading {name}", flush=True)
        hf_hub_download(
            args.repo,
            name,
            revision=args.revision,
            local_dir=workdir,
            # Whatever a resumed run finds, the hashing below is what decides
            # whether the result is the Hub's file.
            force_download=not args.resume,
        )

    # Large files (LFS): the Hub publishes their SHA-256. --manifest-only
    # never downloads them, and --stream takes them one at a time, later.
    large = sorted(name for name in published if published[name].get("sha256"))
    deferred = large if (args.manifest_only or args.stream) else []
    for sibling in siblings:
        if sibling.rfilename not in deferred:
            download(sibling.rfilename)
    # --stream --resume: a large file a stopped run left on disk. build_entries
    # hashes it below, so it is not hashed again when its turn comes.
    kept = {name for name in deferred if workdir.joinpath(*name.split("/")).is_file()}

    try:
        entries = build_entries(workdir, published, metadata_for_missing=bool(deferred))
    except VerificationError as error:
        sys.exit(f"staging refused: {error}")
    manifest = canonical_manifest(args.repo, args.revision, entries)
    manifest_sha256 = hashlib.sha256(manifest).hexdigest()
    (workdir / MANIFEST_NAME).write_bytes(manifest)
    total = sum(entry["size"] for entry in entries)
    if args.stream and len(kept) < len(large):
        print(f"{len(entries)} files, {total} bytes; the large ones are checked as they are staged")
        print(f"work directory: {workdir}")
    else:
        print(f"{len(entries)} files, {total} bytes, each checked against what the Hub publishes")
        print(f"downloaded to {workdir}")
    if args.expect_manifest_sha256 and args.expect_manifest_sha256 != manifest_sha256:
        sys.exit(
            f"the manifest digest is {manifest_sha256}, expected {args.expect_manifest_sha256}; "
            "nothing uploaded"
        )

    if not upload:
        print("nothing uploaded")
    else:
        import boto3
        from boto3.s3.transfer import TransferConfig
        from botocore.config import Config

        client = boto3.client("s3", config=Config(retries={"mode": "adaptive", "max_attempts": 10}))
        transfer = TransferConfig(max_concurrency=args.upload_concurrency)

        def staged(entry: dict[str, Any]) -> bool:
            key = f"{prefix}/{entry['path']}"
            return bool(args.resume and already_staged(client, args.bucket, key, entry["size"]))

        def put(entry: dict[str, Any]) -> None:
            print(f"uploading {entry['path']}", flush=True)
            try:
                client.upload_file(
                    str(local(entry["path"])),
                    args.bucket,
                    f"{prefix}/{entry['path']}",
                    Config=transfer,
                )
            except Exception as error:
                sys.exit(f"upload of {entry['path']} failed: {error}\n{resume_hint}")

        for entry in entries:
            name = entry["path"]
            if staged(entry):
                unhashed = name in deferred and name not in kept
                note = " (not hashed by this run)" if unhashed else ""
                print(f"already in the bucket: {name}{note}", flush=True)
                if name in kept:
                    local(name).unlink()
                continue
            if name in deferred and name not in kept:
                # --stream: this file's turn. Its entry above is what the Hub
                # publishes; the download must match it before it is uploaded.
                stopped = (
                    "no manifest was uploaded; files staged before this one are still in the bucket"
                )
                try:
                    download(name)
                    verify_file(local(name), name, published[name])
                except VerificationError as error:
                    sys.exit(f"staging refused: {error}\n{stopped}")
                except Exception as error:
                    sys.exit(f"download of {name} failed: {error}\n{stopped}\n{resume_hint}")
            put(entry)
            if name in deferred:
                local(name).unlink()
        # Last, so a pod never finds a manifest whose files are still arriving.
        client.put_object(Bucket=args.bucket, Key=f"{prefix}/{MANIFEST_NAME}", Body=manifest)
        print(f"staged at s3://{args.bucket}/{prefix}/")

    print(f"prefix:          {prefix}")
    print(f"manifest sha256: {manifest_sha256}")


if __name__ == "__main__":
    main()
