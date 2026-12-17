"""Specialist capabilities and effective allowlists (ADR-0020, ADR-0023, ADR-0024).

Given the effective config, the adapter registry and a `ContainerCli` (never running Docker in
tests), `specialist_capabilities` classifies every adapter on each specialist's allowlist as:

- *runnable*: native adapter ready to run, or container adapter whose pinned image is pulled;
- *pullable*: container adapter whose image `images.lock` pins, not pulled yet;
- *unavailable*: unpinned image, missing required key, incompatible egress, missing container
  CLI or a daemon that doesn't answer, or a pullable adapter the analyst declined this session.

From that classification, each specialist exposes its **effective allowlist** for a purpose:

- `AllowlistPurpose.PROPOSING`: runnable and pullable (pullable ones marked not pulled yet);
- `AllowlistPurpose.SESSION`: runnable plus analyst-approved pullables, minus ones declined;
- `AllowlistPurpose.OUTSIDE_SESSION`: runnable only (e.g. ``vante dev lead``).

A specialist is enabled when project config selects it (default: all built-in) and its
effective allowlist for proposing is non-empty; otherwise it is disabled with a reason.
"""

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from vante.adapters.base import RunnerError
from vante.adapters.registry import (
    EGRESS_FORWARDER,
    ContainerAdapter,
    RegisteredAdapter,
    Registry,
)
from vante.config import DIRECT, Config
from vante.container_runner import ContainerCli
from vante.egress import resolve_egress
from vante.keys import adapter_key
from vante.schema import EntityType
from vante.specialists.definition import (
    Specialist,
    UnknownSpecialistError,
    adapter_accepts,
    bundled_specialists,
)


class AdapterState(StrEnum):
    """Whether an adapter on a specialist's allowlist can run right now (ADR-0024)."""

    RUNNABLE = "runnable"
    PULLABLE = "pullable"
    """A container adapter whose image `images.lock` pins, not pulled yet."""
    UNAVAILABLE = "unavailable"
    """Can't run or be pulled under the current config and environment."""


class AllowlistPurpose(StrEnum):
    """What an effective allowlist is being computed for (ADR-0024)."""

    PROPOSING = "proposing"
    """Blackboard proposals and what the lead agent is told: runnable + pullable."""
    SESSION = "session"
    """Starting a lead inside a session: runnable + approved pullables - declined."""
    OUTSIDE_SESSION = "outside_session"
    """Starting a lead outside a session (e.g. ``vante dev lead``): runnable only."""


@dataclass(frozen=True, kw_only=True)
class AdapterCapability:
    """One adapter on a specialist's allowlist and its current availability."""

    name: str
    state: AdapterState
    reason: str | None = None
    """Why the adapter is unavailable; `None` when runnable or pullable."""
    accepts: frozenset[EntityType] = frozenset()
    """Entity types this adapter takes, from its manifest."""

    @property
    def runnable(self) -> bool:
        """Whether this adapter can start right now without pulling."""
        return self.state is AdapterState.RUNNABLE

    @property
    def pullable(self) -> bool:
        """Whether this adapter's image is pinned in `images.lock` but not pulled yet."""
        return self.state is AdapterState.PULLABLE


@dataclass(frozen=True, kw_only=True)
class SpecialistCapabilities:
    """A specialist's resolved status, adapter states and effective allowlists."""

    specialist: Specialist
    enabled: bool
    disabled_reason: str | None = None
    """Why the specialist is disabled; `None` when enabled."""
    adapters: tuple[AdapterCapability, ...]

    def effective_allowlist(
        self,
        purpose: AllowlistPurpose,
        *,
        approved: Collection[str] = (),
        declined: Collection[str] = (),
    ) -> tuple[AdapterCapability, ...]:
        """The adapters on this specialist's allowlist usable for `purpose`.

        Returns an empty tuple when the specialist is disabled.
        """
        if not self.enabled:
            return ()
        approved_set = frozenset(approved)
        declined_set = frozenset(declined)
        match purpose:
            case AllowlistPurpose.PROPOSING:
                return tuple(
                    adapter
                    for adapter in self.adapters
                    if adapter.state is AdapterState.RUNNABLE
                    or (adapter.state is AdapterState.PULLABLE and adapter.name not in declined_set)
                )
            case AllowlistPurpose.SESSION:
                return tuple(
                    adapter
                    for adapter in self.adapters
                    if adapter.state is AdapterState.RUNNABLE
                    or (
                        adapter.state is AdapterState.PULLABLE
                        and adapter.name in approved_set
                        and adapter.name not in declined_set
                    )
                )
            case AllowlistPurpose.OUTSIDE_SESSION:
                return tuple(
                    adapter for adapter in self.adapters if adapter.state is AdapterState.RUNNABLE
                )

    def effective_accepts(
        self,
        purpose: AllowlistPurpose = AllowlistPurpose.PROPOSING,
        *,
        approved: Collection[str] = (),
        declined: Collection[str] = (),
    ) -> frozenset[EntityType]:
        """Entity types this specialist accepts that at least one effective adapter takes
        (ADR-0023)."""
        covered: set[EntityType] = set()
        for adapter in self.effective_allowlist(purpose, approved=approved, declined=declined):
            covered.update(adapter.accepts)
        return self.specialist.accepts & covered


