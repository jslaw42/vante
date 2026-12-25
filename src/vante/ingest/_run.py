"""What ingest takes and returns for one adapter run, and the error that refuses it."""

import hashlib
from collections.abc import (
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from datetime import datetime

from vante.adapters.base import AdapterManifest, InputEntity
from vante.errors import VanteError
from vante.schema import (
    EntityType,
    SubjectOutcomeRecord,
    VanteId,
)
from vante.store import (
    Transaction,
)


class IngestError(VanteError):
    """An adapter run's records were refused, so nothing from the run was stored.

    `line` is the 1-based position of the record that broke a rule, which is
    its line in the JSONL output. When the record stream itself failed, it is
    the line the next record would have had.
    """

    def __init__(self, line: int, message: str) -> None:
        super().__init__(f"line {line}: {message}")
        self.line = line
        self.message = message


@dataclass(frozen=True, kw_only=True)
class RunnerArtifact:
    """An artifact vante itself captured from an adapter run, such as a container's stderr.

    The adapter didn't declare it, so ingest doesn't check it against a record: it is
    stored as it is and listed on the run's evidence after the adapter's own artifacts.
    """

    content: bytes
    media_type: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


@dataclass(frozen=True, kw_only=True)
class AdapterRunMetadata:
    """What the runner knows about one adapter run, beyond the records it returned.

    With the header record it becomes the run's adapter run evidence.
    `command` is the `docker run` command line of a container adapter or the
    request a native adapter made, and must not contain credentials. `endpoint`
    is the API a native adapter queried; ingest redacts its userinfo and query
    string before storing it (ADR-0014). `image_digest` is `None` for a native
    adapter. `artifacts` are the ones vante captured itself (`RunnerArtifact`).
    `snapshot_owners` are other adapters' snapshot attributes, by entity type and
    name, with the adapter that owns each: a run that returns one is refused.
    """

    manifest: AdapterManifest
    inputs: Sequence[InputEntity]
    investigation: str
    started_at: datetime
    ended_at: datetime
    command: str
    egress: str
    endpoint: str | None
    image_digest: str | None
    exit_status: int
    artifacts: Sequence[RunnerArtifact] = ()
    snapshot_owners: Mapping[tuple[EntityType, str], str] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class AdapterRunSummary:
    """What one ingested adapter run added to the knowledge base.

    `new_entities` were created by the run. `merged_entities` already existed:
    a hard identifier the run returned was merged into them. Both are in the
    order the run first returned them. `claims` are the claims it proposed,
    including identity conflicts between registry matches.
    """

    evidence: VanteId
    new_entities: tuple[VanteId, ...]
    merged_entities: tuple[VanteId, ...]
    claims: tuple[VanteId, ...]
    outcomes: tuple[SubjectOutcomeRecord, ...] = ()


type AfterIngest = Callable[[Transaction, AdapterRunSummary], Awaitable[None]]
"""More writes that belong with an ingested run, such as the blackboard's proposals."""
