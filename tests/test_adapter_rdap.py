"""Replay registry and IANA responses through the native adapter."""

import ipaddress
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest

from vante.adapters.base import InputEntity, RunContext
from vante.adapters.rdap import _bootstrap
from vante.adapters.registry import NATIVE_ADAPTERS
from vante.config import Config
from vante.ingest import AdapterRunMetadata, ingest
from vante.schema import (
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    SubjectOutcomeRecord,
    VanteId,
)
from vante.store import AnalystInput, Store


def response(name: str) -> httpx2.Response:
    body = (Path(__file__).parent / "fixtures" / "rdap" / f"{name}.json").read_bytes()
    return httpx2.Response(200, content=body, headers={"ETag": '"v1"'})


def recorded(request: httpx2.Request) -> httpx2.Response:
    if request.url.host == "data.iana.org":
        return response("bootstrap-" + Path(request.url.path).stem)
    return response(
        {
            "https://rdap.publicinterestregistry.org/rdap/domain/example.org": "domain-redacted",
            "https://rdap.identitydigital.services/rdap/domain/acme-widgets.io": "domain-published",
            "https://rdap.verisign.com/com/v1/domain/example.net": "domain-org-kind",
            "https://rdap.arin.net/registry/ip/104.16.1.1": "ip-arin",
            "https://rdap.arin.net/registry/ip/2606:4700::1": "ip6-arin",
            "https://rdap.db.ripe.net/ip/193.0.10.5": "ip-ripe",
        }[str(request.url)]
    )


@pytest.fixture(autouse=True)
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))


async def replay(
    directory: Path,
    *values: str | InputEntity,
    handler: Callable[[httpx2.Request], httpx2.Response] = recorded,
) -> list[ContractRecord]:
    native = NATIVE_ADAPTERS["rdap"]
    inputs = []
    for i, value in enumerate(values, 1):
        if isinstance(value, InputEntity):
            inputs.append(value)
            continue
        try:
            ipaddress.ip_address(value)
            kind = EntityType.IP
        except ValueError:
            kind = EntityType.DOMAIN
        inputs.append(InputEntity(id=VanteId.parse(f"e{i}"), type=kind, value=value))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
        context = RunContext(
            inputs=inputs, artifact_dir=directory, http=http, settings=native.settings(Config())
        )
        return [r async for r in native.adapter.run(context)]


async def test_redacted_registration(tmp_path: Path) -> None:
    records = await replay(tmp_path, "example.org")
    domain, *servers = [r for r in records if isinstance(r, EntityRecord)]
    assert domain.attributes["registrar"] == "Example Registrar, Inc."
    assert domain.attributes["registration_status"] == [
        "client delete prohibited",
        "client transfer prohibited",
        "server delete prohibited",
    ]
    assert domain.attributes["registration_events"] == {
        "registration": ["1995-08-31T04:00:00Z"],
        "expiration": ["2027-08-30T04:00:00Z"],
        "last changed": ["2026-08-14T07:01:39Z"],
    }
    assert [s.value for s in servers] == ["a.iana-servers.net", "b.iana-servers.net"]
    assert [r.type for r in records if isinstance(r, RelationRecord)] == ["name_server"] * 2
    assert json.loads((tmp_path / "endpoints.json").read_bytes()) == {
        "e1": "https://rdap.publicinterestregistry.org/rdap/domain/example.org"
    }
    assert (tmp_path / "e1.json").read_bytes() == response("domain-redacted").content


async def test_published_contacts(tmp_path: Path) -> None:
    records = await replay(tmp_path, "acme-widgets.io", "example.net")
    contacts = {
        r.value: r.type
        for r in records
        if isinstance(r, EntityRecord) and r.type != EntityType.DOMAIN
    }
    assert contacts == {
        "Jane Doe": "person",
        "Acme Widgets Ltd": "organization",
        "jane.doe@acme-widgets.io": "email",
        "+442079460000": "phone",
        "Example Networks Inc.": "organization",
    }
    assert sum(isinstance(r, RelationRecord) and r.type == "registered" for r in records) == 5


async def test_allocations(tmp_path: Path) -> None:
    records = await replay(tmp_path, "104.16.1.1", "2606:4700::1", "193.0.10.5")
    entities: dict[RefEndpoint | IdEndpoint, EntityRecord] = {
        RefEndpoint(ref=r.ref): r for r in records if isinstance(r, EntityRecord)
    }
    assert {
        (entities[r.source].identifiers, entities[r.target].value)
        for r in records
        if isinstance(r, RelationRecord) and r.type == "owns"
    } == {
        (("rir-org:arin:CLOUD14",), "104.16.0.0/12"),
        (("rir-org:arin:CLOUD14",), "2606:4700::/32"),
        (("rir-org:ripe:ORG-RIEN1-RIPE",), "193.0.0.0/21"),
        (("rir-org:ripe:ORG-RIEN1-RIPE",), "193.0.8.0/22"),
    }
    assert len(entities) == 6
    assert [
        entities[r.target].value
        for r in records
        if isinstance(r, RelationRecord) and r.type == "in_netblock"
    ] == ["104.16.0.0/12", "2606:4700::/32", "193.0.8.0/22"]


