"""Give a specialist a running lead in the investigation `acme`, and read what its tools said."""

from dispatcher_support import create_approved_lead
from fake_containers import FakeContainerCli
from fake_llm import ScriptedChatModel
from langchain_core.messages import ToolMessage

from vante.adapters.registry import Registry
from vante.config import Config
from vante.schema import VanteId
from vante.specialists import (
    AdapterEnvironment,
    Specialist,
    SpecialistCapabilities,
    specialist_capabilities,
)
from vante.store import Actor, Lead, LeadState, LeadTransition, Store


async def capabilities_for(
    name: str,
    config: Config,
    registry: Registry,
    containers: FakeContainerCli,
    specialists: dict[str, Specialist] | None = None,
) -> SpecialistCapabilities:
    capabilities = await specialist_capabilities(
        AdapterEnvironment(config, registry, containers), specialists=specialists
    )
    return next(c for c in capabilities if c.specialist.name == name)


async def create_running_lead(
    store: Store,
    *,
    specialist: str = "infra-mapper",
    subjects: list[VanteId] | None = None,
    rationale: str = "map seed",
) -> Lead:
    lead = await create_approved_lead(
        store, specialist=specialist, subjects=subjects, rationale=rationale
    )
    async with store.write() as tx:
        return await tx.transition_lead(lead.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))


def tool_results(fake: ScriptedChatModel) -> list[ToolMessage]:
    return [m for m in fake.calls[-1].messages if isinstance(m, ToolMessage)]
