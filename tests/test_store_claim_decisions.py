"""Deciding project claims: each decision commits with its audit entry, once."""

import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from vante.redaction import Redactor
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import (
    Actor,
    AnalystInput,
    Claim,
    ClaimStatus,
    NewClaim,
    Relation,
    Store,
    StoreError,
)
from vante.store.store import DATABASE_NAME

ACME = "acme"
BETA = "beta"
SECRET = "sk-live-0123456789abcdef"  # noqa: S105 -- a fake key

JANE = Entity(type=EntityType.PERSON, value="Jane Doe")
ACME_CORP = Entity(type=EntityType.ORGANIZATION, value="Acme Corp")


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    redactor = Redactor({"llm.api_key": SECRET})
    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation(ACME)
            await tx.add_investigation(BETA)
        yield store


async def said(store: Store, text: str = "Jane Doe works at Acme Corp") -> VanteId:
    async with store.write() as tx:
        return await tx.record_evidence(AnalystInput(ACME, text))


async def propose(
    store: Store, asserts: Entity | Relation, evidence: VanteId, *, investigation: str = ACME
) -> Claim:
    async with store.write() as tx:
        return await tx.propose_claim(
            NewClaim(asserts, confidence=0.8, rationale="the analyst said so", evidence=[evidence]),
            investigation=investigation,
        )


async def test_a_rejection_records_the_acting_investigation_and_a_redacted_reason(
    store: Store,
) -> None:
    source = await said(store)
    claim = await propose(store, JANE, source, investigation=ACME)

    async with store.write() as tx:
        rejected = await tx.reject_claim(
            claim.id, investigation=BETA, reason=f"pasted {SECRET} by mistake"
        )

    assert rejected.status is ClaimStatus.REJECTED
    assert rejected.evidence == (source,)
    decision = await store.claim_decision(claim.id)
    assert decision is not None
    assert decision.investigation == BETA
    assert decision.actor is Actor.ANALYST
    assert decision.action == "claim_rejected"
    assert decision.subject == claim.id
    assert decision.details == {
        "origin": ACME,
        "reason": "pasted [REDACTED:llm.api_key] by mistake",
    }


async def test_a_confirmation_from_another_investigation_audits_its_analyst_evidence(
    store: Store,
) -> None:
    source = await said(store)
    claim = await propose(store, JANE, source, investigation=BETA)

    async with store.write() as tx:
        confirmed = await tx.confirm_claim(claim.id, investigation=ACME)

    assert isinstance(confirmed.fact, VanteId)
    [kept, confirmation] = await store.evidence_for(confirmed.fact)
    assert kept.id == source
    assert confirmation.record == AnalystInput(ACME, f"confirmed {claim.id}")
    decision = await store.claim_decision(claim.id)
    assert decision is not None
    assert decision.investigation == ACME
    assert decision.actor is Actor.ANALYST
    assert decision.action == "claim_confirmed"
    assert decision.details == {
        "origin": BETA,
        "evidence": str(confirmation.id),
        "fact": str(confirmed.fact),
    }


class Abort(Exception):
    pass


async def decide(store: Store, claim: VanteId, how: str, *, investigation: str = ACME) -> None:
    """Confirm or reject `claim` in its own write."""
    async with store.write() as tx:
        if how == "confirm":
            await tx.confirm_claim(claim, investigation=investigation)
        else:
            await tx.reject_claim(claim, investigation=investigation, reason="changed my mind")


async def decide_then_abort(store: Store, claim: VanteId, how: str) -> None:
    """Confirm or reject `claim`, then fail before the write commits."""
    async with store.write() as tx:
        if how == "confirm":
            await tx.confirm_claim(claim, investigation=ACME)
        else:
            await tx.reject_claim(claim, investigation=ACME, reason="wrong Jane")
        raise Abort


@pytest.mark.parametrize("decide", ["confirm", "reject"])
async def test_a_decision_and_its_audit_entry_roll_back_together(store: Store, decide: str) -> None:
    source = await said(store)
    claim = await propose(store, JANE, source)
    evidence_before = await store.list_evidence()
    audit_before = await store.audit_log()

    with pytest.raises(Abort):
        await decide_then_abort(store, claim.id, decide)

    assert (await store.get_claim(claim.id)).status is ClaimStatus.PROPOSED
    assert await store.claim_decision(claim.id) is None
    assert await store.list_evidence() == evidence_before
    assert await store.audit_log() == audit_before
    assert await store.find_entities(EntityType.PERSON, "Jane Doe") == []


