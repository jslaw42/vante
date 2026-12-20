"""The native email-domain adapter: an address's domain, read from the address itself.

It needs no network: its manifest says so, and its runs take no egress. An address at a shared
mail domain, a public mail provider such as gmail.com or a disposable one such as
mailinator.com, says nothing about who the person is with, so the adapter skips it and names it
in the run's artifact. The shared mail domains are a snapshot of two lists shipped with vante in
`shared_mail_domains/`, with their notices; `.github/scripts/update_shared_mail_domains.py`
refreshes it.
"""

import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from functools import cache
from pathlib import Path

from vante import __version__
from vante.adapters.base import AdapterManifest, InputEntity, RunContext, Scope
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
    normalize_domain,
)

SHARED_MAIL_DOMAINS = Path(__file__).parent / "shared_mail_domains"
"""The shipped snapshot: one `<list>.txt` per source list, and the lists' `NOTICE`."""

SNAPSHOT_LISTS = ("public-email-providers-domains", "disposable-email-domains")
"""The snapshot's lists, by file name without `.txt`, in the order they are consulted."""

_ARTIFACT = "email-domain.json"


@dataclass(frozen=True, kw_only=True)
class SharedMailList:
    """One source list of shared mail domains, as the snapshot holds it."""

    name: str
    source: str
    """The list's repository."""
    commit: str
    """The commit the snapshot was taken at."""
    domains: frozenset[str]
    """Normalized domain names."""


@dataclass(frozen=True)
class SharedMailDomains:
    """The shared mail domains: domains whose addresses many unrelated people hold."""

    lists: tuple[SharedMailList, ...]

    def find(self, domain: str) -> tuple[str, str] | None:
        """The listed domain `domain` is or is under, and the list's name; `None` if neither.

        `domain` must be normalized. A subdomain of a shared mail domain is the same provider's.
        """
        labels = domain.split(".")
        for start in range(len(labels) - 1):
            candidate = ".".join(labels[start:])
            for shared_list in self.lists:
                if candidate in shared_list.domains:
                    return candidate, shared_list.name
        return None


def read_shared_mail_list(path: Path) -> SharedMailList:
    """Read one snapshot list: `# key: value` header lines, then one domain per line."""
    header: dict[str, str] = {}
    domains: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#"):
            key, colon, value = line.removeprefix("#").partition(":")
            if colon:
                header[key.strip()] = value.strip()
        elif line.strip():
            domains.add(line.strip())
    return SharedMailList(
        name=path.stem, source=header["source"], commit=header["commit"], domains=frozenset(domains)
    )


@cache
def load_shared_mail_domains() -> SharedMailDomains:
    """The shared mail domains this vante release ships, read once."""
    return SharedMailDomains(
        tuple(read_shared_mail_list(SHARED_MAIL_DOMAINS / f"{name}.txt") for name in SNAPSHOT_LISTS)
    )


class EmailDomainAdapter:
    """Records each input address's domain with `in_domain`, unless it is a shared mail domain.

    Addresses at one domain share its entity. Every address, skipped or not, is listed in one
    JSON artifact together with the lists that decided, so the run names what it skipped. An
    address without a domain fails only its own subject.
    """

    manifest = AdapterManifest(
        name="email-domain",
        version=__version__,
        accepts=frozenset({EntityType.EMAIL}),
        produces=frozenset({EntityType.DOMAIN}),
        scope=Scope.PASSIVE,
        batch=True,
        timeout=timedelta(seconds=30),
        proxy=True,
        required_keys=frozenset(),
        network=False,
    )

    def __init__(self, shared: SharedMailDomains | None = None) -> None:
        self._shared = shared

    async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        shared = load_shared_mail_domains() if self._shared is None else self._shared
        for record in _records(context.inputs, shared, context.artifact_dir):
            yield record


def _records(
    inputs: Sequence[InputEntity], shared: SharedMailDomains, artifact_dir: Path
) -> list[ContractRecord]:
    domains: dict[str, EntityRecord] = {}
    relations: list[ContractRecord] = []
    outcomes: list[ContractRecord] = []
    addresses: list[dict[str, object]] = []
    for entity in inputs:
        if entity.type is not EntityType.EMAIL:
            raise ValueError(
                f"the email-domain adapter accepts only emails, got {entity.type} {entity.id}"
            )
        local, at, domain = entity.value.rpartition("@")
        try:
            if not (local and at):
                raise InvalidIdentifierError(f"not an email address: {entity.value!r}")
            key = normalize_domain(domain)
        except InvalidIdentifierError:
            outcomes.append(SubjectOutcomeRecord(subject=entity.id, status="failed"))
            continue
        entry: dict[str, object] = {"id": str(entity.id), "email": entity.value, "domain": key}
        addresses.append(entry)
        found = shared.find(key)
        if found is not None:
            entry["skipped"] = {"shared_mail_domain": found[0], "list": found[1]}
            continue
        record = domains.get(key)
        if record is None:
            record = EntityRecord(
                ref=f"domain-{len(domains) + 1}", type=EntityType.DOMAIN, value=key
            )
            domains[key] = record
        relations.append(
            RelationRecord(
                type=RelationType.IN_DOMAIN,
                source=IdEndpoint(id=entity.id),
                target=RefEndpoint(ref=record.ref),
            )
        )
    lists = [{"name": s.name, "source": s.source, "commit": s.commit} for s in shared.lists]
    artifact = _write_artifact(artifact_dir, {"lists": lists, "addresses": addresses})
    return [*domains.values(), *relations, *outcomes, artifact]


def _write_artifact(artifact_dir: Path, capture: dict[str, object]) -> ArtifactRecord:
    content = (json.dumps(capture, indent=2, ensure_ascii=False) + "\n").encode()
    (artifact_dir / _ARTIFACT).write_bytes(content)
    return ArtifactRecord(
        sha256=hashlib.sha256(content).hexdigest(), path=_ARTIFACT, media_type="application/json"
    )
