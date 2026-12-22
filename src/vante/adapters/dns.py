"""The native DNS adapter: batched lookups over DNS over HTTPS (ADR-0019)."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from datetime import timedelta
from pathlib import Path

import dns.exception
import dns.message
import dns.name
import dns.rcode
import dns.rdata
import dns.rdataclass
import dns.rdatatype
import dns.rrset
import httpx2
from dns.rdtypes.ANY.CNAME import CNAME
from dns.rdtypes.ANY.MX import MX
from dns.rdtypes.ANY.NS import NS
from dns.rdtypes.IN.A import A
from dns.rdtypes.IN.AAAA import AAAA
from pydantic import JsonValue

from vante import __version__
from vante.adapters.base import (
    AdapterManifest,
    AdapterRunError,
    InputEntity,
    RunContext,
)
from vante.adapters.http import RateLimitedError, SourceClient, SourceError
from vante.config import DnsSettings
from vante.redaction import redact_url
from vante.schema import (
    AdapterScope,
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
    normalize_ip,
)

type Endpoint = IdEndpoint | RefEndpoint

MAX_CONCURRENT_QUERIES = 8
"""How many DoH queries one adapter run has in flight at once."""

_DNS_MESSAGE = "application/dns-message"
_ARTIFACT = "dns.json"
_QUERY_TYPES = (
    dns.rdatatype.A,
    dns.rdatatype.AAAA,
    dns.rdatatype.CNAME,
    dns.rdatatype.MX,
    dns.rdatatype.NS,
)


class DnsAdapter:
    """Looks up A, AAAA, CNAME, MX and NS records for a batch of domains.

    Each input domain is asked for every type through the run's HTTP client as an RFC 8484
    POST to the configured resolver. Every response, failed lookups included, goes into one
    JSON artifact. A NOERROR answer becomes records; NXDOMAIN, SERVFAIL and empty answers
    become none. A relation's TTL is the one in the first answer that states it. Queries go
    through a `SourceClient`, so a rate limit or server error is retried. A domain with a
    query the resolver kept rate limiting is reported `rate_limited`, keeping the answers that
    did arrive. Any other query that can't be completed, such as an HTTP error or a timeout,
    fails the whole run with `AdapterRunError`.
    """

    manifest = AdapterManifest(
        name="dns",
        version=__version__,
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN, EntityType.IP}),
        scope=AdapterScope.PASSIVE,
        batch=True,
        timeout=timedelta(minutes=2),
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(self, context: RunContext[DnsSettings]) -> AsyncIterator[ContractRecord]:
        input_ids = _input_ids(context.inputs)
        yield self.manifest.header()
        resolver = str(context.settings.resolver)
        batch = _Batch(input_ids)
        queries = [
            (subject, _make_query(name, rdtype))
            for name, subject in input_ids.items()
            for rdtype in _QUERY_TYPES
        ]
        responses = await _ask_all(SourceClient(context.http), resolver, [q for _, q in queries])
        captured: list[dict[str, object]] = []
        limited: dict[VanteId, None] = {}
        for (subject, query), response in zip(queries, responses, strict=True):
            question = query.question[0]
            if response is None:
                limited[subject] = None
                captured.append(
                    {
                        "name": _text(question.name),
                        "type": dns.rdatatype.to_text(question.rdtype),
                        "rate_limited": True,
                    }
                )
                continue
            rcode = response.rcode()
            captured.append(
                {
                    "name": _text(question.name),
                    "type": dns.rdatatype.to_text(question.rdtype),
                    "rcode": dns.rcode.to_text(rcode),
                    "response": response.to_text(),
                }
            )
            if rcode == dns.rcode.NOERROR:
                batch.add_answer(query, response)
        for record in batch.records():
            yield record
        for subject in limited:
            yield SubjectOutcomeRecord(subject=subject, status="rate_limited")
        capture: dict[str, object] = {"resolver": redact_url(resolver), "queries": captured}
        yield _write_artifact(context.artifact_dir, capture)


def _input_ids(inputs: Sequence[InputEntity]) -> dict[str, VanteId]:
    """Map each input domain's normalized key, which is also its query name, to its vante ID."""
    input_ids: dict[str, VanteId] = {}
    for entity in inputs:
        if entity.type is not EntityType.DOMAIN:
            raise ValueError(f"the dns adapter accepts only domains, got {entity.type} {entity.id}")
        input_ids.setdefault(normalize_domain(entity.value), entity.id)
    return input_ids


