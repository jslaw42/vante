"""Specialist capabilities and effective allowlists (ADR-0020, ADR-0021, ADR-0023, ADR-0024).

Given an `AdapterEnvironment` (whose `ContainerCli` never runs Docker in tests),
`specialist_capabilities` classifies every adapter on each specialist's allowlist as:

- *runnable*: a native adapter, or a container adapter whose pinned image is pulled;
- *pullable*: a container adapter whose image `images.lock` pins, not pulled yet;
- *unavailable*: whatever would make `run_adapter` refuse it (an unpinned image, a missing
  required key, an egress it can't use, a proxy variable under ``direct`` egress, running as
  root, a missing container CLI or a daemon that doesn't answer), or a pullable adapter the
  analyst declined to pull this session.

Each specialist then has two **effective allowlists**:

- for proposing (`proposing_allowlist`): runnable and pullable adapters;
- for starting (`starting_allowlist`): runnable adapters, plus, in a session, the pullable ones
  the analyst agreed to pull. The session's pull decisions (`SessionPulls`) go in once, to
  `specialist_capabilities`; outside a session (``vante dev lead``) there are none.

A specialist is enabled exactly when its allowlist for proposing isn't empty; it is empty when
the `specialists` setting (default: every built-in) leaves the specialist out.
"""

from collections.abc import Mapping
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
from vante.container_runner import ContainerCli, ask_daemon, refuse_root
from vante.egress import Egress, EgressError, refuse_environment_proxy, resolve_egress
from vante.keys import adapter_key
from vante.schema import AdapterScope, EntityType
from vante.specialists.definition import (
    Specialist,
    UnknownSpecialistError,
    bundled_specialists,
)
from vante.tools import SettingSource

SPECIALISTS_KEY = "specialists"
"""The config key that selects the enabled specialists (ADR-0024)."""


class AdapterState(StrEnum):
    """Whether an adapter on a specialist's allowlist can run right now (ADR-0024)."""

    RUNNABLE = "runnable"
    PULLABLE = "pullable"
    """A container adapter whose image `images.lock` pins, not pulled yet."""
    UNAVAILABLE = "unavailable"
    """Can't run or be pulled under the current config and environment."""


@dataclass(frozen=True)
class AdapterEnvironment:
    """What decides whether an adapter can run here, apart from the analyst's pull decisions."""

    config: Config
    """The effective config."""
    registry: Registry
    cli: ContainerCli
    env: Mapping[str, str] | None = None
    """The process environment, whose proxy variables a ``direct`` run refuses (ADR-0021);
    `None` reads it."""
    uid: int | None = None
    """The user vante runs as, which mustn't be root for container runs; `None` is the current
    process's."""


@dataclass(frozen=True, kw_only=True)
class SessionPulls:
    """What the analyst decided this session about pulling pullable adapters (ADR-0020).

    The one way session state reaches capabilities: pass it to `specialist_capabilities`.
    """

    approved: frozenset[str] = frozenset()
    """Pullable adapters the analyst agreed to pull: on the allowlist for starting."""
    declined: frozenset[str] = frozenset()
    """Pullable adapters the analyst declined to pull: unavailable for the rest of the session."""

    def __post_init__(self) -> None:
        if both := sorted(self.approved & self.declined):
            raise ValueError(f"adapters both approved and declined to pull: {', '.join(both)}")


