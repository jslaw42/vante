"""The analyst's decisions on claims: confirming and rejecting (ADR-0041).

Only a decision made here turns a claim into a fact (ADR-0003), and none of them adds a seed or
starts work (ADR-0027). Each writes its change and audit entries in one transaction.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from vante.claim_review import blocked_reason, endpoints, rejected_endpoints
from vante.errors import VanteError
from vante.schema import IdKind, RelationType, VanteId
from vante.store import Claim, ClaimStatus, MergePreview, Relation, Store, UnknownIdError


class _Reader(Protocol):
    """A store or a transaction: what the checks read."""

    async def get_claim(self, claim: VanteId) -> Claim: ...


@dataclass(frozen=True, kw_only=True)
class ClaimRefusal:
    """A claim the analyst can't decide, and why: it is unknown, already decided or blocked."""

    claim: VanteId
    reason: str
    unknown: bool = False


class ClaimRefusedError(VanteError):
    """The analyst can't decide this claim. Nothing was written."""

    def __init__(self, refusal: ClaimRefusal) -> None:
        super().__init__(refusal.reason)
        self.refusal = refusal


@dataclass(frozen=True, kw_only=True)
class ClaimRejections:
    """What rejecting several claims did to each of them."""

    rejected: tuple[Claim, ...]
    refused: tuple[ClaimRefusal, ...]


async def preview_confirmation(
    store: Store, claim_id: VanteId
) -> tuple[Claim, MergePreview | None]:
    """The claim, and for a `same_as` claim the merge the analyst must approve first.

    Raises `ClaimRefusedError` if the claim can't be confirmed, and `StoreError` if its merge
    can't be made.
    """
    claim = await _confirmable(store, claim_id)
    asserts = claim.asserts
    if isinstance(asserts, Relation) and asserts.type is RelationType.SAME_AS:
        return claim, await store.merge_preview(claim.id)
    return claim, None


async def confirm_claim(
    store: Store, claim_id: VanteId, *, investigation: str, merge: MergePreview | None = None
) -> Claim:
    """Make a proposed claim a fact, with `investigation` as the acting investigation.

    `merge` is the preview the analyst approved. The store raises `StoreError` for a `same_as`
    claim without one, or when the store no longer matches it. Raises `ClaimRefusedError` if
    the claim can't be confirmed.
    """
    async with store.write() as tx:
        claim = await _confirmable(tx, claim_id)
        return await tx.confirm_claim(claim.id, investigation=investigation, merge=merge)


async def reject_claims(
    store: Store, claim_ids: Sequence[VanteId], *, investigation: str, reason: str | None = None
) -> ClaimRejections:
    """Reject each proposed claim, with `investigation` as the acting investigation.

    A claim that can't be decided is refused and doesn't stop the others. Rejection never
    cascades: relation claims on a rejected one stay proposed, but blocked.
    """
    rejected: list[Claim] = []
    refused: list[ClaimRefusal] = []
    async with store.write() as tx:
        for claim_id in claim_ids:
            try:
                await _proposed(tx, claim_id)
            except ClaimRefusedError as error:
                refused.append(error.refusal)
                continue
            rejected.append(
                await tx.reject_claim(claim_id, investigation=investigation, reason=reason)
            )
    return ClaimRejections(rejected=tuple(rejected), refused=tuple(refused))


async def _proposed(reader: _Reader, claim_id: VanteId) -> Claim:
    try:
        claim = await reader.get_claim(claim_id)
    except UnknownIdError:
        raise ClaimRefusedError(
            ClaimRefusal(claim=claim_id, reason=f"No claim {claim_id}.", unknown=True)
        ) from None
    if claim.status is not ClaimStatus.PROPOSED:
        reason = f"{claim_id} was already {claim.status.value}; a decision can't be changed."
        raise ClaimRefusedError(ClaimRefusal(claim=claim_id, reason=reason))
    return claim


async def _confirmable(reader: _Reader, claim_id: VanteId) -> Claim:
    claim = await _proposed(reader, claim_id)
    dependencies = {
        endpoint: await reader.get_claim(endpoint)
        for endpoint in endpoints(claim)
        if endpoint.kind is IdKind.CLAIM
    }
    rejected = rejected_endpoints(claim, dependencies)
    if rejected:
        reason = f"{claim_id} is {blocked_reason(rejected)}."
        raise ClaimRefusedError(ClaimRefusal(claim=claim_id, reason=reason))
    return claim