def _make_query(name: str, rdtype: dns.rdatatype.RdataType) -> dns.message.Message:
    query = dns.message.make_query(name, rdtype)
    query.id = 0  # RFC 8484 section 4.1: a fixed ID keeps responses cacheable.
    return query


async def _ask_all(
    source: SourceClient, resolver: str, queries: list[dns.message.Message]
) -> list[dns.message.Message | None]:
    """Send every query, at most `MAX_CONCURRENT_QUERIES` at a time, and return the answers.

    A query the resolver kept rate limiting has no answer, `None`. The first query that
    fails otherwise cancels the rest and fails the run.
    """
    limit = asyncio.Semaphore(MAX_CONCURRENT_QUERIES)

    async def ask(query: dns.message.Message) -> dns.message.Message | None:
        async with limit:
            return await _ask(source, resolver, query)

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(ask(query)) for query in queries]
    except* AdapterRunError as failures:
        failure = failures.exceptions[0]
        raise failure from failure.__cause__
    return [task.result() for task in tasks]


async def _ask(
    source: SourceClient, resolver: str, query: dns.message.Message
) -> dns.message.Message | None:
    """Send one RFC 8484 POST query and return the resolver's answer, `None` if rate limited.

    Errors name the resolver without its credentials, and they don't chain the
    httpx2 error, whose text and traceback would show the full URL.
    """
    question = query.question[0].to_text()
    shown = redact_url(resolver)
    try:
        reply = await source.send(
            "POST",
            resolver,
            content=query.to_wire(),
            headers={"content-type": _DNS_MESSAGE, "accept": _DNS_MESSAGE},
        )
    except RateLimitedError:
        return None
    except SourceError as error:
        raise AdapterRunError(f"DoH query {question!r} failed: {error}") from None
    try:
        reply.raise_for_status()
    except httpx2.HTTPError as error:
        reason = str(error).replace(resolver, shown)
        raise AdapterRunError(f"DoH query {question!r} to {shown} failed: {reason}") from None
    try:
        response = dns.message.from_wire(reply.content)
    except dns.exception.DNSException as error:
        raise AdapterRunError(
            f"DoH query {question!r} to {shown} got no DNS message back: {error}"
        ) from error
    if not query.is_response(response):
        raise AdapterRunError(
            f"DoH query {question!r} to {shown} got an answer to another question"
        )
    return response


def _write_artifact(artifact_dir: Path, capture: dict[str, object]) -> ArtifactRecord:
    content = (json.dumps(capture, indent=2, ensure_ascii=False) + "\n").encode()
    (artifact_dir / _ARTIFACT).write_bytes(content)
    return ArtifactRecord(
        sha256=hashlib.sha256(content).hexdigest(), path=_ARTIFACT, media_type="application/json"
    )


