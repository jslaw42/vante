"""The analyst's decisions on claims, without a session (`vante.claims`, ADR-0041)."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from vante.claims import ClaimRefusedError, confirm_claim, preview_confirmation, reject_claims
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import (
    Actor,
    AnalystInput,
    Claim,
    ClaimStatus,
    Relation,
    Store,
    StoreError,
    Transaction,
)

ACME, BETA = "acme", "beta"
C1, C2, C3, C4, C9 = (VanteId.parse(f"c{n}") for n in (1, 2, 3, 4, 9))
SAME = VanteId.parse("c5")


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    """Proposed in beta: c1 Jane Doe, c2 Acme Corp, c3 `c1 employed_by c2`, c4 J. Doe and
    c5 `c1 same_as c4`."""
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(ACME)
            await tx.add_investigation(BETA)
            said = await tx.record_evidence(AnalystInput(BETA, "Jane Doe of Acme Corp is J. Doe"))
            for asserts in (
                Entity(type=EntityType.PERSON, value="Jane Doe"),
                Entity(type=EntityType.ORGANIZATION, value="Acme Corp"),
                Relation(RelationType.EMPLOYED_BY, C1, C2),
                Entity(type=EntityType.PERSON, value="J. Doe"),
                Relation(RelationType.SAME_AS, C1, C4),
            ):
                await tx.propose_claim(
                    asserts,
                    investigation=BETA,
                    confidence=0.8,
                    rationale="said",
                    evidence=[said],
                )
        yield store


async def decisions(store: Store) -> list[tuple[str, VanteId | None, Actor, str | None]]:
    return [
        (e.action, e.subject, e.actor, e.investigation)
        for e in await store.audit_log()
        if e.action in ("claim_confirmed", "claim_rejected")
    ]


async def test_confirming_makes_a_fact_on_the_claims_evidence_and_the_confirmation(
    store: Store,
) -> None:
    (cited,) = (await store.get_claim(C1)).evidence

    claim = await confirm_claim(store, C1, investigation=ACME)

    assert claim.status is ClaimStatus.CONFIRMED
    assert isinstance(claim.fact, VanteId)
    fact = await store.get_entity(claim.fact)
    assert fact.evidence[0] == cited
    confirmation = await store.get_evidence(fact.evidence[1])
    assert confirmation.record == AnalystInput(ACME, "confirmed c1")
    assert await decisions(store) == [("claim_confirmed", C1, Actor.ANALYST, ACME)]


async def test_confirming_adds_no_seed_and_no_lead(store: Store) -> None:
    await confirm_claim(store, C1, investigation=ACME)

    for investigation in (ACME, BETA):
        assert await store.seeds(investigation) == []
        assert await store.list_leads(investigation) == []


async def test_a_claim_that_cant_be_confirmed_is_refused_without_writing(store: Store) -> None:
    await confirm_claim(store, C1, investigation=ACME)
    await reject_claims(store, [C2], investigation=ACME)
    before = await store.audit_log()

    for claim_id, message, unknown in (
        (C9, "No claim c9.", True),
        (C1, "c1 was already confirmed; a decision can't be changed.", False),
        (C2, "c2 was already rejected; a decision can't be changed.", False),
        (C3, "c3 is blocked: endpoint c2 was rejected", False),
    ):
        for attempt in (
            confirm_claim(store, claim_id, investigation=ACME),
            preview_confirmation(store, claim_id),
        ):
            with pytest.raises(ClaimRefusedError) as refused:
                await attempt
            assert str(refused.value).startswith(message)
            assert (refused.value.refusal.claim, refused.value.refusal.unknown) == (
                claim_id,
                unknown,
            )
    assert await store.audit_log() == before
    assert (await store.get_claim(C3)).status is ClaimStatus.PROPOSED


async def test_a_relation_waits_for_its_endpoints(store: Store) -> None:
    with pytest.raises(StoreError, match="confirm c1 first"):
        await confirm_claim(store, C3, investigation=ACME)

    assert await decisions(store) == []
    assert (await store.get_claim(C3)).status is ClaimStatus.PROPOSED


async def test_only_a_same_as_claim_has_a_merge_to_approve(store: Store) -> None:
    claim, merge = await preview_confirmation(store, C1)
    assert (claim.id, merge) == (C1, None)
    jane = (await confirm_claim(store, C1, investigation=ACME)).fact
    j_doe = (await confirm_claim(store, C4, investigation=ACME)).fact
    assert isinstance(jane, VanteId)
    assert isinstance(j_doe, VanteId)

    with pytest.raises(StoreError):
        await confirm_claim(store, SAME, investigation=ACME)
    assert (await store.get_claim(SAME)).status is ClaimStatus.PROPOSED

    _, merge = await preview_confirmation(store, SAME)
    assert merge is not None
    confirmed = await confirm_claim(store, SAME, investigation=ACME, merge=merge)

    assert confirmed.fact == jane
    assert (await store.get_entity(j_doe)).id == jane


async def test_a_merge_that_changed_since_its_preview_is_refused(store: Store) -> None:
    await confirm_claim(store, C1, investigation=ACME)
    await confirm_claim(store, C4, investigation=ACME)
    _, merge = await preview_confirmation(store, SAME)
    await confirm_claim(store, C2, investigation=ACME)
    await confirm_claim(store, C3, investigation=ACME)

    with pytest.raises(StoreError, match="changed since it was previewed"):
        await confirm_claim(store, SAME, investigation=ACME, merge=merge)

    assert (await store.get_claim(SAME)).status is ClaimStatus.PROPOSED


async def test_rejecting_audits_each_claim_and_refuses_the_rest(store: Store) -> None:
    await confirm_claim(store, C4, investigation=ACME)

    result = await reject_claims(
        store, [C1, C9, C4, C2], investigation=ACME, reason="not supported"
    )

    assert [(c.id, c.status) for c in result.rejected] == [
        (C1, ClaimStatus.REJECTED),
        (C2, ClaimStatus.REJECTED),
    ]
    assert [(r.claim, r.unknown) for r in result.refused] == [(C9, True), (C4, False)]
    assert (await decisions(store))[1:] == [
        ("claim_rejected", C1, Actor.ANALYST, ACME),
        ("claim_rejected", C2, Actor.ANALYST, ACME),
    ]
    entry = await store.claim_decision(C1)
    assert entry is not None
    assert entry.details["reason"] == "not supported"
    assert (await store.get_claim(C3)).status is ClaimStatus.PROPOSED  # Never cascades.


async def test_a_failing_rejection_rejects_none(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await store.audit_log()
    real = Transaction.reject_claim

    async def fail_late(
        self: Transaction, claim: VanteId, *, investigation: str, reason: str | None = None
    ) -> Claim:
        rejected = await real(self, claim, investigation=investigation, reason=reason)
        if claim == C2:
            raise RuntimeError("disk full")
        return rejected

    monkeypatch.setattr(Transaction, "reject_claim", fail_late)

    with pytest.raises(RuntimeError, match="disk full"):
        await reject_claims(store, [C1, C2], investigation=ACME)

    assert {c.status for c in await store.claims()} == {ClaimStatus.PROPOSED}
    assert await store.audit_log() == before
