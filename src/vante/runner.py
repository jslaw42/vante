"""The runner: one adapter run against a stored entity, its records stored through ingest.

`AdapterRunner.run` runs both kinds of adapter and shares the checks, the config,
ingest and the run result between them (ADR-0020). The runner, not the
adapter, sets up the run: the effective config and the input entity from the
store, then for a native adapter a temporary artifact directory and the HTTP
client with the run's egress, and for a container adapter the hardened
container run (`vante.container_runner`). It then hands everything the adapter
returned to `ingest`, together with the adapter run metadata only vante knows
(ADR-0016).

The egress is the run's egress profile (`vante.egress`, ADR-0021). The HTTP
client ignores proxy variables in the environment, because a proxy taken from
there would make the egress recorded in the evidence untrue (design §5,
"Egress"). A proxy profile whose proxy can't be reached refuses a native run
before it starts, and a `direct` run refuses while a proxy variable is set. A
container run under a proxy profile goes through the egress forwarder, which
probes the proxy from inside Docker's network before the tool starts. The
client speaks HTTP/2, the minimum RFC 8484 recommends for DoH; Quad9, the
default resolver, answers HTTP/1.1 requests with 505.

Every run is classified against the project's subject hosts as they are now (ADR-0033): an
active run is refused unless the investigation permits active scope, or when it belongs to a
lead approved as passive. A passive run receives the subject
hosts in its input, so it can refuse a redirect into one.
"""

import asyncio
import logging
import tempfile
import traceback
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpcore2
import httpx2

from vante import __version__
from vante.adapters.base import (
    Adapter,
    AdapterManifest,
    AdapterRunError,
    InputEntity,
    RunContext,
    RunnerError,
)
from vante.adapters.registry import (
    NativeAdapter,
    Registry,
    UnknownAdapterError,
    bundled_registry,
)
from vante.adapters.run import AdapterRunRequest, ResolvedRun
from vante.blackboard import Blackboard, RunOutsideLead, scope_refusal
from vante.config import Config, load_config
from vante.container_runner import ContainerCli, DockerCli, container_run
from vante.egress import (
    Egress,
    EgressError,
    check_reachable,
    egress_transport,
    install_log_scrubbing,
    refuse_environment_proxy,
    refuse_unproxyable,
    resolve_egress,
)
from vante.ingest import (
    AdapterRunMetadata,
    AdapterRunSummary,
    AfterIngest,
    RunnerArtifact,
    ingest,
)
from vante.keys import adapter_key
from vante.lead_scope import classify_lead
from vante.progress import track_step
from vante.project import INVESTIGATIONS_DIR
from vante.redaction import redacting_errors, sync_redactor
from vante.schema import ContractRecord, Scope, VanteId
from vante.store import Lead, Store, StoredEntity, Transaction, UnknownIdError

USER_AGENT = f"vante/{__version__}"


_logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class AdapterRunResult:
    """What one adapter run did: the entities it ran against and what it stored."""

    inputs: tuple[StoredEntity, ...]
    """The entities the run was about, after following any redirects, deduplicated."""
    summary: AdapterRunSummary
    new_entities: tuple[StoredEntity, ...]
    """The entities the run created, as stored, in `summary.new_entities` order."""
    merged_entities: tuple[StoredEntity, ...]
    """The known entities the run merged a hard identifier into, as stored."""
    proposals: tuple[Lead, ...] = ()
    """The leads the blackboard proposed for the run's new entities, in its transaction."""

    @property
    def input(self) -> StoredEntity:
        """The first input entity; convenience for single-entity runs."""
        return self.inputs[0]