@dataclass(frozen=True, kw_only=True)
class AdapterCapability:
    """One adapter on a specialist's allowlist and its current availability."""

    name: str
    state: AdapterState
    reason: str | None = None
    """Why the adapter is unavailable; `None` when runnable or pullable."""
    accepts: frozenset[EntityType] = frozenset()
    """Entity types this adapter takes, from its manifest."""
    scope: AdapterScope = AdapterScope.PASSIVE
    """Whether the adapter only queries third parties, touches the subject's systems, or
    does either depending on the subject (`per-host`, ADR-0033)."""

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
    """A specialist's adapter states and effective allowlists, as `specialist_capabilities`
    computed them for one config, environment and session (ADR-0024)."""

    specialist: Specialist
    adapters: tuple[AdapterCapability, ...]
    """Every adapter on the specialist's allowlist, in definition order."""
    session: SessionPulls | None
    """The session's pull decisions, or `None` outside a session (e.g. ``vante dev lead``)."""
    deselected_by: str | None = None
    """The config source whose `specialists` setting leaves this specialist out; `None` when
    it is selected."""

    @property
    def proposing_allowlist(self) -> tuple[AdapterCapability, ...]:
        """The effective allowlist for proposing leads (the blackboard, and what the lead agent
        is told): runnable and pullable adapters, pullable ones marked by their state."""
        if self.deselected_by is not None:
            return ()
        return tuple(a for a in self.adapters if a.runnable or a.pullable)

    def proposal_adapters(self, *, allow_active: bool) -> tuple[AdapterCapability, ...]:
        """Classify permitted active work conservatively even if temporarily unavailable
        (ADR-0031). In passive investigations only runnable or pullable adapters can keep a
        subject in the proposal after active pairs are removed (ADR-0033).
        """
        return self.adapters if allow_active else self.proposing_allowlist

    @property
    def starting_allowlist(self) -> tuple[AdapterCapability, ...]:
        """The effective allowlist for starting a lead: runnable adapters, plus, in a session,
        the pullable ones the analyst agreed to pull (still pullable until they are pulled)."""
        approved = frozenset() if self.session is None else self.session.approved
        return tuple(a for a in self.proposing_allowlist if a.runnable or a.name in approved)

    @property
    def enabled(self) -> bool:
        """Whether the specialist is enabled: its allowlist for proposing isn't empty."""
        return bool(self.proposing_allowlist)

    @property
    def disabled_reason(self) -> str | None:
        """Why the specialist is disabled; `None` when enabled."""
        if self.deselected_by is not None:
            return f"not selected by specialists in {self.deselected_by}"
        if self.enabled:
            return None
        details = "; ".join(f"{a.name}: {a.reason}" for a in self.adapters)
        return f"no runnable or pullable adapters ({details})"

    @property
    def effective_accepts(self) -> frozenset[EntityType]:
        """Entity types this specialist accepts that an adapter on its allowlist for proposing
        takes (ADR-0023): what the blackboard proposes it for."""
        covered = frozenset().union(*(a.accepts for a in self.proposing_allowlist))
        return self.specialist.accepts & covered

    @property
    def scope(self) -> AdapterScope:
        """The widest scope of any adapter on its whole allowlist, whether or not it can run
        now, for describing the specialist. A lead's own scope depends on its subjects too
        (`vante.lead_scope`, ADR-0033)."""
        return AdapterScope.widest(a.scope for a in self.adapters)


def allowlist_manifests(
    specialist: Specialist, registry: Registry
) -> tuple[RegisteredAdapter, ...]:
    """Every adapter on `specialist`'s allowlist as `registry` describes it, to classify a
    lead from the manifests alone: no availability is checked, so no container CLI runs."""
    return tuple(registry.get(name) for name in specialist.adapters)


async def specialist_capabilities(
    environment: AdapterEnvironment,
    *,
    specialists: Mapping[str, Specialist] | None = None,
    session: SessionPulls | None = None,
    source: SettingSource | None = None,
) -> tuple[SpecialistCapabilities, ...]:
    """Compute capabilities for every specialist in `environment`.

    `specialists` defaults to the built-in specialists validated against its registry.
    `session` is the session's pull decisions, or `None` outside a session: a declined adapter
    stays unavailable until its image is actually present locally (ADR-0020). `source` says
    which config layer sets a key, to name it in reasons and errors.

    The result is a snapshot: images get pulled and removed, and daemons stop. Callers that
    start leads (the dispatcher) call this again before every lead start, since ADR-0020
    checks the images again before every lead.

    Raises `UnknownSpecialistError` if the config's `specialists` names an unknown specialist.
    """
    catalog = bundled_specialists(environment.registry) if specialists is None else specialists
    where = _specialists_source(source)
    selected = _selected_specialists(environment.config, catalog, where)
    checker = _AdapterChecker(environment, session)
    return tuple(
        [
            SpecialistCapabilities(
                specialist=catalog[name],
                adapters=tuple([await checker.check(a) for a in catalog[name].adapters]),
                session=session,
                deselected_by=None if name in selected else where,
            )
            for name in sorted(catalog)
        ]
    )


def _specialists_source(source: SettingSource | None) -> str:
    found = None if source is None else source(SPECIALISTS_KEY)
    return "the config" if found is None else found


def _selected_specialists(
    config: Config, catalog: Mapping[str, Specialist], where: str
) -> frozenset[str]:
    if config.specialists is None:
        return frozenset(catalog)
    unknown = [name for name in config.specialists if name not in catalog]
    if unknown:
        noun = "specialist" if len(unknown) == 1 else "specialists"
        named = ", ".join(repr(name) for name in unknown)
        known = ", ".join(sorted(catalog)) or "none"
        raise UnknownSpecialistError(
            f"{SPECIALISTS_KEY} in {where} names unknown {noun} {named}; known specialists: {known}"
        )
    return frozenset(config.specialists)


