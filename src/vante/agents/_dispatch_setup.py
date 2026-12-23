"""What a lead dispatcher is built from, grouped by where it comes from."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpcore2
import httpx2
from langgraph.checkpoint.base import BaseCheckpointSaver

from vante.adapters.registry import Registry
from vante.approvals import ProviderGate
from vante.blackboard import FinishedLead
from vante.config import AutoApprovePolicy, Config
from vante.container_runner import ContainerCli
from vante.schema import VanteId
from vante.specialists import Specialist, SpecialistCapabilities
from vante.store import Store
from vante.tools import SettingSource


@dataclass(frozen=True, kw_only=True)
class OpenProject:
    """A project's directory and its open databases."""

    project: Path
    store: Store
    checkpointer: BaseCheckpointSaver[Any]


@dataclass(frozen=True, kw_only=True)
class Surroundings:
    """What leads and turns reach outside vante through. Each `None` is the real one."""

    registry: Registry | None = None
    """The adapters: `None`, the bundled ones."""
    specialists: Mapping[str, Specialist] | None = None
    """The specialists by name: `None`, the bundled ones."""
    containers: ContainerCli | None = None
    """The container CLI: `None`, the configured `container.cli`."""
    transport: httpx2.AsyncBaseTransport | None = None
    """The HTTP transport adapter runs use: `None`, the run's egress."""
    network: httpcore2.AsyncNetworkBackend | None = None
    """The network proxies are reached over from the host."""
    llm_network: httpcore2.NetworkBackend | None = None
    """The network providers are reached over."""


@dataclass(frozen=True, kw_only=True)
class DispatchSettings:
    """What a session settled when it opened, which its jobs keep."""

    config: Config | None = None
    """The session's config: `None`, the investigation's when a job starts."""
    source: SettingSource | None = None
    """Names the config layer that sets a key: `None`, looked up when a job starts."""
    provider_gate: ProviderGate | None = None
    """Clears specialists' providers: `None`, one that can't ask and so refuses new ones."""


@dataclass(frozen=True, kw_only=True)
class DispatchCallbacks:
    """What the dispatcher asks and tells its owner while jobs run."""

    confirm_pull: Callable[[str], Awaitable[bool]] | None = None
    """Asks the analyst to pull an adapter's image; `None` when nobody can answer."""
    auto_approve: Callable[[], AutoApprovePolicy] | None = None
    """The policy when a lead finishes: `None`, the config's."""
    on_capabilities: Callable[[tuple[SpecialistCapabilities, ...]], None] | None = None
    """Told what specialists can run whenever a job has checked."""
    on_finish: Callable[[FinishedLead], Awaitable[None] | None] | None = None
    on_error: Callable[[VanteId, BaseException], None] | None = None
    """Told why a job ended without finishing its lead, unless it was cancelled."""