@dataclass(kw_only=True)
class AdapterRunner:
    """Runs adapters, native or container, with the services that outlive a single run.

    Whoever runs adapters keeps one for as long as it does, as the lead dispatcher does for a
    session: the cap on concurrent container runs holds across the runs of one runner.
    """

    project: Path
    store: Store
    registry: Registry = field(default_factory=bundled_registry)
    """Where adapters are looked up; by default the ones this release ships."""
    containers: ContainerCli | None = None
    """The container CLI container adapters run through; `None` is the configured one."""
    blackboard: Blackboard | None = None
    """Proposes leads for a run's new entities, in the run's transaction, for runs outside any
    lead such as ``vante dev run``, except for a search whose results propose nothing
    (ADR-0038). `None` proposes nothing, as for runs inside a lead, whose proposals come when
    the lead finishes (ADR-0023)."""
    network: httpcore2.AsyncNetworkBackend | None = None
    """Where native adapters' TCP connections go: to the proxy under a proxy profile, both the
    reachability check and the run's own; `None` is the real network."""
    transport: httpx2.AsyncBaseTransport | None = None
    """Replaces native adapters' HTTP transport, egress and all, so it is for tests of what a
    run does with the answers; `None` is the egress's transport over `network`."""
    _container_slots: asyncio.Semaphore | None = field(default=None, init=False, repr=False)

    def container_cli(self, config: Config) -> ContainerCli:
        """The container CLI for a run under `config`: `containers`, or the configured one."""
        return DockerCli(config.container.cli) if self.containers is None else self.containers

    async def run(self, request: AdapterRunRequest) -> AdapterRunResult:
        """Run the requested adapter and store what it returns."""
        # Its errors reach the analyst and agents: none may show a secret (ADR-0014).
        with redacting_errors():
            return await self._run(request)

    async def _run(self, request: AdapterRunRequest) -> AdapterRunResult:
        if request.lead is not None and self.blackboard is not None:
            raise RunnerError(
                "a run linked to a lead cannot also pass a blackboard; "
                "proposals happen when the lead finishes"
            )
        if not request.entities:
            raise RunnerError("at least one input entity is required")

        install_log_scrubbing()
        manifest, native = _runnable_adapter(self.registry, request.adapter)
        # Checked first: the name becomes a path when the investigation's config is read.
        if request.investigation not in {i.name for i in await self.store.investigations()}:
            raise RunnerError(f"no investigation named {request.investigation!r}")
        lead = await self._requested_lead(request)
        targets = await _resolve_targets(self.store, manifest, request.entities)
        config = request.config
        if config is None:
            config = load_config(
                project_dir=self.project,
                investigation_dir=self.project / INVESTIGATIONS_DIR / request.investigation,
            )
        subject_hosts = await self._check_scope(manifest, targets, lead, config)
        _check_settings(manifest, native, config)
        run = ResolvedRun(
            request=request,
            manifest=manifest,
            inputs=tuple(InputEntity(id=t.id, type=t.type, value=t.value) for t in targets),
            config=config,
            egress=_usable_egress(manifest, config),
            subject_hosts=subject_hosts,
        )

        proposals: list[Lead] = []
        after = self._after_ingest(request, targets, proposals)
        if native is not None:
            summary = await self._run_native(native, run, after)
        else:
            async with self._container_slot(run.config.concurrency.containers):
                summary = await self._run_container(run, after)
        return AdapterRunResult(
            inputs=targets,
            summary=summary,
            new_entities=tuple([await self.store.get_entity(e) for e in summary.new_entities]),
            merged_entities=tuple(
                [await self.store.get_entity(e) for e in summary.merged_entities]
            ),
            proposals=tuple(proposals),
        )

    async def _requested_lead(self, request: AdapterRunRequest) -> Lead | None:
        if request.lead is None:
            return None
        try:
            lead = await self.store.get_lead(request.lead)
        except UnknownIdError as error:
            raise RunnerError(str(error)) from None
        if lead.investigation != request.investigation:
            raise RunnerError(
                f"lead {lead.id} belongs to investigation {lead.investigation!r}, "
                f"not {request.investigation!r}"
            )
        return lead

    async def _check_scope(
        self,
        manifest: AdapterManifest,
        targets: tuple[StoredEntity, ...],
        lead: Lead | None,
        config: Config,
    ) -> tuple[str, ...] | None:
        """Refuse a run whose scope isn't permitted (ADR-0033).

        Returns the subject hosts a passive run must avoid, and `None` for an active run.
        """
        hosts = await self.store.subject_hosts()
        classified = classify_lead([manifest], targets, hosts, allow_active=config.allow_active)
        if classified.left_off:
            refusal = scope_refusal(Scope.ACTIVE, allow_active=False)
            pairs = "; ".join(p.describe() for p in classified.left_off)
            raise RunnerError(f"{pairs}: {refusal}")
        if classified.scope is Scope.PASSIVE:
            return hosts.values()
        if lead is not None and lead.scope is Scope.PASSIVE:
            raise RunnerError(
                f"lead {lead.id} was approved as passive, but this run is active "
                f"({classified.active_pairs()}); the lead needs a fresh review to run it"
            )
        return None

    def _after_ingest(
        self, request: AdapterRunRequest, targets: tuple[StoredEntity, ...], proposals: list[Lead]
    ) -> AfterIngest:
        """Link the stored run to its lead, or add the leads it leads to to `proposals`."""

        async def after_ingest(tx: Transaction, summary: AdapterRunSummary) -> None:
            if request.lead is not None:
                await tx.add_lead_run(request.lead, summary.evidence)
            if self.blackboard is not None:
                proposals.extend(
                    await self.blackboard.propose_for_run(
                        tx,
                        request.investigation,
                        RunOutsideLead(
                            adapter=request.adapter,
                            subjects=targets,
                            evidence=summary.evidence,
                            new_entities=summary.new_entities,
                        ),
                    )
                )

        return after_ingest

    def _container_slot(self, limit: int) -> asyncio.Semaphore:
        """The semaphore capping this runner's concurrent container runs.

        The first run fixes the cap for the runner's lifetime: swapping in a new semaphore
        while runs still hold slots on the old one would let old + new run at once.
        """
        if self._container_slots is None:
            self._container_slots = asyncio.Semaphore(limit)
        return self._container_slots

    async def _run_container(self, run: ResolvedRun, after: AfterIngest) -> AdapterRunSummary:
        cli = self.container_cli(run.config)
        forwarder = self.registry.egress_forwarder
        async with container_run(cli, run, project=self.project, forwarder=forwarder) as done:
            metadata = AdapterRunMetadata(
                manifest=run.manifest,
                inputs=run.inputs,
                investigation=run.request.investigation,
                started_at=done.started_at,
                ended_at=done.ended_at,
                command=done.command,
                egress=run.egress.label,
                endpoint=None,
                image_digest=done.image_digest,
                exit_status=done.exit_status,
                artifacts=_stderr_artifact(done.stderr),
                snapshot_owners=self.registry.snapshot_owners(other_than=run.manifest.name),
            )
            return await ingest(
                self.store, metadata, done.records, artifact_dir=done.run_dir, after=after
            )

    async def _run_native[S](
        self, native: NativeAdapter[S], run: ResolvedRun, after: AfterIngest
    ) -> AdapterRunSummary:
        manifest, egress = run.manifest, run.egress
        if self.transport is not None and egress.proxy is not None:
            raise RunnerError(
                f"a test transport replaces the egress, so it can't be used under the egress "
                f"profile {egress.profile}"
            )
        try:
            await check_reachable(egress, self.network)
        except EgressError as error:
            raise RunnerError(str(error)) from None
        transport = self.transport
        if transport is None:
            transport = egress_transport(egress, self.network)
        settings = native.settings(run.config)
        with tempfile.TemporaryDirectory(prefix="vante-run-") as directory:
            artifact_dir = Path(directory)
            async with httpx2.AsyncClient(
                transport=transport,
                http2=True,
                trust_env=False,
                follow_redirects=False,
                timeout=manifest.timeout.total_seconds(),
                headers={"User-Agent": USER_AGENT},
            ) as http:
                context = RunContext(
                    inputs=run.inputs,
                    artifact_dir=artifact_dir,
                    http=http,
                    settings=settings,
                    subject_hosts=run.subject_hosts,
                )
                started_at = datetime.now(UTC)
                with track_step(manifest.name, run.inputs, egress.label) as outcome:
                    records = await _collect(native.adapter, context, manifest, egress)
                    outcome.exit_status = 0
                ended_at = datetime.now(UTC)
            metadata = AdapterRunMetadata(
                manifest=manifest,
                inputs=run.inputs,
                investigation=run.request.investigation,
                started_at=started_at,
                ended_at=ended_at,
                command=_command(manifest, run.inputs),
                egress=egress.label,
                endpoint=native.endpoint(settings),
                image_digest=None,
                exit_status=0,
                snapshot_owners=self.registry.snapshot_owners(other_than=manifest.name),
            )
            return await ingest(
                self.store, metadata, records, artifact_dir=artifact_dir, after=after
            )


