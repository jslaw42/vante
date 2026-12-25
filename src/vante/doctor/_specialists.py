"""Every specialist's capabilities, from what the other checks already found."""

import json
from collections.abc import Callable, Mapping, Sequence

from vante.adapters.base import RunnerError
from vante.adapters.registry import Registry
from vante.container_runner import Completed, ContainerCli, ContainerProcess
from vante.doctor._checks import Check, Status
from vante.doctor._runtime import Runtime
from vante.specialists import (
    AdapterEnvironment,
    AdapterState,
    Specialist,
    SpecialistCapabilities,
    specialist_capabilities,
)
from vante.tools import SettingSource


async def specialist_checks(
    environment: AdapterEnvironment,
    *,
    specialists: Mapping[str, Specialist] | None,
    source: SettingSource | None,
) -> tuple[Check, ...]:
    """What each specialist can do in `environment`, whose CLI is a `CheckedCli`."""
    capabilities = await specialist_capabilities(
        environment, specialists=specialists, source=source
    )
    return tuple(_specialist_check(cap) for cap in capabilities)


def _specialist_check(cap: SpecialistCapabilities) -> Check:
    """One specialist's status for `vante doctor`: enabled, degraded, deselected, or disabled."""
    name = cap.specialist.name
    if cap.deselected_by is not None:
        return Check(name=name, status=Status.SKIPPED, detail=f"disabled: {cap.disabled_reason}")
    if not cap.enabled:
        return Check(
            name=name,
            status=Status.WARNING,
            detail=f"disabled, proposes nothing: {cap.disabled_reason}",
        )
    proposing = ", ".join(
        f"{a.name} (not pulled)" if a.pullable else a.name for a in cap.proposing_allowlist
    )
    unavailable = [a for a in cap.adapters if a.state is AdapterState.UNAVAILABLE]
    if unavailable:
        reasons = "; ".join(f"{a.name}: {a.reason}" for a in unavailable)
        return Check(
            name=name,
            status=Status.WARNING,
            detail=f"enabled (adapters: {proposing}; unavailable: {reasons})",
        )
    if any(a.pullable for a in cap.proposing_allowlist):
        return Check(name=name, status=Status.WARNING, detail=f"enabled (adapters: {proposing})")
    return Check(name=name, status=Status.OK, detail=f"enabled (adapters: {proposing})")


class CheckedCli:
    """Read-only `ContainerCli` backed by what `diagnose` already checked.

    `specialist_capabilities` reads daemon reachability and image presence through this so
    `diagnose` makes no duplicate `info` or `image inspect` calls and never contacts a remote
    Docker daemon.
    """

    def __init__(
        self,
        cli: ContainerCli,
        runtime: Runtime,
        registry: Registry,
        present: Mapping[str, bool],
    ) -> None:
        self._cli = cli
        self._runtime = runtime
        self._present = (
            {image.by_digest: present[name] for name, image in registry.images.items()}
            if runtime.usable
            else {}
        )

    async def call(self, args: Sequence[str], *, env: Mapping[str, str] | None = None) -> Completed:
        if args and args[0] == "info":
            if self._runtime.error is not None:
                raise RunnerError(self._runtime.error)
            payload = {"host": {}} if self._runtime.podman else {"ServerVersion": "ok"}
            return Completed(exit_status=0, stdout=json.dumps(payload), stderr="")
        return await self._cli.call(args, env=env)

    async def has_image(self, reference: str) -> bool:
        if reference in self._present:
            return self._present[reference]
        if self._runtime.error is not None:
            raise RunnerError(self._runtime.error)
        return await self._cli.has_image(reference)

    async def run(
        self, args: Sequence[str], *, stdin: bytes, env: Mapping[str, str] | None = None
    ) -> ContainerProcess:
        raise AssertionError("specialist_capabilities never runs containers")

    async def kill(self, name: str) -> None:
        raise AssertionError("specialist_capabilities never kills containers")

    async def image_size(self, reference: str) -> int | None:
        raise AssertionError("specialist_capabilities never inspects image sizes")

    async def pull(
        self,
        reference: str,
        *,
        platform: str | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        raise AssertionError("specialist_capabilities never pulls images")
