"""`vante doctor`: what can run here, and why not (design §5, ADR-0020, ADR-0021, ADR-0024).

`diagnose` checks the container runtime, whether the project can be mounted, the pinned
images, every egress profile, the stale leftovers of earlier runs, where each LLM provider's
key comes from (never the key), each adapter, and every specialist's capabilities under the
effective config (including which specialists are disabled and why). It never pulls an image
and never talks to a registry; under a proxy profile it sends nothing direct.
"""

import asyncio
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

import httpcore2

from vante.adapters.base import RunnerError
from vante.adapters.images import PinnedImage
from vante.adapters.registry import (
    EGRESS_FORWARDER,
    ContainerAdapter,
    NativeAdapter,
    RegisteredAdapter,
    Registry,
)
from vante.approvals import ApprovalError, Clearance, ProviderGate, trusted_providers
from vante.config import DIRECT, Config, ModelRole, define_provider_advice, lead_model_advice
from vante.container_runner import (
    Completed,
    ContainerCli,
    ContainerProcess,
    LeftoverState,
    ask_daemon,
    check_egress_path,
    check_mount,
    leftover_run_directories,
    remove_stale,
)
from vante.egress import (
    Egress,
    EgressError,
    check_reachable,
    refuse_environment_proxy,
    refuse_unproxyable,
    resolve_egress,
    resolve_llm_egress,
    shown_proxy,
)
from vante.keys import (
    KEYRING_SERVICE,
    IgnoredVariable,
    adapter_key,
    configured_providers,
    ignored_variables_in,
    keyring_account,
    provider_key_advice,
    provider_key_source,
)
from vante.llm_transport import ProbeResult, ProbeStatus, probe_provider
from vante.providers import transport_description
from vante.redaction import redact_url
from vante.specialists import (
    AdapterEnvironment,
    AdapterState,
    Specialist,
    SpecialistCapabilities,
    specialist_capabilities,
)
from vante.tools import SettingSource

_CLEANUP_DEADLINE = 30.0
"""Seconds listing and removing stale leftovers may take."""
_LOCAL_ENDPOINTS = ("unix://", "npipe://")
"""Docker endpoints on this machine; anything else (`tcp://`, `ssh://`) is a remote daemon."""


class Status(StrEnum):
    """How one check went."""

    OK = "ok"
    WARNING = "warning"
    """Worth knowing, but it stops nothing that is selected from running."""
    FAILED = "failed"
    """Something selected can't run because of it."""
    SKIPPED = "skipped"


@dataclass(frozen=True, kw_only=True)
class Check:
    """One thing `vante doctor` checked."""

    name: str
    status: Status
    detail: str


@dataclass(frozen=True, kw_only=True)
class Report:
    """Everything `vante doctor` found, section by section."""

    runtime: tuple[Check, ...]
    project: tuple[Check, ...]
    images: tuple[Check, ...]
    egress: tuple[Check, ...]
    leftovers: tuple[Check, ...]
    llm: tuple[Check, ...]
    adapters: tuple[Check, ...]
    specialists: tuple[Check, ...] = ()
    llm_connection: tuple[Check, ...] = ()
    """What probing each provider in use found; empty unless asked for (``--test-llm``)."""

    @property
    def ok(self) -> bool:
        """Whether everything selected can run."""
        return all(
            check.status is not Status.FAILED
            for check in (
                *self.runtime,
                *self.project,
                *self.images,
                *self.egress,
                *self.leftovers,
                *self.llm,
                *self.llm_connection,
                *self.adapters,
                *self.specialists,
            )
        )


