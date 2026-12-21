"""The native crtsh adapter: certificate transparency lookups through crt.sh."""

import hashlib
from collections.abc import AsyncIterator, Iterable, Sequence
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

_POLICY = RetryPolicy(statuses=RETRIED_STATUSES | {404}, timeouts=True)
"""crt.sh answers 404 and 502, or times out, under load: all of them are worth a retry."""

_CERTIFICATE_ERRORS = (ValueError, x509.DuplicateExtension, x509.UnsupportedGeneralNameType)
"""What `cryptography` raises for a download that isn't a certificate it can read."""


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
    `dev.example.org`, which carries a `wildcard` attribute. Names outside the domain are left
    to the artifact.

    crt.sh's JSON has no fingerprint, so the adapter downloads the newest certificates, up to
    `crtsh.max_certificates` per domain, and records each as a Certificate keyed by the SHA-256
    of its DER, with its issuer and validity as attributes and `covers` to each name at or under
    the domain in its subject or subject alternative names. A `covers` reached through a
    wildcard name has the `wildcard` attribute too. Every search answer and download is kept as
    an artifact.

    Requests go through a `SourceClient` that also retries 404 and timeouts, as crt.sh answers
    with both under load. A domain whose searches or downloads can't be completed is reported
    `failed`, or `rate_limited` if crt.sh kept rate limiting, keeping what did arrive; the
    other domains go on. One domain takes at most 2 searches and `max_certificates` downloads,
    each up to four attempts of `SEARCH_TIMEOUT` or `DOWNLOAD_TIMEOUT` plus 90 s of waits:
    about 57 minutes in the worst case at the default of 20 certificates.
    """

    manifest = AdapterManifest(
        name="crtsh",
        version=__version__,
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN, EntityType.CERTIFICATE}),
        scope=AdapterScope.PASSIVE,
        batch=True,
        timeout=timedelta(hours=2),
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(self, context: RunContext[CrtshSettings]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        source = SourceClient(context.http, policy=_POLICY)
        input_ids = _input_ids(context.inputs)
        batch = _Batch(input_ids)
        for domain, subject in input_ids.items():
            failure: SubjectOutcomeRecord | None = None
            matches: dict[int, _Match] = {}
            for label, query in (("subject", domain), ("subdomains", f"%.{domain}")):
                try:
                    response = await source.send(
                        "GET",
                        CRTSH_URL,
                        params={"q": query, "output": "json", "deduplicate": "Y"},
                        timeout=SEARCH_TIMEOUT,
                    )
                except SourceError as error:
                    failure = error.outcome(subject)
                    if source.rate_limited:
                        break
                    continue
                if not response.is_success:
                    failure = SubjectOutcomeRecord(subject=subject, status="failed")
                    continue
                yield _capture(
                    context.artifact_dir,
                    f"{subject}-{label}.json",
                    response.content,
                    "application/json",
                )
                try:
                    rows = _SEARCH.validate_json(response.content)
                except ValidationError:
                    failure = SubjectOutcomeRecord(subject=subject, status="failed")
                    continue
                names = (name for row in rows for name in row.name_value.splitlines())
                batch.add_names(domain, _names(names, domain))
                matches.update((row.id, row) for row in rows)
            newest = sorted(matches.values(), key=lambda m: (m.not_before, m.id), reverse=True)
            for match in newest[: context.settings.max_certificates]:
                if source.rate_limited:
                    failure = SubjectOutcomeRecord(subject=subject, status="rate_limited")
                    break
                try:
                    response = await source.send(
                        "GET", CRTSH_URL, params={"d": str(match.id)}, timeout=DOWNLOAD_TIMEOUT
                    )
                except SourceError as error:
                    failure = error.outcome(subject)
                    continue
                if not response.is_success:
                    failure = SubjectOutcomeRecord(subject=subject, status="failed")
                    continue
                yield _capture(
                    context.artifact_dir,
                    f"{subject}-{match.id}.crt",
                    response.content,
                    "application/pkix-cert",
                )
                try:
                    batch.add_certificate(domain, _load(response.content))
                except _CERTIFICATE_ERRORS:
                    failure = SubjectOutcomeRecord(subject=subject, status="failed")
            if failure is not None:
                yield failure
        for record in batch.records():
            yield record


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


def _names(values: Iterable[str], domain: str) -> dict[str, bool]:
    """The names at or under `domain`, each mapped to whether it appeared as a wildcard."""
    names: dict[str, bool] = {}
    for value in values:
        value = value.strip()
        wildcard = value.startswith("*.")
        try:
            name = normalize_domain(value.removeprefix("*."))
        except InvalidIdentifierError:
            continue
        if name == domain or name.endswith(f".{domain}"):
            names[name] = names.get(name, False) or wildcard
    return names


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


def _capture(directory: Path, path: str, data: bytes, media_type: str) -> ArtifactRecord:
    (directory / path).write_bytes(data)
    return ArtifactRecord(path=path, sha256=hashlib.sha256(data).hexdigest(), media_type=media_type)


class _Batch:
    """The entity and relation records of one run, shared across overlapping domains.

    Input domains are relation endpoints by vante ID and never entity records. Every other
    name becomes one entity record, `domain-1` onwards, and every certificate one per
    fingerprint, `certificate-1` onwards.
    """

    def __init__(self, input_ids: dict[str, VanteId]) -> None:
        self._input_ids = input_ids
        self._domains: dict[str, EntityRecord] = {}
        self._certificates: dict[str, EntityRecord] = {}
        self._relations: dict[tuple[RelationType, Endpoint, Endpoint], RelationRecord] = {}

    def records(self) -> list[ContractRecord]:
        return [*self._domains.values(), *self._certificates.values(), *self._relations.values()]

    def add_names(
        self, domain: str, names: dict[str, bool], certificate: RefEndpoint | None = None
    ) -> None:
        """Record `names`, found under the input `domain`, and what `certificate` covers."""
        parent = IdEndpoint(id=self._input_ids[domain])
        for name, wildcard in names.items():
            endpoint = self._endpoint(name, wildcard)
            if name != domain:
                self._relate(RelationType.SUBDOMAIN_OF, endpoint, parent, {})
            if certificate is not None:
                self._relate(
                    RelationType.COVERS,
                    certificate,
                    endpoint,
                    {"wildcard": True} if wildcard else {},
                )

    def add_certificate(self, domain: str, certificate: x509.Certificate) -> None:
        """Record a downloaded certificate and the names under `domain` it covers.

        A certificate that names nothing under the domain is left to its artifact.
        """
        names = _names(_certificate_names(certificate), domain)
        if not names:
            return
        fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
        record = self._certificates.get(fingerprint)
        if record is None:
            record = EntityRecord(
                ref=f"certificate-{len(self._certificates) + 1}",
                type=EntityType.CERTIFICATE,
                value=fingerprint,
                attributes={
                    "issuer": certificate.issuer.rfc4514_string(),
                    "not_before": certificate.not_valid_before_utc.isoformat(),
                    "not_after": certificate.not_valid_after_utc.isoformat(),
                },
            )
            self._certificates[fingerprint] = record
        self.add_names(domain, names, RefEndpoint(ref=record.ref))

    def _endpoint(self, name: str, wildcard: bool) -> Endpoint:
        input_id = self._input_ids.get(name)
        if input_id is not None:
            return IdEndpoint(id=input_id)
        record = self._domains.get(name)
        if record is None:
            record = EntityRecord(
                ref=f"domain-{len(self._domains) + 1}", type=EntityType.DOMAIN, value=name
            )
            self._domains[name] = record
        if wildcard:
            record.attributes["wildcard"] = True
        return RefEndpoint(ref=record.ref)

    def _relate(
        self,
        relation_type: RelationType,
        source: Endpoint,
        target: Endpoint,
        attributes: dict[str, JsonValue],
    ) -> None:
        """Record a relation once, adding the attributes a repeat of it brings."""
        key = (relation_type, source, target)
        relation = self._relations.get(key)
        if relation is None:
            self._relations[key] = RelationRecord(
                type=relation_type, source=source, target=target, attributes=dict(attributes)
            )
        else:
            relation.attributes.update(attributes)
