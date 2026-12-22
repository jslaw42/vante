"""The runner: one adapter run against a stored entity, its records stored through ingest.

`run_adapter` runs both kinds of adapter and shares the checks, the config,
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
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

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
from vante.blackboard import Blackboard, scope_refusal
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

_CONTAINER_SEMAPHORES: WeakKeyDictionary[
    asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]
] = WeakKeyDictionary()


def _container_semaphore(limit: int) -> asyncio.Semaphore:
    """Process-wide semaphore capping concurrent container runs on the active event loop.

    The first run on a loop fixes the cap for that loop's lifetime: swapping in a new
    semaphore while runs still hold slots on the old one would let old + new run at once.
    """
    loop = asyncio.get_running_loop()
    entry = _CONTAINER_SEMAPHORES.get(loop)
    if entry is None:
        entry = (limit, asyncio.Semaphore(limit))
        _CONTAINER_SEMAPHORES[loop] = entry
    return entry[1]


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


async def run_adapter(
    project: Path,
    adapter: str,
    entity: VanteId | Sequence[VanteId],
    investigation: str,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    network: httpcore2.AsyncNetworkBackend | None = None,
    registry: Registry | None = None,
    containers: ContainerCli | None = None,
    blackboard: Blackboard | None = None,
    lead: VanteId | None = None,
    store: Store | None = None,
    config: Config | None = None,
) -> AdapterRunResult:
    """Run the adapter named `adapter`, native or container, against `entity` in `investigation`.

    `entity` may be one `VanteId` or a non-empty sequence of them (for batch adapters).
    `network` is where a native adapter's TCP connections go: to the proxy under a proxy
    profile, both the reachability check and the run's own; `None` is the real network.
    `transport` replaces a native adapter's HTTP transport, egress and all, so it is for
    tests of what a run does with the answers; `None` is the egress's transport over
    `network`.
    `registry` is where `adapter` is looked up; `None` is the adapters this release ships.
    `containers` is the container CLI a container adapter runs through; `None` is the
    configured `container.cli`.
    `blackboard` proposes leads for the run's new entities, in the run's transaction, for a
    run outside any lead such as ``vante dev run``, except for a search whose results propose
    nothing (ADR-0038); `None` proposes nothing, as for a run inside a lead, whose proposals
    come when the lead finishes (ADR-0023).
    `lead` links the run's evidence record to that lead inside the ingest transaction, and
    cannot be combined with `blackboard`.
    `store` and `config` reuse an already-open store or loaded effective config when given.
    """
    # Its errors reach the analyst and agents: none may show a secret (ADR-0014).
    with redacting_errors():
        return await _run_adapter(
            project,
            adapter,
            entity,
            investigation,
            transport=transport,
            network=network,
            registry=registry,
            containers=containers,
            blackboard=blackboard,
            lead=lead,
            store=store,
            config=config,
        )


async def _run_adapter(
    project: Path,
    adapter: str,
    entity: VanteId | Sequence[VanteId],
    investigation: str,
    *,
    transport: httpx2.AsyncBaseTransport | None,
    network: httpcore2.AsyncNetworkBackend | None,
    registry: Registry | None,
    containers: ContainerCli | None,
    blackboard: Blackboard | None,
    lead: VanteId | None,
    store: Store | None,
    config: Config | None,
) -> AdapterRunResult:
    if lead is not None and blackboard is not None:
        raise RunnerError(
            "a run linked to a lead cannot also pass a blackboard; "
            "proposals happen when the lead finishes"
        )
    entity_ids = (entity,) if isinstance(entity, VanteId) else tuple(entity)
    if not entity_ids:
        raise RunnerError("at least one input entity is required")

    install_log_scrubbing()
    registry = bundled_registry() if registry is None else registry
    manifest, native = _runnable_adapter(registry, adapter)

    async with AsyncExitStack() as stack:
        active_store = (
            store
            if store is not None
            else await stack.enter_async_context(await Store.open(project))
        )
        # Checked first: the name becomes a path when the investigation's config is read.
        if investigation not in {i.name for i in await active_store.investigations()}:
            raise RunnerError(f"no investigation named {investigation!r}")
        lead_record = None
        if lead is not None:
            try:
                lead_record = await active_store.get_lead(lead)
            except UnknownIdError as error:
                raise RunnerError(str(error)) from None
            if lead_record.investigation != investigation:
                raise RunnerError(
                    f"lead {lead} belongs to investigation {lead_record.investigation!r}, "
                    f"not {investigation!r}"
                )
        targets = await _resolve_targets(active_store, manifest, entity_ids)
        effective_config = (
            config
            if config is not None
            else load_config(
                project_dir=project,
                investigation_dir=project / INVESTIGATIONS_DIR / investigation,
            )
        )
        hosts = await active_store.subject_hosts()
        classified = classify_lead(
            [manifest], targets, hosts, allow_active=effective_config.allow_active
        )
        if classified.left_off:
            refusal = scope_refusal(Scope.ACTIVE, allow_active=False)
            pairs = "; ".join(p.describe() for p in classified.left_off)
            raise RunnerError(f"{pairs}: {refusal}")
        if (
            lead_record is not None
            and lead_record.scope is Scope.PASSIVE
            and classified.scope is Scope.ACTIVE
        ):
            raise RunnerError(
                f"lead {lead_record.id} was approved as passive, but this run is active "
                f"({classified.active_pairs()}); the lead needs a fresh review to run it"
            )
        subject_hosts = hosts.values() if classified.scope is Scope.PASSIVE else None
        if native is not None and (refused := native.config_refusal(effective_config)) is not None:
            raise RunnerError(refused)
        sync_redactor(effective_config)
        for name in manifest.required_keys:
            # Registers a keychain-only key before the run can echo it.
            adapter_key(name, effective_config)
        egress = resolve_egress(effective_config, manifest.name, network=manifest.network)
        inputs = tuple(InputEntity(id=t.id, type=t.type, value=t.value) for t in targets)
        proposals: list[Lead] = []

        async def after_ingest(tx: Transaction, summary: AdapterRunSummary) -> None:
            if lead is not None:
                await tx.add_lead_run(lead, summary.evidence)
            if blackboard is not None:
                proposals.extend(
                    await blackboard.propose_for_run(
                        tx,
                        investigation,
                        adapter=manifest.name,
                        subjects=targets,
                        evidence=summary.evidence,
                        new_entities=summary.new_entities,
                    )
                )

        if native is not None and transport is not None and egress.proxy is not None:
            raise RunnerError(
                f"a test transport replaces the egress, so it can't be used under the egress "
                f"profile {egress.profile}"
            )
        try:
            refuse_unproxyable(egress, manifest)
            refuse_environment_proxy(egress)
        except EgressError as error:
            raise RunnerError(str(error)) from None
        if native is not None:
            try:
                await check_reachable(egress, network)
            except EgressError as error:
                raise RunnerError(str(error)) from None
            if transport is None:
                transport = egress_transport(egress, network)
            summary = await _run(
                native,
                effective_config,
                active_store,
                inputs,
                investigation,
                egress,
                transport,
                registry,
                after_ingest,
                subject_hosts,
            )
        else:
            cli = DockerCli(effective_config.container.cli) if containers is None else containers
            async with _container_semaphore(effective_config.concurrency.containers):
                summary = await _run_container(
                    cli,
                    effective_config,
                    manifest,
                    active_store,
                    inputs,
                    investigation,
                    project,
                    egress,
                    registry,
                    after_ingest,
                    subject_hosts,
                )
        return AdapterRunResult(
            inputs=targets,
            summary=summary,
            new_entities=tuple([await active_store.get_entity(e) for e in summary.new_entities]),
            merged_entities=tuple(
                [await active_store.get_entity(e) for e in summary.merged_entities]
            ),
            proposals=tuple(proposals),
        )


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


async def _run_container(
    cli: ContainerCli,
    config: Config,
    manifest: AdapterManifest,
    store: Store,
    inputs: tuple[InputEntity, ...],
    investigation: str,
    project: Path,
    egress: Egress,
    registry: Registry,
    after: AfterIngest,
    subject_hosts: tuple[str, ...] | None,
) -> AdapterRunSummary:
    async with container_run(
        cli,
        config,
        manifest,
        inputs,
        project=project,
        egress=egress,
        forwarder=registry.egress_forwarder,
        subject_hosts=subject_hosts,
    ) as run:
        metadata = AdapterRunMetadata(
            manifest=manifest,
            inputs=inputs,
            investigation=investigation,
            started_at=run.started_at,
            ended_at=run.ended_at,
            command=run.command,
            egress=egress.label,
            endpoint=None,
            image_digest=run.image_digest,
            exit_status=run.exit_status,
            artifacts=_stderr_artifact(run.stderr),
            snapshot_owners=registry.snapshot_owners(other_than=manifest.name),
        )
        return await ingest(store, metadata, run.records, artifact_dir=run.run_dir, after=after)


def _stderr_artifact(stderr: bytes) -> tuple[RunnerArtifact, ...]:
    """A container adapter run's stderr as an artifact on its evidence, if it wrote any."""
    # Keep diagnostics distinct from the adapter's extracted text in read_artifact.
    return (RunnerArtifact(content=stderr, media_type="text/x-stderr"),) if stderr else ()


