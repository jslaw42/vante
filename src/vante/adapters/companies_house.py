"""Look up UK companies and their officers by organization name."""

import hashlib
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import count

from pydantic import AliasPath, BaseModel, Field, JsonValue, ValidationError

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterRunError, RunContext, Scope
from vante.adapters.http import RateLimitedError, SourceClient, SourceError
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    RefEndpoint,
    RelationRecord,
    RelationType,
)

API = "https://api.company-information.service.gov.uk"


@dataclass(frozen=True)
class Lookup:
    """A run's settings: how many search matches to read, and the key from vante's secret
    sources (ADR-0014), `None` when none has it."""

    max_matches: int
    key: str | None = field(repr=False)


class CompaniesHouseAdapter:
    """Searches UK companies by an organization's name and reads the top matches.

    For each match it reads the company profile and every page of its officers, current and
    resigned. A company becomes an Organization with its `gb-coh` number; each officer a
    Person, or an Organization for a corporate officer, with its `gb-coh-officer` ID and an
    `officer_of` relation carrying the role and appointment dates (ADR-0035). The registry
    identifiers let reruns reuse the entities instead of adding new ones. Matches aren't
    linked to the subject: whether one is the same organization is the analyst's call.

    Requests go one at a time through a `SourceClient`, under the API's limit of 600 per
    5 minutes. A match or officer row that can't be read is skipped and the subject reported
    `failed`, keeping what did arrive; a persistent rate limit reports it and every later
    subject `rate_limited`. A rejected key fails the whole run. Every response goes into one
    JSON artifact.
    """

    manifest = AdapterManifest(
        name="companies-house",
        version=__version__,
        accepts=frozenset({EntityType.ORGANIZATION}),
        produces=frozenset({EntityType.ORGANIZATION, EntityType.PERSON}),
        scope=Scope.PASSIVE,
        batch=True,
        timeout=timedelta(hours=2),
        proxy=True,
        required_keys=frozenset({"companies_house"}),
    )

    async def run(self, context: RunContext[Lookup]) -> AsyncIterator[ContractRecord]:
        if context.settings.key in (None, ""):
            raise AdapterRunError("companies-house requires the companies_house key")
        yield self.manifest.header()
        source = _Registry(SourceClient(context.http), context.settings.key)
        for subject in context.inputs:
            try:
                async for record in source.lookup(subject.value, context.settings.max_matches):
                    yield record
            except SourceError as error:
                yield error.outcome(subject.id)
        path = "companies-house.json"
        content = json.dumps(source.responses, ensure_ascii=False).encode()
        (context.artifact_dir / path).write_bytes(content)
        yield ArtifactRecord(
            path=path, sha256=hashlib.sha256(content).hexdigest(), media_type="application/json"
        )


class _Match(BaseModel):
    company_number: str = Field(pattern=r"^[A-Za-z0-9]{8}$")


class _Profile(_Match):
    company_name: str = Field(min_length=1)
    company_status: str | None = None
    company_type: str | None = Field(None, validation_alias="type")
    jurisdiction: str | None = None
    date_of_creation: str | None = None
    date_of_cessation: str | None = None
    registered_office_address: dict[str, JsonValue] | None = None


class _Page(BaseModel):
    items: list[JsonValue]
    total_results: int | None = None
    start_index: int | None = None


class _Officer(BaseModel):
    name: str = Field(min_length=1)
    officer_role: str = Field(min_length=1)
    appointments: str = Field(validation_alias=AliasPath("links", "officer", "appointments"))
    appointed_on: str | None = None
    appointed_before: str | None = None
    resigned_on: str | None = None

    def records(self, ref: str, company: str) -> tuple[EntityRecord, RelationRecord]:
        link = re.fullmatch(r"/officers/([A-Za-z0-9_-]+)/appointments", self.appointments)
        if link is None:
            raise SourceError("invalid officer appointments link")
        corporate = self.officer_role.startswith("corporate-")
        officer = EntityRecord(
            ref=ref,
            type=EntityType.ORGANIZATION if corporate else EntityType.PERSON,
            value=self.name,
            identifiers=(f"gb-coh-officer:{link[1]}",),
        )
        dates = self.model_dump(exclude={"name", "officer_role", "appointments"}, exclude_none=True)
        return officer, RelationRecord(
            type=RelationType.OFFICER_OF,
            source=RefEndpoint(ref=ref),
            target=RefEndpoint(ref=company),
            attributes={"role": self.officer_role, **dates},
        )


class _Registry:
    """One run's authenticated requests, raw responses and batch-local refs."""

    def __init__(self, client: SourceClient, key: str) -> None:
        self.client = client
        self.auth = (key, "")
        self.responses: list[dict[str, object]] = []
        self.refs = count(1)

    async def get[T: BaseModel](self, model: type[T], path: str, **params: str | int) -> T:
        response = await self.client.send(
            "GET", API + path, auth=self.auth, params=params, timeout=10
        )
        if response.status_code == 401:
            raise AdapterRunError("Companies House refused the companies_house key")
        if not response.is_success:
            raise SourceError(f"HTTP {response.status_code}")
        try:
            body = response.json()
            self.responses.append({"path": path, "params": params, "body": body})
            return model.model_validate(body)
        except ValueError:
            raise SourceError("invalid Companies House response") from None

    async def lookup(self, name: str, limit: int) -> AsyncIterator[ContractRecord]:
        search = await self.get(_Page, "/search/companies", q=name, items_per_page=limit)
        failed = False
        for item in search.items[:limit]:
            try:
                number = _Match.model_validate(item).company_number
                async for record in self.company(number):
                    yield record
            except RateLimitedError:
                raise
            except (SourceError, ValidationError):
                failed = True
        if failed:
            raise SourceError("incomplete company results")

    async def company(self, number: str) -> AsyncIterator[ContractRecord]:
        path = f"/company/{number}"
        profile = await self.get(_Profile, path)
        if profile.company_number != number:
            raise SourceError("profile for another company")
        company = f"company-{next(self.refs)}"
        yield EntityRecord(
            ref=company,
            type=EntityType.ORGANIZATION,
            value=profile.company_name,
            identifiers=(f"gb-coh:{number}",),
            attributes=profile.model_dump(
                exclude={"company_number", "company_name"}, exclude_none=True
            ),
        )
        start = 0
        failed = False
        while True:
            page = await self.get(_Page, path + "/officers", start_index=start, items_per_page=100)
            if page.start_index is not None and page.start_index != start:
                raise SourceError("unexpected officer page")
            for row in page.items:
                try:
                    officer = _Officer.model_validate(row)
                    records = officer.records(f"officer-{next(self.refs)}", company)
                except (ValidationError, SourceError):
                    failed = True
                    continue
                for record in records:
                    yield record
            start += len(page.items)
            if page.total_results is None or start >= page.total_results:
                break
            if not page.items:
                raise SourceError("incomplete officer list")
        if failed:
            raise SourceError("incomplete officer results")
