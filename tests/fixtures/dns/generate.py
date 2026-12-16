"""Build the recorded DoH responses that the DNS adapter's golden tests replay.

Each file is the RFC 8484 wire-format answer to one query, named `<name>-<TYPE>.bin`.
The responses are built with dnspython instead of captured from a live resolver, so
they are reproducible and hold only names and addresses reserved for documentation
(RFC 2606, RFC 6761, RFC 5737, RFC 3849). After changing the tables below, run:

    uv run python tests/fixtures/dns/generate.py
"""

from pathlib import Path

import dns.flags
import dns.message
import dns.rcode
import dns.rdatatype
import dns.rrset

FIXTURES = Path(__file__).parent
QUERY_TYPES = ("A", "AAAA", "CNAME", "MX", "NS")

# owner, TTL, type, rdata
type Rrset = tuple[str, int, str, list[str]]

_WWW_CHAIN: list[Rrset] = [
    ("www.example.com.", 300, "CNAME", ["edge.example.net."]),
    ("edge.example.net.", 120, "CNAME", ["cdn.example.org."]),
]

ANSWERS: dict[tuple[str, str], list[Rrset]] = {
    ("example.com", "A"): [("example.com.", 3600, "A", ["192.0.2.1"])],
    ("example.com", "AAAA"): [("example.com.", 3600, "AAAA", ["2001:db8::1"])],
    ("example.com", "MX"): [("example.com.", 1800, "MX", ["10 mail.example.com."])],
    ("example.com", "NS"): [
        ("example.com.", 86400, "NS", ["ns1.example.com.", "ns2.example.com."]),
    ],
    ("ns1.example.com", "A"): [("ns1.example.com.", 3600, "A", ["192.0.2.53"])],
    ("www.example.com", "A"): [*_WWW_CHAIN, ("cdn.example.org.", 60, "A", ["192.0.2.10"])],
    ("www.example.com", "AAAA"): [
        *_WWW_CHAIN,
        ("cdn.example.org.", 60, "AAAA", ["2001:db8::10"]),
    ],
    ("www.example.com", "CNAME"): _WWW_CHAIN[:1],
    ("www.example.com", "MX"): _WWW_CHAIN,
    ("www.example.com", "NS"): _WWW_CHAIN,
    ("xn--bcher-kva.test", "A"): [("xn--bcher-kva.test.", 600, "A", ["192.0.2.20"])],
    ("a.test", "MX"): [("a.test.", 3600, "MX", ["10 mx.example.net."])],
    ("a.test", "NS"): [("a.test.", 3600, "NS", ["ns.example.net."])],
    ("b.test", "MX"): [("b.test.", 3600, "MX", ["20 MX.Example.NET."])],
    ("b.test", "NS"): [("b.test.", 3600, "NS", ["ns.example.net."])],
    # A null MX (RFC 7505): the domain accepts no mail, so there is no host to emit.
    ("nomail.test", "MX"): [("nomail.test.", 3600, "MX", ["0 ."])],
    # An answer for a name nobody asked about, which must not be attributed to anyone.
    ("stray.test", "A"): [
        ("stray.test.", 300, "A", ["192.0.2.30"]),
        ("other.test.", 300, "A", ["192.0.2.99"]),
    ],
}

FAILING: dict[str, dns.rcode.Rcode] = {
    "missing.test": dns.rcode.NXDOMAIN,
    "broken.test": dns.rcode.SERVFAIL,
}

NAMES = sorted({name for name, _ in ANSWERS} | set(FAILING))


def build() -> dict[str, bytes]:
    """Return every fixture file's name and wire-format content."""
    return {
        f"{name}-{rdtype}.bin": _response(name, rdtype) for name in NAMES for rdtype in QUERY_TYPES
    }


def _response(name: str, rdtype: str) -> bytes:
    query = dns.message.make_query(name, rdtype)
    query.id = 0
    response = dns.message.make_response(query)
    response.flags |= dns.flags.RA
    response.set_rcode(FAILING.get(name, dns.rcode.NOERROR))
    for owner, ttl, answer_type, rdatas in ANSWERS.get((name, rdtype), []):
        response.answer.append(dns.rrset.from_text_list(owner, ttl, "IN", answer_type, rdatas))
    return response.to_wire(want_shuffle=False)


def main() -> None:
    for stale in FIXTURES.glob("*.bin"):
        stale.unlink()
    for filename, wire in build().items():
        (FIXTURES / filename).write_bytes(wire)


if __name__ == "__main__":
    main()
