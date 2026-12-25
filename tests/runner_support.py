"""Replayed runs, refusals and a stalling adapter, for the runner tests."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx2
import pytest
from adapter_runs import run_adapter
from fake_dns import replay_fixtures
from fake_proxy import FakeProxy

from vante.adapters.base import AdapterManifest, AdapterScope, RunContext
from vante.runner import RunnerError
from vante.schema import ContractRecord, EntityType, VanteId
from vante.store import Snapshot, Store


def replay() -> httpx2.MockTransport:
    return httpx2.MockTransport(replay_fixtures)


async def snapshot(project: Path) -> Snapshot:
    async with await Store.open(project) as store:
        return await store.snapshot()


async def refused(
    project: Path,
    adapter: str,
    entity: VanteId,
    investigation: str,
    *,
    network: FakeProxy | None = None,
) -> str:
    """Run what the runner must refuse; check nothing was stored and return the message.

    Without a fake `network`, the run gets the replayed DoH answers as its transport.
    """
    transport = replay() if network is None else None
    before = await snapshot(project)
    with pytest.raises(RunnerError) as caught:
        await run_adapter(
            project, adapter, entity, investigation, transport=transport, network=network
        )
    assert await snapshot(project) == before
    return str(caught.value)


class Stalls:
    """An adapter that starts its output and then never finishes."""

    manifest = AdapterManifest(
        name="stalls",
        version="0.0.1",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN}),
        scope=AdapterScope.PASSIVE,
        batch=False,
        timeout=timedelta(milliseconds=50),
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        await asyncio.sleep(60)


TOR = '[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n'
