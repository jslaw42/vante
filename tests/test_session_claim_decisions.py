"""Deciding project claims in the session: `/confirm` and `/reject`, audited and offline."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from test_session import environment, setup_project
from test_session_claims import review, sections

from vante.project import CHECKPOINTS_NAME, new_investigation
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import AnalystInput, ClaimStatus, Relation, Store
from vante.store.store import DATABASE_NAME

__all__ = ["environment"]

JANE = Entity(type=EntityType.PERSON, value="Jane Doe")
ACME_CORP = Entity(type=EntityType.ORGANIZATION, value="Acme Corp")


@dataclass(frozen=True)
class Proposed:
    jane: VanteId
    acme_corp: VanteId
    employed_by: VanteId
    said: VanteId


async def proposed_claims(project: Path) -> Proposed:
    """c1 Jane Doe, c2 Acme Corp and c3 `c1 employed_by c2`, all proposed in `beta`."""
    await new_investigation(project, "beta", ["domain:example.org"], purpose="Other case")
    async with await Store.open(project) as store, store.write() as tx:
        said = await tx.record_evidence(AnalystInput("beta", "Jane Doe works at Acme Corp"))
        claims = [
            await tx.propose_claim(
                asserts, investigation="beta", confidence=0.8, rationale="said", evidence=[said]
            )
            for asserts in (JANE, ACME_CORP)
        ]
        works = await tx.propose_claim(
            Relation(RelationType.EMPLOYED_BY, claims[0].id, claims[1].id),
            investigation="beta",
            confidence=0.7,
            rationale="works at",
            evidence=[said],
        )
    return Proposed(claims[0].id, claims[1].id, works.id, said)


async def test_reject_with_a_reason_survives_reopening_without_checkpoints(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    claims = await proposed_claims(project)

    out = await review(project, f"/reject {claims.acme_corp} isn't the right  Acme\n")
    (project / CHECKPOINTS_NAME).unlink(missing_ok=True)
    reopened = await review(project, f"/claims {claims.acme_corp}\n")

    assert f"Rejected {claims.acme_corp} (organization: Acme Corp)." in out
    assert f"{claims.employed_by} is now blocked: endpoint {claims.acme_corp} was rejected" in out
    assert "Origin: beta" in reopened
    assert "Decision: rejected at " in reopened
    assert "in acme · reason: isn't the right  Acme" in reopened
    async with await Store.open(project) as store:
        rejected = await store.get_claim(claims.acme_corp)
        assert rejected.status is ClaimStatus.REJECTED
        assert rejected.evidence == (claims.said,)
        assert (await store.get_claim(claims.employed_by)).status is ClaimStatus.PROPOSED


async def test_confirm_in_another_investigation_records_it_and_starts_no_work(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    claims = await proposed_claims(project)
    async with await Store.open(project) as store:
        seeds_before = await store.seeds("acme")
        leads_before = await store.list_leads("acme")

    out = await review(
        project,
        f"/confirm {claims.employed_by}\n/confirm {claims.jane}\n/confirm {claims.jane}\n"
        f"/claims {claims.jane}\n",
    )
    _, refused, confirmed, retried, shown = sections(
        out,
        f"/confirm {claims.employed_by}",
        f"/confirm {claims.jane}",
        f"/confirm {claims.jane}",
        f"/claims {claims.jane}",
    )

    assert f"confirm {claims.jane} first" in refused
    async with await Store.open(project) as store:
        jane = await store.get_claim(claims.jane)
        assert jane.status is ClaimStatus.CONFIRMED
        assert (await store.get_claim(claims.employed_by)).status is ClaimStatus.PROPOSED
        assert await store.seeds("acme") == seeds_before
        assert await store.list_leads("acme") == leads_before
        assert await store.list_leads("beta") == []
        audit = [e for e in await store.audit_log() if e.subject == claims.jane]
    assert f"Confirmed {claims.jane} (person: Jane Doe) in acme: fact {jane.fact}." in confirmed
    assert "Confirming adds no seed and starts no work." in confirmed
    assert f"{claims.jane} was already confirmed; a decision can't be changed." in retried
    assert [(e.investigation, e.action) for e in audit] == [("acme", "claim_confirmed")]
    assert "Origin: beta" in shown
    assert f"in acme · fact {jane.fact}" in shown


async def test_confirm_refuses_a_blocked_relation_without_writing(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    claims = await proposed_claims(project)

    out = await review(
        project,
        f"/confirm {claims.jane}\n/reject {claims.acme_corp}\n/confirm {claims.employed_by}\n",
    )

    assert (
        f"{claims.employed_by} is blocked: endpoint {claims.acme_corp} was rejected, "
        "so this relation can't be confirmed." in out
    )
    async with await Store.open(project) as store:
        assert (await store.get_claim(claims.employed_by)).status is ClaimStatus.PROPOSED
        decided = {e.subject for e in await store.audit_log() if e.action.startswith("claim_")}
    assert decided == {claims.jane, claims.acme_corp}


async def test_confirm_requires_one_id_and_reject_requires_at_least_one(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    claims = await proposed_claims(project)

    out = await review(
        project,
        f"/confirm\n\n/confirm {claims.jane} {claims.acme_corp}\n/confirm e1\n/reject\n\n"
        "/reject c99 nope\n/reject l1\n",
    )

    assert "Usage: /confirm <claim-id> (one claim at a time)" in out
    assert "'e1' is not a claim ID; claim IDs look like c7" in out
    assert "Usage: /reject <ids> [reason]" in out
    assert "No claim c99. Use /claims to list proposed claims." in out
    assert "'l1' is not a claim ID" in out
    async with await Store.open(project) as store:
        assert {c.status for c in await store.claims()} == {ClaimStatus.PROPOSED}


async def test_a_decision_from_before_audited_decisions_has_an_unknown_acting_investigation(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    claims = await proposed_claims(project)
    conn = sqlite3.connect(project / DATABASE_NAME)
    with conn:
        conn.execute(
            "UPDATE claims SET status = 'rejected', decided_at = '2026-01-02T03:04:05+00:00' "
            "WHERE id = ?",
            (claims.jane.number,),
        )
    conn.close()

    out = await review(project, f"/claims {claims.jane}\n")

    assert (
        "Decision: rejected at 2026-01-02T03:04:05Z · acting investigation unknown "
        "(decided before vante audited decisions)" in out
    )


async def test_bulk_reject_audits_each_claim_once_with_the_same_reason(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    await proposed_claims(project)
    out = await review(project, "/reject c3,c1 c1-c2 isn't  supported\n")
    assert out.count("Rejected c") == 3
    assert "is now blocked" not in out
    reopened = await review(project, "/claims c1\n/claims c2\n/claims c3\n")
    assert reopened.count("in acme · reason: isn't  supported") == 3


async def test_invalid_rejection_range_leaves_all_claims_proposed(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    await proposed_claims(project)
    out = await review(project, "/reject c1 c3-c2 wrong order\n/reject c1 -c3\n")
    assert out.count("invalid claim range") == 2
    async with await Store.open(project) as store:
        assert all(c.status is ClaimStatus.PROPOSED for c in await store.claims())


async def test_reject_can_start_the_reason_with_a_claim_id(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    claims = await proposed_claims(project)
    await review(project, "/reject c1 -- c2 contradicts this\n")
    reopened = await review(project, "/claims c1\n")
    assert "reason: c2 contradicts this" in reopened
    async with await Store.open(project) as store:
        assert (await store.get_claim(claims.acme_corp)).status is ClaimStatus.PROPOSED
