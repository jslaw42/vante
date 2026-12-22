"""The shodan adapter, replaying InternetDB's answers.

`ipv4.json` and `ipv6.json` are the answers for Cloudflare's public resolver, recorded in
December 2026. `miss.json` is written by hand after InternetDB's answer for an address it has no
data on. Its docs describe neither that answer nor a rate limit.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest

from vante.adapters.base import InputEntity, RunContext
from vante.adapters.shodan import ShodanAdapter
from vante.export import export_json
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    SubjectOutcomeRecord,
    VanteId,
)
from vante.store import AdapterRun, Store

FIXTURES = Path(__file__).parent / "fixtures" / "shodan"
IPV4 = "1.1.1.1"
IPV6 = "2606:4700:4700::1111"
OTHER = "8.8.8.8"
E1 = VanteId.parse("e1")

type Handler = Callable[[httpx2.Request], httpx2.Response]


def fixture(name: str) -> bytes:
    return (FIXTURES / f"{name}.json").read_bytes()


def source(request: httpx2.Request) -> httpx2.Response:
    """The recorded answers for the resolver's addresses, and a miss for any other."""
    assert request.method == "GET"
    assert request.url.host == "internetdb.shodan.io"
    match request.url.path.removeprefix("/"):
        case "1.1.1.1":
            return httpx2.Response(200, content=fixture("ipv4"))
        case "2606:4700:4700::1111":
            return httpx2.Response(200, content=fixture("ipv6"))
        case _:
            return httpx2.Response(404, content=fixture("miss"))


def host(**fields: object) -> dict[str, Any]:
    """The recorded IPv4 answer with some fields changed."""
    return json.loads(fixture("ipv4")) | fields


def answering(body: object, status: int = 200) -> Handler:
    content = json.dumps(body).encode()  # ASCII with escapes, so it can carry any text.
    return lambda _request: httpx2.Response(status, content=content)


async def replay(tmp_path: Path, handler: Handler, *ips: str) -> list[ContractRecord]:
    """Run the adapter on the addresses, as e1, e2 and so on, answered by `handler`."""
    inputs = [
        InputEntity(id=VanteId.parse(f"e{n}"), type=EntityType.IP, value=ip)
        for n, ip in enumerate(ips or (IPV4,), start=1)
    ]
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        context = RunContext(inputs=inputs, artifact_dir=tmp_path, http=client, settings=None)
        return [record async for record in ShodanAdapter().run(context)]


def found(records: list[ContractRecord]) -> dict[str, dict[str, Any]]:
    return {r.value: r.attributes for r in records if isinstance(r, EntityRecord)}


def outcomes(records: list[ContractRecord]) -> list[tuple[str, str]]:
    return [(str(r.subject), r.status) for r in records if isinstance(r, SubjectOutcomeRecord)]


def captured(tmp_path: Path, records: list[ContractRecord]) -> list[dict[str, Any]]:
    [artifact] = [r for r in records if isinstance(r, ArtifactRecord)]
    return json.loads((tmp_path / artifact.path).read_text())


async def case(tmp_path: Path, ip: str = IPV4) -> Path:
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "case", [f"ip:{ip}"])
    return project


async def look_up(project: Path, handler: Handler) -> VanteId:
    """Run the adapter on the seeded address; the run's evidence."""
    result = await run_adapter(
        project, "shodan", E1, "case", transport=httpx2.MockTransport(handler)
    )
    return result.summary.evidence


async def attributes(project: Path) -> dict[str, Any]:
    async with await Store.open(project) as store:
        return dict((await store.get_entity(E1)).attributes)


async def test_what_shodan_saw_becomes_attributes_of_the_address_and_nothing_else(
    tmp_path: Path,
) -> None:
    project = await case(tmp_path)

    await look_up(project, answering(host(vulns=["CVE-2021-44228"])))

    async with await Store.open(project) as store:
        knowledge = await store.snapshot()
    [entity] = knowledge.entities  # The hostnames became no Domains.
    assert (entity.id, entity.value) == (E1, IPV4)
    assert entity.attributes == {
        "shodan_ports": [53, 80, 443, 2082, 2087, 8080],
        "shodan_cpes": ["cpe:/a:cloudflare:cloudflare"],
        "shodan_hostnames": ["wifipw.smit.ee", "one.one.one.one", "wlc100.cabq.gov"],
        "shodan_tags": ["pqc"],
        "shodan_unconfirmed_vulnerabilities": ["CVE-2021-44228"],
    }
    assert knowledge.relations == []
    assert knowledge.claims == []


async def test_an_ipv6_address_is_looked_up_too(tmp_path: Path) -> None:
    project = await case(tmp_path, IPV6)

    await look_up(project, source)

    assert await attributes(project) == {
        "shodan_ports": [80, 443, 2082, 2083, 2087, 8880],
        "shodan_cpes": ["cpe:/a:cloudflare:cloudflare"],
        "shodan_hostnames": ["one.one.one.one", "ping.icomera.com"],
        "shodan_tags": ["cdn", "pqc"],
    }


async def test_an_export_presents_vulnerabilities_as_unconfirmed_and_from_shodan(
    tmp_path: Path,
) -> None:
    project = await case(tmp_path)
    evidence = await look_up(project, answering(host(vulns=["CVE-2021-44228"])))

    [entity] = json.loads(await export_json(project))["entities"]

    assert entity["attributes"]["shodan_unconfirmed_vulnerabilities"] == ["CVE-2021-44228"]
    [snapshot] = entity["snapshots"]
    assert (snapshot["adapter"], snapshot["evidence"]) == ("shodan", str(evidence))
    assert "shodan_unconfirmed_vulnerabilities" in snapshot["attributes"]


