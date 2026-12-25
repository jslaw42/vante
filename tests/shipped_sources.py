"""The world vante's own adapters see: what each source answers and each adapter image prints."""

import hashlib
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import dns.flags
import dns.message
import dns.rdatatype
import dns.rrset
import httpx2
from end_to_end_support import IMAGES, VERSION
from fake_certificates import certificate
from fake_containers import FakeRun, jsonl
from source_support import Source, by_host

from vante.schema import (
    CONTRACT_VERSION,
    AdapterInfo,
    ArtifactRecord,
    EntityRecord,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    VanteId,
)

EMAIL = "jane@acme.com"
TEAM = "https://acme.com/team"
FORUM = "https://forum.example/u/jane"
NEWS = "https://news.example/story"
ACME_IP = "104.16.1.1"
LEI = "529900ACMECORP000042"
PARENT_LEI = "529900ACMEHOLDING017"
COMPANY_NUMBER = "01234567"
JANE_OFFICER = "jAnE-0ff1cer"
TEAM_TEXT = "Our team. Jane Doe is head of security at Acme Corp."
RDAP_FIXTURES = Path(__file__).parent / "fixtures" / "rdap"


def header(adapter: str) -> HeaderRecord:
    return HeaderRecord(
        contract_version=CONTRACT_VERSION, adapter=AdapterInfo(name=adapter, version=VERSION)
    )


def image_of(run: FakeRun) -> str:
    """The adapter whose image `run` starts."""
    [name] = [name for name in IMAGES if any(f"vante-adapter-{name}@" in a for a in run.args)]
    return name


def inputs_of(run: FakeRun) -> dict[str, str]:
    """The run's input entities, value by vante ID, as the container reads them on stdin."""
    return {e["id"]: e["value"] for e in json.loads(run.stdin)["inputs"]}


def artifact(run: FakeRun, path: str, content: bytes, media_type: str) -> ArtifactRecord:
    (run.run_dir / path).write_bytes(content)
    return ArtifactRecord(
        path=path, media_type=media_type, sha256=hashlib.sha256(content).hexdigest()
    )


def image_output(pages: Mapping[str, bytes] | None = None) -> Callable[[FakeRun], bytes]:
    """What each adapter image prints: user-scanner finds the email on GitHub, maigret the
    username, and archive-page has a capture of each URL in `pages` (the team page by default)."""
    captures = {TEAM: TEAM_TEXT.encode()} if pages is None else pages

    def answer(run: FakeRun) -> bytes:
        name = image_of(run)
        records: list[Any] = [header(name)]
        for vante_id, value in inputs_of(run).items():
            subject = IdEndpoint(id=VanteId.parse(vante_id))
            if name in ("user-scanner", "maigret"):
                records += [
                    EntityRecord(ref="github", type=EntityType.PLATFORM, value="github"),
                    RelationRecord(
                        type=RelationType.HAS_ACCOUNT_ON,
                        source=subject,
                        target=RefEndpoint(ref="github"),
                    ),
                ]
            elif name == "archive-page" and value in captures:
                records.append(artifact(run, f"{vante_id}.txt", captures[value], "text/plain"))
        return jsonl(*records)

    return answer


def doh(request: httpx2.Request) -> httpx2.Response:
    """The DoH resolver: acme.com has one IPv4 address and nothing else."""
    query = dns.message.from_wire(request.content)
    response = dns.message.make_response(query)
    response.flags |= dns.flags.RA
    question = query.question[0]
    if question.name.to_text() == "acme.com." and dns.rdatatype.to_text(question.rdtype) == "A":
        response.answer.append(dns.rrset.from_text("acme.com.", 300, "IN", "A", ACME_IP))
    return httpx2.Response(
        200, headers={"content-type": "application/dns-message"}, content=response.to_wire()
    )


CERTIFICATE = certificate("acme.com", "www.acme.com")
CRTSH_ROWS = [
    {"id": 7, "name_value": "acme.com\nwww.acme.com", "not_before": "2025-01-01T00:00:00"}
]


def gleif_record(lei: str, name: str, **relationships: Any) -> dict[str, Any]:
    return {
        "id": lei,
        "attributes": {
            "entity": {
                "legalName": {"name": name},
                "registeredAt": {"id": "RA000585"},
                "jurisdiction": "GB",
                "status": "ACTIVE",
            }
            | ({"registeredAs": COMPANY_NUMBER} if lei == LEI else {})
        },
        "relationships": relationships,
    }


