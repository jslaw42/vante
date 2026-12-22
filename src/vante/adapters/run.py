"""One adapter run as data: what a caller asks for, and what the runner makes of it.

Both hold only what differs from run to run. What outlives a run, such as the store and the
registry, belongs to `vante.runner.AdapterRunner`.
"""

from dataclasses import dataclass

from vante.adapters.base import AdapterManifest, InputEntity
from vante.config import Config
from vante.egress import Egress
from vante.schema import VanteId


@dataclass(frozen=True, kw_only=True)
class AdapterRunRequest:
    """Run `adapter` on `entities` in `investigation`."""

    adapter: str
    """The adapter's name in the registry."""
    entities: tuple[VanteId, ...]
    """The entities to run on, at least one; only a batch adapter takes several."""
    investigation: str
    lead: VanteId | None = None
    """The lead the run belongs to; its evidence is linked to it. `None` is a run outside any."""
    config: Config | None = None
    """The effective config, if it is already loaded; `None` loads the investigation's."""


@dataclass(frozen=True, kw_only=True)
class ResolvedRun:
    """A request that passed the runner's checks, with everything it named looked up."""

    request: AdapterRunRequest
    manifest: AdapterManifest
    inputs: tuple[InputEntity, ...]
    """The requested entities, after following merges, each once."""
    config: Config
    egress: Egress
    subject_hosts: tuple[str, ...] | None
    """The hosts a passive run must avoid (ADR-0033); `None` for an active run."""
