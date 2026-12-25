"""Pulling a lead's missing images before it starts, and what specialists can run after the
analyst's answers (ADR-0020)."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from vante.adapters.base import RunnerError
from vante.adapters.registry import Registry
from vante.config import Config
from vante.container_runner import ContainerCli, PullError
from vante.redaction import process_redactor
from vante.specialists import (
    AdapterEnvironment,
    SessionPulls,
    Specialist,
    SpecialistCapabilities,
    specialist_capabilities,
)
from vante.store import Lead
from vante.tools import SettingSource, pull_image


@dataclass(frozen=True, kw_only=True)
class JobSettings:
    """What a job runs under, read when it starts and kept until it ends."""

    config: Config
    """The effective config."""
    containers: ContainerCli
    source: SettingSource
    """Names the config layer that sets a key."""


@dataclass(frozen=True, kw_only=True)
class PreparedImages:
    """What specialists can run once a lead's missing images were asked about."""

    capabilities: tuple[SpecialistCapabilities, ...]
    pull_error: str | None = None
    """Why a pull the analyst agreed to failed, which fails the lead."""


@dataclass(kw_only=True)
class ImagePulls:
    """Asks about and pulls images, one lead at a time, and remembers what was declined."""

    registry: Registry
    specialists: Mapping[str, Specialist] | None
    """The specialists by name; `None` is the bundled ones."""
    confirm: Callable[[str], Awaitable[bool]] | None
    """Asks the analyst to pull an adapter's image; `None` when nobody can answer."""
    session_pulls: SessionPulls | None = field(default=None, init=False)
    """The analyst's pull decisions so far; `None` until there is one."""
    _asking: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    async def capabilities(self, settings: JobSettings) -> tuple[SpecialistCapabilities, ...]:
        """Check local availability with session declines, without prompting or pulling."""
        # A concurrent lead can decline an image while the runtime checks are in flight.
        while True:
            session_pulls = self.session_pulls
            current = await specialist_capabilities(
                AdapterEnvironment(settings.config, self.registry, settings.containers),
                specialists=self.specialists,
                source=settings.source,
                session=session_pulls,
            )
            if session_pulls is self.session_pulls:
                return current

    async def prepare(
        self, lead: Lead, settings: JobSettings, permitted: set[str]
    ) -> PreparedImages:
        """Resolve the missing images of `lead`'s `permitted` adapters before it starts."""
        if self.confirm is None:
            return PreparedImages(capabilities=await self.capabilities(settings))
        # Check inside the lock so waiting leads see the preceding answer.
        async with self._asking:
            capabilities = await self.capabilities(settings)
            missing = [
                a.name
                for caps in capabilities
                if caps.specialist.name == lead.specialist
                for a in caps.proposing_allowlist
                if a.pullable and a.name in permitted
            ]
            if not missing:
                return PreparedImages(capabilities=capabilities)
            error = await self._pull_confirmed(missing, self.confirm, settings)
            return PreparedImages(capabilities=await self.capabilities(settings), pull_error=error)

    async def _pull_confirmed(
        self,
        names: list[str],
        confirm: Callable[[str], Awaitable[bool]],
        settings: JobSettings,
    ) -> str | None:
        """Pull each image the analyst agrees to, up to the first failure, which is returned."""
        for name in names:
            if not await confirm(name):
                self._decline(name)
                continue
            try:
                await pull_image(
                    settings.containers,
                    self.registry.images[name],
                    platform=settings.config.container.platform,
                )
            except (PullError, RunnerError) as error:
                detail = process_redactor().redact_text(str(error))
                return f"couldn't pull {name}: {detail} (run `vante tools pull {name}`)"
        return None

    def _decline(self, name: str) -> None:
        pulls = self.session_pulls or SessionPulls()
        self.session_pulls = SessionPulls(
            approved=pulls.approved - {name}, declined=pulls.declined | {name}
        )