async def _run[S](
    native: NativeAdapter[S],
    config: Config,
    store: Store,
    inputs: tuple[InputEntity, ...],
    investigation: str,
    egress: Egress,
    transport: httpx2.AsyncBaseTransport,
    registry: Registry,
    after: AfterIngest,
    subject_hosts: tuple[str, ...] | None,
) -> AdapterRunSummary:
    manifest = native.adapter.manifest
    settings = native.settings(config)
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
                inputs=inputs,
                artifact_dir=artifact_dir,
                http=http,
                settings=settings,
                subject_hosts=subject_hosts,
            )
            started_at = datetime.now(UTC)
            with track_step(manifest.name, inputs, egress.label) as outcome:
                records = await _collect(native.adapter, context, manifest, egress)
                outcome.exit_status = 0
            ended_at = datetime.now(UTC)
        run = AdapterRunMetadata(
            manifest=manifest,
            inputs=inputs,
            investigation=investigation,
            started_at=started_at,
            ended_at=ended_at,
            command=_command(manifest, inputs),
            egress=egress.label,
            endpoint=native.endpoint(settings),
            image_digest=None,
            exit_status=0,
            snapshot_owners=registry.snapshot_owners(other_than=manifest.name),
        )
        return await ingest(store, run, records, artifact_dir=artifact_dir, after=after)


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