async def test_revalidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requests = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "data.iana.org":
            requests.append(request.headers.get("If-None-Match"))
            if len(requests) > 1:
                return httpx2.Response(304)
        return recorded(request)

    now = datetime.now(UTC)
    monkeypatch.setattr(_bootstrap, "_now", lambda: now)
    for days in (0, 0, 2, 2):
        now = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=days)
        records = await replay(tmp_path, "example.org", handler=handler)
        assert any(isinstance(r, EntityRecord) for r in records)
    assert requests == [None, '"v1"']
    assert (tmp_path / "vante/rdap/dns.json").exists()


async def test_partial_failures(tmp_path: Path, backoff_waits: list[float]) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        match request.url.path.split("/")[-1]:
            case "busy.org":
                return httpx2.Response(429, headers={"Retry-After": "2"})
            case "broken.io":
                return httpx2.Response(200, content=b"invalid")
            case "redirect.io":
                return httpx2.Response(
                    302, headers={"Location": "https://rdap.org/domain/redirect.io"}
                )
            case "absent.io":
                return httpx2.Response(404)
            case _:
                return recorded(request)

    records = await replay(
        tmp_path,
        "broken.io",
        "redirect.io",
        "absent.io",
        "example.net",
        "busy.org",
        "unknown.invalid",
        handler=handler,
    )
    assert backoff_waits == [2, 2, 2]
    assert [(str(r.subject), r.status) for r in records if isinstance(r, SubjectOutcomeRecord)] == [
        ("e1", "failed"),
        ("e2", "failed"),
        ("e5", "rate_limited"),
        ("e6", "rate_limited"),
    ]
    assert any(isinstance(r, EntityRecord) and r.value == "example.net" for r in records)


async def test_unrelated_records_never_become_facts(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "data.iana.org":
            return recorded(request)
        return response("domain-published" if "/domain/" in request.url.path else "ip-arin")

    records = await replay(tmp_path, "example.org", "23.0.0.1", handler=handler)
    assert [r.status for r in records if isinstance(r, SubjectOutcomeRecord)] == [
        "failed",
        "failed",
    ]
    assert not any(isinstance(r, (EntityRecord, RelationRecord)) for r in records)


async def test_ingest_merges_registration_and_reuses_the_holder(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.add_investigation("acme")
            evidence = await tx.record_evidence(AnalystInput("acme", "registration subjects"))
            inputs = []
            for kind, value in [
                (EntityType.DOMAIN, "example.org"),
                (EntityType.IP, "104.16.1.1"),
                (EntityType.IP, "2606:4700::1"),
            ]:
                entity = await tx.upsert_entity(Entity(type=kind, value=value), evidence=evidence)
                inputs.append(InputEntity(id=entity.id, type=kind, value=value))
        native = NATIVE_ADAPTERS["rdap"]
        now = datetime.now(UTC)
        for i, subjects in enumerate([inputs[:2], inputs[2:]]):
            directory = tmp_path / f"run-{i}"
            directory.mkdir()
            records = await replay(directory, *subjects)
            run = AdapterRunMetadata(
                manifest=native.manifest,
                inputs=subjects,
                investigation="acme",
                started_at=now,
                ended_at=now,
                command="rdap",
                egress="direct",
                endpoint=native.endpoint(native.settings(Config())),
                image_digest=None,
                exit_status=0,
            )
            summary = await ingest(store, run, records, artifact_dir=directory)
            if i == 0:
                assert summary.merged_entities == (inputs[0].id,)
                assert (await store.get_entity(inputs[0].id)).attributes[
                    "registrar"
                ] == "Example Registrar, Inc."
            else:
                (holder,) = summary.merged_entities
                assert (await store.get_entity(holder)).value == "Cloudflare, Inc."
                assert [r.type for r in await store.relations_of(holder)] == ["owns", "owns"]


async def test_redaction_paths_and_repeated_events(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "data.iana.org":
            return recorded(request)
        body = response("domain-redacted").json()
        body["redacted"][-2]["name"] = {"description": "Registrant email address"}
        body["events"].extend(
            {"eventAction": "transfer", "eventDate": date} for date in ["2020-01-01", "2021-01-01"]
        )
        return httpx2.Response(200, json=body)

    records = await replay(tmp_path, "example.org", handler=handler)
    domain, *others = [r for r in records if isinstance(r, EntityRecord)]
    assert all(r.type == EntityType.DOMAIN for r in others)
    events = domain.attributes["registration_events"]
    assert isinstance(events, dict)
    assert events["transfer"] == ["2020-01-01", "2021-01-01"]


async def test_inconsistent_cidrs_do_not_create_ownership(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "data.iana.org":
            return recorded(request)
        body = response("ip-arin").json()
        body["cidr0_cidrs"].append({"v4prefix": "23.0.0.0", "length": 8})
        return httpx2.Response(200, json=body)

    records = await replay(tmp_path, "104.16.1.1", handler=handler)
    assert [r.status for r in records if isinstance(r, SubjectOutcomeRecord)] == ["failed"]
    assert not any(isinstance(r, EntityRecord) for r in records)
