"""`vante export`: deterministic JSON and GraphML exports of the knowledge base (design §7).

Both exports are deterministic: the same knowledge base always exports to the
same text, ending in a newline, and neither carries secrets (ADR-0014).

JSON (`--format json`) is the full archival dump of the knowledge base. Keys
come in the order shown below and keys inside `attributes` are sorted, every
list is oldest first (in vante ID order) except an investigation's `seeds`,
which keep the order they were added in, and an entity's `snapshots`, which are
in the order they were observed in and list their attributes by name, vante IDs
are strings such as `e1`, `v2` or `c3`, and times are ISO 8601 in UTC with a `Z`. `export_version`
changes when readers must adapt to an incompatible format. Adding `lead` keeps
version 1 because all existing fields retain their meaning. Older exports omit
`lead` (unknown). An explicit null means the run was made outside a lead,
as with `vante dev run`.

```
{
  "export_version": "1",
  "vante_version": "<the vante that wrote it>",
  "investigations": [{"name", "created_at", "seeds": [entity ID, ...]}],
  "entities": [{"id", "type", "value", "normalized_key" (null for a soft type),
                "attributes", optional "identifiers" (sorted registry identifiers),
                optional "snapshots": [{"adapter", "observed_at", "attributes": [name, ...],
                                        "evidence": evidence ID}],
                "evidence": [evidence ID, ...]}],
  "redirects": {merged-away entity ID: surviving entity ID},
  "relations": [{"type", "source", "target", "attributes", "evidence": [...]}],
  "evidence": [
    {"id", "kind": "analyst_input", "recorded_at", "investigation", "description"},
    {"id", "kind": "adapter_run", "recorded_at", "investigation", "adapter",
     "adapter_version", "contract_version", "image_digest" (null for a native
     adapter), "command", "started_at", "ended_at", "egress", "endpoint",
     "exit_status", optional "subjects" (input entity IDs), optional "outcomes",
     "artifacts": [{"sha256", "media_type"}], "lead": lead ID or null}
  ],
  "claims": [{"id", "status": "proposed" | "confirmed" | "rejected",
              "asserts": {"kind": "entity", "type", "value", "attributes"}
                       | {"kind": "relation", "type", "source", "target", "attributes"},
              "confidence", "rationale", "evidence": [...],
              "fact": null | {"entity": entity ID} | {"relation": <a relation as above>}}]
}
```

An entity's `snapshots` say when an adapter observed the attributes a later run
replaces (ADR-0039); a listed name missing from the entity's `attributes` had no
value then. `entities` holds only current entities; a merged-away ID appears in
`redirects` and wherever it was cited before the merge. A claimed relation's
endpoints may be claim IDs. Artifacts are referred to by their SHA-256 only:
their bytes stay in the project's `artifacts/` directory. The export holds no
config values, and endpoints are redacted (again, after ingest did) on the way
out.

GraphML (`--format graphml`) writes a GraphML 1.0 directed graph of confirmed
facts only — current entities as `<node>`s and confirmed relations as `<edge>`s
— keeping unconfirmed claims out of visual layouts (ADR-0003). All `<key>`s
are always declared in fixed order; optional `<data>` elements (`normalized_key`
on soft types, `seed_investigations` on non-seeds, `snapshots`) are omitted when absent,
`attributes` and `snapshots` are canonical compact sorted JSON, and characters disallowed in
XML 1.0 are replaced with `U+FFFD`.
"""

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from vante import __version__
from vante.adapters.base import redact_url
from vante.schema import Entity, VanteId
from vante.store import AnalystInput, Claim, Evidence, Snapshot, Store, StoredEntity, StoredRelation

EXPORT_VERSION = "1"

_GRAPHML_NS = "http://graphml.graphdrawing.org/xmlns"
_XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
_GRAPHML_SCHEMA_LOCATION = f"{_GRAPHML_NS} http://graphml.graphdrawing.org/xmlns/1.0/graphml.xsd"
# XML 1.0 Fifth Edition allows only #x9, #xA, #xD, #x20-#xD7FF, #xE000-#xFFFD, #x10000-#x10FFFF.
_XML10_DISALLOWED = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


@dataclass(frozen=True, slots=True)
class _GraphmlKey:
    id: str
    target: str
    attr_name: str
    attr_type: str
    default: str | None = None


