"""Claim origins and idempotent proposals (M4): retries, reuse and preserved decisions."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from vante.schema import Entity, EntityType, VanteId
from vante.store import AnalystInput, Claim, Relation, Store

ACME = "acme"
OTHER = "globex-review"

JANE = Entity(type=EntityType.PERSON, value="Jane Doe")


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(ACME)
            await tx.add_investigation(OTHER)
        yield store


async def message(store: Store, text: str, investigation: str = ACME) -> VanteId:
    async with store.write() as tx:
        return await tx.record_evidence(AnalystInput(investigation, text))


async def propose(
    store: Store,
    asserts: Entity | Relation,
    evidence: list[VanteId],
    *,
    investigation: str = ACME,
    key: str | None = None,
) -> Claim:
    async with store.write() as tx:
        return await tx.propose_claim(
            asserts,
            investigation=investigation,
            confidence=0.8,
            rationale="the analyst said so",
            evidence=evidence,
            proposal_key=key,
        )


async def test_a_claim_records_its_originating_investigation_apart_from_its_evidence(
    store: Store,
) -> None:
    said_in_acme = await message(store, "Jane Doe works at Acme")

    claim = await propose(store, JANE, [said_in_acme], investigation=OTHER)

    assert claim.originating_investigation == OTHER
    assert (await store.get_claim(claim.id)).originating_investigation == OTHER
    evidence = await store.get_evidence(said_in_acme)
    assert evidence.record.investigation == ACME
