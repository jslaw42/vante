"""The rdap adapter: one run over a batch of subjects, and one subject's lookup."""

import hashlib
import ipaddress
import json
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
from pydantic import ValidationError

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterScope, InputEntity, RunContext
from vante.adapters.http import SourceClient, SourceError
from vante.adapters.rdap._answers import DomainAnswer, NetworkAnswer
from vante.adapters.rdap._bootstrap import BootstrapKind, Bootstraps
from vante.adapters.rdap._records import Batch, hard_key
from vante.adapters.rdap._requests import RDAP_MEDIA_TYPE, request_answer
from vante.redaction import redact_url
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityType,
    SubjectOutcomeRecord,
    VanteId,
    normalize_domain,
    normalize_ip,
)

TIMEOUT = timedelta(hours=2)
"""The manifest's timeout for one run, however many subjects it takes."""
MARGIN = timedelta(minutes=16)
"""How long before `TIMEOUT` the run starts no more lookups. It covers up to five
requests of four attempts of `REQUEST_TIMEOUT` and their waits, so the run ends with what
it found."""

_RIRS = {
    "afrinic.net": "afrinic",
    "apnic.net": "apnic",
    "arin.net": "arin",
    "lacnic.net": "lacnic",
    "ripe.net": "ripe",
}
"""The regional internet registries by the domain their RDAP servers are under. A holder's
`rir-org` identifier names the registry whose server answered."""


def _clock() -> float:
    # The one place the run reads the monotonic time; tests replace it to reach the deadline.
    return time.monotonic()


@dataclass(frozen=True)
class RdapRunSettings:
    """What one run gets: where the IANA bootstrap files are cached between runs."""

    cache_dir: Path


