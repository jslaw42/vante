"""Golden tests for the native DNS adapter: recorded DoH responses in, contract records out."""

import asyncio
import hashlib
import json
import runpy
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import dns.message
import dns.rdatatype
import httpx
import pytest

import vante
from vante.adapters.base import Adapter, AdapterRunError, InputEntity, RunContext
from vante.adapters.dns import MAX_CONCURRENT_QUERIES, DnsAdapter
from vante.config import DnsSettings
from vante.schema import AdapterScope, EntityType, VanteId, parse_record, serialize_record

FIXTURES = Path(__file__).parent / "fixtures" / "dns"
RESOLVER = "https://doh.example/dns-query"


type Handler = (
    Callable[[httpx.Request], httpx.Response]
    | Callable[[httpx.Request], Coroutine[Any, Any, httpx.Response]]
)


def replay_fixtures(request: httpx.Request) -> httpx.Response:
    """Answer a DoH POST with the recorded response for its query name and type."""
    assert request.method == "POST"
    assert (request.url.scheme, request.url.host, request.url.path) == (
        "https",
        "doh.example",
        "/dns-query",
    )
    assert request.headers["content-type"] == "application/dns-message"
    question = dns.message.from_wire(request.content).question[0]
    name = question.name.to_text(omit_final_dot=True)
    rdtype = dns.rdatatype.to_text(question.rdtype)
    fixture = FIXTURES / f"{name}-{rdtype}.bin"
    assert fixture.is_file(), f"no recorded response for {name} {rdtype}"
    return httpx.Response(
        200, headers={"content-type": "application/dns-message"}, content=fixture.read_bytes()
    )