class _AdapterChecker:
    """Checks and caches each adapter's availability once per `specialist_capabilities` call."""

    def __init__(self, environment: AdapterEnvironment, session: SessionPulls | None) -> None:
        self._config = environment.config
        self._registry = environment.registry
        self._cli = environment.cli
        self._env = environment.env
        self._uid = environment.uid
        self._declined = frozenset() if session is None else session.declined
        self._adapters: dict[str, AdapterCapability] = {}
        self._images: dict[str, bool] = {}
        self._runtime: _Runtime | None = None
        self._runtime_error: str | None = None

    async def check(self, name: str) -> AdapterCapability:
        cached = self._adapters.get(name)
        if cached is not None:
            return cached
        adapter = self._registry.get(name)
        state, reason = await self._state(adapter)
        result = AdapterCapability(
            name=name,
            state=state,
            reason=reason,
            accepts=frozenset(adapter.accepts),
            scope=adapter.scope,
        )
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

    async def _state(self, adapter: RegisteredAdapter) -> tuple[AdapterState, str | None]:
        """The adapter's state, and why it is unavailable (`None` unless it is)."""
        egress = resolve_egress(self._config, adapter.name, network=adapter.network)
        reasons = self._refusals(adapter, egress)
        image = None
        if isinstance(adapter, ContainerAdapter):
            image = None if adapter.manifest is None else adapter.manifest.image
            if image is None:
                reasons.insert(0, "images.lock pins no image for it")
        if reasons:
            return AdapterState.UNAVAILABLE, "; ".join(reasons)
        if image is None:  # a native adapter: it runs inside vante
            return AdapterState.RUNNABLE, None
        reason = await self._container_refusal(adapter.name, egress)
        if reason is not None:
            return AdapterState.UNAVAILABLE, reason
        present = await self._has_image(image.by_digest)
        if present is None:
            return AdapterState.UNAVAILABLE, self._runtime_error
        if present:
            return AdapterState.RUNNABLE, None
        if adapter.name in self._declined:
            return AdapterState.UNAVAILABLE, "the analyst declined to pull it this session"
        return AdapterState.PULLABLE, None

    def _refusals(self, adapter: RegisteredAdapter, egress: Egress) -> list[str]:
        """Why the config and environment refuse a run of `adapter`, without asking the daemon."""
        reasons: list[str] = []
        container = isinstance(adapter, ContainerAdapter)
        if isinstance(adapter, ContainerAdapter):
            manifest = adapter.manifest_file
            try:
                refuse_root(adapter.name, self._uid)
            except RunnerError as error:
                reasons.append(str(error))
        else:
            manifest = adapter.manifest
            if (refusal := adapter.config_refusal(self._config)) is not None:
                reasons.append(refusal)

        if egress.proxy is not None and not manifest.proxy:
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
        try:
            refuse_environment_proxy(egress, self._env)
        except EgressError as error:
            reasons.append(str(error))

        missing_keys = [
            key for key in sorted(manifest.required_keys) if adapter_key(key, self._config) is None
        ]
        if missing_keys:
            noun = "key" if len(missing_keys) == 1 else "keys"
            reasons.append(f"missing required {noun}: {', '.join(missing_keys)}")
        return reasons

    async def _container_refusal(self, name: str, egress: Egress) -> str | None:
        """Why the container daemon can't run the container adapter `name` under `egress`."""
        forwarder = self._registry.egress_forwarder
        if egress.proxy is not None and forwarder is None:
            return (
                f"images.lock pins no image for {EGRESS_FORWARDER}, needed for proxy egress "
                f"profile {egress.profile}"
            )
        runtime = await self._runtime_check()
        if runtime.error is not None:
            return runtime.error
        if egress.proxy is None or forwarder is None:
            return None
        if runtime.podman:
            # Podman's default network isn't `bridge` and the gateway options are Docker's, so
            # a proxied container run fails closed at setup (ADR-0021).
            return (
                "vante doesn't support proxied container runs on Podman yet; pin it to "
                f'{DIRECT}: [egress.adapters] {name} = "{DIRECT}"'
            )
        present = await self._has_image(forwarder.by_digest)
        if present is None:
            return self._runtime_error
        if not present:
            return (
                f"{EGRESS_FORWARDER} image isn't pulled; run `vante tools pull {EGRESS_FORWARDER}`"
            )
        return None


@dataclass(frozen=True, kw_only=True)
class _Runtime:
    """What the container daemon said about itself."""

    error: str | None = None
    """Why container adapters can't run at all; `None` when the daemon answers."""
    podman: bool = False


async def _ask_runtime(cli: ContainerCli, binary: str) -> _Runtime:
    try:
        answer = await ask_daemon(cli, binary)
    except RunnerError as error:
        return _Runtime(error=str(error))
    if answer.down is not None:
        return _Runtime(error=f"{Path(binary).name}'s daemon doesn't answer: {answer.down}")
    return _Runtime(podman=answer.podman)
