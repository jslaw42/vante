"""The runner: one adapter run against a stored entity, its records stored through ingest.

M1 runs built-in native adapters only. The runner, not the adapter, sets up the
run: the effective config, the input entity from the store, a temporary
artifact directory and the HTTP client with the run's egress. It then hands
everything the adapter returned to `ingest`, together with the adapter run
metadata only vante knows (ADR-0016).

The egress is `direct`. The HTTP client ignores proxy variables in the
environment (`trust_env=False`), because a proxy taken from there would make
the egress recorded in the evidence untrue (design §5, "Egress"). And because
vante has no egress setting yet, a run refuses to start while a proxy variable
is set: going direct behind an analyst who relies on that proxy would expose
their address. It speaks
HTTP/2, the minimum RFC 8484 recommends for DoH; Quad9, the default resolver,
answers HTTP/1.1 requests with 505.
"""

import asyncio
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from vante import __version__
from vante.adapters.base import Adapter, AdapterManifest, AdapterRunError, InputEntity, RunContext
from vante.adapters.registry import (
    NativeAdapter,
    Registry,
    UnknownAdapterError,
    bundled_registry,
)
from vante.config import DIRECT, Config, load_config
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


_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


def _refuse_environment_proxy() -> None:
    for name in (*_PROXY_VARIABLES, *(v.lower() for v in _PROXY_VARIABLES)):
        if os.environ.get(name, ""):  # an empty variable means no proxy
            raise RunnerError(
                f"{name} is set, but vante can't send adapter traffic through a proxy yet; "
                "the run would go direct and expose your address. Unset it to run direct."
            )


def _refuse_proxy_egress(config: Config, adapter: str) -> None:
    """Refuse a run whose selected egress profile is a proxy, rather than go direct (ADR-0021)."""
    profile = config.egress.adapters.get(adapter, config.egress.profile)
    if profile != DIRECT:
        raise RunnerError(
            f"the egress profile {profile} is selected for {adapter}, but vante can't send "
            "adapter traffic through a proxy yet; select direct to run it"
        )


async def run_native_adapter(
    project: Path,
    adapter: str,
    entity: VanteId,
    investigation: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    registry: Registry | None = None,
) -> NativeRunResult:
    """Run the built-in native adapter named `adapter` against `entity` in `investigation`.

    `transport` replaces the HTTP client's network transport; `None` is the real network.
    `registry` is where `adapter` is looked up; `None` is the adapters this release ships.
    Container adapters are known there but refused: running them comes later (ADR-0020).
    """
    native = _native_adapter(bundled_registry() if registry is None else registry, adapter)
    _refuse_environment_proxy()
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
        _refuse_proxy_egress(config, manifest.name)
        summary = await _run(native, config, store, target, investigation, transport)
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
    transport: httpx.AsyncBaseTransport | None,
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
            records = await _collect(native.adapter, context, manifest)
            ended_at = datetime.now(UTC)
        run = AdapterRunMetadata(
            manifest=manifest,
            inputs=inputs,
            investigation=investigation,
            started_at=started_at,
            ended_at=ended_at,
            command=_command(manifest, target),
            egress=DIRECT,
            endpoint=native.endpoint(settings),
            image_digest=None,
            exit_status=0,
        )
        return await ingest(store, run, records, artifact_dir=artifact_dir)


def _command(manifest: AdapterManifest, target: StoredEntity) -> str:
    """What ran, for the evidence: the native adapter and its input, never its settings."""
    return f"{manifest.name} {manifest.version} on {target.id} ({target.type}:{target.value})"


async def _collect[S](
    adapter: Adapter[S], context: RunContext[S], manifest: AdapterManifest
) -> list[ContractRecord]:
    """Everything the adapter run returns, within the manifest's timeout.

    The run finishes before ingest starts, so the timeout covers the adapter
    run alone and never interrupts the store transaction.
    """
    seconds = manifest.timeout.total_seconds()
    try:
        async with asyncio.timeout(seconds):
            return [record async for record in adapter.run(context)]
    except AdapterRunError:
        raise
    except TimeoutError:
        raise AdapterRunError(
            f"the {manifest.name} adapter run timed out after {seconds:g} s"
        ) from None
    except Exception as error:
        raise AdapterRunError(f"the {manifest.name} adapter run failed: {error}") from error
