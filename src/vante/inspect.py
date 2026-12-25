"""Read-only inspection views of the knowledge base, for `vante ls` and `vante graph`."""

from collections import defaultdict, deque
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from vante.export import (
    dump_json,
    format_timestamp,
    serialize_claim,
    serialize_entity,
    serialize_evidence,
    serialize_relation,
)
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import (
    AnalystInput,
    ClaimStatus,
    Direction,
    Evidence,
    EvidenceKind,
    Investigation,
    Store,
    StoredEntity,
    StoredRelation,
    Subgraph,
)


@dataclass(frozen=True, slots=True)
class JsonOutput:
    """Pre-serialized deterministic JSON text ready to write verbatim to stdout."""

    text: str


type InspectOutput = JsonOutput | RenderableType


@dataclass(frozen=True, kw_only=True, slots=True)
class EntityFilter:
    """Which entities to list: those that match everything that is set."""

    entity_type: EntityType | None = None
    investigation: str | None = None
    """Only entities backed by evidence in this investigation."""
    query: str | None = None
    """A case-insensitive substring of the value."""
    limit: int | None = None
    """At most this many."""


@dataclass(frozen=True, kw_only=True, slots=True)
class Neighborhood:
    """The part of the graph around one entity."""

    entity: VanteId
    depth: int = 1
    """The maximum hops from the entity."""
    direction: Direction = Direction.BOTH
    """Which relation directions to follow from it."""


async def render_entities(
    project: Path, *, matching: EntityFilter, as_json: bool = False
) -> InspectOutput:
    """List current entities as JSON text or a Rich table."""
    async with await Store.open(project) as store:
        entities = await store.list_entities(
            entity_type=matching.entity_type,
            query=matching.query,
            investigation=matching.investigation,
            limit=matching.limit,
        )
    if as_json:
        return JsonOutput(dump_json([serialize_entity(e) for e in entities]))
    if not entities:
        return "No entities found."
    table = Table(show_edge=False)
    table.add_column("ID", no_wrap=True)
    table.add_column("Type", no_wrap=True)
    table.add_column("Value")
    table.add_column("Evidence")
    for item in entities:
        table.add_row(
            Text(str(item.id)),
            Text(item.type.value),
            Text(item.value),
            Text(", ".join(str(v) for v in item.evidence)),
        )
    return table


async def render_investigations(project: Path, *, as_json: bool = False) -> InspectOutput:
    """List investigations with their seeds as JSON text or a Rich table."""
    async with await Store.open(project) as store:
        investigations = await store.investigations()
        seeds_by_inv = {inv.name: await store.seeds(inv.name) for inv in investigations}
    if as_json:
        return JsonOutput(
            dump_json([_investigation_dict(inv, seeds_by_inv[inv.name]) for inv in investigations])
        )
    if not investigations:
        return "No investigations found."
    table = Table(show_edge=False)
    table.add_column("Name", no_wrap=True)
    table.add_column("Created", no_wrap=True)
    table.add_column("Seeds")
    for inv in investigations:
        seed_text = ", ".join(str(s.id) for s in seeds_by_inv[inv.name])
        table.add_row(Text(inv.name), Text(format_timestamp(inv.created_at)), Text(seed_text))
    return table


