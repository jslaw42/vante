"""The native gleif adapter: LEI records found by an Organization's name (M5, Corporate).

GLEIF's API needs no key, its data is CC0, and it allows 60 requests a minute from a client.
"""

import hashlib
import json
from asyncio import sleep
from collections import deque
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import timedelta
from time import monotonic

import httpx
from pydantic import AliasPath, BaseModel, Field, JsonValue

from vante import __version__
from vante.adapters.base import AdapterManifest, RunContext, Scope
from vante.adapters.http import SourceClient, SourceError
from vante.config import GleifSettings
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    InvalidIdentifierError,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
)
from vante.schema.entities import normalize_registry_identifier

LEI_RECORDS = "https://api.gleif.org/api/v1/lei-records"
"""GLEIF's LEI records: searched by name, and read for a record's parents."""

REQUESTS_PER_MINUTE = 60
"""GLEIF's rate limit, which every gleif run in this process shares."""

_ARTIFACT = "gleif.json"
_PARENTS = ("direct", "ultimate")

# Companies House's codes in GLEIF's Registration Authorities List: England and Wales,
# Northern Ireland and Scotland. A company number they assign is a `gb-coh` identifier.
_COMPANIES_HOUSE = frozenset({"RA000585", "RA000586", "RA000587"})

# When each of the last REQUESTS_PER_MINUTE requests to GLEIF was sent, by `monotonic()`.
_sent: deque[float] = deque(maxlen=REQUESTS_PER_MINUTE)


async def _pace(request: httpx.Request) -> None:
    """Hold a request until it is at most the 60th to GLEIF in the last minute.

    A request hook, so it counts every attempt, the retries `SourceClient` makes included.
    """
    while len(_sent) == _sent.maxlen:
        remaining = _sent[0] + 60 - monotonic()
        if remaining <= 0:
            break
        await sleep(remaining)
    _sent.append(monotonic())


class _Entity(BaseModel):
    name: str = Field(validation_alias=AliasPath("legalName", "name"))
    registration_authority: str | None = Field(
        default=None, validation_alias=AliasPath("registeredAt", "id")
    )
    registered_as: str | None = Field(default=None, alias="registeredAs")
    legal_form: JsonValue = Field(default=None, alias="legalForm")
    status: str | None = None
    jurisdiction: str | None = None
    legal_address: JsonValue = Field(default=None, alias="legalAddress")
    headquarters_address: JsonValue = Field(default=None, alias="headquartersAddress")
    other_addresses: JsonValue = Field(default=None, alias="otherAddresses")


class _Record(BaseModel):
    """One LEI record, as much of it as the adapter reads."""

    lei: str = Field(alias="id")
    entity: _Entity = Field(validation_alias=AliasPath("attributes", "entity"))
    # A parent the record reports has a link to its LEI record; a reporting exception doesn't.
    direct: str | None = Field(
        default=None,
        validation_alias=AliasPath("relationships", "direct-parent", "links", "lei-record"),
    )
    ultimate: str | None = Field(
        default=None,
        validation_alias=AliasPath("relationships", "ultimate-parent", "links", "lei-record"),
    )

    def parents(self) -> list[str]:
        """The parents the record reports: `direct`, `ultimate` or both."""
        return [kind for kind in _PARENTS if getattr(self, kind) is not None]

    def organization(self) -> EntityRecord:
        """The Organization, with its LEI and, from Companies House, its company number."""
        entity = self.entity
        identifiers = [f"lei:{self.lei}"]
        if entity.registration_authority in _COMPANIES_HOUSE and entity.registered_as is not None:
            # A company number vante can't read leaves the LEI to identify the Organization.
            with suppress(InvalidIdentifierError):
                identifiers.append(normalize_registry_identifier(f"gb-coh:{entity.registered_as}"))
        return EntityRecord(
            ref=self.lei,
            type=EntityType.ORGANIZATION,
            value=entity.name,
            identifiers=tuple(identifiers),
            attributes=entity.model_dump(exclude={"name"}, exclude_none=True),
        )


class GleifAdapter:
    """Searches GLEIF's LEI records by the name of each input Organization.

    Each subject's best matches, `gleif.max_matches` of them, become Organizations of their
    own, never the subject: a name match says nothing about which company the analyst means.
    Each carries its LEI and, when Companies House registered it, its company number as
    registry identifiers, so later runs reuse it (ADR-0035). A match's direct and ultimate
    parents become Organizations that `owns` it, one relation per parent with the kinds of
    parent it is. Every response goes into one JSON artifact.

    A subject whose search or parents GLEIF won't answer is reported failed or rate limited,
    keeping the matches already read; once GLEIF rate-limits the run, every later subject is
    reported rate limited without a request.
    """

    manifest = AdapterManifest(
        name="gleif",
        version=__version__,
        accepts=frozenset({EntityType.ORGANIZATION}),
        produces=frozenset({EntityType.ORGANIZATION}),
        scope=Scope.PASSIVE,
        batch=True,
        timeout=timedelta(minutes=30),
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(self, context: RunContext[GleifSettings]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        source = SourceClient(context.http)
        limit = context.settings.max_matches
        entities: dict[str, EntityRecord] = {}
        owners: dict[tuple[str, str], list[str]] = {}
        captured: list[dict[str, object]] = []

        async def read(url: str, params: dict[str, str] | None = None) -> object:
            reply = await source.send("GET", url, params=params, timeout=30)
            if not reply.is_success:
                raise SourceError(f"GET {url} answered {reply.status_code}")
            body = reply.json()
            captured.append({"url": str(reply.request.url), "response": body})
            if not isinstance(body, dict) or "data" not in body:
                raise SourceError(f"GET {url} answered without data")
            return body["data"]

        hooks = context.http.event_hooks["request"]
        hooks.append(_pace)
        try:
            for subject in context.inputs:
                try:
                    found = await read(
                        LEI_RECORDS,
                        {"filter[entity.legalName]": subject.value, "page[size]": str(limit)},
                    )
                    if not isinstance(found, list):
                        raise SourceError("GLEIF's search answered no list of records")
                    for raw in found[:limit]:
                        match = _Record.model_validate(raw)
                        entities[match.lei] = match.organization()
                        for kind in match.parents():
                            # The record's own parent URL, never a host the response names.
                            data = await read(f"{LEI_RECORDS}/{match.lei}/{kind}-parent")
                            parent = _Record.model_validate(data)
                            entities.setdefault(parent.lei, parent.organization())
                            kinds = owners.setdefault((parent.lei, match.lei), [])
                            if kind not in kinds:
                                kinds.append(kind)
                except SourceError as error:
                    yield error.outcome(subject.id)
                except ValueError:  # not JSON, or not a record
                    yield SubjectOutcomeRecord(subject=subject.id, status="failed")
        finally:
            hooks.remove(_pace)
        for entity in entities.values():
            yield entity
        for (parent_lei, child_lei), kinds in owners.items():
            yield RelationRecord(
                type=RelationType.OWNS,
                source=RefEndpoint(ref=parent_lei),
                target=RefEndpoint(ref=child_lei),
                attributes={"parent": kinds},
            )
        if captured:
            content = (json.dumps(captured, indent=2, ensure_ascii=False) + "\n").encode()
            (context.artifact_dir / _ARTIFACT).write_bytes(content)
            yield ArtifactRecord(
                path=_ARTIFACT,
                sha256=hashlib.sha256(content).hexdigest(),
                media_type="application/json",
            )
