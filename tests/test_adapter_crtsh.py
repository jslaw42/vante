"""Replay recorded crt.sh responses through the registered native crtsh adapter.

`search.json` is a crt.sh JSON search answer trimmed to two rows. `22.pem` is the download
for row 22: a self-signed certificate for `*.dev.example.org` with the subject alternative
names `*.example.org` and `other.test`.
"""

import hashlib
import ssl
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import NameOID

from vante.adapters import crtsh
from vante.adapters.base import InputEntity, RunContext
from vante.adapters.registry import NATIVE_ADAPTERS
from vante.config import Config
from vante.ingest import AdapterRunMetadata, ingest
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
    VanteId,
)
from vante.store import AnalystInput, Store

FIXTURES = Path(__file__).parent / "fixtures" / "crtsh"
SEARCH = (FIXTURES / "search.json").read_bytes()
PEM = (FIXTURES / "22.pem").read_bytes()
FINGERPRINT = "75845c61ea24bda51b50a5d17cdefa3993e5baddd952e9456ff437b0e180f361"

type Handler = Callable[[httpx2.Request], httpx2.Response]


def recorded(request: httpx2.Request) -> httpx2.Response:
    """crt.sh answering every search with `search.json` and every download with `22.pem`."""
    if "d" in request.url.params:
        return httpx2.Response(200, content=PEM)
    return httpx2.Response(200, content=SEARCH)


async def replay(
    directory: Path,
    handler: Handler,
    *domains: str | InputEntity,
    limit: int | None = None,
) -> list[ContractRecord]:
    native = NATIVE_ADAPTERS["crtsh"]
    config = (
        Config() if limit is None else Config.model_validate({"crtsh": {"max_certificates": limit}})
    )
    inputs = [
        domain
        if isinstance(domain, InputEntity)
        else InputEntity(id=VanteId.parse(f"e{i}"), type=EntityType.DOMAIN, value=domain)
        for i, domain in enumerate(domains, 1)
    ]
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
        context = RunContext(
            inputs=inputs, artifact_dir=directory, http=http, settings=native.settings(config)
        )
        return [r async for r in native.adapter.run(context)]


def entities(records: list[ContractRecord], entity_type: EntityType) -> list[EntityRecord]:
    return [r for r in records if isinstance(r, EntityRecord) and r.type is entity_type]


def relations(records: list[ContractRecord], relation_type: RelationType) -> list[RelationRecord]:
    return [r for r in records if isinstance(r, RelationRecord) and r.type is relation_type]


def outcomes(records: list[ContractRecord]) -> list[tuple[str, str]]:
    return [(str(r.subject), r.status) for r in records if isinstance(r, SubjectOutcomeRecord)]


def e(number: int) -> IdEndpoint:
    return IdEndpoint(id=VanteId.parse(f"e{number}"))


