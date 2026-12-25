"""Ingest of artifacts: only the declared file in the artifact directory is stored."""

import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest
from ingest_support import (
    ACME,
    artifact,
    header,
    metadata,
    refused,
)

from vante.ingest import ingest
from vante.schema import (
    ArtifactRecord,
)
from vante.store import (
    AdapterRun,
    ArtifactRef,
    Store,
    UnknownIdError,
)


async def test_artifacts_are_stored_and_listed_on_the_adapter_run_evidence(
    store: Store, artifact_dir: Path
) -> None:
    raw = artifact(artifact_dir, "raw/whois.txt", b"Registrant: ACME\n", "text/plain")
    parsed = artifact(artifact_dir, "parsed.json", b'{"registrant": "ACME"}', "application/json")

    summary = await ingest(
        store, metadata(), [header(), raw, ACME, parsed], artifact_dir=artifact_dir
    )

    evidence = await store.get_evidence(summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.artifacts == (
        ArtifactRef(raw.sha256, "text/plain"),
        ArtifactRef(parsed.sha256, "application/json"),
    )
    assert store.artifact_path(raw.sha256).read_bytes() == b"Registrant: ACME\n"
    assert store.artifact_path(parsed.sha256).read_bytes() == b'{"registrant": "ACME"}'


SECRET = b"outside the artifact directory"
SECRET_SHA256 = hashlib.sha256(SECRET).hexdigest()


def wrong_hash(directory: Path) -> ArtifactRecord:
    (directory / "raw.txt").write_bytes(b"what the adapter wrote")
    return ArtifactRecord(sha256=SECRET_SHA256, path="raw.txt", media_type="text/plain")


def missing(directory: Path) -> ArtifactRecord:
    return ArtifactRecord(sha256=SECRET_SHA256, path="raw.txt", media_type="text/plain")


def symlink_out(directory: Path) -> ArtifactRecord:
    outside = directory.parent / "secret.txt"
    outside.write_bytes(SECRET)
    (directory / "raw.txt").symlink_to(outside)
    return ArtifactRecord(sha256=SECRET_SHA256, path="raw.txt", media_type="text/plain")


def directory_out(directory: Path) -> ArtifactRecord:
    (directory.parent / "elsewhere").mkdir()
    (directory.parent / "elsewhere" / "secret.txt").write_bytes(SECRET)
    (directory / "sub").symlink_to(directory.parent / "elsewhere")
    return ArtifactRecord(sha256=SECRET_SHA256, path="sub/secret.txt", media_type="text/plain")


def not_a_file(directory: Path) -> ArtifactRecord:
    (directory / "raw.txt").mkdir()
    return ArtifactRecord(sha256=SECRET_SHA256, path="raw.txt", media_type="text/plain")


@pytest.mark.parametrize(
    ("declare", "message"),
    [
        (wrong_hash, "the SHA-256 of artifact 'raw.txt' is "),
        (missing, "artifact 'raw.txt' is not a file in the artifact directory"),
        (symlink_out, "artifact 'raw.txt' is outside the artifact directory"),
        (directory_out, "artifact 'sub/secret.txt' is outside the artifact directory"),
        (not_a_file, "artifact 'raw.txt' is not a file in the artifact directory"),
    ],
    ids=["wrong-hash", "missing", "symlink-out", "directory-out", "not-a-file"],
)
async def test_an_artifact_that_is_not_the_declared_file_in_the_artifact_directory_is_refused(
    store: Store,
    artifact_dir: Path,
    declare: Callable[[Path], ArtifactRecord],
    message: str,
) -> None:
    good = artifact(artifact_dir, "good.txt", b"fine", "text/plain")

    error = await refused(
        store, metadata(), [header(), good, declare(artifact_dir), ACME], artifact_dir
    )

    assert error.line == 3
    assert message in str(error)
    for sha256 in (good.sha256, SECRET_SHA256):
        with pytest.raises(UnknownIdError):
            store.artifact_path(sha256)


async def test_artifact_files_with_the_same_content_are_listed_once(
    store: Store, artifact_dir: Path
) -> None:
    first = artifact(artifact_dir, "a.json", b"{}", "application/json")
    second = artifact(artifact_dir, "b.json", b"{}", "application/json")

    summary = await ingest(store, metadata(), [header(), first, second], artifact_dir=artifact_dir)

    evidence = await store.get_evidence(summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.artifacts == (ArtifactRef(first.sha256, "application/json"),)
