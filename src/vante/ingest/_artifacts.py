"""The artifacts of one run: checked against their records, then stored."""

import hashlib
from collections.abc import (
    Iterable,
    Sequence,
)
from pathlib import Path

from vante.ingest._records import RunRecords
from vante.ingest._run import IngestError
from vante.schema import (
    ArtifactRecord,
)
from vante.store import (
    ArtifactChangedError,
    ArtifactRef,
    Store,
)


def check_artifacts(
    artifacts: Iterable[tuple[int, ArtifactRecord]], artifact_dir: Path
) -> list[Path]:
    """The file of each artifact record, checked against its declared SHA-256."""
    root = artifact_dir.resolve()
    files: list[Path] = []
    for line, artifact in artifacts:
        file = (root / artifact.path).resolve()
        if not file.is_relative_to(root):
            raise IngestError(line, f"artifact {artifact.path!r} is outside the artifact directory")
        if not file.is_file():
            raise IngestError(
                line, f"artifact {artifact.path!r} is not a file in the artifact directory"
            )
        actual = _sha256(file)
        if actual != artifact.sha256:
            raise IngestError(
                line,
                f"the SHA-256 of artifact {artifact.path!r} is {actual}, "
                f"not {artifact.sha256} as declared",
            )
        files.append(file)
    return files


async def store_artifacts(
    store: Store, records: RunRecords, files: Sequence[Path]
) -> tuple[ArtifactRef, ...]:
    """Store the checked `files` and what vante captured itself; the references to list."""
    # One artifact per stored content: two files with the same bytes (before or after
    # redaction) become one artifact reference (ADR-0014).
    stored_artifacts: dict[str, ArtifactRef] = {}
    for (line, artifact), file in zip(records.artifacts, files, strict=True):
        try:
            stored_sha = await store.put_artifact_file(file, expected_sha256=artifact.sha256)
        except ArtifactChangedError as error:
            raise IngestError(
                line, f"artifact {artifact.path!r} changed while it was stored"
            ) from error
        stored_artifacts.setdefault(stored_sha, ArtifactRef(stored_sha, artifact.media_type))
    for artifact in records.run.artifacts:
        stored_sha = await store.put_artifact(artifact.content)
        stored_artifacts.setdefault(stored_sha, ArtifactRef(stored_sha, artifact.media_type))
    return tuple(stored_artifacts.values())


def _sha256(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
