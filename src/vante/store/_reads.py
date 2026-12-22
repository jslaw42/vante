"""The reads a `Store` and a `Transaction` both offer, on their own connection."""

import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Concatenate

from vante.schema import IdKind, SubjectHosts, VanteId
from vante.store import _claim_decisions, _claims, _entities, _leads, _values
from vante.store.models import Claim, Lead, MergePreview, StoredEntity


class SharedReads(ABC):
    """Reads that see only committed writes on a `Store`, and the unit of work's own writes
    too on a `Transaction`."""

    @abstractmethod
    async def _run[**P, T](
        self,
        work: Callable[Concatenate[sqlite3.Connection, P], T],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Run `work`, a domain module's function, with the connection and these arguments.

        It runs on the connection's own thread and inside a transaction, so domain functions
        never begin or commit one.
        """

    async def get_entity(self, entity: VanteId) -> StoredEntity:
        """The entity with this ID. Raises `UnknownIdError` if there is none."""
        return await self._run(_entities.read_entity, _values.number(entity, IdKind.ENTITY))

    async def get_claim(self, claim: VanteId) -> Claim:
        """The claim with this ID. Raises `UnknownIdError` if there is none."""
        return await self._run(_claims.read_claim, _values.number(claim, IdKind.CLAIM))

    async def get_lead(self, lead: VanteId) -> Lead:
        """The lead with this ID (e.g. `l12`). Raises `UnknownIdError` if there is none."""
        return await self._run(_leads.read_lead, _values.number(lead, IdKind.LEAD))

    async def subject_hosts(self) -> SubjectHosts:
        """The project's subject hosts: its Domains and IPs, facts and confirmed claims alike,
        since only those are entities (ADR-0033)."""
        return await self._run(_entities.subject_hosts)

    async def merge_preview(self, claim: VanteId) -> MergePreview:
        """What confirming the proposed same_as `claim` would merge (ADR-0017).

        Show it to the analyst and pass it to `Transaction.confirm_claim` once they
        approve; confirming refuses a preview the store has since moved past. Raises
        `StoreError` if the claim isn't a proposed same_as or an endpoint's own claim
        isn't confirmed.
        """
        return await self._run(_claim_decisions.merge_preview, claim)
