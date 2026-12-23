"""The commands that show an entity and add one as a seed."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text

from vante.blackboard import Blackboard
from vante.export import format_timestamp
from vante.project import ProjectError, add_seeds, parse_seed
from vante.schema import IdKind, InvalidVanteIdError, VanteId, parse_id
from vante.session._command_helpers import format_evidence_summary, load_entities
from vante.session._rendering import redact
from vante.store import Evidence, LeadState, StoredEntity, StoredRelation, UnknownIdError

if TYPE_CHECKING:
    from vante.session._session import Session


async def entity_command(session: "Session", args: list[str]) -> bool:
    try:
        entity_id = parse_id(args[0], IdKind.ENTITY)
    except InvalidVanteIdError as error:
        session.echo(str(error), style="red")
        return True
    try:
        entity = await session.store.get_entity(entity_id)
    except UnknownIdError:
        session.echo(f"No entity {entity_id}.", style="red")
        return True

    # Load every piece of store data before printing so background output can't interleave.
    relations = await session.store.relations_of(entity.id)
    others: dict[VanteId, StoredEntity] = {}
    if relations:
        other_ids = {rel.target if rel.source == entity.id else rel.source for rel in relations}
        others = await load_entities(session.store, other_ids)
    evidence_list = await session.store.evidence_for(entity.id)

    _show_facts(session, entity, entity_id)
    _show_relations(session, entity, relations, others)
    _show_evidence(session, evidence_list)
    return True


def _show_facts(session: "Session", entity: StoredEntity, asked: VanteId) -> None:
    """Show the entity itself, noting when the ID `asked` for was merged into it."""
    session.echo(f"{entity.id} ({entity.type.value}): {entity.value}", style="bold")
    if entity.id != asked:
        session.echo(f"Merged: {asked} -> {entity.id}", style="yellow")
    if entity.attributes:
        session.echo("Attributes:", style="bold")
        for key, value in sorted(entity.attributes.items()):
            session.echo(f"  {key}: {value}")
    for snapshot in filter(lambda s: s.names, entity.snapshots):
        session.echo(
            f"Observed by {snapshot.adapter} at {format_timestamp(snapshot.observed_at)} "
            f"({snapshot.evidence}): {', '.join(snapshot.names)}"
        )


def _show_relations(
    session: "Session",
    entity: StoredEntity,
    relations: Sequence[StoredRelation],
    others: Mapping[VanteId, StoredEntity],
) -> None:
    if relations:
        rel_table = Table(title="Relations", show_edge=False)
        for col in ("Dir", "Relation", "Entity", "Evidence"):
            rel_table.add_column(col, no_wrap=col in ("Dir", "Relation"))
        for rel in relations:
            outgoing = rel.source == entity.id
            other_id = rel.target if outgoing else rel.source
            other = others.get(other_id)
            other_label = (
                f"{other.id} ({other.type.value}: {other.value})"
                if other is not None
                else str(other_id)
            )
            rel_table.add_row(
                Text("->" if outgoing else "<-"),
                Text(rel.type.value),
                Text(redact(other_label)),
                Text(", ".join(str(v) for v in rel.evidence)),
            )
        session.print(rel_table)
    else:
        session.echo("Relations: none")


def _show_evidence(session: "Session", evidence_list: Sequence[Evidence]) -> None:
    if evidence_list:
        ev_table = Table(title="Evidence", show_edge=False)
        for col in ("ID", "Recorded", "Kind", "Details"):
            ev_table.add_column(col, no_wrap=col in ("ID", "Recorded", "Kind"))
        for ev in evidence_list:
            ev_table.add_row(
                Text(str(ev.id)),
                Text(format_timestamp(ev.recorded_at)),
                Text(ev.kind.value),
                Text(redact(format_evidence_summary(ev))),
            )
        session.print(ev_table)
    else:
        session.echo("Evidence: none")


async def seed_command(session: "Session", args: list[str]) -> bool:
    # One seed per command, so a soft value such as `person:Jane Doe` needs no quotes.
    text = " ".join(args)
    try:
        target = parse_seed(text)
        # New seeds propose under the session's policy, like every other proposal now
        # (ADR-0027); the blackboard's config keeps the investigation scope (ADR-0031).
        board = replace(
            Blackboard.from_config(
                session.config, await session.dispatcher.current_capabilities(session.investigation)
            ),
            policy=session.state.policy,
        )
        async with session.store.write() as tx:
            result = await add_seeds(tx, session.investigation, [(text, target)], board)
    except ProjectError as error:
        session.echo(str(error), style="red")
        return True
    for entity in result.repeated:
        session.echo(
            f"{entity.id} ({entity.type.value}: {entity.value}) is already a seed of "
            f"{session.investigation}; nothing added.",
            style="yellow",
        )
    for entity in result.added:
        session.echo(f"Seeded {entity.id} ({entity.type.value}: {entity.value}).", style="green")
    session.display.show_proposals(result.proposals)
    for lead in result.proposals:
        if lead.state is LeadState.APPROVED:
            session.dispatcher.start(lead.id)
    return True
