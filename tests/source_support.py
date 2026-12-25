"""Fake sources by host, and what their results left in the knowledge base."""

from collections.abc import Callable, Mapping
from pathlib import Path

import httpx2

from vante.schema import VanteId
from vante.store import AdapterRun, Snapshot, Store

type Source = Callable[[httpx2.Request], httpx2.Response]


def by_host(sources: Mapping[str, Source]) -> Source:
    """Every source a test's adapters ask, by host. Any other request fails its adapter run."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        assert request.url.host in sources, f"no fake answers {request.url}"
        return sources[request.url.host](request)

    return answer


async def snapshot(project: Path) -> Snapshot:
    async with await Store.open(project) as store:
        return await store.snapshot()


def runs_in(known: Snapshot) -> dict[VanteId, AdapterRun]:
    """The adapter runs by their evidence ID, oldest first; seeds have evidence of their own."""
    return {e.id: e.record for e in known.evidence if isinstance(e.record, AdapterRun)}
