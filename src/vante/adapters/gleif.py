"""The native gleif adapter: LEI records found by an Organization's name.

GLEIF's API needs no key, its data is CC0, and it allows 60 requests a minute from a client.
"""

import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import timedelta
from pathlib import Path

from pydantic import AliasPath, BaseModel, Field, JsonValue

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterScope, RunContext
from vante.adapters.gleif_courts import COURT_CODES
from vante.adapters.http import RequestPace, SourceClient, SourceError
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
    SubjectStatus,
)
from vante.schema.entities import normalize_registry_identifier

LEI_RECORDS = "https://api.gleif.org/api/v1/lei-records"
"""GLEIF's LEI records: searched by name, and read for a record's parents."""

PACE = RequestPace(60, period=60)
"""GLEIF's rate limit, which every gleif run in this process keeps to together."""

_ARTIFACT = "gleif.json"
_PARENT_KINDS = ("direct", "ultimate")

# Companies House's codes in GLEIF's Registration Authorities List: England and Wales,
# Northern Ireland and Scotland. A company number they assign is a `gb-coh` identifier.
_COMPANIES_HOUSE = frozenset({"RA000585", "RA000586", "RA000587"})

# The French registers that number a company by its SIREN: Sirene, the commercial register
# (Infogreffe) and the national business register (RNE).
_FRENCH_REGISTERS = frozenset({"RA000189", "RA000192", "RA001129"})


def _register_identifier(authority: str | None, number: str | None) -> str | None:
    """The registry identifier behind a registration, if vante has a scheme for its authority.

    Raises `InvalidIdentifierError` for a number its scheme refuses.
    """
    if authority is None or number is None:
        return None
    if authority in _COMPANIES_HOUSE:
        return normalize_registry_identifier(f"gb-coh:{number}")
    if authority in _FRENCH_REGISTERS:
        return normalize_registry_identifier(f"fr-siren:{number}")
    court = COURT_CODES.get(authority)
    entry = re.fullmatch(r"([A-Za-z]+)\s*([0-9].*)", number.strip())  # `HRB 205072 B`
    if court is None or entry is None:
        return None
    return normalize_registry_identifier(f"de-register:{entry[1]}-{court}-{entry[2]}")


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


class _Relationship(BaseModel):
    links: dict[str, JsonValue] = {}


class _Record(BaseModel):
    """One LEI record, as much of it as the adapter reads."""

    lei: str = Field(alias="id")
    entity: _Entity = Field(validation_alias=AliasPath("attributes", "entity"))
    relationships: dict[str, _Relationship] = {}

    def parent_kinds(self) -> list[str]:
        """The kinds of parent the record reports, `direct` and `ultimate`.

        A reported parent links to its LEI record; a reporting exception, which says why the
        record names no parent, doesn't.
        """
        return [
            kind
            for kind in _PARENT_KINDS
            if "lei-record" in self.relationships.get(f"{kind}-parent", _Relationship()).links
        ]

    def organization(self) -> EntityRecord:
        """The Organization, with its LEI and, from a register vante knows, its number there.

        Raises `ValueError` for a record without a valid LEI.
        """
        entity = self.entity
        identifiers = [normalize_registry_identifier(f"lei:{self.lei}")]
        # A number vante can't read leaves the LEI to identify the Organization.
        with suppress(InvalidIdentifierError):
            number = _register_identifier(entity.registration_authority, entity.registered_as)
            if number is not None:
                identifiers.append(number)
        return EntityRecord(
            ref=self.lei,
            type=EntityType.ORGANIZATION,
            value=entity.name,
            identifiers=tuple(identifiers),
            attributes=entity.model_dump(exclude={"name"}, exclude_none=True),
        )