_GRAPHML_KEYS: tuple[_GraphmlKey, ...] = (
    _GraphmlKey("g_export_version", "graph", "export_version", "string"),
    _GraphmlKey("g_vante_version", "graph", "vante_version", "string"),
    _GraphmlKey("n_label", "node", "label", "string"),
    _GraphmlKey("n_type", "node", "type", "string"),
    _GraphmlKey("n_value", "node", "value", "string"),
    _GraphmlKey("n_normalized_key", "node", "normalized_key", "string"),
    _GraphmlKey("n_is_seed", "node", "is_seed", "boolean", default="false"),
    _GraphmlKey("n_seed_investigations", "node", "seed_investigations", "string"),
    _GraphmlKey("n_evidence", "node", "evidence", "string"),
    _GraphmlKey("n_evidence_count", "node", "evidence_count", "int"),
    _GraphmlKey("n_attributes", "node", "attributes", "string"),
    _GraphmlKey("n_identifiers", "node", "identifiers", "string"),
    _GraphmlKey("n_snapshots", "node", "snapshots", "string"),
    _GraphmlKey("e_label", "edge", "label", "string"),
    _GraphmlKey("e_type", "edge", "type", "string"),
    _GraphmlKey("e_evidence", "edge", "evidence", "string"),
    _GraphmlKey("e_evidence_count", "edge", "evidence_count", "int"),
    _GraphmlKey("e_attributes", "edge", "attributes", "string"),
)


async def _snapshot(project: Path) -> Snapshot:
    async with await Store.open(project) as store:
        return await store.snapshot()


async def export_json(project: Path) -> str:
    """The project's knowledge base as JSON text, ending in a newline."""
    snapshot = await _snapshot(project)
    return dump_json(_document(snapshot))


async def export_graphml(project: Path) -> str:
    """The project's confirmed entity/relation graph as GraphML 1.0 text, ending in a newline."""
    snapshot = await _snapshot(project)
    root = _graphml(snapshot)
    ET.indent(root, space="  ")
    # XML 1.0 parsers normalize literal CR to LF; encode CR as a character reference.
    return ET.tostring(root, encoding="unicode", xml_declaration=True).replace("\r", "&#13;") + "\n"


def _xml_safe(text: str) -> str:
    return _XML10_DISALLOWED.sub("\ufffd", text)


def _add_data(parent: ET.Element, key: str, value: str) -> None:
    element = ET.SubElement(parent, "data", {"key": key})
    element.text = _xml_safe(value)


