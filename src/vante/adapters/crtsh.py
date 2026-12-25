"""The native crtsh adapter: certificate transparency lookups through crt.sh."""

import hashlib
import time
from collections.abc import AsyncIterator, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.x509.oid import NameOID
from pydantic import AfterValidator, BaseModel, JsonValue, TypeAdapter, ValidationError

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterScope, InputEntity, RunContext
from vante.adapters.http import RETRIED_STATUSES, RetryPolicy, SourceClient, SourceError
from vante.config import CrtshSettings
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    IdEndpoint,
    InvalidIdentifierError,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
    VanteId,
    normalize_domain,
)

type Endpoint = IdEndpoint | RefEndpoint

CRTSH_URL = "https://crt.sh/"

SEARCH_TIMEOUT = 30.0
"""Seconds one search may take: crt.sh is often slow, and the run's client waits much longer."""
DOWNLOAD_TIMEOUT = 15.0
"""Seconds one certificate download may take."""

TIMEOUT = timedelta(hours=2)
"""The manifest's timeout for one run, however many domains it takes."""
MARGIN = timedelta(minutes=5)
"""How long before `TIMEOUT` the run starts no more requests. It covers the slowest request,
four attempts of `SEARCH_TIMEOUT` and 90 s of waits, so the run ends with what it found."""

_POLICY = RetryPolicy(statuses=RETRIED_STATUSES | {404}, timeouts=True)
"""crt.sh answers 404 and 502, or times out, under load: all of them are worth a retry."""

_CERTIFICATE_ERRORS = (ValueError, x509.DuplicateExtension, x509.UnsupportedGeneralNameType)
"""What `cryptography` raises for a download that isn't a certificate it can read."""


def _clock() -> float:
    # The one place the run reads the time; tests replace it to reach the deadline.
    return time.monotonic()


def _as_utc(value: datetime) -> datetime:
    # crt.sh writes UTC without an offset; compare every timestamp as aware.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class _Match(BaseModel):
    """One row of a crt.sh JSON search: a certificate and the names it matched with."""

    id: int
    name_value: str
    not_before: Annotated[datetime, AfterValidator(_as_utc)]


_SEARCH = TypeAdapter(list[_Match])