def _check_settings(
    manifest: AdapterManifest, native: NativeAdapter[Any] | None, config: Config
) -> None:
    """Refuse unusable settings, and register the run's secrets for redaction."""
    if native is not None and (refused := native.config_refusal(config)) is not None:
        raise RunnerError(refused)
    sync_redactor(config)
    for name in manifest.required_keys:
        # Registers a keychain-only key before the run can echo it.
        adapter_key(name, config)


def _usable_egress(manifest: AdapterManifest, config: Config) -> Egress:
    """The run's egress, refused if the adapter or the environment rules it out."""
    egress = resolve_egress(config, manifest.name, network=manifest.network)
    try:
        refuse_unproxyable(egress, manifest.name, proxy=manifest.proxy)
        refuse_environment_proxy(egress)
    except EgressError as error:
        raise RunnerError(str(error)) from None
    return egress


async def _resolve_targets(
    store: Store, manifest: AdapterManifest, entity_ids: Sequence[VanteId]
) -> tuple[StoredEntity, ...]:
    """Resolve and deduplicate input entities, checking accepted types and batch support."""
    targets: list[StoredEntity] = []
    seen: set[VanteId] = set()
    for entity_id in entity_ids:
        try:
            target = await store.get_entity(entity_id)
        except UnknownIdError as error:
            raise RunnerError(str(error)) from None
        if target.id in seen:
            continue
        if target.type not in manifest.accepts:
            accepts = ", ".join(sorted(manifest.accepts))
            raise RunnerError(
                f"the {manifest.name} adapter accepts {accepts} entities, not {target.type} "
                f"({target.id})"
            )
        seen.add(target.id)
        targets.append(target)
    if len(targets) > 1 and not manifest.batch:
        raise RunnerError(
            f"the {manifest.name} adapter does not support batch input ({len(targets)} entities)"
        )
    return tuple(targets)


