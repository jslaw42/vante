"""Recorded DNS-over-HTTPS answers, for every test whose DNS lookups must not reach a network."""

from pathlib import Path

import dns.message
import dns.rdatatype
import httpx2

FIXTURES = Path(__file__).parent / "fixtures" / "dns"
RESOLVER = "https://doh.example/dns-query"


def replay_fixtures(request: httpx2.Request) -> httpx2.Response:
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
    return httpx2.Response(
        200, headers={"content-type": "application/dns-message"}, content=fixture.read_bytes()
    )


def dns_transport() -> httpx2.MockTransport:
    return httpx2.MockTransport(replay_fixtures)