async def render_claims(
    project: Path,
    *,
    status: ClaimStatus | None = None,
    as_json: bool = False,
) -> InspectOutput:
    """List claims as JSON text or a Rich table."""
    async with await Store.open(project) as store:
        claims = await store.claims(status=status)
    if as_json:
        return JsonOutput(dump_json([serialize_claim(c) for c in claims]))
    if not claims:
        return "No claims found."
    table = Table(show_edge=False)
    table.add_column("ID", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Confidence", justify="right", no_wrap=True)
    table.add_column("Asserts", no_wrap=True)
    table.add_column("Evidence", no_wrap=True)
    table.add_column("Rationale")
    for item in claims:
        asserts = (
            f"{item.asserts.type.value}: {item.asserts.value}"
            if isinstance(item.asserts, Entity)
            else f"{item.asserts.source} -[{item.asserts.type.value}]-> {item.asserts.target}"
        )
        table.add_row(
            Text(str(item.id)),
            Text(item.status.value),
            Text(f"{item.confidence:.2f}"),
            Text(asserts),
            Text(", ".join(str(v) for v in item.evidence)),
            Text(item.rationale),
        )
    return table


async def render_evidence(
    project: Path,
    *,
    investigation: str | None = None,
    kind: EvidenceKind | None = None,
    limit: int | None = None,
    as_json: bool = False,
) -> InspectOutput:
    """List evidence records as JSON text or a Rich table."""
    async with await Store.open(project) as store:
        records = await store.list_evidence(
            investigation=investigation,
            kind=kind,
            limit=limit,
        )
    if as_json:
        return JsonOutput(dump_json([serialize_evidence(r) for r in records]))
    if not records:
        return "No evidence found."
    table = Table(show_edge=False)
    table.add_column("ID", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Investigation", no_wrap=True)
    table.add_column("Recorded", no_wrap=True)
    table.add_column("Summary")
    for item in records:
        table.add_row(
            Text(str(item.id)),
            Text(item.kind.value),
            Text(item.record.investigation),
            Text(format_timestamp(item.recorded_at)),
            Text(_evidence_summary(item)),
        )
    return table


async def render_graph(
    project: Path,
    *,
    around: Neighborhood | None = None,
    relation_types: Collection[RelationType] | None = None,
    as_json: bool = False,
) -> InspectOutput:
    """Render the whole project graph, or the neighborhood `around` an entity, as JSON or a
    Rich tree.

    Shows confirmed facts only (entities and relations), never unconfirmed claims (ADR-0003).
    """
    async with await Store.open(project) as store:
        if around is None:
            graph = await store.graph_snapshot(relation_types=relation_types)
            if as_json:
                return JsonOutput(
                    dump_json(
                        {
                            "entities": [serialize_entity(e) for e in graph.entities],
                            "relations": [serialize_relation(r) for r in graph.relations],
                        }
                    )
                )
            return _project_graph_tree(project.name, graph.entities, graph.relations)

        subgraph = await store.neighbors(
            around.entity,
            depth=around.depth,
            direction=around.direction,
            relation_types=relation_types,
        )
    if as_json:
        return JsonOutput(
            dump_json(
                {
                    "root": str(subgraph.root.id),
                    "depth": around.depth,
                    "direction": around.direction.value,
                    "entities": [serialize_entity(e) for e in subgraph.entities],
                    "distances": {str(k): v for k, v in subgraph.distances.items()},
                    "relations": [serialize_relation(r) for r in subgraph.relations],
                }
            )
        )
    tree = _neighborhood_tree(subgraph, depth=around.depth, direction=around.direction)
    if around.entity != subgraph.root.id:
        return Group(Text(f"{around.entity} → merged into {subgraph.root.id}"), tree)
    return tree


def _entity_label(entity: StoredEntity) -> str:
    return f"{entity.id} ({entity.type.value}) {entity.value}"


def _relation_label(
    relation: StoredRelation, target: StoredEntity, *, outgoing: bool, seen: bool = False
) -> str:
    evidence = ", ".join(str(v) for v in relation.evidence)
    arrow = f"─[{relation.type.value}]→" if outgoing else f"←[{relation.type.value}]─"
    suffix = " (seen)" if seen else ""
    return f"{arrow} {_entity_label(target)} [{evidence}]{suffix}"


def _project_graph_tree(
    project_name: str,
    entities: Sequence[StoredEntity],
    relations: Sequence[StoredRelation],
) -> str | Tree:
    if not entities:
        return "No entities in this project."
    by_id = {e.id: e for e in entities}
    outgoing: dict[VanteId, list[StoredRelation]] = defaultdict(list)
    connected: set[VanteId] = set()
    for rel in relations:
        outgoing[rel.source].append(rel)
        connected.add(rel.source)
        connected.add(rel.target)
    tree = Tree(Text(project_name))
    for item in entities:
        if item.id not in outgoing:
            continue
        branch = tree.add(Text(_entity_label(item)))
        for rel in outgoing[item.id]:
            branch.add(Text(_relation_label(rel, by_id[rel.target], outgoing=True)))
    isolated = [e for e in entities if e.id not in connected]
    if isolated:
        iso_branch = tree.add(Text("Isolated entities"))
        for item in isolated:
            iso_branch.add(Text(_entity_label(item)))
    return tree


def _neighborhood_tree(subgraph: Subgraph, *, depth: int, direction: Direction) -> Tree:
    by_id = {e.id: e for e in subgraph.entities}
    adjacency: dict[VanteId, list[tuple[StoredRelation, VanteId, bool]]] = defaultdict(list)
    for rel in subgraph.relations:
        if direction in (Direction.OUT, Direction.BOTH):
            adjacency[rel.source].append((rel, rel.target, True))
        if direction is Direction.IN or (direction is Direction.BOTH and rel.source != rel.target):
            adjacency[rel.target].append((rel, rel.source, False))

    tree = Tree(Text(_entity_label(subgraph.root)))
    seen: set[VanteId] = {subgraph.root.id}
    queue: deque[tuple[Tree, VanteId, int, tuple[RelationType, VanteId, VanteId] | None]] = deque(
        [(tree, subgraph.root.id, 0, None)]
    )
    while queue:
        branch, current, current_depth, via = queue.popleft()
        if current_depth >= depth:
            continue
        next_depth = current_depth + 1
        for rel, other_id, outgoing in adjacency[current]:
            relation_key = (rel.type, rel.source, rel.target)
            if relation_key == via:
                continue
            already_seen = other_id in seen
            child = branch.add(
                Text(_relation_label(rel, by_id[other_id], outgoing=outgoing, seen=already_seen))
            )
            if not already_seen:
                seen.add(other_id)
                if next_depth < depth:
                    queue.append((child, other_id, next_depth, relation_key))
    return tree


def _evidence_summary(item: Evidence) -> str:
    record = item.record
    if isinstance(record, AnalystInput):
        return record.description
    count = len(record.artifacts)
    noun = "artifact" if count == 1 else "artifacts"
    return f"{record.adapter} {record.adapter_version} ({record.egress}, {count} {noun})"


def _investigation_dict(
    investigation: Investigation, seeds: list[StoredEntity]
) -> dict[str, object]:
    return {
        "name": investigation.name,
        "created_at": format_timestamp(investigation.created_at),
        "seeds": [str(s.id) for s in seeds],
    }
