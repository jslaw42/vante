"""Artifacts and ingest errors are redacted before anything is stored (ADR-0014)."""

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

from pathlib import Path

import pytest

from vante.redaction import Redactor


async def test_ingest_redacts_artifacts_runner_artifacts_and_records_post_redaction_hashes(
    tmp_path: Path,
) -> None:
    import hashlib
    from datetime import UTC, datetime, timedelta

    from vante.adapters.base import AdapterManifest, AdapterScope
    from vante.ingest import AdapterRunMetadata, RunnerArtifact, ingest
    from vante.schema import (
        CONTRACT_VERSION,
        AdapterInfo,
        ArtifactRecord,
        EntityRecord,
        EntityType,
        HeaderRecord,
    )
    from vante.store import AdapterRun, ArtifactRef, Store

    secret = "shodan-ingest-secret-77"
    redactor = Redactor({"keys.shodan": secret})
    artifact_dir = tmp_path / "out"
    artifact_dir.mkdir()
    raw_artifact_bytes = f'{{"query": "https://api.shodan.io?key={secret}"}}\n'.encode()
    raw_artifact = artifact_dir / "response.json"
    raw_artifact.write_bytes(raw_artifact_bytes)
    raw_sha = hashlib.sha256(raw_artifact_bytes).hexdigest()

    expected_redacted_artifact = b'{"query": "https://api.shodan.io?key=[REDACTED:keys.shodan]"}\n'
    expected_artifact_sha = hashlib.sha256(expected_redacted_artifact).hexdigest()

    raw_stderr = f"warning: auth header {secret}\n".encode()
    expected_redacted_stderr = b"warning: auth header [REDACTED:keys.shodan]\n"
    expected_stderr_sha = hashlib.sha256(expected_redacted_stderr).hexdigest()

    manifest = AdapterManifest(
        name="fake-shodan",
        version="0.1.0",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN}),
        scope=AdapterScope.PASSIVE,
        batch=False,
        timeout=timedelta(seconds=30),
        proxy=True,
        required_keys=frozenset({"shodan"}),
    )
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    run = AdapterRunMetadata(
        manifest=manifest,
        inputs=(),
        investigation="case-1",
        started_at=now,
        ended_at=now,
        command=f"fake-shodan --key {secret}",
        egress="direct",
        endpoint=f"https://api.shodan.io/dns?key={secret}",
        image_digest=None,
        exit_status=0,
        artifacts=(RunnerArtifact(content=raw_stderr, media_type="text/plain"),),
    )
    records = [
        HeaderRecord(
            contract_version=CONTRACT_VERSION,
            adapter=AdapterInfo(name="fake-shodan", version="0.1.0"),
        ),
        EntityRecord(
            ref="d1",
            type=EntityType.DOMAIN,
            value="example.com",
            attributes={"leaked": f"token={secret}"},
        ),
        ArtifactRecord(sha256=raw_sha, path="response.json", media_type="application/json"),
    ]

    project = tmp_path / "project"
    project.mkdir()
    async with await Store.open(project, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
        summary = await ingest(store, run, records, artifact_dir=artifact_dir)

        evidence = await store.get_evidence(summary.evidence)
        assert isinstance(evidence.record, AdapterRun)
        assert evidence.record.artifacts == (
            ArtifactRef(expected_artifact_sha, "application/json"),
            ArtifactRef(expected_stderr_sha, "text/plain"),
        )
        assert store.artifact_path(expected_artifact_sha).read_bytes() == expected_redacted_artifact
        assert store.artifact_path(expected_stderr_sha).read_bytes() == expected_redacted_stderr

        entity = await store.get_entity(summary.new_entities[0])
        assert entity.attributes == {"leaked": "token=[REDACTED:keys.shodan]"}

    assert (project / "vante.db").is_file()
    for db_file in project.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()
    for art_file in (project / "artifacts").iterdir():
        assert secret.encode("utf-8") not in art_file.read_bytes()


async def test_ingest_redacts_secrets_in_ingest_error_messages(tmp_path: Path) -> None:
    from collections.abc import AsyncGenerator
    from datetime import UTC, datetime, timedelta

    from vante.adapters.base import AdapterManifest, AdapterScope
    from vante.ingest import AdapterRunMetadata, IngestError, ingest
    from vante.schema import ContractRecord, EntityType
    from vante.store import Store

    secret = "shodan-error-secret-55"
    redactor = Redactor({"keys.shodan": secret})
    manifest = AdapterManifest(
        name="fake-shodan",
        version="0.1.0",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN}),
        scope=AdapterScope.PASSIVE,
        batch=False,
        timeout=timedelta(seconds=30),
        proxy=True,
        required_keys=frozenset({"shodan"}),
    )
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    run = AdapterRunMetadata(
        manifest=manifest,
        inputs=(),
        investigation="case-1",
        started_at=now,
        ended_at=now,
        command="fake-shodan",
        egress="direct",
        endpoint=None,
        image_digest=None,
        exit_status=0,
    )

    async def failing_stream() -> AsyncGenerator[ContractRecord]:
        raise RuntimeError(f"upstream failed for key {secret}")
        yield  # pragma: no cover

    project = tmp_path / "project"
    project.mkdir()
    artifact_dir = tmp_path / "out"
    artifact_dir.mkdir()
    async with await Store.open(project, redactor=redactor) as store:
        with pytest.raises(IngestError) as exc_info:
            await ingest(store, run, failing_stream(), artifact_dir=artifact_dir)

    assert secret not in str(exc_info.value)
    assert "[REDACTED:keys.shodan]" in str(exc_info.value)
    assert exc_info.value.__cause__ is None


async def test_file_redaction_streams_split_secrets_and_verifies_original_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    from vante.store import ArtifactChangedError, Store, artifacts

    monkeypatch.setattr(artifacts, "_CHUNK", 5)
    redactor = Redactor({"keys.short": "abcdefgh", "keys.long": "abcdefghijk"})
    source = tmp_path / "capture"
    data = b"\xffxabcdefghijkabcdefghijk-abcdefgh\x00"
    source.write_bytes(data)
    expected = b"\xffx[REDACTED:keys.long][REDACTED:keys.long]-[REDACTED:keys.short]\x00"
    project = tmp_path / "case"
    project.mkdir()
    async with await Store.open(project, redactor=redactor) as store:
        digest = await store.put_artifact_file(
            source, expected_sha256=hashlib.sha256(data).hexdigest()
        )
        assert digest == hashlib.sha256(expected).hexdigest()
        assert store.artifact_path(digest).read_bytes() == expected
        source.write_bytes(b"changed")
        with pytest.raises(ArtifactChangedError):
            await store.put_artifact_file(source, expected_sha256=hashlib.sha256(data).hexdigest())
        assert list((project / "artifacts").iterdir()) == [store.artifact_path(digest)]