class GleifAdapter:
    """Searches GLEIF's LEI records by the name of an input Organization.

    The subject's best matches, `gleif.max_matches` of them, become Organizations of their own,
    never the subject: a name match says nothing about which company the analyst means. Each
    carries its LEI and, when a British, French or German register vante knows registered it, its
    number there as registry identifiers, so later runs reuse it (ADR-0035). A match's direct
    and ultimate parents become Organizations that `owns` it, one relation per parent with the
    kinds of parent it is. Every response goes into one JSON artifact.

    A subject whose search GLEIF won't answer is reported failed or rate limited. So is one with
    a match or a parent GLEIF won't give, keeping everything else found for it.
    """

    manifest = AdapterManifest(
        name="gleif",
        version=__version__,
        accepts=frozenset({EntityType.ORGANIZATION}),
        produces=frozenset({EntityType.ORGANIZATION}),
        scope=AdapterScope.PASSIVE,
        # One subject a run bounds its requests: a search and two parent reads for each of at
        # most 20 matches. At 60 a minute, each waiting at most 90 s to be retried
        # (`vante.adapters.http`), 41 requests take under 65 minutes.
        batch=False,
        timeout=timedelta(minutes=65),
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(self, context: RunContext[GleifSettings]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        search = _Search(SourceClient(context.http, pace=PACE), context.settings.max_matches)
        for subject in context.inputs:
            status = await search.run(subject.value)
            if status is not None:
                yield SubjectOutcomeRecord(subject=subject.id, status=status)
        for record in search.records():
            yield record
        if search.captured:
            yield _write_artifact(context.artifact_dir, search.captured)


class _Search:
    """The Organizations and parents a run finds, and every response it read."""

    def __init__(self, source: SourceClient, max_matches: int) -> None:
        self._source = source
        self._max_matches = max_matches
        self._organizations: dict[str, EntityRecord] = {}
        self._parents: dict[tuple[str, str], list[str]] = {}
        """The kinds of parent each (parent LEI, child LEI) pair is."""
        self.captured: list[dict[str, JsonValue]] = []

    async def run(self, name: str) -> SubjectStatus | None:
        """Search for `name` and read its matches' parents: the subject's outcome, if not ok."""
        params = {"filter[entity.legalName]": name, "page[size]": str(self._max_matches)}
        try:
            found = await self._read(LEI_RECORDS, params)
            if not isinstance(found, list):
                raise ValueError("GLEIF's search answered no list of records")
        except SourceError as error:
            return error.status
        except ValueError:
            return "failed"
        outcome = _Outcome()
        for match in self._add_matches(found[: self._max_matches], outcome):
            for kind in match.parent_kinds():
                await self._read_parent(match, kind, outcome)
        return outcome.status

    def _add_matches(self, found: list[object], outcome: "_Outcome") -> list[_Record]:
        """Add every match that can be read as an Organization, and return those matches.

        One that can't be read marks `outcome` failed.
        """
        matches: list[_Record] = []
        for raw in found:
            try:
                match = _Record.model_validate(raw)
                self._organizations.setdefault(match.lei, match.organization())
            except ValueError:
                outcome.failed()
                continue
            matches.append(match)
        return matches

    async def _read_parent(self, match: _Record, kind: str, outcome: "_Outcome") -> None:
        """Add the match's parent of this `kind` as an Organization that owns it."""
        try:
            # The record's own parent URL, never a host the response names.
            data = await self._read(f"{LEI_RECORDS}/{match.lei}/{kind}-parent")
            parent = _Record.model_validate(data)
            self._organizations.setdefault(parent.lei, parent.organization())
        except SourceError as error:
            outcome.gave_up(error)
            return
        except ValueError:
            outcome.failed()
            return
        kinds = self._parents.setdefault((parent.lei, match.lei), [])
        if kind not in kinds:
            kinds.append(kind)

    def records(self) -> list[ContractRecord]:
        relations = [
            RelationRecord(
                type=RelationType.OWNS,
                source=RefEndpoint(ref=parent),
                target=RefEndpoint(ref=child),
                attributes={"parent": list(kinds)},
            )
            for (parent, child), kinds in self._parents.items()
        ]
        return [*self._organizations.values(), *relations]

    async def _read(self, url: str, params: dict[str, str] | None = None) -> object:
        """The `data` of GLEIF's answer, captured for the artifact.

        Raises `SourceError` when GLEIF won't answer, and `ValueError` for an answer that is no
        JSON:API document.
        """
        reply = await self._source.send("GET", url, params=params, timeout=30)
        if not reply.is_success:
            raise SourceError(f"GET {url} answered {reply.status_code}")
        body = reply.json()
        self.captured.append({"url": str(reply.request.url), "response": body})
        if not isinstance(body, dict) or "data" not in body:
            raise ValueError(f"GET {url} answered without data")
        return body["data"]


class _Outcome:
    """A subject's outcome as its requests go wrong; a rate limit outweighs a failure."""

    def __init__(self) -> None:
        self.status: SubjectStatus | None = None

    def failed(self) -> None:
        self.status = self.status or "failed"

    def gave_up(self, error: SourceError) -> None:
        if self.status != "rate_limited":
            self.status = error.status


def _write_artifact(artifact_dir: Path, captured: list[dict[str, JsonValue]]) -> ArtifactRecord:
    content = (json.dumps(captured, indent=2, ensure_ascii=False) + "\n").encode()
    (artifact_dir / _ARTIFACT).write_bytes(content)
    return ArtifactRecord(
        path=_ARTIFACT, sha256=hashlib.sha256(content).hexdigest(), media_type="application/json"
    )