ACME_RECORD = gleif_record(
    LEI,
    "ACME CORP LIMITED",
    **{"ultimate-parent": {"links": {"lei-record": f"/lei-records/{LEI}/ultimate-parent"}}},
)
"""GLEIF's match for Acme Corp, owned by ACME HOLDINGS PLC."""
PARENT_RECORD = gleif_record(PARENT_LEI, "ACME HOLDINGS PLC")

COMPANIES_HOUSE: dict[str, Any] = {
    "/search/companies": {"items": [{"company_number": COMPANY_NUMBER}], "total_results": 1},
    f"/company/{COMPANY_NUMBER}": {
        "company_number": COMPANY_NUMBER,
        "company_name": "ACME CORP LIMITED",
        "company_status": "active",
        "type": "ltd",
        "jurisdiction": "england-wales",
    },
    f"/company/{COMPANY_NUMBER}/officers": {
        "start_index": 0,
        "total_results": 1,
        "items": [
            {
                "name": "DOE, Jane",
                "officer_role": "director",
                "appointed_on": "2019-04-01",
                "links": {"officer": {"appointments": f"/officers/{JANE_OFFICER}/appointments"}},
            }
        ],
    },
}


def search_results(query: str) -> list[dict[str, Any]]:
    if query == f'"{EMAIL}"':
        return [
            {
                "url": TEAM,
                "title": "Our team - Acme Corp",
                "content": "Jane Doe, head of security",
                "engines": ["bing"],
            }
        ]
    if query == '"jane"':
        return [{"url": FORUM, "title": "jane - Forum", "content": "", "engines": ["bing"]}]
    return []


def crtsh(request: httpx2.Request) -> httpx2.Response:
    if "d" in request.url.params:
        return httpx2.Response(200, content=CERTIFICATE)
    return httpx2.Response(200, json=CRTSH_ROWS)


def rdap_bootstrap(request: httpx2.Request) -> httpx2.Response:
    body = (RDAP_FIXTURES / f"bootstrap-{Path(request.url.path).stem}.json").read_bytes()
    return httpx2.Response(200, content=body, headers={"ETag": '"v1"'})


def rdap_domain(request: httpx2.Request) -> httpx2.Response:
    assert request.url.path == "/com/v1/domain/acme.com", request.url
    text = (RDAP_FIXTURES / "domain-redacted.json").read_text()
    return httpx2.Response(200, content=text.replace("example.org", "acme.com"))


def rdap_ip(request: httpx2.Request) -> httpx2.Response:
    assert request.url.path == f"/registry/ip/{ACME_IP}", request.url
    return httpx2.Response(200, content=(RDAP_FIXTURES / "ip-arin.json").read_bytes())


def search(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json={"results": search_results(request.url.params["q"])})


def gleif(request: httpx2.Request) -> httpx2.Response:
    url = request.url
    if url.path == f"/api/v1/lei-records/{LEI}/ultimate-parent":
        return httpx2.Response(200, json={"data": PARENT_RECORD})
    assert url.path == "/api/v1/lei-records", url
    name = url.params["filter[entity.legalName]"]
    return httpx2.Response(200, json={"data": [ACME_RECORD] if "Acme" in name else []})


def french_register(request: httpx2.Request) -> httpx2.Response:
    assert request.url.path == "/search", request.url
    return httpx2.Response(200, json={"results": []})


SOURCES: dict[str, Source] = {
    "doh.example": doh,
    "crt.sh": crtsh,
    "data.iana.org": rdap_bootstrap,
    "rdap.verisign.com": rdap_domain,
    "rdap.arin.net": rdap_ip,
    "internetdb.shodan.io": lambda _: httpx2.Response(
        404, json={"detail": "No information available"}
    ),
    "search.example": search,
    "api.gleif.org": gleif,
    "recherche-entreprises.api.gouv.fr": french_register,
    "api.xposedornot.com": lambda _: httpx2.Response(200, json={"ExposedBreaches": None}),
    "api.gravatar.com": lambda _: httpx2.Response(404, json={"error": "Profile not found"}),
    "api.company-information.service.gov.uk": lambda request: httpx2.Response(
        200, json=COMPANIES_HOUSE[request.url.path]
    ),
}


sources = by_host(SOURCES)
"""Every source a native adapter asks, answered from the tables above."""