def _runnable_adapter(
    registry: Registry, name: str
) -> tuple[AdapterManifest, NativeAdapter[Any] | None]:
    """The manifest of the adapter `name`, and the native adapter if it is one."""
    try:
        adapter = registry.get(name)
    except UnknownAdapterError as error:
        raise RunnerError(str(error)) from None
    if isinstance(adapter, NativeAdapter):
        return adapter.manifest, adapter
    if adapter.manifest is None:
        raise RunnerError(
            f"{name} is a container adapter, but images.lock pins no image for it, so it can't run"
        )
    return adapter.manifest, None


def _stderr_artifact(stderr: bytes) -> tuple[RunnerArtifact, ...]:
    """A container adapter run's stderr as an artifact on its evidence, if it wrote any."""
    # Keep diagnostics distinct from the adapter's extracted text in read_artifact.
    return (RunnerArtifact(content=stderr, media_type="text/x-stderr"),) if stderr else ()


def _command(manifest: AdapterManifest, inputs: Sequence[InputEntity]) -> str:
    """What ran, for the evidence: the native adapter and its inputs, never its settings."""
    targets = ", ".join(f"{e.id} ({e.type}:{e.value})" for e in inputs)
    return f"{manifest.name} {manifest.version} on {targets}"


async def _collect[S](
    adapter: Adapter[S], context: RunContext[S], manifest: AdapterManifest, egress: Egress
) -> list[ContractRecord]:
    """Everything the adapter run returns, within the manifest's timeout.

    The run finishes before ingest starts, so the timeout covers the adapter
    run alone and never interrupts the store transaction. A failure's message
    never shows the egress proxy's credentials, and then doesn't chain the
    original error, whose text would.
    """
    seconds = manifest.timeout.total_seconds()
    try:
        async with asyncio.timeout(seconds):
            return [record async for record in adapter.run(context)]
    except AdapterRunError as error:
        message = egress.redact(str(error))
        if message == str(error):
            raise
        raise AdapterRunError(message) from None
    except TimeoutError:
        raise AdapterRunError(
            f"the {manifest.name} adapter run timed out after {seconds:g} s"
        ) from None
    except Exception as error:  # noqa: BLE001 - logged as text, without the proxy's credentials
        # Callers show the message only, so this is where a bug's traceback would be lost.
        trace = egress.redact("".join(traceback.format_exception(error)))
        _logger.error("The %s adapter run failed\n%s", manifest.name, trace.rstrip())
        message = egress.redact(str(error))
        failed = AdapterRunError(f"the {manifest.name} adapter run failed: {message}")
        raise failed from (error if message == str(error) else None)