class CrtshAdapter:
    """Looks up a batch of domains in crt.sh's certificate transparency search.

    For each input domain it searches crt.sh twice, for the domain itself and for
    `%.<domain>`, and records every name at or under the domain. A name other than the input
    gets `subdomain_of` to it. A wildcard name such as `*.dev.example.org` maps to its base name,
    `dev.example.org`, which gets a `wildcard` attribute, an input domain included. Names
    outside the domain are left to the artifact.

    crt.sh's JSON has no fingerprint, so the adapter downloads the newest certificates, up to
    `crtsh.max_certificates` per domain, and records each as a Certificate keyed by the SHA-256
    of its DER, with its issuer and validity as attributes and `covers` to each name at or under
    the domain in its subject or subject alternative names. A `covers` to a name the certificate
    holds only as a wildcard has the `wildcard` attribute too. Each successful answer is kept as
    an artifact, and a certificate shared by several domains is downloaded once.

    Requests go through a `SourceClient` that also retries 404 and timeouts, as crt.sh answers
    with both under load. A domain whose searches or downloads can't be completed is reported
    `failed`, or `rate_limited` if crt.sh kept rate limiting, keeping what did arrive; the
    other domains go on. One domain can take close to an hour when crt.sh stays slow, so a
    run starts no request after `TIMEOUT - MARGIN` and reports the domains it didn't finish
    `failed`, rather than hitting its timeout and losing everything.
    """

    manifest = AdapterManifest(
        name="crtsh",
        version=__version__,
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN, EntityType.CERTIFICATE}),
        scope=AdapterScope.PASSIVE,
        batch=True,
        timeout=TIMEOUT,
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(self, context: RunContext[CrtshSettings]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        crtsh = _Crtsh(SourceClient(context.http, policy=_POLICY), _clock() + _budget())
        input_ids = _input_ids(context.inputs)
        batch = _Batch(input_ids)
        for domain, subject in input_ids.items():
            lookup = _DomainLookup(domain, subject, crtsh, batch, context.artifact_dir)
            async for artifact in lookup.search():
                yield artifact
            async for artifact in lookup.download(context.settings.max_certificates):
                yield artifact
            if lookup.failure is not None:
                yield lookup.failure
        for record in batch.records():
            yield record


def _budget() -> float:
    return (TIMEOUT - MARGIN).total_seconds()


@dataclass
class _Crtsh:
    """One run's requests to crt.sh, up to its deadline on `_clock`."""

    source: SourceClient
    deadline: float
    downloads: dict[int, bytes] = field(default_factory=dict)
    """The certificates downloaded so far, by their crt.sh ID."""

    async def get(
        self, subject: VanteId, params: dict[str, str], timeout: float
    ) -> bytes | SubjectOutcomeRecord:
        """The body of a successful answer, or `subject`'s outcome if there is none.

        Past the deadline nothing is sent and the outcome is `failed`; once crt.sh has rate
        limited the run, `rate_limited`.
        """
        if not self.source.rate_limited and _clock() >= self.deadline:
            return SubjectOutcomeRecord(subject=subject, status="failed")
        try:
            response = await self.source.send("GET", CRTSH_URL, params=params, timeout=timeout)
        except SourceError as error:
            return error.outcome(subject)
        if not response.is_success:
            return SubjectOutcomeRecord(subject=subject, status="failed")
        return response.content


@dataclass
class _DomainLookup:
    """One input domain's searches and downloads, which add what they find to the batch."""

    domain: str
    subject: VanteId
    crtsh: _Crtsh
    batch: "_Batch"
    artifact_dir: Path
    failure: SubjectOutcomeRecord | None = None
    """The domain's outcome if a request or an answer failed, the last one that did."""
    _matches: dict[int, _Match] = field(default_factory=dict)

    async def search(self) -> AsyncIterator[ArtifactRecord]:
        """Search for the domain and the names under it; each answer as an artifact."""
        for suffix, query in (("exact", self.domain), ("subdomains", f"%.{self.domain}")):
            got = await self.crtsh.get(
                self.subject, {"q": query, "output": "json", "deduplicate": "Y"}, SEARCH_TIMEOUT
            )
            if isinstance(got, SubjectOutcomeRecord):
                self.failure = got
                continue
            yield _capture(self.artifact_dir, f"{self.subject}-{suffix}.json", got)
            try:
                rows = _SEARCH.validate_json(got)
            except ValidationError:
                self.failure = SubjectOutcomeRecord(subject=self.subject, status="failed")
                continue
            values = (name for row in rows for name in row.name_value.splitlines())
            self.batch.add_names(self.domain, _Names.under(self.domain, values))
            self._matches.update((row.id, row) for row in rows)

    async def download(self, limit: int) -> AsyncIterator[ArtifactRecord]:
        """Read the newest `limit` certificates found; each new download as an artifact."""
        newest = sorted(self._matches.values(), key=lambda m: (m.not_before, m.id), reverse=True)
        for match in newest[:limit]:
            data = self.crtsh.downloads.get(match.id)
            if data is None:
                got = await self.crtsh.get(self.subject, {"d": str(match.id)}, DOWNLOAD_TIMEOUT)
                if isinstance(got, SubjectOutcomeRecord):
                    self.failure = got
                    continue
                data = self.crtsh.downloads[match.id] = got
                yield _capture(self.artifact_dir, f"{match.id}.crt", data)
            try:
                self.batch.add_certificate(self.domain, _load(data))
            except _CERTIFICATE_ERRORS:
                self.failure = SubjectOutcomeRecord(subject=self.subject, status="failed")


def _input_ids(inputs: Sequence[InputEntity]) -> dict[str, VanteId]:
    """Map each input domain's normalized key, which is also what crt.sh is asked, to its ID."""
    input_ids: dict[str, VanteId] = {}
    for entity in inputs:
        if entity.type is not EntityType.DOMAIN:
            raise ValueError(
                f"the crtsh adapter accepts only domains, got {entity.type} {entity.id}"
            )
        input_ids.setdefault(normalize_domain(entity.value), entity.id)
    return input_ids


@dataclass
class _Names:
    """Names at or under one domain, by how they appeared: as themselves or as `*.<name>`."""

    exact: set[str] = field(default_factory=set)
    wildcard: set[str] = field(default_factory=set)

    @classmethod
    def under(cls, domain: str, values: Iterable[str]) -> "_Names":
        names = cls()
        for value in values:
            value = value.strip()
            found = names.wildcard if value.startswith("*.") else names.exact
            try:
                name = normalize_domain(value.removeprefix("*."))
            except InvalidIdentifierError:
                continue
            if name == domain or name.endswith(f".{domain}"):
                found.add(name)
        return names

    def all(self) -> list[str]:
        return sorted(self.exact | self.wildcard)


def _load(data: bytes) -> x509.Certificate:
    """Read a download, which crt.sh serves as PEM; DER is accepted too."""
    if data.lstrip().startswith(b"-----BEGIN"):
        return x509.load_pem_x509_certificate(data)
    return x509.load_der_x509_certificate(data)


def _certificate_names(certificate: x509.Certificate) -> Iterable[str]:
    """The DNS names in a certificate's subject common name and subject alternative names."""
    for attribute in certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME):
        if isinstance(attribute.value, str):
            yield attribute.value
    try:
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return
    yield from san.value.get_values_for_type(x509.DNSName)