async def run_dns(
    tmp_path: Path,
    *domains: str,
    handler: Handler = replay_fixtures,
    resolver: str = RESOLVER,
) -> list[dict[str, object]]:
    """Run the adapter on input domains e1, e2, ... and return its records as parsed JSONL."""
    inputs = [
        InputEntity(id=VanteId.parse(f"e{n}"), type=EntityType.DOMAIN, value=domain)
        for n, domain in enumerate(domains, start=1)
    ]
    settings = DnsSettings.model_validate({"resolver": resolver})
    tmp_path.mkdir(exist_ok=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        context = RunContext(inputs=inputs, artifact_dir=tmp_path, http=http, settings=settings)
        lines = [serialize_record(record) async for record in DnsAdapter().run(context)]
    assert [serialize_record(parse_record(line)) for line in lines] == lines
    return [json.loads(line) for line in lines]


def relations(records: list[dict[str, object]]) -> list[dict[str, object]]:
    return [record for record in records if record["kind"] == "relation"]


def entities(records: list[dict[str, object]]) -> list[dict[str, object]]:
    return [record for record in records if record["kind"] == "entity"]


async def test_a_and_aaaa_records_become_ip_entities_the_input_domain_resolves_to(
    tmp_path: Path,
) -> None:
    records = await run_dns(tmp_path, "example.com")

    assert entities(records)[:2] == [
        {"kind": "entity", "ref": "ip-1", "type": "ip", "value": "192.0.2.1", "attributes": {}},
        {"kind": "entity", "ref": "ip-2", "type": "ip", "value": "2001:db8::1", "attributes": {}},
    ]
    assert relations(records)[:2] == [
        {
            "kind": "relation",
            "type": "resolves_to",
            "source": {"id": "e1"},
            "target": {"ref": "ip-1"},
            "attributes": {"ttl": 3600},
        },
        {
            "kind": "relation",
            "type": "resolves_to",
            "source": {"id": "e1"},
            "target": {"ref": "ip-2"},
            "attributes": {"ttl": 3600},
        },
    ]


async def test_output_starts_with_a_header_naming_the_dns_adapter_at_vantes_version(
    tmp_path: Path,
) -> None:
    records = await run_dns(tmp_path, "example.com")

    assert records[0] == {
        "kind": "header",
        "contract_version": "1.3",
        "adapter": {"name": "dns", "version": vante.__version__},
    }
    assert [record["kind"] for record in records].count("header") == 1


async def test_a_cname_chain_becomes_alias_of_relations_and_the_target_resolves_to_the_ip(
    tmp_path: Path,
) -> None:
    records = await run_dns(tmp_path, "www.example.com")

    assert entities(records) == [
        {
            "kind": "entity",
            "ref": "domain-1",
            "type": "domain",
            "value": "edge.example.net",
            "attributes": {},
        },
        {
            "kind": "entity",
            "ref": "domain-2",
            "type": "domain",
            "value": "cdn.example.org",
            "attributes": {},
        },
        {"kind": "entity", "ref": "ip-1", "type": "ip", "value": "192.0.2.10", "attributes": {}},
        {"kind": "entity", "ref": "ip-2", "type": "ip", "value": "2001:db8::10", "attributes": {}},
    ]
    assert relations(records) == [
        {
            "kind": "relation",
            "type": "alias_of",
            "source": {"id": "e1"},
            "target": {"ref": "domain-1"},
            "attributes": {"ttl": 300},
        },
        {
            "kind": "relation",
            "type": "alias_of",
            "source": {"ref": "domain-1"},
            "target": {"ref": "domain-2"},
            "attributes": {"ttl": 120},
        },
        {
            "kind": "relation",
            "type": "resolves_to",
            "source": {"ref": "domain-2"},
            "target": {"ref": "ip-1"},
            "attributes": {"ttl": 60},
        },
        {
            "kind": "relation",
            "type": "resolves_to",
            "source": {"ref": "domain-2"},
            "target": {"ref": "ip-2"},
            "attributes": {"ttl": 60},
        },
    ]


async def test_mx_and_ns_records_become_mail_handled_by_and_name_server_relations(
    tmp_path: Path,
) -> None:
    records = await run_dns(tmp_path, "example.com")

    assert entities(records)[2:] == [
        {
            "kind": "entity",
            "ref": "domain-1",
            "type": "domain",
            "value": "mail.example.com",
            "attributes": {},
        },
        {
            "kind": "entity",
            "ref": "domain-2",
            "type": "domain",
            "value": "ns1.example.com",
            "attributes": {},
        },
        {
            "kind": "entity",
            "ref": "domain-3",
            "type": "domain",
            "value": "ns2.example.com",
            "attributes": {},
        },
    ]
    assert relations(records)[2:] == [
        {
            "kind": "relation",
            "type": "mail_handled_by",
            "source": {"id": "e1"},
            "target": {"ref": "domain-1"},
            "attributes": {"preference": 10, "ttl": 1800},
        },
        {
            "kind": "relation",
            "type": "name_server",
            "source": {"id": "e1"},
            "target": {"ref": "domain-2"},
            "attributes": {"ttl": 86400},
        },
        {
            "kind": "relation",
            "type": "name_server",
            "source": {"id": "e1"},
            "target": {"ref": "domain-3"},
            "attributes": {"ttl": 86400},
        },
    ]


async def test_the_artifact_records_the_resolver_every_query_and_each_response(
    tmp_path: Path,
) -> None:
    records = await run_dns(tmp_path, "example.com")

    artifact = records[-1]
    assert artifact["kind"] == "artifact"
    assert artifact["path"] == "dns.json"
    assert artifact["media_type"] == "application/json"
    raw = (tmp_path / "dns.json").read_bytes()
    assert artifact["sha256"] == hashlib.sha256(raw).hexdigest()
    capture = json.loads(raw)
    assert capture["resolver"] == RESOLVER
    assert [(q["name"], q["type"], q["rcode"]) for q in capture["queries"]] == [
        ("example.com", "A", "NOERROR"),
        ("example.com", "AAAA", "NOERROR"),
        ("example.com", "CNAME", "NOERROR"),
        ("example.com", "MX", "NOERROR"),
        ("example.com", "NS", "NOERROR"),
    ]
    assert "example.com. 3600 IN A 192.0.2.1" in capture["queries"][0]["response"].splitlines()
    assert "example.com. 1800 IN MX 10 mail.example.com." in (
        capture["queries"][3]["response"].splitlines()
    )


@pytest.mark.parametrize(
    ("domain", "rcode"), [("missing.test", "NXDOMAIN"), ("broken.test", "SERVFAIL")]
)
async def test_a_failed_lookup_yields_no_records_but_is_captured_in_the_artifact(
    tmp_path: Path, domain: str, rcode: str
) -> None:
    records = await run_dns(tmp_path, domain)

    assert [record["kind"] for record in records] == ["header", "artifact"]
    capture = json.loads((tmp_path / "dns.json").read_bytes())
    assert {q["rcode"] for q in capture["queries"]} == {rcode}
    assert len(capture["queries"]) == 5
    assert f"rcode {rcode}" in capture["queries"][0]["response"].splitlines()


async def test_an_idn_input_is_queried_by_its_a_label_and_keeps_its_vante_id(
    tmp_path: Path,
) -> None:
    records = await run_dns(tmp_path, "Bücher.test")

    assert entities(records) == [
        {"kind": "entity", "ref": "ip-1", "type": "ip", "value": "192.0.2.20", "attributes": {}},
    ]
    assert relations(records) == [
        {
            "kind": "relation",
            "type": "resolves_to",
            "source": {"id": "e1"},
            "target": {"ref": "ip-1"},
            "attributes": {"ttl": 600},
        },
    ]
    capture = json.loads((tmp_path / "dns.json").read_bytes())
    assert {q["name"] for q in capture["queries"]} == {"xn--bcher-kva.test"}


async def test_hosts_shared_across_a_batch_are_one_entity_each(tmp_path: Path) -> None:
    records = await run_dns(tmp_path, "a.test", "b.test")

    assert entities(records) == [
        {
            "kind": "entity",
            "ref": "domain-1",
            "type": "domain",
            "value": "mx.example.net",
            "attributes": {},
        },
        {
            "kind": "entity",
            "ref": "domain-2",
            "type": "domain",
            "value": "ns.example.net",
            "attributes": {},
        },
    ]
    assert relations(records) == [
        {
            "kind": "relation",
            "type": "mail_handled_by",
            "source": {"id": "e1"},
            "target": {"ref": "domain-1"},
            "attributes": {"preference": 10, "ttl": 3600},
        },
        {
            "kind": "relation",
            "type": "name_server",
            "source": {"id": "e1"},
            "target": {"ref": "domain-2"},
            "attributes": {"ttl": 3600},
        },
        {
            "kind": "relation",
            "type": "mail_handled_by",
            "source": {"id": "e2"},
            "target": {"ref": "domain-1"},
            "attributes": {"preference": 20, "ttl": 3600},
        },
        {
            "kind": "relation",
            "type": "name_server",
            "source": {"id": "e2"},
            "target": {"ref": "domain-2"},
            "attributes": {"ttl": 3600},
        },
    ]


def http_503(request: httpx.Request) -> httpx.Response:
    return httpx.Response(503, request=request)


def timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("timed out", request=request)


def not_dns(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html></html>")


def wrong_question(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=(FIXTURES / "example.com-A.bin").read_bytes())


@pytest.mark.parametrize("handler", [http_503, timeout, not_dns, wrong_question])
async def test_a_transport_failure_fails_the_whole_run(
    tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    with pytest.raises(AdapterRunError, match=r"a\.test"):
        await run_dns(tmp_path, "a.test", handler=handler)


async def test_a_rate_limited_query_is_retried_after_the_wait_the_resolver_asks_for(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    limited: set[bytes] = set()

    def limit_once(request: httpx.Request) -> httpx.Response:
        if request.content not in limited:
            limited.add(request.content)
            return httpx.Response(429, headers={"Retry-After": "2"}, request=request)
        return replay_fixtures(request)

    expected = await run_dns(tmp_path / "one", "example.com")
    retried = await run_dns(tmp_path / "two", "example.com", handler=limit_once)

    assert retried == expected
    assert backoff_waits == [2.0] * len(limited)


async def test_a_resolver_that_stays_rate_limited_reports_the_domains_rate_limited(
    tmp_path: Path,
) -> None:
    sent: list[httpx.Request] = []

    def always_limited(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(429, request=request)

    records = await run_dns(tmp_path, "example.com", "www.example.com", handler=always_limited)

    assert [r for r in records if r["kind"] == "outcome"] == [
        {"kind": "outcome", "subject": "e1", "status": "rate_limited"},
        {"kind": "outcome", "subject": "e2", "status": "rate_limited"},
    ]
    assert not entities(records)
    assert not relations(records)
    queries = json.loads((tmp_path / "dns.json").read_text())["queries"]
    assert len(queries) == 10
    assert all(query["rate_limited"] for query in queries)
    # Once a query gives up, the others stop asking: at most the queries in flight retry.
    assert len(sent) <= MAX_CONCURRENT_QUERIES * 4


async def test_queries_run_concurrently_up_to_the_cap(tmp_path: Path) -> None:
    in_flight = peak = 0

    async def slow_replay(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return replay_fixtures(request)

    sequential = await run_dns(tmp_path / "one", "example.com", "www.example.com", "a.test")
    concurrent = await run_dns(
        tmp_path / "two", "example.com", "www.example.com", "a.test", handler=slow_replay
    )

    assert peak == MAX_CONCURRENT_QUERIES
    assert concurrent == sequential


async def test_an_input_domain_found_in_another_answer_is_pointed_to_by_its_vante_id(
    tmp_path: Path,
) -> None:
    records = await run_dns(tmp_path, "example.com", "NS1.example.com")

    assert "ns1.example.com" not in [entity["value"] for entity in entities(records)]
    assert {
        "kind": "relation",
        "type": "name_server",
        "source": {"id": "e1"},
        "target": {"id": "e2"},
        "attributes": {"ttl": 86400},
    } in relations(records)
    assert {
        "kind": "relation",
        "type": "resolves_to",
        "source": {"id": "e2"},
        "target": {"ref": "ip-3"},
        "attributes": {"ttl": 3600},
    } in relations(records)


async def test_a_null_mx_names_no_mail_host(tmp_path: Path) -> None:
    records = await run_dns(tmp_path, "nomail.test")

    assert [record["kind"] for record in records] == ["header", "artifact"]


async def test_answers_off_the_queried_name_and_its_cname_chain_are_ignored(
    tmp_path: Path,
) -> None:
    records = await run_dns(tmp_path, "stray.test")

    assert [entity["value"] for entity in entities(records)] == ["192.0.2.30"]
    assert [relation["source"] for relation in relations(records)] == [{"id": "e1"}]


def test_the_recorded_responses_are_what_the_generator_builds() -> None:
    build = runpy.run_path(str(FIXTURES / "generate.py"))["build"]

    committed = {path.name: path.read_bytes() for path in FIXTURES.glob("*.bin")}

    assert committed == build(), (
        "tests/fixtures/dns is stale: run `uv run python tests/fixtures/dns/generate.py`"
    )


async def test_an_input_that_is_not_a_domain_is_refused(tmp_path: Path) -> None:
    inputs = [InputEntity(id=VanteId.parse("e1"), type=EntityType.EMAIL, value="jane@example.com")]
    settings = DnsSettings.model_validate({"resolver": RESOLVER})
    async with httpx.AsyncClient(transport=httpx.MockTransport(replay_fixtures)) as http:
        context = RunContext(inputs=inputs, artifact_dir=tmp_path, http=http, settings=settings)
        with pytest.raises(ValueError, match="only domains"):
            _ = [record async for record in DnsAdapter().run(context)]


def test_the_manifest_describes_a_passive_batched_domain_lookup() -> None:
    adapter: Adapter[DnsSettings] = DnsAdapter()
    manifest = adapter.manifest

    assert manifest.name == "dns"
    assert manifest.version == vante.__version__
    assert manifest.scope is AdapterScope.PASSIVE
    assert manifest.batch
    assert manifest.accepts == {EntityType.DOMAIN}
    assert manifest.produces == {EntityType.DOMAIN, EntityType.IP}


RESOLVER_WITH_CREDENTIALS = "https://analyst:s3cret@doh.example/dns-query"


async def test_resolver_credentials_never_reach_the_artifact(tmp_path: Path) -> None:
    await run_dns(tmp_path, "example.com", resolver=RESOLVER_WITH_CREDENTIALS)

    raw = (tmp_path / "dns.json").read_text()
    assert "s3cret" not in raw
    assert "analyst" not in raw
    assert json.loads(raw)["resolver"] == "https://***@doh.example/dns-query"


@pytest.mark.parametrize("handler", [http_503, timeout, not_dns, wrong_question])
async def test_resolver_credentials_never_reach_a_run_error(
    tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    with pytest.raises(AdapterRunError) as excinfo:
        await run_dns(tmp_path, "a.test", handler=handler, resolver=RESOLVER_WITH_CREDENTIALS)

    message = str(excinfo.value)
    assert "s3cret" not in message
    assert "analyst" not in message


async def test_a_resolver_query_string_never_reaches_the_artifact(tmp_path: Path) -> None:
    await run_dns(tmp_path, "example.com", resolver=f"{RESOLVER}?key=s3cret")

    raw = (tmp_path / "dns.json").read_text()
    assert "s3cret" not in raw
    assert json.loads(raw)["resolver"] == f"{RESOLVER}?***"


async def test_a_resolver_with_an_empty_query_is_recorded_unchanged(tmp_path: Path) -> None:
    await run_dns(tmp_path, "example.com", resolver=f"{RESOLVER}?")

    assert json.loads((tmp_path / "dns.json").read_text())["resolver"] == f"{RESOLVER}?"
