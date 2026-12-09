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


# --resume, end to end with a fake Hub and a fake bucket -----------------------

REVISION = "c" * 40
forced: list[bool] = []  # force_download of every fake Hub download, newest last


class FakeClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeS3:
    exceptions = SimpleNamespace(ClientError=FakeClientError)

    def __init__(self, objects: dict[str, int], head_error: str | None = None) -> None:
        self.objects = dict(objects)
        self.head_error = head_error
        self.uploaded: list[str] = []
        self.put: list[str] = []
        self.transfer_configs: list[Any] = []
        self.client_config: Any = None
        self.upload_error: Exception | None = None

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        if self.head_error:
            raise FakeClientError(self.head_error)
        if Key not in self.objects:
            raise FakeClientError("404")
        return {"ContentLength": self.objects[Key]}

    def upload_file(self, filename: str, bucket: str, key: str, Config: Any = None) -> None:  # noqa: N803
        if self.upload_error:
            raise self.upload_error
        self.uploaded.append(key)
        self.transfer_configs.append(Config)

    def put_object(self, Bucket: str, Key: str, Body: bytes) -> None:  # noqa: N803
        self.put.append(Key)


def stage(
    monkeypatch: pytest.MonkeyPatch,
    workdir: Path,
    *extra: str,
    hub_files: dict[str, bytes] = FILES,
    bucket: FakeS3 | None = None,
) -> tuple[list[str], FakeS3]:
    """Run main() against a fake Hub; return the downloaded names and the bucket."""
    downloaded: list[str] = []
    client = bucket or FakeS3({})

    def make_client(service: str, config: Any = None) -> FakeS3:
        client.client_config = config
        return client

    def model_info(repo: str, revision: str, files_metadata: bool) -> Any:
        siblings = [
            SimpleNamespace(
                rfilename=name,
                size=PUBLISHED[name]["size"],
                blob_id=PUBLISHED[name].get("git_sha1", "pointer"),
                lfs={"sha256": PUBLISHED[name]["sha256"]} if "sha256" in PUBLISHED[name] else None,
            )
            for name in PUBLISHED
        ]
        return SimpleNamespace(sha=revision, siblings=siblings)

    def hf_hub_download(
        repo: str, name: str, revision: str, local_dir: Path, force_download: bool
    ) -> None:
        downloaded.append(name)
        forced.append(force_download)
        write(Path(local_dir), {name: hub_files[name]})

    fakes = {
        "huggingface_hub": SimpleNamespace(
            HfApi=lambda: SimpleNamespace(model_info=model_info), hf_hub_download=hf_hub_download
        ),
        "boto3": SimpleNamespace(client=make_client),
        "boto3.s3": SimpleNamespace(),
        "boto3.s3.transfer": SimpleNamespace(TransferConfig=lambda **kwargs: kwargs),
        "botocore": SimpleNamespace(),
        "botocore.config": SimpleNamespace(Config=lambda **kwargs: kwargs),
    }
    for name, module in fakes.items():
        monkeypatch.setitem(sys.modules, name, module)
    argv = ["stage_weights.py", "--repo", "org/m", "--revision", REVISION, "--name", "m"]
    monkeypatch.setattr(sys, "argv", [*argv, "--bucket", "b", "--workdir", str(workdir), *extra])
    sw.main()
    return downloaded, client


def test_an_existing_work_directory_is_refused_without_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "m" / REVISION).mkdir(parents=True)
    with pytest.raises(SystemExit, match="already exists"):
        stage(monkeypatch, tmp_path)


def test_resume_needs_the_work_directory_it_continues(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["stage_weights.py", "--repo", "o/m", "--revision", REVISION, "--name", "m", "--resume"]
        + ["--bucket", "b"],
    )
    with pytest.raises(SystemExit):
        sw.main()
    assert "--resume needs the --workdir" in capsys.readouterr().err


def test_resume_downloads_only_what_is_missing_and_uploads_only_what_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = f"models/m/{REVISION}"
    write(tmp_path / "m" / REVISION, {"model.safetensors": FILES["model.safetensors"]})
    bucket = FakeS3({f"{prefix}/config.json": 2})
    downloaded, client = stage(monkeypatch, tmp_path, "--resume", bucket=bucket)
    assert sorted(downloaded) == ["config.json", "sub/vocab.json"]
    assert sorted(client.uploaded) == [f"{prefix}/model.safetensors", f"{prefix}/sub/vocab.json"]
    assert client.put == [f"{prefix}/manifest.json"]


def test_resume_refuses_a_kept_file_that_differs_from_the_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path / "m" / REVISION, {"model.safetensors": b"w" * 60})  # cut short
    bucket = FakeS3({})
    with pytest.raises(SystemExit, match="staging refused"):
        stage(monkeypatch, tmp_path, "--resume", bucket=bucket)
    assert bucket.uploaded == [] and bucket.put == []


def test_resume_uploads_again_an_object_of_the_wrong_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = f"models/m/{REVISION}"
    bucket = FakeS3({f"{prefix}/model.safetensors": 60})
    _, client = stage(monkeypatch, tmp_path, "--resume", bucket=bucket)
    assert f"{prefix}/model.safetensors" in client.uploaded


def test_resume_does_not_take_a_denied_request_for_an_absent_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(FakeClientError):
        stage(monkeypatch, tmp_path, "--resume", bucket=FakeS3({}, head_error="403"))


def test_without_resume_nothing_in_the_bucket_is_consulted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = f"models/m/{REVISION}"
    bucket = FakeS3({f"{prefix}/config.json": 2}, head_error="403")
    downloaded, client = stage(monkeypatch, tmp_path, bucket=bucket)
    assert len(downloaded) == 3 and len(client.uploaded) == 3


def test_a_fresh_run_forces_every_download_and_a_resumed_one_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forced.clear()
    stage(monkeypatch, tmp_path / "fresh")
    assert forced == [True, True, True]
    forced.clear()
    stage(monkeypatch, tmp_path / "resumed", "--resume")
    assert forced == [False, False, False]


def test_the_upload_uses_the_requested_concurrency_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, client = stage(monkeypatch, tmp_path / "default")
    assert client.transfer_configs == [{"max_concurrency": 4}] * 3
    assert client.client_config == {"retries": {"mode": "adaptive", "max_attempts": 10}}
    _, client = stage(monkeypatch, tmp_path / "slow", "--upload-concurrency", "1")
    assert client.transfer_configs == [{"max_concurrency": 1}] * 3


def test_an_upload_concurrency_below_one_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        stage(monkeypatch, tmp_path, "--upload-concurrency", "0")
    assert "--upload-concurrency must be at least 1" in capsys.readouterr().err


def test_a_failed_upload_says_how_to_continue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bucket = FakeS3({})
    bucket.upload_error = RuntimeError("UploadPart timed out")
    with pytest.raises(SystemExit) as stopped:
        stage(monkeypatch, tmp_path, bucket=bucket)
    message = str(stopped.value)
    assert "UploadPart timed out" in message
    assert f"--workdir {tmp_path} --resume" in message
    assert bucket.put == []  # no manifest for a bucket that lacks a file


def test_resume_refuses_a_kept_file_of_the_right_size_and_the_wrong_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path / "m" / REVISION, {"model.safetensors": b"x" * 100})
    bucket = FakeS3({})
    with pytest.raises(SystemExit, match="staging refused"):
        stage(monkeypatch, tmp_path, "--resume", bucket=bucket)
    assert bucket.uploaded == [] and bucket.put == []