def _compact_json(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _seed_investigations(snapshot: Snapshot) -> dict[VanteId, list[str]]:
    by_entity: dict[VanteId, list[str]] = {}
    for investigation in snapshot.investigations:
        for seed_id in snapshot.seeds[investigation.name]:
            names = by_entity.setdefault(seed_id, [])
            if investigation.name not in names:
                names.append(investigation.name)
    return by_entity


def _add_node(graph: ET.Element, entity: StoredEntity, seed_investigations: list[str]) -> None:
    node = ET.SubElement(graph, "node", {"id": str(entity.id)})
    _add_data(node, "n_label", entity.value)
    _add_data(node, "n_type", entity.type.value)
    _add_data(node, "n_value", entity.value)
    if entity.normalized_key is not None:
        _add_data(node, "n_normalized_key", entity.normalized_key)
    _add_data(node, "n_is_seed", "true" if seed_investigations else "false")
    if seed_investigations:
        _add_data(node, "n_seed_investigations", ",".join(seed_investigations))
    _add_data(node, "n_evidence", ",".join(_ids(entity.evidence)))
    _add_data(node, "n_evidence_count", str(len(entity.evidence)))
    _add_data(node, "n_attributes", _compact_json(entity.attributes))
    if entity.identifiers:
        _add_data(node, "n_identifiers", _compact_json(entity.identifiers))
    if snapshots := serialize_snapshots(entity):
        _add_data(node, "n_snapshots", _compact_json(snapshots))


def _add_edge(graph: ET.Element, relation: StoredRelation) -> None:
    source = str(relation.source)
    target = str(relation.target)
    rel_type = relation.type.value
    edge = ET.SubElement(
        graph,
        "edge",
        {
            "id": f"{source}__{rel_type}__{target}",
            "source": source,
            "target": target,
        },
    )
    _add_data(edge, "e_label", rel_type)
    _add_data(edge, "e_type", rel_type)
    _add_data(edge, "e_evidence", ",".join(_ids(relation.evidence)))
    _add_data(edge, "e_evidence_count", str(len(relation.evidence)))
    _add_data(edge, "e_attributes", _compact_json(relation.attributes))


def _graphml(snapshot: Snapshot) -> ET.Element:
    root = ET.Element(
        "graphml",
        {
            "xmlns": _GRAPHML_NS,
            "xmlns:xsi": _XSI_NS,
            "xsi:schemaLocation": _GRAPHML_SCHEMA_LOCATION,
        },
    )
    for key in _GRAPHML_KEYS:
        key_el = ET.SubElement(
            root,
            "key",
            {
                "id": key.id,
                "for": key.target,
                "attr.name": key.attr_name,
                "attr.type": key.attr_type,
            },
        )
        if key.default is not None:
            ET.SubElement(key_el, "default").text = key.default

    graph = ET.SubElement(root, "graph", {"id": "vante", "edgedefault": "directed"})
    _add_data(graph, "g_export_version", EXPORT_VERSION)
    _add_data(graph, "g_vante_version", __version__)

    seeds = _seed_investigations(snapshot)
    for entity in snapshot.entities:
        _add_node(graph, entity, seeds.get(entity.id, []))
    for relation in snapshot.relations:
        _add_edge(graph, relation)
    return root


def _document(snapshot: Snapshot) -> dict[str, object]:
    return {
        "export_version": EXPORT_VERSION,
        "vante_version": __version__,
        "investigations": [
            {
                "name": investigation.name,
                "created_at": format_timestamp(investigation.created_at),
                "seeds": [str(seed) for seed in snapshot.seeds[investigation.name]],
            }
            for investigation in snapshot.investigations
        ],
        "entities": [serialize_entity(entity) for entity in snapshot.entities],
        "redirects": {str(old): str(new) for old, new in snapshot.redirects.items()},
        "relations": [serialize_relation(relation) for relation in snapshot.relations],
        "evidence": [
            serialize_evidence(evidence, run_leads=snapshot.run_leads)
            for evidence in snapshot.evidence
        ],
        "claims": [serialize_claim(claim) for claim in snapshot.claims],
    }


def dump_json(payload: object) -> str:
    """Serialize `payload` as deterministic pretty JSON ending in a newline."""
    return json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def format_timestamp(moment: datetime) -> str:
    """ISO 8601 in UTC, written with a `Z`."""
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _ids(ids: Iterable[VanteId]) -> list[str]:
    return [str(i) for i in ids]


def serialize_entity(entity: StoredEntity) -> dict[str, object]:
    """Serialize a stored entity to its JSON dict representation."""
    return {
        "id": str(entity.id),
        "type": entity.type.value,
        "value": entity.value,
        "normalized_key": entity.normalized_key,
        "attributes": entity.attributes,
        **({"identifiers": list(entity.identifiers)} if entity.identifiers else {}),
        **({"snapshots": snapshots} if (snapshots := serialize_snapshots(entity)) else {}),
        "evidence": _ids(entity.evidence),
    }


def serialize_snapshots(entity: StoredEntity) -> list[dict[str, object]]:
    """When each adapter observed the entity's snapshot attributes (ADR-0039)."""
    return [
        {
            "adapter": snapshot.adapter,
            "observed_at": format_timestamp(snapshot.observed_at),
            "attributes": list(snapshot.names),
            "evidence": str(snapshot.evidence),
        }
        for snapshot in entity.snapshots
        if snapshot.names
    ]


def serialize_evidence(
    evidence: Evidence, *, run_leads: Mapping[VanteId, VanteId] | None = None
) -> dict[str, object]:
    """Redact endpoints and include the run's lead when given the export snapshot's links."""
    record = evidence.record
    common = {
        "id": str(evidence.id),
        "kind": evidence.kind.value,
        "recorded_at": format_timestamp(evidence.recorded_at),
    }
    if isinstance(record, AnalystInput):
        return common | {"investigation": record.investigation, "description": record.description}
    result: dict[str, object] = common | {
        "investigation": record.investigation,
        "adapter": record.adapter,
        "adapter_version": record.adapter_version,
        "contract_version": record.contract_version,
        "image_digest": record.image_digest,
        "command": record.command,
        "started_at": format_timestamp(record.started_at),
        "ended_at": format_timestamp(record.ended_at),
        "egress": record.egress,
        # Ingest already redacts, but evidence can reach the store another way.
        "endpoint": None if record.endpoint is None else redact_url(record.endpoint),
        "exit_status": record.exit_status,
        "artifacts": [
            {"sha256": artifact.sha256, "media_type": artifact.media_type}
            for artifact in record.artifacts
        ],
    }
    if record.subjects:
        result["subjects"] = [str(subject) for subject in record.subjects]
    if record.outcomes:
        result["outcomes"] = [o.model_dump(mode="json") for o in record.outcomes]
    if run_leads is not None:
        lead = run_leads.get(evidence.id)
        result["lead"] = str(lead) if lead is not None else None
    return result


def serialize_relation(relation: StoredRelation) -> dict[str, object]:
    """Serialize a stored relation to its JSON dict representation."""
    return {
        "type": relation.type.value,
        "source": str(relation.source),
        "target": str(relation.target),
        "attributes": relation.attributes,
        "evidence": _ids(relation.evidence),
    }


def serialize_claim(claim: Claim) -> dict[str, object]:
    """Serialize a claim to its JSON dict representation."""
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
            else {"relation": serialize_relation(fact)}
        ),
    }
