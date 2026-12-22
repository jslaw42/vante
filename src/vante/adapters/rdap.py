"""The native rdap adapter: registration data for domains and IP addresses over RDAP."""

import hashlib
import ipaddress
import json
import os
import tempfile
import time
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit

import httpx2
from pydantic import AwareDatetime, BaseModel, Field, JsonValue, ValidationError

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterScope, InputEntity, RunContext
from vante.adapters.http import SourceClient, SourceError
from vante.redaction import redact_url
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
    normalize_email,
    normalize_ip,
    normalize_phone,
    normalized_key,
)
from vante.schema.entities import normalize_registry_identifier

type Endpoint = IdEndpoint | RefEndpoint
type Network = ipaddress.IPv4Network | ipaddress.IPv6Network
type BootstrapKind = Literal["dns", "ipv4", "ipv6"]

BOOTSTRAP_URL = "https://data.iana.org/rdap/"
"""Where IANA publishes the RDAP bootstrap files (RFC 9224): `dns.json`, `ipv4.json` and
`ipv6.json` name the authoritative RDAP servers for each top-level domain and address block."""

FRESH_FOR = timedelta(hours=24)
"""How long a cached bootstrap file is used without asking IANA whether it changed."""

REQUEST_TIMEOUT = 20.0
"""Seconds one request to IANA or an RDAP server may take."""

MAX_REDIRECTS = 3
"""How many redirects between RDAP servers one lookup follows, such as from one RIR to another
for a block transferred between them."""

TIMEOUT = timedelta(hours=2)
"""The manifest's timeout for one run, however many subjects it takes."""
MARGIN = timedelta(minutes=16)
"""How long before `TIMEOUT` the run starts no more lookups. It covers up to five
requests of four attempts of `REQUEST_TIMEOUT` and their waits, so the run ends with what
it found."""

RDAP_MEDIA_TYPE = "application/rdap+json"

_REDIRECTS = frozenset({301, 302, 303, 307, 308})

_RIRS = {
    "afrinic.net": "afrinic",
    "apnic.net": "apnic",
    "arin.net": "arin",
    "lacnic.net": "lacnic",
    "ripe.net": "ripe",
}
"""The regional internet registries by the domain their RDAP servers are under. A holder's
`rir-org` identifier names the registry whose server answered."""

_UNCHANGING_EVENTS = frozenset({"last update of rdap database"})
"""Events that say when the answer was made, not anything about the registration: they would
change the attributes on every run."""

_PLACEHOLDERS = (
    "redacted",
    "not disclosed",
    "data protected",
    "statutory masking",
    "withheld for privacy",
    "privacy service",
    "non-public data",
    "please query the rdap service",
)
"""Text a registry or registrar writes in place of a redacted value, matched case-insensitively
anywhere in it. Such a value is treated as redacted even without a `redacted` entry."""

_REGISTRANT_FIELDS = {
    "registrant name": "fn",
    "registrant organization": "org",
    "registrant email": "email",
    "registrant phone": "tel",
}
"""RFC 9537 redaction names, as ICANN's RDAP Response Profile uses them, by the vCard property
they redact on the registrant."""


def _clock() -> float:
    # The one place the run reads the monotonic time; tests replace it to reach the deadline.
    return time.monotonic()


def _now() -> datetime:
    # The one place the run reads the wall clock, for bootstrap freshness; tests replace it.
    return datetime.now(UTC)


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
        bootstraps = _Bootstraps(source, context.settings.cache_dir)
        batch = _Batch(_input_ids(context.inputs))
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
        input_ids.setdefault((entity.type, _key(entity.type, entity.value)), entity.id)
    return input_ids


