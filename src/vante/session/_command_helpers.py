"""What several commands parse, load and format alike."""

from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from typing import TYPE_CHECKING

from vante.schema import IdKind, InvalidVanteIdError, VanteId, parse_id, parse_ids
from vante.store import AnalystInput, Evidence, Lead, Store, StoredEntity, UnknownIdError

if TYPE_CHECKING:
    from vante.session._session import Session

SUBJECT_PREVIEW_LIMIT = 3
"""How many of a lead's subjects a table names before it only counts the rest."""


def parse_id_arguments(
    session: "Session", args: Sequence[str], kind: IdKind
) -> list[VanteId] | None:
    """The IDs of `kind` in `args`, or `None` after echoing why they aren't valid."""
    try:
        return parse_ids(args, kind)
    except InvalidVanteIdError as error:
        session.echo(str(error), style="red")
        return None


async def lead_in_investigation(session: "Session", text: str) -> Lead | None:
    """The lead `text` names in this investigation, or `None` after echoing why not."""
    try:
        lead_id = parse_id(text, IdKind.LEAD)
    except InvalidVanteIdError as error:
        session.echo(str(error), style="red")
        return None
    try:
        lead = await session.store.get_lead(lead_id)
    except UnknownIdError:
        session.echo(f"No lead {lead_id}.", style="red")
        return None
    if lead.investigation != session.investigation:
        session.echo(f"{lead_id} belongs to investigation {lead.investigation!r}.", style="red")
        return None
    return lead


async def load_entities(store: Store, entity_ids: Iterable[VanteId]) -> dict[VanteId, StoredEntity]:
    loaded: dict[VanteId, StoredEntity] = {}
    for eid in entity_ids:
        if eid not in loaded:
            with suppress(UnknownIdError):
                loaded[eid] = await store.get_entity(eid)
    return loaded


def investigation_scope(session: "Session") -> str:
    if session.config.allow_active:
        return "active (allow_active = true in this investigation's vante.toml)"
    return "passive"


def format_evidence_summary(evidence: Evidence) -> str:
    record = evidence.record
    if isinstance(record, AnalystInput):
        return record.description
    return f"{record.adapter} {record.adapter_version} (exit {record.exit_status}, {record.egress})"


def format_subjects(
    subjects: tuple[VanteId, ...],
    entities: Mapping[VanteId, StoredEntity],
) -> str:
    """Format a lead's subject set as its count plus the first few entities."""
    preview_items: list[str] = []
    for eid in subjects[:SUBJECT_PREVIEW_LIMIT]:
        entity = entities.get(eid)
        if entity is not None:
            preview_items.append(f"{eid} ({entity.value})")
        else:
            preview_items.append(str(eid))
    preview = ", ".join(preview_items)
    extra = len(subjects) - len(preview_items)
    if extra > 0:
        preview = f"{preview}, +{extra} more"
    return f"{len(subjects)}: {preview}"