async def diagnose(
    registry: Registry,
    cli: ContainerCli,
    config: Config,
    *,
    project: Path | None,
    network: httpcore2.AsyncNetworkBackend | None = None,
    env: Mapping[str, str] | None = None,
    specialists: Mapping[str, Specialist] | None = None,
    source: SettingSource | None = None,
    test_llm: bool = False,
) -> Report:
    """Check what can run here under `config`, and remove the stale leftovers of earlier runs.

    `project` is the project whose mounting is checked, `None` outside one. `network` is the
    network proxies are checked over, and `env` the process environment; both are the real
    ones when `None`, and tests pass fakes. `specialists` defaults to the built-in specialists
    validated against `registry`; `source` names the config layer that set a key, for messages.

    Nothing here talks to an LLM provider unless `test_llm` is set: then each defined provider
    the roles use gets one `probe_provider` request, a GET of its models list (ADR-0028).
    """
    runtime = await check_runtime(cli, Path(config.container.cli).name)
    egress = {
        adapter.name: resolve_egress(config, adapter.name, network=adapter.network)
        for adapter in registry
    }
    proxied = any(
        isinstance(adapter, ContainerAdapter) and egress[adapter.name].proxy is not None
        for adapter in registry
    )
    if runtime.usable:
        images = tuple(
            [
                await _image_check(cli, name, image, needed=name != EGRESS_FORWARDER or proxied)
                for name, image in sorted(registry.images.items())
            ]
        )
    else:
        images = tuple(
            Check(name=name, status=Status.SKIPPED, detail="not checked: no container runtime")
            for name in sorted(registry.images)
        )
    present = {check.name: check.status is Status.OK for check in images}
    leftovers = await _leftovers(cli, project, runtime_usable=runtime.usable)
    mount = await _mount_check(cli, config, project, runtime, registry, present)
    selected = {config.egress.profile, *config.egress.adapters.values()}
    llm_proxied = _llm_egress_used(config)
    used = {
        egress[adapter.name].profile
        for adapter in registry
        if adapter.network
        and not (isinstance(adapter, NativeAdapter) and adapter.config_refusal(config) is not None)
    } | ({config.llm.egress} if llm_proxied else set())
    used_by_containers = {
        egress[adapter.name].profile
        for adapter in registry
        if isinstance(adapter, ContainerAdapter)
    }
    profiles = [
        await _profile(
            name,
            config,
            selected=name in selected,
            used=name in used,
            used_by_containers=name in used_by_containers,
            env=env,
            network=network,
            cli=cli,
            runtime=runtime,
            forwarder=registry.egress_forwarder,
        )
        for name in [DIRECT, *sorted(config.egress.profiles)]
    ]
    found = _Found(
        config=config,
        runtime=runtime,
        present=present,
        mount=mount,
        profiles={profile.name: profile for profile in profiles},
    )
    adapters = tuple(found.adapter(adapter, egress[adapter.name]) for adapter in registry)
    present_by_digest = (
        {image.by_digest: present[name] for name, image in registry.images.items()}
        if runtime.usable
        else {}
    )
    capabilities = await specialist_capabilities(
        AdapterEnvironment(config, registry, _CheckedCli(cli, runtime, present_by_digest), env=env),
        specialists=specialists,
        source=source,
    )
    return Report(
        runtime=runtime.checks,
        project=(mount,),
        images=images,
        egress=tuple(profile.check for profile in profiles),
        leftovers=leftovers,
        llm=(
            _llm_egress(found) if llm_proxied else _llm_egress_unused(config),
            *model_checks(config, source),
            *(provider_check(alias, config, env) for alias in configured_providers(config)),
            *ignored_variables(env),
        ),
        adapters=adapters,
        specialists=tuple(_specialist_check(cap) for cap in capabilities),
        llm_connection=tuple(
            _connection_check(alias, config, project)
            for alias in configured_providers(config)
            if test_llm and alias in config.providers
        ),
    )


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


class _CheckedCli:
    """Read-only `ContainerCli` backed by what `diagnose` already checked.

    `specialist_capabilities` reads daemon reachability and image presence through this so
    `diagnose` makes no duplicate `info` or `image inspect` calls and never contacts a remote
    Docker daemon.
    """

    def __init__(
        self,
        cli: ContainerCli,
        runtime: "Runtime",
        present_by_digest: Mapping[str, bool],
    ) -> None:
        self._cli = cli
        self._runtime = runtime
        self._present = present_by_digest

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