async def _look_up(
    subject: InputEntity,
    bootstraps: "_Bootstraps",
    source: SourceClient,
    batch: "_Batch",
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
        answer = await _request(source, subject.id, base + path, bootstrap.hosts)
    except (ValueError, httpx2.InvalidURL):
        return [failed]
    if answer is None or isinstance(answer, SubjectOutcomeRecord):
        return [] if answer is None else [answer]
    url, body = answer
    batch.endpoints[str(subject.id)] = redact_url(url)
    artifact = _capture(context.artifact_dir, f"{subject.id}.json", body, RDAP_MEDIA_TYPE)
    try:
        if subject.type is EntityType.DOMAIN:
            domain = _Domain.model_validate_json(body)
            if normalize_domain(domain.ldh_name) != key:
                return [artifact, failed]
            batch.add_domain(subject.id, key, domain)
        else:
            network = _Network.model_validate_json(body)
            batch.add_network(subject.id, key, network, network.cidrs(), _rir(url))
    except (ValidationError, ValueError):
        return [artifact, failed]
    return [artifact]


def _key(entity_type: EntityType, value: str) -> str:
    """The normalized key of a hard identifier; raises `ValueError` for an invalid one."""
    key = normalized_key(entity_type, value)
    if key is None:
        raise ValueError(f"{entity_type} has no normalized key")
    return key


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


# Bootstrap files


class _BootstrapFile(BaseModel):
    """What vante reads from an IANA bootstrap file: its services, each a list of entries
    (top-level domains or CIDR blocks) and the base URLs of the servers for them."""

    services: list[tuple[list[str], list[str]]]


class _CachedBootstrap(_BootstrapFile):
    """A bootstrap file in the cache, with what it takes to revalidate it."""

    etag: str | None = None
    last_modified: str | None = None
    checked_at: AwareDatetime
    """When IANA last confirmed or sent it."""


@dataclass(frozen=True)
class _Bootstrap:
    """One bootstrap file's servers, by the `https` base URL each entry names first."""

    services: list[tuple[list[str], list[str]]]

    @property
    def hosts(self) -> frozenset[str]:
        """The hosts of every `https` server the file names: where a redirect may go."""
        return frozenset(
            host
            for _, urls in self.services
            for url in urls
            if url.startswith("https://") and (host := urlsplit(url).hostname) is not None
        )

    def server_for_domain(self, domain: str) -> str | None:
        """The base URL for `domain`: the entry matching most of its trailing labels."""
        servers = {entry.lower(): urls for entries, urls in self.services for entry in entries}
        labels = domain.split(".")
        for start in range(len(labels)):
            urls = servers.get(".".join(labels[start:]))
            if urls is not None:
                return _https(urls)
        return None

    def server_for_ip(self, address: str) -> str | None:
        """The base URL for `address`: the entry with the longest prefix that holds it."""
        ip = ipaddress.ip_address(address)
        best: tuple[int, list[str]] | None = None
        for entries, urls in self.services:
            for entry in entries:
                try:
                    network = ipaddress.ip_network(entry)
                except ValueError:
                    continue
                if ip in network and (best is None or network.prefixlen > best[0]):
                    best = (network.prefixlen, urls)
        return None if best is None else _https(best[1])


def _https(urls: Iterable[str]) -> str | None:
    """The first `https` base URL, ending in `/`; plain `http` is never used."""
    for url in urls:
        if url.startswith("https://"):
            return url if url.endswith("/") else f"{url}/"
    return None


class _Bootstraps:
    """One run's bootstrap files, read from the cache or IANA once each."""

    def __init__(self, source: SourceClient, cache_dir: Path) -> None:
        self._source = source
        self._cache_dir = cache_dir
        self._files: dict[BootstrapKind, _Bootstrap | SourceError] = {}

    async def get(self, kind: BootstrapKind) -> _Bootstrap:
        """The bootstrap file `kind`; raises `SourceError` when there is neither a cached
        copy nor one from IANA. A failure is remembered for the rest of the run."""
        found = self._files.get(kind)
        if found is None:
            try:
                found = _Bootstrap(await self._fetch(kind))
            except SourceError as error:
                found = error
            self._files[kind] = found
        if isinstance(found, SourceError):
            raise found
        return found

    async def _fetch(self, kind: BootstrapKind) -> list[tuple[list[str], list[str]]]:
        path = self._cache_dir / f"{kind}.json"
        cached = _read_cache(path)
        now = _now()
        if cached is not None and now - cached.checked_at < FRESH_FOR:
            return cached.services
        headers: dict[str, str] = {}
        if cached is not None and cached.etag is not None:
            headers["If-None-Match"] = cached.etag
        if cached is not None and cached.last_modified is not None:
            headers["If-Modified-Since"] = cached.last_modified
        url = f"{BOOTSTRAP_URL}{kind}.json"
        try:
            response = await self._source.send(
                "GET", url, headers=headers, timeout=REQUEST_TIMEOUT, follow_redirects=False
            )
            fresh = _revalidated(cached, response, now)
        except SourceError:
            if cached is None:
                raise
            return cached.services  # a stale copy beats no lookup at all
        _write_cache(path, fresh)
        return fresh.services


def _revalidated(
    cached: _CachedBootstrap | None, response: httpx2.Response, now: datetime
) -> _CachedBootstrap:
    """The cache entry IANA's `response` leaves; raises `SourceError` for an unusable one."""
    if response.status_code == 304 and cached is not None:
        return cached.model_copy(update={"checked_at": now})
    if not response.is_success:
        raise SourceError(f"GET {response.request.url} answered {response.status_code}")
    try:
        file = _BootstrapFile.model_validate_json(response.content)
    except ValidationError:
        raise SourceError(f"GET {response.request.url} answered no bootstrap file") from None
    return _CachedBootstrap(
        services=file.services,
        etag=response.headers.get("etag"),
        last_modified=response.headers.get("last-modified"),
        checked_at=now,
    )


def _read_cache(path: Path) -> _CachedBootstrap | None:
    """The cached bootstrap file at `path`, or `None` when it is missing or unreadable."""
    try:
        return _CachedBootstrap.model_validate_json(path.read_bytes())
    except (OSError, ValidationError):
        return None


def _write_cache(path: Path, entry: _CachedBootstrap) -> None:
    """Replace the cache entry atomically. A cache that can't be written costs a request next
    time, nothing more."""
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(entry.model_dump_json().encode())
            Path(temporary).replace(path)
        except OSError:
            Path(temporary).unlink(missing_ok=True)
            raise


# Lookups


async def _request(
    client: SourceClient, subject: VanteId, url: str, hosts: frozenset[str]
) -> tuple[str, bytes] | SubjectOutcomeRecord | None:
    """The URL that answered and its body, `None` if the server has no such record, or
    `subject`'s outcome when the lookup failed.

    Redirects are followed, up to `MAX_REDIRECTS`, only to `https` URLs on `hosts`.
    """
    failed = SubjectOutcomeRecord(subject=subject, status="failed")
    for _ in range(MAX_REDIRECTS + 1):
        try:
            response = await client.send(
                "GET",
                url,
                headers={"Accept": RDAP_MEDIA_TYPE},
                timeout=REQUEST_TIMEOUT,
                follow_redirects=False,
            )
        except SourceError as error:
            return error.outcome(subject)
        if response.status_code in _REDIRECTS:
            target = urljoin(url, response.headers.get("location", ""))
            parts = urlsplit(target)
            if (
                parts.scheme != "https"
                or parts.hostname not in hosts
                or parts.port not in (None, 443)
                or parts.username is not None
            ):
                return failed
            url = target
            continue
        if response.status_code == 404:
            return None
        if not response.is_success:
            return failed
        return url, response.content
    return failed


# Answers


class _Event(BaseModel):
    action: str = Field(alias="eventAction")
    date: str = Field(alias="eventDate")


class _PublicId(BaseModel):
    type: str
    identifier: str


class _Entity(BaseModel):
    handle: str | None = None
    roles: list[str] = []
    vcard: list[JsonValue] = Field(default_factory=list, alias="vcardArray")
    public_ids: list[_PublicId] = Field(default_factory=list, alias="publicIds")

    def properties(self, name: str) -> list[tuple[dict[str, JsonValue], JsonValue]]:
        """The parameters and value of each `name` property of the entity's vCard (RFC 7095)."""
        found: list[tuple[dict[str, JsonValue], JsonValue]] = []
        if len(self.vcard) < 2 or not isinstance(self.vcard[1], list):
            return found
        for item in self.vcard[1]:
            if (
                isinstance(item, list)
                and len(item) >= 4
                and item[0] == name
                and isinstance(item[1], dict)
            ):
                found.append((item[1], item[3]))
        return found

    def text(self, name: str) -> str | None:
        """The first `name` property's text, or its first component for a structured value;
        `None` when it is absent, empty or a redaction placeholder."""
        for _, value in self.properties(name):
            if isinstance(value, list):
                value = next((part for part in value if isinstance(part, str) and part), None)
            if isinstance(value, str) and not _placeholder(value):
                return value.strip()
        return None


class _Redaction(BaseModel):
    name: dict[str, JsonValue] = {}

    pre_path: str = Field("", alias="prePath")
    post_path: str = Field("", alias="postPath")

    def names(self) -> set[str]:
        """The redacted field's names, as `type` or `description` give them, in lower case."""
        return {
            value.strip().lower()
            for key in ("type", "description")
            if isinstance(value := self.name.get(key), str)
        }


class _Nameserver(BaseModel):
    ldh_name: str | None = Field(None, alias="ldhName")


class _Domain(BaseModel):
    ldh_name: str = Field(alias="ldhName")
    object_class: Literal["domain"] = Field(alias="objectClassName")
    status: list[str] = []
    events: list[_Event] = []
    nameservers: list[_Nameserver] = []
    entities: list[_Entity] = []
    redacted: list[_Redaction] = []

    def with_role(self, role: str) -> list[_Entity]:
        return [entity for entity in self.entities if role in entity.roles]

    def redacted_fields(self) -> set[str]:
        """The registrant's vCard properties the answer says it redacted."""
        fields = set()
        for redaction in self.redacted:
            names = redaction.names()
            fields.update(field for name, field in _REGISTRANT_FIELDS.items() if name in names)
            for path in (redaction.pre_path, redaction.post_path):
                path = path.lower().replace('"', "'")
                if "registrant" in path or any("registrant" in name for name in names):
                    fields.update(
                        field for field in _REGISTRANT_FIELDS.values() if f"'{field}'" in path
                    )
        return fields


class _Cidr(BaseModel):
    v4prefix: str | None = None
    v6prefix: str | None = None
    length: int


class _Network(BaseModel):
    object_class: Literal["ip network"] = Field(alias="objectClassName")
    handle: str | None = None
    name: str | None = None
    type: str | None = None
    country: str | None = None
    parent_handle: str | None = Field(None, alias="parentHandle")
    start_address: str = Field(alias="startAddress")
    end_address: str = Field(alias="endAddress")
    status: list[str] = []
    events: list[_Event] = []
    entities: list[_Entity] = []
    cidrs0: list[_Cidr] = Field(default_factory=list, alias="cidr0_cidrs")

    def cidrs(self) -> list[Network]:
        """The allocation's CIDR blocks: as the cidr0 extension lists them, or else the
        fewest that cover its address range. Raises `ValueError` for an invalid one."""
        start = ipaddress.ip_address(self.start_address)
        end = ipaddress.ip_address(self.end_address)
        if start.version != end.version:
            raise ValueError("an address range across IP versions")
        if not self.cidrs0:
            return list(ipaddress.summarize_address_range(start, end))
        blocks = [
            ipaddress.ip_network(f"{cidr.v4prefix or cidr.v6prefix}/{cidr.length}")
            for cidr in self.cidrs0
        ]
        # The extension must cover the declared range exactly, with no gaps or overlaps.
        cursor = int(start)
        for block in sorted(blocks, key=lambda block: int(block.network_address)):
            if block.version != start.version or int(block.network_address) != cursor:
                raise ValueError("inconsistent allocation CIDRs")
            cursor += block.num_addresses
        if cursor != int(end) + 1:
            raise ValueError("inconsistent allocation end")
        return blocks

    def attributes(self) -> dict[str, JsonValue]:
        attributes: dict[str, JsonValue] = {
            "handle": self.handle,
            "name": self.name,
            "type": self.type,
            "country": self.country,
            "parent_handle": self.parent_handle,
            "start_address": self.start_address,
            "end_address": self.end_address,
        }
        attributes.update(_registration(self.status, self.events))
        return {key: value for key, value in attributes.items() if value is not None}


def _placeholder(value: str) -> bool:
    """Whether `value` is empty or stands in for a redacted one."""
    text = value.strip().lower()
    return not text or any(marker in text for marker in _PLACEHOLDERS)


def _registration(status: list[str], events: list[_Event]) -> dict[str, JsonValue]:
    """The status and events of a registration as attributes."""
    attributes: dict[str, JsonValue] = {}
    if status:
        attributes["registration_status"] = list(status)
    dated: dict[str, list[JsonValue]] = {}
    for event in events:
        if event.action.lower() not in _UNCHANGING_EVENTS:
            dated.setdefault(event.action, []).append(event.date)
    if dated:
        attributes["registration_events"] = dict(dated)
    return attributes


def _phone(value: JsonValue) -> str | None:
    """A vCard `tel` value as E.164: `tel:+44.2079460000;ext=12` is `+442079460000`."""
    if not isinstance(value, str):
        return None
    number = value.strip().removeprefix("tel:").partition(";")[0]
    try:
        return normalize_phone(number)
    except InvalidIdentifierError:
        return None


def _is_fax(parameters: dict[str, JsonValue]) -> bool:
    types = parameters.get("type")
    names = {types} if isinstance(types, str) else types if isinstance(types, list) else []
    lowered = {name.lower() for name in names if isinstance(name, str)}
    return "fax" in lowered and "voice" not in lowered


# Records


class _Batch:
    """The entity and relation records of one run, shared across subjects.

    Inputs are relation endpoints by vante ID; an input domain also gets an entity record to
    carry its registration attributes, which ingest merges into it. Hard-identifier entities
    get one record per normalized key, and holders one per registry identifier. Refs are
    `<type>-1` onwards.
    """

    def __init__(self, input_ids: dict[tuple[EntityType, str], VanteId]) -> None:
        self.endpoints: dict[str, str] = {}
        self._input_ids = input_ids
        self._entities: dict[tuple[EntityType, str], EntityRecord] = {}
        self._relations: dict[tuple[RelationType, Endpoint, Endpoint], RelationRecord] = {}
        self._refs = count(1)

    def records(self) -> list[ContractRecord]:
        return [*self._entities.values(), *self._relations.values()]

    def add_domain(self, subject: VanteId, domain: str, answer: _Domain) -> None:
        """Record what a domain's answer says: registration, name servers and registrant."""
        attributes: dict[str, JsonValue] = {}
        for registrar in answer.with_role("registrar")[:1]:
            name = registrar.text("fn")
            if name is not None:
                attributes["registrar"] = name
            for public_id in registrar.public_ids:
                if public_id.type.lower() == "iana registrar id":
                    attributes["registrar_iana_id"] = public_id.identifier
        attributes.update(_registration(answer.status, answer.events))
        self._hard(EntityType.DOMAIN, domain, attributes)
        source = IdEndpoint(id=subject)
        for nameserver in answer.nameservers:
            if nameserver.ldh_name is None:
                continue
            with suppress(InvalidIdentifierError):
                target = self._hard(EntityType.DOMAIN, nameserver.ldh_name)
                self._relate(RelationType.NAME_SERVER, source, target)
        redacted = answer.redacted_fields()
        for registrant in answer.with_role("registrant"):
            for endpoint in self._registrant(registrant, redacted):
                self._relate(RelationType.REGISTERED, endpoint, source)

    def add_network(
        self,
        subject: VanteId,
        address: str,
        answer: _Network,
        cidrs: list[Network],
        rir: str | None,
    ) -> None:
        """Record an IP's allocation: its CIDRs, the one the address is in, and its holder."""
        ip = ipaddress.ip_address(address)
        if not any(ip in cidr for cidr in cidrs):
            raise ValueError("the allocation does not contain the input IP")
        attributes = answer.attributes()
        netblocks: list[Endpoint] = []
        for cidr in cidrs:
            netblock = self._hard(EntityType.NETBLOCK, str(cidr), attributes)
            netblocks.append(netblock)
            if ip in cidr:
                self._relate(RelationType.IN_NETBLOCK, IdEndpoint(id=subject), netblock)
        for holder in answer.entities:
            if "registrant" not in holder.roles:
                continue
            owner = self._holder(holder, rir)
            if owner is not None:
                for netblock in netblocks:
                    self._relate(RelationType.OWNS, owner, netblock)

    def _registrant(self, entity: _Entity, redacted: set[str]) -> list[Endpoint]:
        """The registrant's unredacted name, organization, emails and phones as entities."""
        name = None if "fn" in redacted else entity.text("fn")
        organization = None if "org" in redacted else entity.text("org")
        if (entity.text("kind") or "").lower() == "org":
            organization, name = organization or name, None
        elif name == organization:
            name = None
        endpoints: list[Endpoint] = []
        if name is not None:
            endpoints.append(self._soft(EntityType.PERSON, name))
        if organization is not None:
            endpoints.append(self._soft(EntityType.ORGANIZATION, organization))
        if "email" not in redacted:
            for _, value in entity.properties("email"):
                if isinstance(value, str) and not _placeholder(value):
                    with suppress(InvalidIdentifierError):
                        endpoints.append(self._hard(EntityType.EMAIL, normalize_email(value)))
        if "tel" not in redacted:
            for parameters, value in entity.properties("tel"):
                number = None if _is_fax(parameters) else _phone(value)
                if number is not None:
                    endpoints.append(self._hard(EntityType.PHONE, number))
        return endpoints

    def _holder(self, entity: _Entity, rir: str | None) -> Endpoint | None:
        """An allocation's holder as an Organization with its `rir-org` identifier, if it
        has a name; holders with one identifier share one record."""
        name = entity.text("fn") or entity.text("org")
        if name is None:
            return None
        identifier = None
        if rir is not None and entity.handle is not None:
            with suppress(InvalidIdentifierError):
                identifier = normalize_registry_identifier(f"rir-org:{rir}:{entity.handle}")
        if identifier is None:
            return self._soft(EntityType.ORGANIZATION, name)
        key = (EntityType.ORGANIZATION, identifier)
        record = self._entities.get(key)
        if record is None:
            record = self._entities[key] = EntityRecord(
                ref=self._ref(EntityType.ORGANIZATION),
                type=EntityType.ORGANIZATION,
                value=name,
                identifiers=(identifier,),
            )
        return RefEndpoint(ref=record.ref)

    def _hard(
        self, entity_type: EntityType, value: str, attributes: dict[str, JsonValue] | None = None
    ) -> Endpoint:
        """The endpoint for a hard identifier: its input's ID, or one record per key, which
        `attributes` are added to. An input gets a record only to carry attributes."""
        key = _key(entity_type, value)
        input_id = self._input_ids.get((entity_type, key))
        record = self._entities.get((entity_type, key))
        if record is None and (input_id is None or bool(attributes)):
            record = self._entities[(entity_type, key)] = EntityRecord(
                ref=self._ref(entity_type), type=entity_type, value=key
            )
        if record is not None and attributes is not None:
            record.attributes.update(attributes)
        if record is None or input_id is not None:
            return IdEndpoint(id=input_id)
        return RefEndpoint(ref=record.ref)

    def _soft(self, entity_type: EntityType, name: str) -> RefEndpoint:
        """A new record for a Person or Organization known only by name: names are shared, so
        two registrants with one name stay two entities."""
        ref = self._ref(entity_type)
        self._entities[(entity_type, f"#{ref}")] = EntityRecord(
            ref=ref, type=entity_type, value=name
        )
        return RefEndpoint(ref=ref)

    def _ref(self, entity_type: EntityType) -> str:
        return f"{entity_type.value}-{next(self._refs)}"

    def _relate(self, relation_type: RelationType, source: Endpoint, target: Endpoint) -> None:
        key = (relation_type, source, target)
        if key not in self._relations:
            self._relations[key] = RelationRecord(type=relation_type, source=source, target=target)