async def specialist_capabilities(
    config: Config,
    registry: Registry,
    cli: ContainerCli,
    *,
    specialists: Mapping[str, Specialist] | None = None,
    declined: Collection[str] = (),
) -> tuple[SpecialistCapabilities, ...]:
    """Compute capabilities for every specialist under `config`, `registry` and `cli`.

    `specialists` defaults to the built-in specialists validated against `registry`.
    `declined` names pullable adapters the analyst already declined to pull this session:
    they stay unavailable until their image is actually present locally (ADR-0020).
    Raises `UnknownSpecialistError` if `config.specialists` names an unknown specialist.
    """
    catalog = bundled_specialists(registry) if specialists is None else specialists
    selected = _selected_specialists(config, catalog)
    declined_set = frozenset(declined)
    checker = _AdapterChecker(config=config, registry=registry, cli=cli, declined=declined_set)

    results: list[SpecialistCapabilities] = []
    for name in sorted(catalog):
        specialist = catalog[name]
        adapter_caps = tuple([await checker.check(adapter) for adapter in specialist.adapters])
        if name not in selected:
            results.append(
                SpecialistCapabilities(
                    specialist=specialist,
                    enabled=False,
                    disabled_reason="not enabled in project config (specialists)",
                    adapters=adapter_caps,
                )
            )
            continue
        proposing = [
            adapter
            for adapter in adapter_caps
            if adapter.state in (AdapterState.RUNNABLE, AdapterState.PULLABLE)
        ]
        if proposing:
            results.append(
                SpecialistCapabilities(
                    specialist=specialist,
                    enabled=True,
                    disabled_reason=None,
                    adapters=adapter_caps,
                )
            )
        else:
            details = "; ".join(f"{a.name}: {a.reason}" for a in adapter_caps)
            results.append(
                SpecialistCapabilities(
                    specialist=specialist,
                    enabled=False,
                    disabled_reason=f"no available adapters ({details})",
                    adapters=adapter_caps,
                )
            )
    return tuple(results)


def _selected_specialists(config: Config, catalog: Mapping[str, Specialist]) -> frozenset[str]:
    if config.specialists is None:
        return frozenset(catalog)
    unknown = [name for name in config.specialists if name not in catalog]
    if unknown:
        known = ", ".join(sorted(catalog)) or "none"
        raise UnknownSpecialistError(
            f"no specialist named {unknown[0]!r}; known specialists: {known}"
        )
    return frozenset(config.specialists)


