"""Checks every relation of a run, once all its refs are known."""

from collections.abc import Collection
from typing import NamedTuple

from vante.ingest._records import RunRecords
from vante.ingest._run import IngestError
from vante.schema import (
    ClaimedRelationRecord,
    EntityType,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    VanteId,
    is_allowed_relation,
)
from vante.store import (
    Store,
    UnknownIdError,
)


class _LinkedEntity(NamedTuple):
    """The entity a relation endpoint names, as far as the checks need it."""

    type: EntityType
    key: str | None
    """The entity's normalized key, `None` for a soft type."""


async def check_relations(store: Store, records: RunRecords) -> None:
    """Check every relation's endpoints and types, now that every ref is known."""
    inputs = {entity.id for entity in records.run.inputs}
    relations: list[tuple[int, RelationRecord | ClaimedRelationRecord, bool]] = [
        (line, relation, False) for line, relation in records.relations
    ]
    relations += [(line, relation, True) for line, _, relation in records.relation_claims]
    for line, relation, in_claim in relations:
        source, target = [
            await _input(store, inputs, line, endpoint)
            if isinstance(endpoint, IdEndpoint)
            else _defined(records, line, endpoint, in_claim=in_claim)
            for endpoint in (relation.source, relation.target)
        ]
        _check_types(line, relation, source, target, in_claim=in_claim)


async def _input(
    store: Store, inputs: Collection[VanteId], line: int, endpoint: IdEndpoint
) -> _LinkedEntity:
    """The one of the run's `inputs` that `endpoint` names by its vante ID."""
    if endpoint.id not in inputs:
        raise IngestError(line, f"{endpoint.id} is not an input entity of this adapter run")
    try:
        stored = await store.get_entity(endpoint.id)
    except UnknownIdError:
        raise IngestError(line, f"input entity {endpoint.id} is not in the store") from None
    return _LinkedEntity(stored.type, stored.normalized_key)


def _defined(
    records: RunRecords, line: int, endpoint: RefEndpoint, *, in_claim: bool
) -> _LinkedEntity:
    """The entity that `endpoint` names by the ref of its record in this run."""
    defined = records.refs.get(endpoint.ref)
    if defined is None:
        raise IngestError(line, f"no entity record has the ref {endpoint.ref!r}")
    if defined.claimed and not in_claim:
        raise IngestError(
            line,
            f"{endpoint.ref!r} is a claimed entity (line {defined.line}); "
            "a fact can't rest on a claim",
        )
    return _LinkedEntity(defined.type, defined.key)


def _check_types(
    line: int,
    relation: RelationRecord | ClaimedRelationRecord,
    source: _LinkedEntity,
    target: _LinkedEntity,
    *,
    in_claim: bool,
) -> None:
    """Check that `relation` may link these two entities."""
    if not is_allowed_relation(relation.type, source.type, target.type, in_claim=in_claim):
        raise IngestError(
            line, f"{relation.type} is not allowed from {source.type} to {target.type}"
        )
    if relation.type is RelationType.SAME_AS and relation.source == relation.target:
        raise IngestError(line, "same_as needs two different entities")
    if relation.type is RelationType.SUBDOMAIN_OF and not _is_under(source.key, target.key):
        # Unlike resolves_to, the meaning is in the names, so check it.
        raise IngestError(line, f"{source.key} is not a name under {target.key}")


def _is_under(name: str | None, parent: str | None) -> bool:
    """Whether the domain `name` is a strict subdomain of `parent`, at any depth."""
    return name is not None and parent is not None and name.endswith(f".{parent}")