class _Batch:
    """The entity and relation records of one adapter run, deduplicated as answers come in.

    Input domains are relation endpoints by vante ID and never entity records. Every other
    name or address becomes one entity record per normalized key, with a ref such as
    `domain-1` or `ip-1` numbered in the order the batch first meets it.
    """

    def __init__(self, input_ids: dict[str, VanteId]) -> None:
        self._input_ids = input_ids
        self._entities: dict[tuple[EntityType, str], EntityRecord] = {}
        self._relations: dict[tuple[RelationType, Endpoint, Endpoint], RelationRecord] = {}

    def add_answer(self, query: dns.message.Message, response: dns.message.Message) -> None:
        """Turn the answer to one query into records.

        Only rrsets owned by the queried name or by the CNAME chain that starts there count,
        and each is attributed to the name that owns it: the A record at the end of a chain
        belongs to the chain's target, not to the queried name.
        """
        question = query.question[0]
        name: dns.name.Name | None = question.name
        seen: set[dns.name.Name] = set()
        while name is not None and name not in seen:
            seen.add(name)
            if question.rdtype != dns.rdatatype.CNAME:
                self._add_rrset(_find(response, name, question.rdtype))
            cname = _find(response, name, dns.rdatatype.CNAME)
            self._add_rrset(cname)
            name = None if cname is None else _cname_target(cname)

    def records(self) -> list[ContractRecord]:
        return [*self._entities.values(), *self._relations.values()]

    def _add_rrset(self, rrset: dns.rrset.RRset | None) -> None:
        if rrset is None:
            return
        for rdata in rrset:
            found = _relation_to(rdata)
            if found is None:
                continue
            relation_type, (target_type, target_value), attributes = found
            try:
                source = _identify(EntityType.DOMAIN, _text(rrset.name))
                target = _identify(target_type, target_value)
            except InvalidIdentifierError:
                # Not an entity, such as the root in a null MX (RFC 7505): there is no host.
                continue
            key = (relation_type, self._endpoint(*source), self._endpoint(*target))
            if key not in self._relations:
                self._relations[key] = RelationRecord(
                    type=relation_type,
                    source=key[1],
                    target=key[2],
                    attributes={**attributes, "ttl": rrset.ttl},
                )

    def _endpoint(self, entity_type: EntityType, value: str, key: str) -> Endpoint:
        input_id = self._input_ids.get(key) if entity_type is EntityType.DOMAIN else None
        if input_id is not None:
            return IdEndpoint(id=input_id)
        record = self._entities.get((entity_type, key))
        if record is None:
            number = sum(1 for known, _ in self._entities if known is entity_type) + 1
            record = EntityRecord(ref=f"{entity_type}-{number}", type=entity_type, value=value)
            self._entities[(entity_type, key)] = record
        return RefEndpoint(ref=record.ref)


def _find(
    response: dns.message.Message, name: dns.name.Name, rdtype: dns.rdatatype.RdataType
) -> dns.rrset.RRset | None:
    return response.get_rrset(response.answer, name, dns.rdataclass.IN, rdtype)


def _cname_target(cname: dns.rrset.RRset) -> dns.name.Name | None:
    rdata = cname[0]
    return rdata.target if isinstance(rdata, CNAME) else None


def _relation_to(
    rdata: dns.rdata.Rdata,
) -> tuple[RelationType, tuple[EntityType, str], dict[str, JsonValue]] | None:
    """The relation an rdata states from its owner name, its target entity and attributes."""
    match rdata:
        case A() | AAAA():
            return RelationType.RESOLVES_TO, (EntityType.IP, str(rdata.address)), {}
        case CNAME():
            return RelationType.ALIAS_OF, (EntityType.DOMAIN, _text(rdata.target)), {}
        case MX():
            target = (EntityType.DOMAIN, _text(rdata.exchange))
            return RelationType.MAIL_HANDLED_BY, target, {"preference": rdata.preference}
        case NS():
            return RelationType.NAME_SERVER, (EntityType.DOMAIN, _text(rdata.target)), {}
        case _:
            return None


_NORMALIZERS = {EntityType.DOMAIN: normalize_domain, EntityType.IP: normalize_ip}


def _identify(entity_type: EntityType, value: str) -> tuple[EntityType, str, str]:
    """Return the type, value and normalized key, or raise `InvalidIdentifierError`."""
    return entity_type, value, _NORMALIZERS[entity_type](value)


def _text(name: dns.name.Name) -> str:
    return name.to_text(omit_final_dot=True)