async def test_it_searches_the_domain_and_its_subdomains_deduplicated(tmp_path: Path) -> None:
    searches: list[dict[str, str]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        assert (request.url.scheme, request.url.host, request.url.path) == ("https", "crt.sh", "/")
        searches.append(dict(request.url.params))
        return httpx2.Response(200, content=SEARCH)

    await replay(tmp_path, answer, "Example.org", limit=0)

    assert searches == [
        {"q": "example.org", "output": "json", "deduplicate": "Y"},
        {"q": "%.example.org", "output": "json", "deduplicate": "Y"},
    ]


async def test_names_under_the_subject_get_subdomain_of_and_wildcards_their_base_name(
    tmp_path: Path,
) -> None:
    records = await replay(tmp_path, recorded, "example.org", limit=0)

    domains = {r.value: r.attributes for r in entities(records, EntityType.DOMAIN)}
    # notexample.org and other.test are not under example.org. *.example.org marks the
    # subject itself, through a record ingest merges into it.
    assert domains == {
        "example.org": {"wildcard": True},
        "old.example.org": {},
        "dev.example.org": {"wildcard": True},
    }
    refs = {r.ref: r.value for r in entities(records, EntityType.DOMAIN)}
    subdomains = relations(records, RelationType.SUBDOMAIN_OF)
    assert sorted(refs[r.source.ref] for r in subdomains if isinstance(r.source, RefEndpoint)) == [
        "dev.example.org",
        "old.example.org",
    ]
    assert all(r.target == e(1) for r in subdomains)
    assert outcomes(records) == []


async def test_an_input_found_under_another_is_linked_by_id_and_shares_downloads(
    tmp_path: Path,
) -> None:
    downloads: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        if "d" in request.url.params:
            downloads.append(request.url.params["d"])
        return recorded(request)

    records = await replay(tmp_path, answer, "example.org", "dev.example.org", limit=1)

    assert downloads == ["22"]
    subdomains = relations(records, RelationType.SUBDOMAIN_OF)
    assert any(r.source == e(2) and r.target == e(1) for r in subdomains)
    assert not any(isinstance(r.source, IdEndpoint) and r.target == e(2) for r in subdomains)
    covers = relations(records, RelationType.COVERS)
    assert {r.target for r in covers} >= {e(1), e(2)}
    assert len(entities(records, EntityType.CERTIFICATE)) == 1


async def test_the_newest_certificate_is_keyed_by_its_der_hash_and_covers_its_names(
    tmp_path: Path,
) -> None:
    downloads: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        if "d" in request.url.params:
            downloads.append(request.url.params["d"])
        return recorded(request)

    records = await replay(tmp_path, answer, "example.org", limit=1)

    assert downloads == ["22"]
    (certificate,) = entities(records, EntityType.CERTIFICATE)
    der = ssl.PEM_cert_to_DER_cert(PEM.decode())
    assert certificate.value == hashlib.sha256(der).hexdigest() == FINGERPRINT
    assert certificate.attributes == {
        "issuer": "CN=Example CA",
        "not_before": "2025-01-01T00:00:00+00:00",
        "not_after": "2026-01-01T00:00:00+00:00",
    }
    refs = {r.ref: r.value for r in entities(records, EntityType.DOMAIN)}
    covers = relations(records, RelationType.COVERS)
    assert {
        refs[r.target.ref] if isinstance(r.target, RefEndpoint) else str(r.target.id)
        for r in covers
    } == {"dev.example.org", "e1"}  # other.test is not under the subject
    assert all(r.source == RefEndpoint(ref=certificate.ref) for r in covers)
    assert all(r.attributes == {"wildcard": True} for r in covers)


async def test_the_newest_certificates_up_to_the_default_cap_are_downloaded_once_each(
    tmp_path: Path,
) -> None:
    der = ssl.PEM_cert_to_DER_cert(PEM.decode())
    downloads: list[int] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        if "d" in request.url.params:
            downloads.append(int(request.url.params["d"]))
            return httpx2.Response(200, content=der)
        # Both searches list the same 21 certificates.
        return httpx2.Response(
            200,
            json=[
                {"id": i, "name_value": "*.example.org", "not_before": f"2025-01-{i:02}T00:00:00"}
                for i in range(1, 22)
            ],
        )

    records = await replay(tmp_path, answer, "example.org")

    assert downloads == list(range(21, 1, -1))
    artifacts = [r for r in records if isinstance(r, ArtifactRecord)]
    assert len(artifacts) == 2 + 20
    for artifact in artifacts:
        assert hashlib.sha256((tmp_path / artifact.path).read_bytes()).hexdigest() == (
            artifact.sha256
        )
    assert len(entities(records, EntityType.CERTIFICATE)) == 1


async def test_slow_failing_and_rate_limited_answers_are_retried_then_reported_per_subject(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    # e1: 404, 502 and a timeout are retried until the first search succeeds; the second
    # is refused with 403 and its download succeeds. e2: crt.sh keeps rate limiting, so e2
    # and e3 are rate limited and e3 is never sent.
    replies = iter([404, 502, 0, 200, 403, 200, 429, 429, 429, 429])
    sent: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.params.get("q") or request.url.params["d"])
        code = next(replies)
        if not code:
            raise httpx2.ReadTimeout("slow response", request=request)
        if code != 200:
            return httpx2.Response(code)
        return recorded(request)

    records = await replay(tmp_path, answer, "example.org", "next.test", "last.test", limit=1)

    assert backoff_waits == [1, 4, 10, 1, 4, 10]
    assert sent == [*["example.org"] * 4, "%.example.org", "22", *["next.test"] * 4]
    assert outcomes(records) == [("e1", "failed"), ("e2", "rate_limited"), ("e3", "rate_limited")]
    assert {r.value for r in entities(records, EntityType.DOMAIN)} == {
        "example.org",
        "old.example.org",
        "dev.example.org",
    }
    assert len(entities(records, EntityType.CERTIFICATE)) == 1


async def test_a_rate_limit_during_downloads_stops_the_rest_of_them(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    downloads: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        if "d" in request.url.params:
            downloads.append(request.url.params["d"])
            return httpx2.Response(429, headers={"retry-after": "120"})
        return recorded(request)

    records = await replay(tmp_path, answer, "example.org", "other.test")

    assert downloads == ["22"]  # a Retry-After beyond 30 s gives up at once
    assert backoff_waits == []
    assert outcomes(records) == [("e1", "rate_limited"), ("e2", "rate_limited")]
    assert {r.value for r in entities(records, EntityType.DOMAIN)} == {
        "example.org",
        "old.example.org",
        "dev.example.org",
    }


async def test_timestamps_with_and_without_offset_sort_together_and_a_bad_download_fails_alone(
    tmp_path: Path,
) -> None:
    downloads: list[str] = []
    search = SEARCH.replace(b"2023-01-01T00:00:00", b"2023-01-01T00:00:00Z")

    def answer(request: httpx2.Request) -> httpx2.Response:
        if "d" not in request.url.params:
            return httpx2.Response(200, content=search)
        downloads.append(request.url.params["d"])
        return httpx2.Response(200, content=b"not a certificate" if downloads[-1] == "31" else PEM)

    records = await replay(tmp_path, answer, "example.org")

    assert downloads == ["22", "31"]
    assert [r.value for r in entities(records, EntityType.CERTIFICATE)] == [FINGERPRINT]
    assert outcomes(records) == [("e1", "failed")]
    assert (tmp_path / "31.crt").read_bytes() == b"not a certificate"


async def test_an_answer_that_isnt_a_search_result_fails_the_subject(tmp_path: Path) -> None:
    def answer(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=b"<html>busy</html>")

    records = await replay(tmp_path, answer, "example.org")

    assert outcomes(records) == [("e1", "failed")]
    assert [r for r in records if isinstance(r, EntityRecord | RelationRecord)] == []


async def test_a_certificate_naming_nothing_under_the_subject_is_left_to_its_artifact(
    tmp_path: Path,
) -> None:
    records = await replay(tmp_path, recorded, "unrelated.test")

    assert [r for r in records if isinstance(r, EntityRecord | RelationRecord)] == []
    assert outcomes(records) == []
    assert (tmp_path / "22.crt").read_bytes() == PEM


def certificate(*names: str) -> bytes:
    """A self-signed PEM certificate for `names`, the first also its common name."""
    key = ed25519.Ed25519PrivateKey.generate()
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test CA")])
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
    built = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(datetime(2025, 1, 1, tzinfo=UTC))
        .not_valid_after(datetime(2026, 1, 1, tzinfo=UTC))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), False)
        .sign(key, None)
    )
    return built.public_bytes(serialization.Encoding.PEM)