async def test_a_second_run_shows_the_newer_ports_and_keeps_both_answers(tmp_path: Path) -> None:
    project = await case(tmp_path)

    runs = [
        await look_up(project, answering(host(ports=[22, 80], vulns=["CVE-2021-44228"]))),
        await look_up(project, answering(host(ports=[443]))),
    ]

    shown = await attributes(project)
    assert shown["shodan_ports"] == [443]
    assert "shodan_unconfirmed_vulnerabilities" not in shown
    ports = []
    async with await Store.open(project) as store:
        for evidence in runs:
            record = (await store.get_evidence(evidence)).record
            assert isinstance(record, AdapterRun)
            [kept] = json.loads(store.artifact_path(record.artifacts[0].sha256).read_bytes())
            ports.append(kept["response"]["ports"])
    assert ports == [[22, 80], [443]]


async def test_a_404_is_a_result_that_clears_what_shodan_reported_before(tmp_path: Path) -> None:
    records = await replay(tmp_path, source, OTHER)
    assert found(records) == {OTHER: {}}
    assert outcomes(records) == []
    [answer] = captured(tmp_path, records)
    assert (answer["status"], answer["response"]) == (404, json.loads(fixture("miss")))

    project = await case(tmp_path)
    await look_up(project, source)
    await look_up(project, answering({"detail": "No information available"}, 404))
    assert await attributes(project) == {}


@pytest.mark.parametrize("status", [429, 500, 403, 422])
async def test_a_lookup_without_an_answer_keeps_what_shodan_reported_before(
    tmp_path: Path, status: int
) -> None:
    project = await case(tmp_path)
    await look_up(project, source)
    before = await attributes(project)

    result = await run_adapter(
        project, "shodan", E1, "case", transport=httpx2.MockTransport(answering({}, status))
    )

    expected = "rate_limited" if status == 429 else "failed"
    assert [(o.subject, o.status) for o in result.summary.outcomes] == [(E1, expected)]
    assert await attributes(project) == before != {}


async def test_a_persistent_rate_limit_stops_the_run_asking_and_keeps_earlier_answers(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    sent: list[str] = []

    def limited(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.path)
        return source(request) if len(sent) == 1 else httpx2.Response(429)

    records = await replay(tmp_path, limited, IPV4, OTHER, IPV6)

    assert list(found(records)) == [IPV4]
    assert outcomes(records) == [("e2", "rate_limited"), ("e3", "rate_limited")]
    assert sent == [f"/{IPV4}"] + [f"/{OTHER}"] * 4
    assert backoff_waits == [1.0, 4.0, 10.0]


@pytest.mark.parametrize(
    "content",
    [
        b"<html>",
        b"[]",
        json.dumps({"ip": OTHER, "ports": [80]}).encode(),
        json.dumps(host(ip=OTHER, ports=["http"])).encode(),
        json.dumps(host(ip=OTHER, ports=[70000])).encode(),
        json.dumps(host(ip=OTHER, vulns=None)).encode(),
        json.dumps(host(ip=IPV6)).encode(),
        json.dumps(host(ip="elsewhere")).encode(),
    ],
    ids=[
        "not JSON",
        "not a host",
        "missing fields",
        "port not a number",
        "port out of range",
        "null list",
        "another address",
        "no address",
    ],
)
async def test_an_unreadable_answer_fails_only_its_subject_and_is_kept(
    tmp_path: Path, content: bytes
) -> None:
    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == f"/{OTHER}":
            return httpx2.Response(200, content=content)
        return source(request)

    records = await replay(tmp_path, handle, OTHER, IPV4)

    assert outcomes(records) == [("e1", "failed")]
    assert list(found(records)) == [IPV4]
    assert [answer["ip"] for answer in captured(tmp_path, records)] == [OTHER, IPV4]


async def test_a_strangers_text_cant_break_the_run_or_hide_the_ports(tmp_path: Path) -> None:
    project = await case(tmp_path)
    hostile = host(hostnames=["a\nb.example", "\ud83d.example", "\u202egpj.example"])

    await look_up(project, answering(hostile))

    shown = await attributes(project)
    assert shown["shodan_ports"] == [53, 80, 443, 2082, 2087, 8080]
    assert shown["shodan_hostnames"] == [
        r"a\nb.example",
        r"\ud83d.example",
        r"\u202egpj.example",
    ]


@pytest.mark.parametrize(
    "ip",
    [
        "10.0.0.5",
        "127.0.0.1",
        "169.254.1.1",
        "100.64.0.1",
        "192.0.2.1",
        "224.0.0.1",
        "239.1.2.3",
        "::1",
        "fe80::1",
        "fec0::1",
        "fd00::1",
        "ff0e::1",
        "2001:db8::1",
        "2002:a00:5::1",
        "64:ff9b::a00:5",
        "::ffff:10.0.0.5",
    ],
)
async def test_an_address_outside_the_public_internet_is_never_sent(
    tmp_path: Path, ip: str
) -> None:
    sent: list[str] = []

    def recording(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.path)
        return source(request)

    records = await replay(tmp_path, recording, ip, IPV4)

    assert sent == [f"/{IPV4}"]
    assert outcomes(records) == [("e1", "failed")]
    assert list(found(records)) == [IPV4]


def test_the_terms_state_the_non_commercial_limit() -> None:
    terms = ShodanAdapter.manifest.terms

    assert terms is not None
    assert "Non-commercial" in terms
    assert terms.isprintable()