def _llm_egress_used(config: Config) -> bool:
    """Whether LLM requests may take ``llm.egress``: unless every provider the roles use is
    defined and on the loopback, which is reached directly (ADR-0028)."""
    used = [config.providers.get(alias) for alias in configured_providers(config)]
    return not used or any(provider is None or not provider.is_loopback for provider in used)


def _llm_egress_unused(config: Config) -> Check:
    return Check(
        name="egress",
        status=Status.SKIPPED,
        detail=f"{config.llm.egress}: not used; every provider in use is on this machine and is "
        "reached directly",
    )


def _llm_egress(found: "_Found") -> Check:
    """Whether the configured LLM egress profile can be used from the host."""
    try:
        route = resolve_llm_egress(found.config)
    except EgressError as error:
        return Check(name="egress", status=Status.FAILED, detail=str(error))
    profile = found.profiles[route.profile]
    if profile.host_error is not None:
        return Check(
            name="egress", status=Status.FAILED, detail=f"{profile.name}: {profile.host_error}"
        )
    if profile.shown is None:
        return Check(name="egress", status=Status.OK, detail=f"{profile.name}: no proxy")
    return Check(
        name="egress",
        status=Status.OK,
        detail=f"{profile.name}: {profile.shown} is reachable from the host",
    )


@dataclass(frozen=True, kw_only=True)
class _Found:
    """What the checks found that decides whether an adapter can run."""

    config: Config
    runtime: "Runtime"
    present: Mapping[str, bool]
    mount: Check
    profiles: Mapping[str, "_Profile"]

    def adapter(self, adapter: RegisteredAdapter, egress: Egress) -> Check:
        """Whether `adapter` can run under `egress`, and if not, every reason why not."""
        reasons = []
        if isinstance(adapter, ContainerAdapter):
            reasons += self._container(adapter)
            required = adapter.manifest_file.required_keys
        else:
            if (refusal := adapter.config_refusal(self.config)) is not None:
                # A warning: an analyst who never set an adapter up isn't missing anything else.
                return Check(
                    name=adapter.name, status=Status.WARNING, detail=f"can't run: {refusal}"
                )
            required = adapter.manifest.required_keys
        if egress.network:
            reasons += self._egress(adapter, egress)
        reasons += [
            _missing_key(key) for key in sorted(required) if adapter_key(key, self.config) is None
        ]
        pin = self.config.egress.adapters.get(adapter.name)
        if not egress.network:  # no profile or pin concerns it
            route = " without network"
        else:
            route = "" if pin is None else f", pinned to {pin}"
        if not reasons:
            return Check(name=adapter.name, status=Status.OK, detail=f"can run{route}")
        return Check(
            name=adapter.name,
            status=Status.FAILED,
            detail=f"can't run{route}: {'; '.join(reasons)}",
        )

    def _egress(self, adapter: RegisteredAdapter, egress: Egress) -> list[str]:
        """Why `adapter` can't use `egress`, a profile it sends traffic through."""
        reasons = []
        profile = self.profiles[egress.profile]
        if adapter.manifest is not None:
            try:
                refuse_unproxyable(egress, adapter.name, proxy=adapter.manifest.proxy)
            except EgressError as error:
                reasons.append(str(error))
        if profile.host_error is not None:
            reasons.append(f"its egress profile {profile.name} can't be used (see Egress profiles)")
        elif isinstance(adapter, ContainerAdapter) and profile.container_error is not None:
            reasons.append(
                f"its egress profile {profile.name} can't be used from a container "
                "(see Egress profiles)"
            )
        return reasons

    def _container(self, adapter: ContainerAdapter) -> list[str]:
        if adapter.manifest is None:
            return ["images.lock pins no image for it"]
        if not self.runtime.usable:
            return [f"the container CLI {self.runtime.binary} isn't usable"]
        reasons = []
        if not self.present[adapter.name]:
            reasons.append(f"its image isn't pulled; run `vante tools pull {adapter.name}`")
        if self.mount.status is Status.FAILED:
            reasons.append("the project mount check failed (see Project)")
        return reasons


