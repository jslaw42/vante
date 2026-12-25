"""Whether each egress profile can be used, from the host and from a container."""

from collections.abc import Mapping
from dataclasses import dataclass, replace

from vante.adapters.base import RunnerError
from vante.adapters.images import PinnedImage
from vante.adapters.registry import ContainerAdapter, NativeAdapter, Registry
from vante.config import DIRECT, Config
from vante.container_runner import check_egress_path
from vante.doctor._checks import Check, Status
from vante.doctor._runtime import Runtime
from vante.doctor._surroundings import Machine
from vante.egress import (
    Egress,
    EgressError,
    check_reachable,
    refuse_environment_proxy,
    shown_proxy,
)


@dataclass(frozen=True, kw_only=True)
class ProfileUse:
    """What relies on an egress profile, which decides how bad it is when it fails."""

    selected: bool
    """Whether the config names it, as the selected profile or in an egress pin."""
    used: bool
    """Whether some adapter or the LLM runs under it: only then can its failure stop anything."""
    by_containers: bool
    """Whether some container adapter runs under it, through the egress forwarder."""


def profile_uses(
    registry: Registry, config: Config, egress: Mapping[str, Egress], *, llm_proxied: bool
) -> dict[str, ProfileUse]:
    """Who uses each profile, ``direct`` first and then by name. `egress` is the route of each
    adapter, and `llm_proxied` whether LLM requests may take ``llm.egress``."""
    selected = {config.egress.profile, *config.egress.adapters.values()}
    used = {
        egress[adapter.name].profile
        for adapter in registry
        if adapter.network
        and not (isinstance(adapter, NativeAdapter) and adapter.config_refusal(config) is not None)
    } | ({config.llm.egress} if llm_proxied else set())
    by_containers = {
        egress[adapter.name].profile
        for adapter in registry
        if isinstance(adapter, ContainerAdapter)
    }
    return {
        name: ProfileUse(
            selected=name in selected, used=name in used, by_containers=name in by_containers
        )
        for name in [DIRECT, *sorted(config.egress.profiles)]
    }


@dataclass(frozen=True, kw_only=True)
class Profile:
    """What `vante doctor` found out about one egress profile."""

    name: str
    use: ProfileUse
    shown: str | None = None
    """The proxy without its credentials; `None` for ``direct``."""
    host_error: str | None = None
    """Why no run can use it, or `None` if runs can."""
    container_error: str | None = None
    """Why container runs can't use it, or `None` if they can or it wasn't checked."""
    not_checked: str | None = None
    """Why the path through the egress forwarder wasn't checked."""

    @property
    def check(self) -> Check:
        prefix = "selected; " if self.use.selected else ""
        failed = Status.FAILED if self.use.used else Status.WARNING
        if self.host_error is not None:
            return Check(name=self.name, status=failed, detail=prefix + self.host_error)
        failed = Status.FAILED if self.use.by_containers else Status.WARNING
        if self.shown is None:
            return Check(name=self.name, status=Status.OK, detail=prefix + "no proxy")
        reachable = f"{prefix}{self.shown} is reachable from the host"
        if self.container_error is not None:
            detail = f"{reachable}, but not from a container: {self.container_error}"
            return Check(name=self.name, status=failed, detail=detail)
        if self.not_checked is not None:
            detail = f"{reachable}; not checked from a container: {self.not_checked}"
            return Check(name=self.name, status=Status.OK, detail=detail)
        detail = f"{reachable} and from a container through the egress forwarder"
        return Check(name=self.name, status=Status.OK, detail=detail)


@dataclass(frozen=True)
class EgressChecks:
    """Checks egress profiles over what `machine` offers."""

    machine: Machine
    config: Config
    runtime: Runtime
    forwarder: PinnedImage | None

    async def profile(self, name: str, use: ProfileUse) -> Profile:
        """Check `name` from the host and, for a proxy profile, through the egress forwarder."""
        found = Profile(name=name, use=use)
        if name == DIRECT:
            try:
                refuse_environment_proxy(Egress(profile=DIRECT), self.machine.env)
            except EgressError as error:
                return replace(found, host_error=str(error))
            return found
        egress = Egress(profile=name, proxy=self.config.egress.profiles[name].url)
        found = replace(found, shown=shown_proxy(egress))
        try:
            await check_reachable(egress, self.machine.network)
        except EgressError as error:
            return replace(found, host_error=str(error))
        return await self._from_a_container(egress, found)

    async def _from_a_container(self, egress: Egress, found: Profile) -> Profile:
        if not self.runtime.usable:
            return replace(found, not_checked="no container runtime")
        if self.runtime.podman:
            return replace(
                found, container_error="vante doesn't support proxied container runs on Podman yet"
            )
        try:
            await check_egress_path(self.machine.containers, self.config, egress, self.forwarder)
        except RunnerError as error:
            # The runner's messages already hide the proxy's credentials: redacting them again
            # would garble them wherever a short password happens to appear.
            return replace(found, container_error=str(error))
        return found
