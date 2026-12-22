"""One adapter run on a project's store, for tests that don't need the runner itself."""

from collections.abc import Sequence
from pathlib import Path
from typing import TypedDict, Unpack

import httpcore2
import httpx2

from vante.adapters.registry import Registry
from vante.adapters.run import AdapterRunRequest
from vante.blackboard import Blackboard
from vante.container_runner import ContainerCli
from vante.runner import AdapterRunner, AdapterRunResult
from vante.schema import VanteId
from vante.store import Store


class Services(TypedDict, total=False):
    """The services of `AdapterRunner` a test may replace."""

    registry: Registry
    containers: ContainerCli | None
    blackboard: Blackboard | None
    network: httpcore2.AsyncNetworkBackend | None
    transport: httpx2.AsyncBaseTransport | None


async def run_adapter(
    project: Path,
    adapter: str,
    entity: VanteId | Sequence[VanteId],
    investigation: str,
    **services: Unpack[Services],
) -> AdapterRunResult:
    """Run `adapter` once, on a store and a runner of its own."""
    entities = (entity,) if isinstance(entity, VanteId) else tuple(entity)
    request = AdapterRunRequest(adapter=adapter, entities=entities, investigation=investigation)
    async with await Store.open(project) as store:
        return await AdapterRunner(project=project, store=store, **services).run(request)
