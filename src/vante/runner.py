"""The runner: one adapter run against a stored entity, its records stored through ingest.

M1 runs built-in native adapters only. The runner, not the adapter, sets up the
run: the effective config, the input entity from the store, a temporary
artifact directory and the HTTP client with the run's egress. It then hands
everything the adapter returned to `ingest`, together with the adapter run
metadata only vante knows (ADR-0016).

The egress is the run's egress profile (`vante.egress`, ADR-0021). The HTTP
client ignores proxy variables in the environment, because a proxy taken from
there would make the egress recorded in the evidence untrue (design §5,
"Egress"). A proxy profile whose proxy can't be reached refuses the run before
it starts, and so does a `direct` run while a proxy variable is set. The
client speaks HTTP/2, the minimum RFC 8484 recommends for DoH; Quad9, the
default resolver, answers HTTP/1.1 requests with 505.
"""

import asyncio
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpcore
import httpx

from vante import __version__
from vante.adapters.base import Adapter, AdapterManifest, AdapterRunError, InputEntity, RunContext
from vante.adapters.registry import (
    NativeAdapter,
    Registry,
    UnknownAdapterError,
    bundled_registry,
)
from vante.config import Config, load_config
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
from vante.ingest import AdapterRunMetadata, AdapterRunSummary, ingest
from vante.project import INVESTIGATIONS_DIR
from vante.schema import ContractRecord, VanteId
from vante.store import Store, StoredEntity, UnknownIdError

USER_AGENT = f"vante/{__version__}"


class RunnerError(Exception):
    """An adapter run was refused before it started, so nothing was stored."""


@dataclass(frozen=True, kw_only=True)
class NativeRunResult:
    """What one native adapter run did: the entity it ran against and what it stored."""

    input: StoredEntity
    """The entity the run was about, after following any redirect."""
    summary: AdapterRunSummary
    new_entities: tuple[StoredEntity, ...]
    """The entities the run created, as stored, in `summary.new_entities` order."""
    merged_entities: tuple[StoredEntity, ...]
    """The known entities the run merged a hard identifier into, as stored."""


async def run_native_adapter(
    project: Path,
    adapter: str,
    entity: VanteId,
    investigation: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    network: httpcore.AsyncNetworkBackend | None = None,
    registry: Registry | None = None,
) -> NativeRunResult:
    """Run the built-in native adapter named `adapter` against `entity` in `investigation`.

    `network` is where TCP connections go: to the proxy under a proxy profile, both the
    reachability check and the run's own; `None` is the real network. `transport` replaces
    the HTTP client's transport, egress and all, so it is for tests of what a run does with
    the answers; `None` is the egress's transport over `network`.
    `registry` is where `adapter` is looked up; `None` is the adapters this release ships.
    Container adapters are known there but refused: running them comes later (ADR-0020).
    """
    install_log_scrubbing()
    native = _native_adapter(bundled_registry() if registry is None else registry, adapter)
    async with await Store.open(project) as store:
        # Checked first: the name becomes a path when the investigation's config is read.
        if investigation not in {i.name for i in await store.investigations()}:
            raise RunnerError(f"no investigation named {investigation!r}")
        try:
            target = await store.get_entity(entity)
        except UnknownIdError as error:
            raise RunnerError(str(error)) from None
        manifest = native.adapter.manifest
        if target.type not in manifest.accepts:
            accepts = ", ".join(sorted(manifest.accepts))
            raise RunnerError(
                f"the {manifest.name} adapter accepts {accepts} entities, not {target.type} "
                f"({target.id})"
            )
        config = load_config(
            project_dir=project, investigation_dir=project / INVESTIGATIONS_DIR / investigation
        )
        egress = resolve_egress(config, manifest.name)
        if transport is not None and egress.proxy is not None:
            raise RunnerError(
                f"a test transport replaces the egress, so it can't be used under the egress "
                f"profile {egress.profile}"
            )
        try:
            refuse_unproxyable(egress, manifest)
            refuse_environment_proxy(egress)
            await check_reachable(egress, network)
        except EgressError as error:
            raise RunnerError(str(error)) from None
        if transport is None:
            transport = egress_transport(egress, network)
        summary = await _run(native, config, store, target, investigation, egress, transport)
        return NativeRunResult(
            input=target,
            summary=summary,
            new_entities=tuple([await store.get_entity(e) for e in summary.new_entities]),
            merged_entities=tuple([await store.get_entity(e) for e in summary.merged_entities]),
        )


def _native_adapter(registry: Registry, name: str) -> NativeAdapter[Any]:
    try:
        adapter = registry.get(name)
    except UnknownAdapterError as error:
        raise RunnerError(str(error)) from None
    if isinstance(adapter, NativeAdapter):
        return adapter
    if not adapter.runnable:
        raise RunnerError(
            f"{name} is a container adapter, but images.lock pins no image for it, so it can't run"
        )
    raise RunnerError(f"{name} is a container adapter, and vante can't run those yet")


async def _run[S](
    native: NativeAdapter[S],
    config: Config,
    store: Store,
    target: StoredEntity,
    investigation: str,
    egress: Egress,
    transport: httpx.AsyncBaseTransport,
) -> AdapterRunSummary:
    manifest = native.adapter.manifest
    settings = native.settings(config)
    inputs = (InputEntity(id=target.id, type=target.type, value=target.value),)
    with tempfile.TemporaryDirectory(prefix="vante-run-") as directory:
        artifact_dir = Path(directory)
        async with httpx.AsyncClient(
            transport=transport,
            http2=True,
            trust_env=False,
            follow_redirects=False,
            timeout=manifest.timeout.total_seconds(),
            headers={"User-Agent": USER_AGENT},
        ) as http:
            context = RunContext(
                inputs=inputs, artifact_dir=artifact_dir, http=http, settings=settings
            )
            started_at = datetime.now(UTC)
            records = await _collect(native.adapter, context, manifest, egress)
            ended_at = datetime.now(UTC)
        run = AdapterRunMetadata(
            manifest=manifest,
            inputs=inputs,
            investigation=investigation,
            started_at=started_at,
            ended_at=ended_at,
            command=_command(manifest, target),
            egress=egress.label,
            endpoint=native.endpoint(settings),
            image_digest=None,
            exit_status=0,
        )
        return await ingest(store, run, records, artifact_dir=artifact_dir)


def _command(manifest: AdapterManifest, target: StoredEntity) -> str:
    """What ran, for the evidence: the native adapter and its input, never its settings."""
    return f"{manifest.name} {manifest.version} on {target.id} ({target.type}:{target.value})"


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
    except Exception as error:
        message = egress.redact(str(error))
        failed = AdapterRunError(f"the {manifest.name} adapter run failed: {message}")
        raise failed from (error if message == str(error) else None)