def _certificate_record(ref: str, certificate: x509.Certificate) -> EntityRecord:
    """The Certificate entity: the SHA-256 of its DER, with its issuer and validity."""
    return EntityRecord(
        ref=ref,
        type=EntityType.CERTIFICATE,
        value=certificate.fingerprint(hashes.SHA256()).hex(),
        attributes={
            "issuer": certificate.issuer.rfc4514_string(),
            "not_before": certificate.not_valid_before_utc.isoformat(),
            "not_after": certificate.not_valid_after_utc.isoformat(),
        },
    )


def _capture(directory: Path, path: str, data: bytes) -> ArtifactRecord:
    (directory / path).write_bytes(data)
    media_type = "application/json" if path.endswith(".json") else "application/x-pem-file"
    return ArtifactRecord(path=path, sha256=hashlib.sha256(data).hexdigest(), media_type=media_type)


class _Batch:
    """The entity and relation records of one run, shared across overlapping domains.

    Input domains are relation endpoints by vante ID. One gets an entity record only to carry
    its `wildcard` attribute, which ingest merges into it. Every other name becomes one entity
    record, and every certificate one per normalized key; refs are `domain-1` or
    `certificate-1` onwards.
    """

    def __init__(self, input_ids: dict[str, VanteId]) -> None:
        self._input_ids = input_ids
        self._domains: dict[str, EntityRecord] = {}
        self._certificates: dict[str, EntityRecord] = {}
        self._relations: dict[tuple[RelationType, Endpoint, Endpoint], RelationRecord] = {}

    def records(self) -> list[ContractRecord]:
        return [*self._domains.values(), *self._certificates.values(), *self._relations.values()]

    def add_names(self, domain: str, names: _Names, certificate: RefEndpoint | None = None) -> None:
        """Record `names`, found under the input `domain`, and what `certificate` covers."""
        parent = IdEndpoint(id=self._input_ids[domain])
        for name in names.all():
            endpoint = self._endpoint(name, wildcard=name in names.wildcard)
            if name != domain:
                self._relate(RelationType.SUBDOMAIN_OF, endpoint, parent, {})
            if certificate is not None:
                only_wildcard = name not in names.exact
                attributes: dict[str, JsonValue] = {"wildcard": True} if only_wildcard else {}
                self._relate(RelationType.COVERS, certificate, endpoint, attributes)

    def add_certificate(self, domain: str, certificate: x509.Certificate) -> None:
        """Record a downloaded certificate and the names under `domain` it covers.

        A certificate that names nothing under the domain is left to its artifact.
        """
        names = _Names.under(domain, _certificate_names(certificate))
        if not names.all():
            return
        record = _certificate_record(f"certificate-{len(self._certificates) + 1}", certificate)
        record = self._certificates.setdefault(record.value, record)
        self.add_names(domain, names, RefEndpoint(ref=record.ref))

    def _endpoint(self, name: str, *, wildcard: bool) -> Endpoint:
        input_id = self._input_ids.get(name)
        if input_id is not None and not wildcard:
            return IdEndpoint(id=input_id)
        record = self._domains.get(name)
        if record is None:
            record = EntityRecord(
                ref=f"domain-{len(self._domains) + 1}", type=EntityType.DOMAIN, value=name
            )
            self._domains[name] = record
        if wildcard:
            record.attributes["wildcard"] = True
        return IdEndpoint(id=input_id) if input_id is not None else RefEndpoint(ref=record.ref)

    def _relate(
        self,
        relation_type: RelationType,
        source: Endpoint,
        target: Endpoint,
        attributes: dict[str, JsonValue],
    ) -> None:
        """Record a relation once. A `covers` stays wildcard only if every sighting was."""
        key = (relation_type, source, target)
        relation = self._relations.get(key)
        if relation is None:
            self._relations[key] = RelationRecord(
                type=relation_type, source=source, target=target, attributes=dict(attributes)
            )
        elif not attributes:
            relation.attributes.pop("wildcard", None)
