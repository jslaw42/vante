"""The native shodan adapter: what Shodan last saw on an IP address (M6, Emails and IPs).

It reads InternetDB, Shodan's free lookup, which answers without a key, for IPv4 and IPv6, from
data Shodan updates once a week. Shodan publishes no rate limit for it.
"""

import hashlib
import ipaddress
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field, JsonValue

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterScope, RunContext
from vante.adapters.http import SourceClient, SourceError
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    SubjectOutcomeRecord,
    VanteId,
    normalize_ip,
)

INTERNETDB = "https://internetdb.shodan.io"
"""Shodan's free lookup; an address follows as the path."""

_ARTIFACT = "shodan.json"

_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
"""The only IPv6 block IANA allocates public addresses from. It leaves out the blocks that wrap
an IPv4 address, such as NAT64's, which could be a private one."""


def _escaped(text: str) -> str:
    """`text` with each unprintable character as its escape.

    Strangers choose these names. One with a line break or a lone surrogate must neither break
    the output or the store nor cost the address its other findings.
    """
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


type _Text = Annotated[str, AfterValidator(_escaped)]
type _Port = Annotated[int, Field(strict=True, ge=0, le=65535)]


class _Host(BaseModel):
    """InternetDB's answer. It always has every field, so one without is unreadable."""

    ip: Annotated[str, AfterValidator(normalize_ip)]
    ports: list[_Port]
    cpes: list[_Text]
    hostnames: list[_Text]
    tags: list[_Text]
    vulns: list[_Text]

    def attributes(self) -> dict[str, JsonValue]:
        """The snapshot attributes that have a value."""
        fields: dict[str, JsonValue] = {
            "shodan_ports": [*self.ports],
            "shodan_cpes": [*self.cpes],
            "shodan_hostnames": [*self.hostnames],
            "shodan_tags": [*self.tags],
            "shodan_unconfirmed_vulnerabilities": [*self.vulns],
        }
        return {name: value for name, value in fields.items() if bool(value)}


class ShodanAdapter:
    """Asks Shodan's InternetDB what it knows about each input IP.

    Open ports, software (CPEs), hostnames, tags and vulnerabilities become snapshot attributes
    of the IP (ADR-0039). Shodan can infer a vulnerability from a software version alone, so the
    attribute's name calls them unconfirmed. Hostnames can belong to strangers and stay an
    attribute: each Domain would propose a lead. All of it is untrusted text (ADR-0034).

    Each name says it is Shodan's and holds one flat list, so the full Shodan API can fill the
    same names and add its own, such as the services behind the ports.

    A 404 means Shodan has no data, which is a result: the IP comes back without attributes, so
    earlier ones go. A subject whose lookup fails is reported failed or rate limited and keeps
    them. An address outside the public internet is reported failed, as rdap does, and never
    sent. Every answer goes into one JSON artifact.
    """

    manifest = AdapterManifest(
        name="shodan",
        version=__version__,
        accepts=frozenset({EntityType.IP}),
        produces=frozenset({EntityType.IP}),
        scope=AdapterScope.PASSIVE,
        # One subject a run bounds its waits: 4 attempts of 30 s, with at most 90 s between them
        # (`vante.adapters.http`).
        batch=False,
        timeout=timedelta(minutes=5),
        proxy=True,
        required_keys=frozenset(),
        snapshot_attributes=frozenset(
            {
                "shodan_ports",
                "shodan_cpes",
                "shodan_hostnames",
                "shodan_tags",
                "shodan_unconfirmed_vulnerabilities",
            }
        ),
        terms="Non-commercial use only without an enterprise licence from Shodan.",
    )

    async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        source = SourceClient(context.http)
        captured: list[dict[str, JsonValue]] = []
        for subject in context.inputs:
            try:
                yield await _look_up(source, subject.id, normalize_ip(subject.value), captured)
            except SourceError as error:
                yield error.outcome(subject.id)
            except ValueError:
                yield SubjectOutcomeRecord(subject=subject.id, status="failed")
        if captured:
            yield _write_artifact(context.artifact_dir, captured)


async def _look_up(
    source: SourceClient, subject: VanteId, ip: str, captured: list[dict[str, JsonValue]]
) -> EntityRecord:
    """The address with everything Shodan knows about it; the answer goes into `captured`.

    Raises `SourceError` when InternetDB won't answer, and `ValueError` for an answer vante
    can't read.
    """
    if not _is_public(ip):
        raise SourceError(f"{ip} isn't a public address")
    url = f"{INTERNETDB}/{ip}"
    reply = await source.send("GET", url, timeout=30)
    if not reply.is_success and reply.status_code != 404:
        raise SourceError(f"GET {url} answered {reply.status_code}")
    try:
        body = reply.json()
    except ValueError:
        body = reply.text
    captured.append({"ip": ip, "url": url, "status": reply.status_code, "response": body})
    attributes: dict[str, JsonValue] = {}
    if reply.status_code != 404:
        host = _Host.model_validate(body)
        if host.ip != ip:
            raise ValueError(f"the answer for {ip} is about another address")
        attributes = host.attributes()
    return EntityRecord(ref=f"ip-{subject}", type=EntityType.IP, value=ip, attributes=attributes)


def _is_public(ip: str) -> bool:
    address = ipaddress.ip_address(ip)
    if isinstance(address, ipaddress.IPv6Address) and address not in _GLOBAL_UNICAST:
        return False
    return address.is_global and not address.is_multicast


def _write_artifact(artifact_dir: Path, captured: list[dict[str, JsonValue]]) -> ArtifactRecord:
    text = json.dumps(captured, indent=2, ensure_ascii=False) + "\n"
    # A lone surrogate, which JSON can carry but UTF-8 can't, goes back to its JSON escape.
    content = text.encode(errors="backslashreplace")
    (artifact_dir / _ARTIFACT).write_bytes(content)
    return ArtifactRecord(
        path=_ARTIFACT, sha256=hashlib.sha256(content).hexdigest(), media_type="application/json"
    )