class _AdapterChecker:
    """Checks and caches each adapter's availability once per `specialist_capabilities` call."""

    def __init__(
        self,
        *,
        config: Config,
        registry: Registry,
        cli: ContainerCli,
        declined: frozenset[str],
    ) -> None:
        self._config = config
        self._registry = registry
        self._cli = cli
        self._declined = declined
        self._adapters: dict[str, AdapterCapability] = {}
        self._images: dict[str, bool] = {}
        self._runtime: _Runtime | None = None
        self._runtime_error: str | None = None

    async def check(self, name: str) -> AdapterCapability:
        cached = self._adapters.get(name)
        if cached is not None:
            return cached
        result = await self._classify(self._registry.get(name))
        self._adapters[name] = result
        return result

    async def _runtime_check(self) -> "_Runtime":
        """Ask the container daemon about itself, once: whether it answers, and if it's Podman.

        `image inspect` fails the same way for a missing image and a dead daemon, so no image
        check is trusted before the daemon has answered.
        """
        if self._runtime is None:
            self._runtime = await _ask_runtime(self._cli, self._config.container.cli)
            if self._runtime.error is not None:
                self._runtime_error = self._runtime.error
        return self._runtime

    async def _has_image(self, reference: str) -> bool | None:
        """Whether `reference` is present locally, or `None` when the container CLI failed."""
        if self._runtime_error is not None:
            return None
        if reference in self._images:
            return self._images[reference]
        try:
            present = await self._cli.has_image(reference)
        except RunnerError as error:
            self._runtime_error = str(error)
            return None
        self._images[reference] = present
        return present

    async def _classify(self, adapter: RegisteredAdapter) -> AdapterCapability:
        accepts = frozenset(adapter_accepts(adapter))
        egress = resolve_egress(self._config, adapter.name)
        reasons: list[str] = []

        if isinstance(adapter, ContainerAdapter):
            proxy_ok = adapter.manifest_file.proxy
            required_keys = adapter.manifest_file.required_keys
            image = None if adapter.manifest is None else adapter.manifest.image
            if image is None:
                reasons.append("images.lock pins no image for it")
        else:
            proxy_ok = adapter.manifest.proxy
            required_keys = adapter.manifest.required_keys
            image = None

        container = isinstance(adapter, ContainerAdapter)
        if egress.proxy is not None and not proxy_ok:
            reasons.append(
                f"can't run behind proxy egress profile {egress.profile}; "
                f'pin it to {DIRECT} in [egress.adapters] {adapter.name} = "{DIRECT}"'
            )
        elif container and egress.proxy is not None and egress.proxy.scheme == "https":
            # The egress forwarder relays TCP, so a tool checking an https:// proxy's
            # certificate would see the forwarder's address; `container_run` refuses it (ADR-0021).
            reasons.append(
                f"container adapters can't use the https:// proxy of egress profile "
                f"{egress.profile} yet; pin it to an http:// or socks5h:// profile, or to "
                f'{DIRECT}: [egress.adapters] {adapter.name} = "{DIRECT}"'
            )
        elif container and egress.proxy is not None and self._registry.egress_forwarder is None:
            reasons.append(
                f"images.lock pins no image for {EGRESS_FORWARDER}, needed for proxy egress "
                f"profile {egress.profile}"
            )

        missing_keys = [
            key for key in sorted(required_keys) if adapter_key(key, self._config) is None
        ]
        if missing_keys:
            noun = "key" if len(missing_keys) == 1 else "keys"
            reasons.append(f"missing required {noun}: {', '.join(missing_keys)}")

        if reasons:
            return AdapterCapability(
                name=adapter.name,
                state=AdapterState.UNAVAILABLE,
                reason="; ".join(reasons),
                accepts=accepts,
            )

        if not isinstance(adapter, ContainerAdapter) or image is None:
            return AdapterCapability(
                name=adapter.name,
                state=AdapterState.RUNNABLE,
                accepts=accepts,
            )

        runtime = await self._runtime_check()
        if runtime.error is not None:
            return AdapterCapability(
                name=adapter.name,
                state=AdapterState.UNAVAILABLE,
                reason=runtime.error,
                accepts=accepts,
            )
        if runtime.podman and egress.proxy is not None:
            # Podman's default network isn't `bridge` and the gateway options are Docker's, so
            # a proxied container run fails closed at setup (ADR-0021).
            return AdapterCapability(
                name=adapter.name,
                state=AdapterState.UNAVAILABLE,
                reason=(
                    "vante doesn't support proxied container runs on Podman yet; pin it to "
                    f'{DIRECT}: [egress.adapters] {adapter.name} = "{DIRECT}"'
                ),
                accepts=accepts,
            )

        if egress.proxy is not None and (forwarder := self._registry.egress_forwarder) is not None:
            forwarder_present = await self._has_image(forwarder.by_digest)
            if forwarder_present is None:
                return AdapterCapability(
                    name=adapter.name,
                    state=AdapterState.UNAVAILABLE,
                    reason=self._runtime_error,
                    accepts=accepts,
                )
            if not forwarder_present:
                return AdapterCapability(
                    name=adapter.name,
                    state=AdapterState.UNAVAILABLE,
                    reason=(
                        f"{EGRESS_FORWARDER} image isn't pulled; "
                        f"run `vante tools pull {EGRESS_FORWARDER}`"
                    ),
                    accepts=accepts,
                )

        present = await self._has_image(image.by_digest)
        if present is None:
            return AdapterCapability(
                name=adapter.name,
                state=AdapterState.UNAVAILABLE,
                reason=self._runtime_error,
                accepts=accepts,
            )
        if present:
            return AdapterCapability(
                name=adapter.name,
                state=AdapterState.RUNNABLE,
                accepts=accepts,
            )
        if adapter.name in self._declined:
            return AdapterCapability(
                name=adapter.name,
                state=AdapterState.UNAVAILABLE,
                reason="declined to pull this session",
                accepts=accepts,
            )
        return AdapterCapability(
            name=adapter.name,
            state=AdapterState.PULLABLE,
            accepts=accepts,
        )


@dataclass(frozen=True, kw_only=True)
class _Runtime:
    """What the container daemon said about itself."""

    error: str | None = None
    """Why container adapters can't run at all; `None` when the daemon answers."""
    podman: bool = False


async def _ask_runtime(cli: ContainerCli, binary: str) -> _Runtime:
    try:
        info = await cli.call(["info", "--format", "{{json .}}"])
    except RunnerError as error:
        return _Runtime(error=str(error))
    name = Path(binary).name
    if info.exit_status != 0:
        lines = info.stderr.strip().splitlines()
        detail = lines[-1].strip() if lines else f"exit status {info.exit_status}"
        return _Runtime(error=f"{name}'s daemon doesn't answer: {detail}")
    try:
        daemon = json.loads(info.stdout)
    except ValueError:
        daemon = None
    # Podman answers `info` with a `host` object, even behind a binary called `docker`.
    host = daemon.get("host") if isinstance(daemon, dict) else None
    return _Runtime(podman=name == "podman" or isinstance(host, dict))