async def test_covers_is_wildcard_only_for_names_the_certificate_holds_only_as_wildcards(
    tmp_path: Path,
) -> None:
    pem = certificate("example.org", "*.example.org", "*.api.example.org")

    def answer(request: httpx2.Request) -> httpx2.Response:
        if "d" in request.url.params:
            return httpx2.Response(200, content=pem)
        return httpx2.Response(200, content=SEARCH)

    records = await replay(tmp_path, answer, "example.org", limit=1)

    refs = {r.ref: r.value for r in entities(records, EntityType.DOMAIN)}
    covers = {
        refs[r.target.ref] if isinstance(r.target, RefEndpoint) else str(r.target.id): r.attributes
        for r in relations(records, RelationType.COVERS)
    }
    assert covers == {"e1": {}, "api.example.org": {"wildcard": True}}
    domains = {r.value: r.attributes for r in entities(records, EntityType.DOMAIN)}
    assert domains["api.example.org"] == {"wildcard": True}


async def test_a_run_near_its_timeout_sends_nothing_more_and_keeps_what_it_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The run starts at 0 and reads the clock before each request; the third request, the
    # download for example.org, is the last one sent before the deadline.
    times = iter([0.0, 0.0, 0.0, 0.0])
    monkeypatch.setattr(crtsh, "_clock", lambda: next(times, 1e9))
    sent: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.params.get("q") or request.url.params["d"])
        return recorded(request)

    records = await replay(tmp_path, answer, "example.org", "other.test", limit=1)

    assert sent == ["example.org", "%.example.org", "22"]
    assert outcomes(records) == [("e2", "failed")]
    assert len(entities(records, EntityType.CERTIFICATE)) == 1
    assert timedelta(hours=1) < crtsh.TIMEOUT - crtsh.MARGIN


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    project = tmp_path / "project"
    project.mkdir()
    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.add_investigation("acme")
        yield store


async def test_the_records_pass_ingest_into_a_store(store: Store, tmp_path: Path) -> None:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput("acme", "seed example.org"))
        seeded = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="example.org"), evidence=evidence
        )
    subject = InputEntity(id=seeded.id, type=EntityType.DOMAIN, value="example.org")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    records = await replay(artifacts, recorded, subject)
    now = datetime.now(UTC)
    run = AdapterRunMetadata(
        manifest=NATIVE_ADAPTERS["crtsh"].adapter.manifest,
        inputs=[subject],
        investigation="acme",
        started_at=now,
        ended_at=now,
        command="crtsh",
        egress="direct",
        endpoint="https://crt.sh/",
        image_digest=None,
        exit_status=0,
    )

    summary = await ingest(store, run, records, artifact_dir=artifacts)

    assert len(summary.new_entities) == 3  # two subdomains and the certificate
    assert summary.merged_entities == (seeded.id,)
    assert (await store.get_entity(seeded.id)).attributes == {"wildcard": True}
    stored = await store.relations_of(seeded.id)
    assert sorted(r.type for r in stored) == [
        RelationType.COVERS,
        RelationType.SUBDOMAIN_OF,
        RelationType.SUBDOMAIN_OF,
    ]
