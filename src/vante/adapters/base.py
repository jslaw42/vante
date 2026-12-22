"""The adapter protocol: how vante runs an adapter and what it gets back (ADR-0002, ADR-0016).

An adapter is called with a `RunContext` for one adapter run and returns an async iterator of
contract records, header record first: the same records a container adapter prints as JSONL.
Native adapters implement `Adapter` directly as an async generator; the container runner will
implement the same shape around an image. Either way the records go through one ingest path.

The runner, not the adapter, builds the run context. In particular it builds the HTTP client,
so egress and proxy settings stay out of adapters and tests can inject a mock transport.
"""

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx2

from vante.adapters.images import PinnedImage
from vante.errors import VanteError
from vante.schema import (
    CONTRACT_VERSION,
    AdapterInfo,
    AdapterInputEntity,
    AdapterScope,
    ContractRecord,
    EntityType,
    HeaderRecord,
)


@dataclass(frozen=True, kw_only=True)
class Resources:
    """The limits a container adapter run gets: the defaults its manifest sets (ADR-0020).

    Sizes are whole numbers of bytes; manifests and config write them with a unit
    (`512m`, `1.5g`), see `vante.config.ByteSize`.
    """

    memory: int
    cpus: float
    pids: int
    tmpfs_size: int
    """The size of the writable `/tmp` on the otherwise read-only root filesystem."""


@dataclass(frozen=True, kw_only=True)
class AdapterManifest:
    """What an adapter is and what it does, so leads can be planned and checked before a run."""

    name: str
    version: str
    accepts: frozenset[EntityType]
    """The entity types it takes as input."""
    produces: frozenset[EntityType]
    """The entity types it may return."""
    scope: AdapterScope
    """Passive, active, or per-host: active on a URL on a subject host only (ADR-0033)."""
    batch: bool
    """Whether one adapter run takes many input entities."""
    timeout: timedelta
    """How long one adapter run may take before the runner stops it."""
    proxy: bool
    """Whether the adapter can run behind a proxy egress profile (ADR-0021)."""
    required_keys: frozenset[str]
    """The API keys, by their name in the global config, it can't run without."""
    snapshot_attributes: frozenset[str] = frozenset()
    """The entity attributes that describe the time of the lookup, such as open ports. On every
    entity a run returns as a fact, its values replace this adapter's earlier ones as a set, and
    one it leaves out is gone. No other adapter may write them (ADR-0039)."""
    image: PinnedImage | None = None
    """The pinned image a container adapter runs; `None` for a native adapter."""
    resources: Resources | None = None
    """A container adapter's default limits; `None` for a native adapter."""
    settings: tuple[str, ...] = ()
    """The keys of its own config section a container adapter receives on stdin. A native
    adapter's settings come from its registry entry instead."""
    network: bool = True
    """Whether a run sends any network traffic. A native adapter that sends none, such as
    email-domain, takes the egress ``none``: no egress profile, proxy or proxy variable
    concerns it, and its HTTP client refuses every request."""
    terms: str | None = None
    """The source's terms of use on one line, where it restricts commercial use or requires
    credit. They are shown to the analyst, who is responsible for following them, and gate
    nothing."""

    def header(self) -> HeaderRecord:
        """The header record that starts every adapter run's output."""
        return HeaderRecord(
            contract_version=CONTRACT_VERSION,
            adapter=AdapterInfo(name=self.name, version=self.version),
        )


InputEntity = AdapterInputEntity
"""An entity an adapter run is asked about. Records point to it as `{"id": ...}`.

It is the contract's `AdapterInputEntity`, so what a native adapter gets in its run context
and what a container adapter reads on stdin can't drift apart.
"""


@dataclass(frozen=True, kw_only=True)
class RunContext[S]:
    """Everything one adapter run gets from the runner.

    `S` is the adapter's own settings type, taken from the effective config.
    """

    inputs: Sequence[InputEntity]
    artifact_dir: Path
    """Where the run writes raw captures. It declares each one with an artifact record."""
    http: httpx2.AsyncClient
    """The client for all of the run's HTTP traffic, set up with the egress by the runner."""
    settings: S
    subject_hosts: tuple[str, ...] | None = None
    """Project domains and IPs to avoid on passive runs, including redirects (ADR-0033)."""


class Adapter[S](Protocol):
    """An adapter: a manifest plus a run that yields contract records, header first."""

    @property
    def manifest(self) -> AdapterManifest: ...

    def run(self, context: RunContext[S]) -> AsyncIterator[ContractRecord]:
        """Run once over `context.inputs`, yielding the header record and then the results.

        Raises `AdapterRunError` when the run as a whole fails.
        """
        ...


def redact_url(url: str) -> str:
    """Return `url` with any userinfo and query string replaced by `***`.

    Use it wherever an endpoint URL is written down (artifacts, evidence, error
    messages): a URL from the global config or a `VANTE_*` variable may carry
    credentials, as userinfo or as a query parameter such as `?key=…`, and
    those must never end up in a project (ADR-0014). Scheme, host and path stay,
    because they are what provenance needs.
    """
    parts = urlsplit(url)
    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"***@{netloc.rpartition('@')[2]}"
    redacted = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    # Built by hand because urlunsplit drops an empty query's `?`, which would
    # record a different endpoint.
    if "?" in url.partition("#")[0]:
        redacted += "?***" if parts.query else "?"
    if parts.fragment:
        redacted += f"#{parts.fragment}"
    return redacted


class AdapterRunError(VanteError):
    """An adapter run failed as a whole, for example because its source couldn't be reached.

    The run's records must not be ingested: they would be an incomplete picture.
    """


class RunnerError(VanteError):
    """An adapter run was refused before it started, so nothing was stored."""
