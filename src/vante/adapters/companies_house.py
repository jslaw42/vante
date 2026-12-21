"""The native companies-house adapter: UK companies and their officers by organization name."""

import hashlib
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import count
from pathlib import Path

from pydantic import AliasPath, BaseModel, Field, JsonValue, ValidationError

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterRunError, AdapterScope, RunContext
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

API_URL = "https://api.company-information.service.gov.uk"
"""The Companies House public data API."""

KEY_NAME = "companies_house"
"""The adapter key it needs, by its name in the global config."""

_ARTIFACT = "companies-house.json"


@dataclass(frozen=True)
class CompaniesHouseRunSettings:
    """What one run gets from the effective config: `companies_house.max_matches` and the
    adapter key, `None` when no secret source has it (ADR-0014)."""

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

    Requests go one at a time through a `SourceClient`, which retries a rate limit; nothing
    else paces them (ADR-0030). A match or officer row that can't be read is skipped and the
    subject reported `failed`, keeping what did arrive; a persistent rate limit reports it
    and every later subject `rate_limited`. A company without officers (404) has none to
    report. A rejected key fails the whole run. Every response, with its status, goes into
    one JSON artifact.
    """

    manifest = AdapterManifest(
        name="companies-house",
        version=__version__,
        accepts=frozenset({EntityType.ORGANIZATION}),
        produces=frozenset({EntityType.ORGANIZATION, EntityType.PERSON}),
        scope=AdapterScope.PASSIVE,
        batch=True,
        timeout=timedelta(hours=2),
        proxy=True,
        required_keys=frozenset({KEY_NAME}),
    )

    async def run(
        self, context: RunContext[CompaniesHouseRunSettings]
    ) -> AsyncIterator[ContractRecord]:
        key = context.settings.key
        if key is None or key == "":
            raise AdapterRunError(f"companies-house requires the {KEY_NAME} key")
        yield self.manifest.header()
        api = _CompaniesHouseApi(SourceClient(context.http), key)
        for subject in context.inputs:
            try:
                async for record in api.lookup(subject.value, context.settings.max_matches):
                    yield record
            except SourceError as error:
                yield error.outcome(subject.id)
        yield _write_artifact(context.artifact_dir, api.responses)


def _write_artifact(artifact_dir: Path, capture: list[dict[str, object]]) -> ArtifactRecord:
    content = (json.dumps(capture, indent=2, ensure_ascii=False) + "\n").encode()
    (artifact_dir / _ARTIFACT).write_bytes(content)
    return ArtifactRecord(
        sha256=hashlib.sha256(content).hexdigest(), path=_ARTIFACT, media_type="application/json"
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
    items: list[JsonValue] = []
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


class _CompaniesHouseApi:
    """One run's authenticated requests, the responses they got and batch-local refs."""

    def __init__(self, client: SourceClient, key: str) -> None:
        self.client = client
        self.auth = (key, "")
        self.responses: list[dict[str, object]] = []
        self.refs = count(1)

    async def get[T: BaseModel](self, model: type[T], path: str, **params: str | int) -> T | None:
        """The answer to a GET of `path`, or `None` when the API has no such record (404)."""
        response = await self.client.send(
            "GET", API_URL + path, auth=self.auth, params=params, timeout=10
        )
        try:
            body: object = response.json()
        except ValueError:
            body = None
        self.responses.append(
            {"path": path, "params": params, "status": response.status_code, "body": body}
        )
        if response.status_code == 401:
            raise AdapterRunError(f"Companies House refused the {KEY_NAME} key")
        if response.status_code == 404:
            return None
        if not response.is_success:
            raise SourceError(f"GET {path} answered {response.status_code}")
        try:
            return model.model_validate(body)
        except ValidationError:
            raise SourceError(f"GET {path} answered something unexpected") from None

    async def lookup(self, name: str, limit: int) -> AsyncIterator[ContractRecord]:
        search = await self.get(_Page, "/search/companies", q=name, items_per_page=limit)
        failed = False
        for item in [] if search is None else search.items[:limit]:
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
        if profile is None:
            raise SourceError(f"no profile for the match {number}")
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
            if page is None:
                if start:  # a later page vanished
                    raise SourceError("incomplete officer list")
                break  # no officers on record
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
