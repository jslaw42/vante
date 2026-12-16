"""`vante export --format json`: the whole knowledge base as one JSON document (design §7).

The document is deterministic: the same knowledge base always exports to the
same text. Keys come in the order shown below and keys inside `attributes` are
sorted, every list is oldest first (in vante ID order) except an investigation's
`seeds`, which keep the order they were added in, vante IDs are strings
such as `e1`, `v2` or `c3`, and times are ISO 8601 in UTC with a `Z`.
`export_version` changes whenever the shape below changes in a way a reader
could notice; this is version 1:

```
{
  "export_version": "1",
  "vante_version": "<the vante that wrote it>",
  "investigations": [{"name", "created_at", "seeds": [entity ID, ...]}],
  "entities": [{"id", "type", "value", "normalized_key" (null for a soft type),
                "attributes", "evidence": [evidence ID, ...]}],
  "redirects": {merged-away entity ID: surviving entity ID},
  "relations": [{"type", "source", "target", "attributes", "evidence": [...]}],
  "evidence": [
    {"id", "kind": "analyst_input", "recorded_at", "investigation", "description"},
    {"id", "kind": "adapter_run", "recorded_at", "investigation", "adapter",
     "adapter_version", "contract_version", "image_digest" (null for a native
     adapter), "command", "started_at", "ended_at", "egress", "endpoint",
     "exit_status", "artifacts": [{"sha256", "media_type"}]}
  ],
  "claims": [{"id", "status": "proposed" | "confirmed" | "rejected",
              "asserts": {"kind": "entity", "type", "value", "attributes"}
                       | {"kind": "relation", "type", "source", "target", "attributes"},
              "confidence", "rationale", "evidence": [...],
              "fact": null | {"entity": entity ID} | {"relation": <a relation as above>}}]
}
```

`entities` holds only current entities; a merged-away ID appears in
`redirects` and wherever it was cited before the merge. A claimed relation's
endpoints may be claim IDs. Artifacts are referred to by their SHA-256 only:
their bytes stay in the project's `artifacts/` directory. The export holds no
config values, and endpoints are redacted (again, after ingest did) on the way
out, so it holds no secrets (ADR-0014).
"""

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from vante import __version__
from vante.adapters.base import redact_url
from vante.schema import Entity, VanteId
from vante.store import AnalystInput, Claim, Evidence, Snapshot, Store, StoredEntity, StoredRelation

EXPORT_VERSION = "1"


async def export_json(project: Path) -> str:
    """The project's knowledge base as JSON text, ending in a newline."""
    async with await Store.open(project) as store:
        snapshot = await store.snapshot()
    return json.dumps(_document(snapshot), indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def _document(snapshot: Snapshot) -> dict[str, object]:
    return {
        "export_version": EXPORT_VERSION,
        "vante_version": __version__,
        "investigations": [
            {
                "name": investigation.name,
                "created_at": _time(investigation.created_at),
                "seeds": [str(seed) for seed in snapshot.seeds[investigation.name]],
            }
            for investigation in snapshot.investigations
        ],
        "entities": [_entity(entity) for entity in snapshot.entities],
        "redirects": {str(old): str(new) for old, new in snapshot.redirects.items()},
        "relations": [_relation(relation) for relation in snapshot.relations],
        "evidence": [_evidence(evidence) for evidence in snapshot.evidence],
        "claims": [_claim(claim) for claim in snapshot.claims],
    }


def _time(moment: datetime) -> str:
    """ISO 8601 in UTC, written with a `Z`."""
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _ids(ids: Iterable[VanteId]) -> list[str]:
    return [str(i) for i in ids]


def _entity(entity: StoredEntity) -> dict[str, object]:
    return {
        "id": str(entity.id),
        "type": entity.type.value,
        "value": entity.value,
        "normalized_key": entity.normalized_key,
        "attributes": entity.attributes,
        "evidence": _ids(entity.evidence),
    }


def _evidence(evidence: Evidence) -> dict[str, object]:
    record = evidence.record
    common = {
        "id": str(evidence.id),
        "kind": evidence.kind,
        "recorded_at": _time(evidence.recorded_at),
    }
    if isinstance(record, AnalystInput):
        return common | {"investigation": record.investigation, "description": record.description}
    return common | {
        "investigation": record.investigation,
        "adapter": record.adapter,
        "adapter_version": record.adapter_version,
        "contract_version": record.contract_version,
        "image_digest": record.image_digest,
        "command": record.command,
        "started_at": _time(record.started_at),
        "ended_at": _time(record.ended_at),
        "egress": record.egress,
        # Ingest already redacts, but evidence can reach the store another way.
        "endpoint": None if record.endpoint is None else redact_url(record.endpoint),
        "exit_status": record.exit_status,
        "artifacts": [
            {"sha256": artifact.sha256, "media_type": artifact.media_type}
            for artifact in record.artifacts
        ],
    }


def _relation(relation: StoredRelation) -> dict[str, object]:
    return {
        "type": relation.type.value,
        "source": str(relation.source),
        "target": str(relation.target),
        "attributes": relation.attributes,
        "evidence": _ids(relation.evidence),
    }


def _claim(claim: Claim) -> dict[str, object]:
    asserts = claim.asserts
    fact = claim.fact
    return {
        "id": str(claim.id),
        "status": claim.status.value,
        "asserts": (
            {
                "kind": "entity",
                "type": asserts.type.value,
                "value": asserts.value,
                "attributes": asserts.attributes,
            }
            if isinstance(asserts, Entity)
            else {
                "kind": "relation",
                "type": asserts.type.value,
                "source": str(asserts.source),
                "target": str(asserts.target),
                "attributes": asserts.attributes,
            }
        ),
        "confidence": claim.confidence,
        "rationale": claim.rationale,
        "evidence": _ids(claim.evidence),
        "fact": (
            None
            if fact is None
            else {"entity": str(fact)}
            if isinstance(fact, VanteId)
            else {"relation": _relation(fact)}
        ),
    }