@dataclass(frozen=True, kw_only=True)
class _Profile:
    """What `vante doctor` found out about one egress profile."""

    name: str
    selected: bool
    """Whether the config names it, as the selected profile or in an egress pin."""
    used: bool = False
    """Whether some adapter or the LLM runs under it: only then can its failure stop anything."""
    used_by_containers: bool = False
    """Whether some container adapter runs under it, through the egress forwarder."""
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
        prefix = "selected; " if self.selected else ""
        failed = Status.FAILED if self.used else Status.WARNING
        if self.host_error is not None:
            return Check(name=self.name, status=failed, detail=prefix + self.host_error)
        failed = Status.FAILED if self.used_by_containers else Status.WARNING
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


async def _profile(
    name: str,
    config: Config,
    *,
    selected: bool,
    used: bool,
    used_by_containers: bool,
    env: Mapping[str, str] | None,
    network: httpcore2.AsyncNetworkBackend | None,
    cli: ContainerCli,
    runtime: "Runtime",
    forwarder: PinnedImage | None,
) -> _Profile:
    """Check `name` from the host and, for a proxy profile, through the egress forwarder."""
    found = _Profile(name=name, selected=selected, used=used, used_by_containers=used_by_containers)
    if name == DIRECT:
        try:
            refuse_environment_proxy(Egress(profile=DIRECT), env)
        except EgressError as error:
            return replace(found, host_error=str(error))
        return found
    egress = Egress(profile=name, proxy=config.egress.profiles[name].url)
    found = replace(found, shown=shown_proxy(egress))
    try:
        await check_reachable(egress, network)
    except EgressError as error:
        return replace(found, host_error=str(error))
    if not runtime.usable:
        return replace(found, not_checked="no container runtime")
    if runtime.podman:
        return replace(
            found, container_error="vante doesn't support proxied container runs on Podman yet"
        )
    try:
        await check_egress_path(cli, config, egress, forwarder)
    except RunnerError as error:
        # The runner's messages already hide the proxy's credentials: redacting them again
        # would garble them wherever a short password happens to appear.
        return replace(found, container_error=str(error))
    return found


_LEFTOVERS = {
    LeftoverState.REMOVED: (Status.OK, "removed: its lease ran out"),
    LeftoverState.NOT_REMOVED: (
        Status.WARNING,
        "its lease ran out, but vante couldn't remove it; the next run tries again",
    ),
    LeftoverState.UNLEASED: (
        Status.WARNING,
        "left alone: it has no lease vante can read, so another vante may still be using it; "
        "remove it yourself if none is running",
    ),
    LeftoverState.LIVE: (
        Status.OK,
        "left alone: its lease hasn't run out, so a run may still use it",
    ),
}


_LEFTOVER_RUN_DIR_DETAIL = (
    "left alone under artifacts/.runs: a live run may still use it, or a killed run left "
    "it behind; the next writing command removes it"
)


async def _leftovers(
    cli: ContainerCli, project: Path | None, *, runtime_usable: bool
) -> tuple[Check, ...]:
    """Remove stale container/network leftovers and report leftover run directories read-only."""
    checks: list[Check] = []
    if runtime_usable:
        try:
            async with asyncio.timeout(_CLEANUP_DEADLINE):
                found = await remove_stale(cli)
        except TimeoutError:
            checks.append(
                Check(
                    name="leftovers",
                    status=Status.WARNING,
                    detail=f"not checked: listing them took longer than {_CLEANUP_DEADLINE:g} s",
                )
            )
        except RunnerError as error:
            checks.append(
                Check(name="leftovers", status=Status.WARNING, detail=f"not checked: {error}")
            )
        else:
            checks.extend(
                Check(name=f"{leftover.kind} {leftover.name}", status=status, detail=detail)
                for leftover in found
                for status, detail in [_LEFTOVERS[leftover.state]]
            )
    if project is not None:
        checks.extend(await asyncio.to_thread(_run_directory_leftovers, project))
    if not checks and runtime_usable:
        return (Check(name="leftovers", status=Status.OK, detail="none"),)
    return tuple(checks)