@pytest.mark.parametrize("again", ["confirm", "reject"])
@pytest.mark.parametrize("first", ["confirm", "reject"])
async def test_a_second_decision_fails_without_writing(
    store: Store, first: str, again: str
) -> None:
    claim = await propose(store, JANE, await said(store))
    await decide(store, claim.id, first)
    decided = await store.get_claim(claim.id)
    evidence_before = await store.list_evidence()
    audit_before = await store.audit_log()

    with pytest.raises(StoreError, match="already"):
        await decide(store, claim.id, again, investigation=BETA)

    assert await store.get_claim(claim.id) == decided
    assert await store.list_evidence() == evidence_before
    assert await store.audit_log() == audit_before


async def test_a_relation_needs_confirmed_endpoints_and_rejection_never_cascades(
    store: Store,
) -> None:
    source = await said(store)
    jane = await propose(store, JANE, source)
    acme_corp = await propose(store, ACME_CORP, source)
    works = await propose(store, Relation(RelationType.EMPLOYED_BY, jane.id, acme_corp.id), source)
    audit_before = await store.audit_log()

    with pytest.raises(StoreError, match=f"confirm {jane.id} first"):
        async with store.write() as tx:
            await tx.confirm_claim(works.id, investigation=ACME)
    assert await store.audit_log() == audit_before

    async with store.write() as tx:
        await tx.confirm_claim(jane.id, investigation=ACME)
        await tx.reject_claim(acme_corp.id, investigation=ACME)

    assert (await store.get_claim(works.id)).status is ClaimStatus.PROPOSED
    assert (await store.get_claim(acme_corp.id)).evidence == (source,)
    audit_before = await store.audit_log()
    with pytest.raises(StoreError, match=f"{acme_corp.id} was rejected"):
        async with store.write() as tx:
            await tx.confirm_claim(works.id, investigation=ACME)
    assert (await store.get_claim(works.id)).status is ClaimStatus.PROPOSED
    assert await store.audit_log() == audit_before


async def test_a_decision_needs_a_known_acting_investigation(store: Store) -> None:
    claim = await propose(store, JANE, await said(store))

    with pytest.raises(StoreError):
        async with store.write() as tx:
            await tx.reject_claim(claim.id, investigation="nowhere")

    assert (await store.get_claim(claim.id)).status is ClaimStatus.PROPOSED


async def test_a_claim_decided_before_decisions_were_audited_has_no_known_decision(
    tmp_path: Path,
) -> None:
    project = tmp_path / "historical"
    project.mkdir()
    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.add_investigation(ACME)
        claim = await propose(store, JANE, await said(store))
    conn = sqlite3.connect(project / DATABASE_NAME)
    with conn:
        conn.execute(
            "UPDATE claims SET status = 'rejected', decided_at = '2026-01-02T03:04:05+00:00' "
            "WHERE id = ?",
            (claim.id.number,),
        )
    conn.close()

    async with await Store.open(project) as store:
        assert (await store.get_claim(claim.id)).status is ClaimStatus.REJECTED
        assert await store.claim_decision(claim.id) is None


async def test_new_decisions_are_those_made_in_or_on_claims_of_the_investigation(
    store: Store,
) -> None:
    assert await store.new_claim_decisions(ACME, after=0) == (0, [])
    source = await said(store)
    people = [Entity(type=EntityType.PERSON, value=f"Person {n}") for n in range(4)]
    ours, theirs, elsewhere, late = [
        await propose(store, person, source, investigation=origin)
        for person, origin in zip(people, (ACME, BETA, BETA, ACME), strict=True)
    ]
    async with store.write() as tx:
        await tx.confirm_claim(ours.id, investigation=BETA)
        await tx.reject_claim(theirs.id, investigation=ACME)
        await tx.reject_claim(elsewhere.id, investigation=BETA)
        # An entry that names neither investigation is nobody's news.
        await tx.append_audit(None, actor=Actor.ANALYST, action="claim_rejected", subject=late.id)
        await tx.append_audit(ACME, actor=Actor.SYSTEM, action="session_started")

    cursor, decisions = await store.new_claim_decisions(ACME, after=0)
    assert [(d.subject, d.action) for d in decisions] == [
        (ours.id, "claim_confirmed"),
        (theirs.id, "claim_rejected"),
    ]
    # The cursor passes entries that aren't decisions too.
    assert cursor == (await store.audit_log())[-1].id
    assert await store.new_claim_decisions(ACME, after=cursor) == (cursor, [])

    async with store.write() as tx:
        await tx.reject_claim(late.id, investigation=ACME)
    _, decisions = await store.new_claim_decisions(ACME, after=cursor)
    assert [d.subject for d in decisions] == [late.id]