class RdapAdapter:
    """Looks up a batch of domains and IP addresses in the registries' RDAP servers.

    The authoritative server for each subject comes from IANA's bootstrap files (RFC 9224),
    never from a third-party redirector such as rdap.org. They are cached in the user cache
    directory for `FRESH_FOR` and then revalidated with `If-None-Match` and
    `If-Modified-Since`; when IANA can't be reached, a stale copy is used. Only `https`
    servers are asked, and a redirect is followed only to another server the same bootstrap
    file names.

    For a domain it records the registrar, its IANA ID, the status and the events as attributes
    of the domain, a `name_server` relation to each name server, and the registrant where the
    registry publishes it: a Person or Organization, Email and Phone with `registered` to the
    domain. Since ICANN's Registration Data Policy (2025) most of that is redacted. A field the
    answer lists in `redacted` (RFC 9537), or whose value is empty or a placeholder such as
    "REDACTED FOR PRIVACY", stays absent and is never guessed. Other contacts are left to the
    artifact.

    For an IP address it records each CIDR of the allocation that holds it as a Netblock with
    the allocation's handle, name, type and events, and `in_netblock` from the address to the
    CIDR it is in. The holder, the allocation's registrant, becomes an Organization with its
    registry handle as a `rir-org` identifier (ADR-0035) and `owns` each CIDR.

    Each answer is kept as an artifact. A subject without a record (404) has nothing to
    report. One whose lookup can't be completed, because the bootstrap has no server for it,
    the server failed or its answer can't be read, is reported `failed`, or `rate_limited` if
    its server kept rate limiting; the other subjects go on. A persistent rate limit stops further
    requests in the run. A run starts no lookup after `TIMEOUT - MARGIN` and reports the
    subjects it didn't reach `failed`.
    """

    manifest = AdapterManifest(
        name="rdap",
        version=__version__,
        accepts=frozenset({EntityType.DOMAIN, EntityType.IP}),
        produces=frozenset(
            {
                EntityType.DOMAIN,
                EntityType.NETBLOCK,
                EntityType.ORGANIZATION,
                EntityType.PERSON,
                EntityType.EMAIL,
                EntityType.PHONE,
            }
        ),
        scope=AdapterScope.PASSIVE,
        batch=True,
        timeout=TIMEOUT,
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(self, context: RunContext[RdapRunSettings]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        deadline = _clock() + (TIMEOUT - MARGIN).total_seconds()
        source = SourceClient(context.http)
        bootstraps = Bootstraps(source, context.settings.cache_dir)
        batch = Batch(_input_ids(context.inputs))
        for subject in context.inputs:
            if source.rate_limited:
                yield SubjectOutcomeRecord(subject=subject.id, status="rate_limited")
                continue
            if _clock() >= deadline:
                yield SubjectOutcomeRecord(subject=subject.id, status="failed")
                continue
            for record in await _look_up(subject, bootstraps, source, batch, context):
                yield record
        if batch.endpoints:
            yield _capture(
                context.artifact_dir,
                "endpoints.json",
                json.dumps(batch.endpoints).encode(),
                "application/json",
            )
        for record in batch.records():
            yield record


def _input_ids(inputs: Sequence[InputEntity]) -> dict[tuple[EntityType, str], VanteId]:
    """Map each input's type and normalized key to its ID, refusing types it doesn't take."""
    input_ids: dict[tuple[EntityType, str], VanteId] = {}
    for entity in inputs:
        if entity.type not in (EntityType.DOMAIN, EntityType.IP):
            raise ValueError(
                f"the rdap adapter accepts only domains and IPs, got {entity.type} {entity.id}"
            )
        input_ids.setdefault((entity.type, hard_key(entity.type, entity.value)), entity.id)
    return input_ids


async def _look_up(
    subject: InputEntity,
    bootstraps: Bootstraps,
    source: SourceClient,
    batch: Batch,
    context: RunContext[RdapRunSettings],
) -> list[ContractRecord]:
    """Look `subject` up, add what its answer says to `batch` and return its artifact and
    outcome records."""
    if subject.type is EntityType.DOMAIN:
        key = normalize_domain(subject.value)
        kind: BootstrapKind = "dns"
        path = f"domain/{key}"
    else:
        key = normalize_ip(subject.value)
        kind = "ipv4" if ipaddress.ip_address(key).version == 4 else "ipv6"
        path = f"ip/{key}"
    failed = SubjectOutcomeRecord(subject=subject.id, status="failed")
    try:
        bootstrap = await bootstraps.get(kind)
    except SourceError as error:
        return [error.outcome(subject.id)]
    base = bootstrap.server_for_domain(key) if kind == "dns" else bootstrap.server_for_ip(key)
    if base is None:
        return [failed]
    try:
        answer = await request_answer(source, subject.id, base + path, bootstrap.hosts)
    except (ValueError, httpx2.InvalidURL):
        return [failed]
    if answer is None or isinstance(answer, SubjectOutcomeRecord):
        return [] if answer is None else [answer]
    url, body = answer
    batch.endpoints[str(subject.id)] = redact_url(url)
    artifact = _capture(context.artifact_dir, f"{subject.id}.json", body, RDAP_MEDIA_TYPE)
    try:
        if subject.type is EntityType.DOMAIN:
            domain = DomainAnswer.model_validate_json(body)
            if normalize_domain(domain.ldh_name) != key:
                return [artifact, failed]
            batch.add_domain(subject.id, key, domain)
        else:
            network = NetworkAnswer.model_validate_json(body)
            batch.add_network(subject.id, key, network, network.cidrs(), _rir(url))
    except (ValidationError, ValueError):
        return [artifact, failed]
    return [artifact]


def _capture(directory: Path, path: str, data: bytes, media_type: str) -> ArtifactRecord:
    (directory / path).write_bytes(data)
    return ArtifactRecord(path=path, sha256=hashlib.sha256(data).hexdigest(), media_type=media_type)


def _rir(url: str) -> str | None:
    """The regional internet registry whose server is at `url`, if it is one."""
    host = urlsplit(url).hostname or ""
    for domain, rir in _RIRS.items():
        if host == domain or host.endswith(f".{domain}"):
            return rir
    return None