def _run_directory_leftovers(project: Path) -> list[Check]:
    """Read-only checks for leftover entries under `<project>/artifacts/.runs/`."""
    try:
        names = leftover_run_directories(project)
    except OSError as error:
        return [
            Check(name="run directories", status=Status.WARNING, detail=f"not checked: {error}")
        ]
    return [
        Check(name=f"run directory {name}", status=Status.WARNING, detail=_LEFTOVER_RUN_DIR_DETAIL)
        for name in names
    ]


async def _mount_check(
    cli: ContainerCli,
    config: Config,
    project: Path | None,
    runtime: "Runtime",
    registry: Registry,
    present: Mapping[str, bool],
) -> Check:
    """Whether the runtime can mount the project, checked with a pinned image that is present,
    the egress forwarder's if it is."""
    if project is None:
        return Check(name="mount", status=Status.SKIPPED, detail="not checked: not in a project")
    name = str(project)
    if not runtime.usable:
        return Check(name=name, status=Status.SKIPPED, detail="not checked: no container runtime")
    candidates = sorted(present, key=lambda image: (image != EGRESS_FORWARDER, image))
    image = next((registry.images[c] for c in candidates if present[c]), None)
    if image is None:
        return Check(
            name=name,
            status=Status.SKIPPED,
            detail="not checked: no pinned image is present to check it with",
        )
    try:
        await check_mount(cli, config, project, image)
    except RunnerError as error:
        return Check(name=name, status=Status.FAILED, detail=str(error))
    return Check(name=name, status=Status.OK, detail="the container runtime can mount it")


@dataclass(frozen=True, kw_only=True)
class Runtime:
    """What `check_runtime` found out about the container CLI."""

    binary: str
    podman: bool = False
    checks: tuple[Check, ...]
    error: str | None = None
    """Why container adapters can't run through this runtime; `None` when usable."""

    @property
    def usable(self) -> bool:
        """Whether vante can run containers through it: no check failed."""
        return all(check.status is not Status.FAILED for check in self.checks)


async def check_runtime(cli: ContainerCli, binary: str) -> Runtime:
    """The container CLI `binary`: on PATH, its daemon answering, and a setup vante supports.

    `vante doctor` and `vante setup` both show these checks, so the advice is the same.
    """

    def failed(detail: str, *, error: str | None = None) -> Runtime:
        return Runtime(
            binary=binary,
            checks=(Check(name=binary, status=Status.FAILED, detail=detail),),
            error=detail if error is None else error,
        )

    context = None
    if binary != "podman":
        # The context first: a remote daemon is never contacted, not even by `info`.
        try:
            context = await _context(cli)
        except RunnerError as error:
            return failed(str(error))
        if context.status is Status.FAILED:
            skipped = Check(
                name=binary,
                status=Status.SKIPPED,
                detail="found; its daemon wasn't asked, since vante doesn't use a remote one",
            )
            return Runtime(binary=binary, checks=(skipped, context), error=context.detail)
    try:
        answer = await ask_daemon(cli, binary)
    except RunnerError as error:
        return failed(str(error))
    if answer.down is not None:
        return failed(
            f"found, but its daemon doesn't answer: {answer.down}",
            error=f"{binary}'s daemon doesn't answer: {answer.down}",
        )
    daemon = answer.info
    if answer.podman:
        version = daemon.get("version")
        number = version.get("Version") if isinstance(version, dict) else None
        detail = (
            f"Podman {number or '(unknown version)'}, whose daemon answers; vante supports it "
            "for direct runs, but not yet for proxied container runs"
        )
        return Runtime(
            binary=binary,
            podman=True,
            checks=(Check(name=binary, status=Status.WARNING, detail=detail),),
        )
    system = daemon.get("OperatingSystem") or "unknown system"
    version = daemon.get("ServerVersion") or "unknown"
    checks = [
        Check(
            name=binary,
            status=Status.OK,
            detail=f"found; the daemon answers ({system}, version {version})",
        ),
        context if context is not None else await _context(cli),
    ]
    rootless = any("name=rootless" in str(option) for option in daemon.get("SecurityOptions") or [])
    checks.append(
        Check(
            name="rootless",
            status=Status.FAILED,
            detail="yes: vante doesn't support rootless Docker yet",
        )
        if rootless
        else Check(name="rootless", status=Status.OK, detail="no")
    )
    return Runtime(
        binary=binary,
        checks=tuple(checks),
        error="vante doesn't support rootless Docker yet" if rootless else None,
    )


