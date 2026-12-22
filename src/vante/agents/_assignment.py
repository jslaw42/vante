"""What one specialist works on: its lead, the lead's subjects and what it may run on them."""

from dataclasses import dataclass

from vante.config import Config
from vante.lead_scope import LeadScope, classify_lead
from vante.schema import VanteId
from vante.specialists import SpecialistCapabilities
from vante.store import Lead, Store, StoredEntity


@dataclass(frozen=True, kw_only=True)
class Assignment:
    """A lead with everything its specialist's prompts and tools need to know about it."""

    lead: Lead
    capabilities: SpecialistCapabilities
    config: Config
    subjects: tuple[StoredEntity, ...]
    """The lead's subjects, following merges, each once."""
    scope: LeadScope
    """Which adapters the investigation scope leaves off for which subjects (ADR-0033)."""


async def assignment_for(
    store: Store, lead: Lead, capabilities: SpecialistCapabilities, config: Config
) -> Assignment:
    """The assignment for `lead`, with its subjects and scope as the store has them now."""
    subjects = await resolve_lead_subjects(store, lead)
    scope = classify_lead(
        capabilities.adapters,
        subjects,
        await store.subject_hosts(),
        allow_active=config.allow_active,
    )
    return Assignment(
        lead=lead, capabilities=capabilities, config=config, subjects=subjects, scope=scope
    )


async def resolve_lead_subjects(store: Store, lead: Lead) -> tuple[StoredEntity, ...]:
    """The lead's subject entities, following merges, each once."""
    resolved: list[StoredEntity] = []
    seen: set[VanteId] = set()
    for subject_id in lead.subjects:
        entity = await store.get_entity(subject_id)
        if entity.id not in seen:
            seen.add(entity.id)
            resolved.append(entity)
    return tuple(resolved)