async def _context(cli: ContainerCli) -> Check:
    """Whether the current Docker context (`DOCKER_HOST` included) is a local socket."""
    inspected = await cli.call(["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    host = inspected.stdout.strip()
    if inspected.exit_status != 0 or not host:
        error = inspected.reason
        return Check(
            name="context",
            status=Status.WARNING,
            detail=f"vante couldn't tell whether it is local: {error}",
        )
    if host.startswith(_LOCAL_ENDPOINTS):
        return Check(name="context", status=Status.OK, detail=f"local ({host})")
    return Check(
        name="context",
        status=Status.FAILED,
        detail=f"remote ({redact_url(host)}): vante doesn't support remote Docker contexts yet",
    )


async def _image_check(cli: ContainerCli, name: str, image: PinnedImage, *, needed: bool) -> Check:
    """Whether the pinned image is present by its digest; `needed` says whether anything
    selected needs it.

    vante only ever uses an image by its digest, so the only way to have it "with another
    digest" is the pin's tag naming another image locally: pulled by tag after the tag moved,
    or built locally. Neither is the pinned image, so vante can't run it.
    """
    if await cli.has_image(image.by_digest):
        return Check(name=name, status=Status.OK, detail="present")
    tag = f"{image.repository}:{image.tag}"
    if await cli.has_image(tag):
        problem = f"digest mismatch: {tag} is present, but not as the pinned {image.digest}"
    else:
        problem = "missing"
    pull = f"run `vante tools pull {name}`"
    if needed:
        return Check(name=name, status=Status.FAILED, detail=f"{problem}; {pull}")
    return Check(
        name=name,
        status=Status.WARNING,
        detail=f"{problem}; only proxied container runs need it; {pull}",
    )


def ignored_variables(env: Mapping[str, str] | None = None) -> tuple[Check, ...]:
    """A warning for each OpenAI SDK or LangChain variable that is set, since vante ignores it."""
    replacements = {
        IgnoredVariable.KEY: "a provider's key comes only from VANTE_PROVIDERS__<NAME>__API_KEY, "
        "the global config or the OS keychain",
        IgnoredVariable.ENDPOINT: "LLM calls go only to each provider's base_url",
        IgnoredVariable.PROXY: "LLM calls to a remote provider go out through the egress "
        "profile llm.egress names in the global config",
        IgnoredVariable.ROUTING: "vante sends no organization, project or extra headers",
    }
    ignored = ignored_variables_in(os.environ if env is None else env)
    return tuple(
        Check(
            name=variable,
            status=Status.WARNING,
            detail=f"is set, but vante ignores it: {replacements[kind]}",
        )
        for variable, kind in ignored.items()
    )


def model_checks(config: Config, source: SettingSource | None = None) -> tuple[Check, ...]:
    """The effective model of each role and the config layer that sets it, offline.

    A missing ``lead`` is a warning, not a failure: commands that run no LLM work without one,
    and only sessions need it. `source` names the layer that sets a key, if given.
    """
    lead = config.models.lead
    if lead is None:
        detail = "no lead model is configured, so sessions can't start; " + lead_model_advice()
        return (Check(name="models.lead", status=Status.WARNING, detail=detail),)
    checks = []
    for role in ModelRole:
        explicit = config.models.explicit(role)
        if explicit is None:
            detail = f"{lead}, the lead model"
        else:
            layer = None if source is None else source(f"models.{role.value}")
            detail = explicit if layer is None else f"{explicit}, from {layer}"
        checks.append(Check(name=f"models.{role.value}", status=Status.OK, detail=detail))
    return tuple(checks)


_PROBE_STATUSES = {
    ProbeStatus.CONNECTED: Status.OK,
    ProbeStatus.INCONCLUSIVE: Status.WARNING,
    ProbeStatus.AUTH_REJECTED: Status.FAILED,
    ProbeStatus.UNREACHABLE: Status.FAILED,
    ProbeStatus.REFUSED: Status.FAILED,
}


def _connection_check(alias: str, config: Config, project: Path | None) -> Check:
    """Probe `alias` only when it may receive requests: a trusted provider, or one approved
    for `project`. Doctor never asks, so it reports any other provider instead of probing it
    (ADR-0028)."""
    endpoint = config.providers[alias].base_url
    trusted = trusted_providers(config)
    try:
        cleared = (alias, endpoint) in trusted or (
            project is not None
            and ProviderGate(project, trusted=trusted).clearance(alias, endpoint)
            is Clearance.APPROVED
        )
    except ApprovalError as error:
        return Check(name=alias, status=Status.WARNING, detail=f"not probed: {error}")
    if not cleared:
        return Check(
            name=alias,
            status=Status.WARNING,
            detail="not probed: needs approval for this project; run `vante providers approve "
            f"{alias}` first",
        )
    return probe_check(alias, probe_provider(alias, config))


def probe_check(alias: str, result: ProbeResult) -> Check:
    """What probing `alias` found, without claiming more than HTTP connectivity."""
    detail = result.detail
    if result.status is ProbeStatus.CONNECTED:
        detail += (
            ": the endpoint is reachable over HTTP; that doesn't show that a model is available "
            "or supports tool calling"
        )
    return Check(name=alias, status=_PROBE_STATUSES[result.status], detail=detail)


def provider_check(alias: str, config: Config, env: Mapping[str, str] | None = None) -> Check:
    """Whether provider `alias` is defined and has the key it needs, its endpoint and how its
    requests travel, offline; never the key.

    A missing key is a warning, not a failure: adapters and the ``dev`` commands run without
    one, and only sessions need it.
    """
    provider = config.providers.get(alias)
    if provider is None:
        return Check(
            name=alias,
            status=Status.WARNING,
            detail=f"no provider is named {alias}, so sessions can't start; "
            + define_provider_advice(alias),
        )
    auth = "without authentication"
    if provider.auth:
        source = provider_key_source(alias, config, env=env)
        if source is None:
            return Check(
                name=alias,
                status=Status.WARNING,
                detail="no key is configured, so sessions can't start; "
                + provider_key_advice(alias),
            )
        auth = f"key from {source}"
    streaming = "" if provider.streaming else "; streaming off"
    detail = f"{provider.base_url}, {transport_description(provider, config)}; {auth}{streaming}"
    return Check(name=alias, status=Status.OK, detail=detail)


def _missing_key(name: str) -> str:
    return (
        f"it needs the {name} key; set [keys] {name} in the global config or "
        f"VANTE_KEYS__{name.upper()}, or store it in the OS keychain (service {KEYRING_SERVICE}, "
        f"account {keyring_account(name)})"
    )
