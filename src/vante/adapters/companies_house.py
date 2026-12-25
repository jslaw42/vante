"""The native companies-house adapter: UK companies by organization name, officers by person."""

import hashlib
import json
import re
from collections.abc import AsyncIterator, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import count
from pathlib import Path

from pydantic import AliasPath, BaseModel, Field, JsonValue, ValidationError

from vante import __version__
from vante.adapters.base import (
    AdapterManifest,
    AdapterRunError,
    AdapterScope,
    InputEntity,
    RunContext,
)
from vante.adapters.http import RateLimitedError, SourceClient, SourceError
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
    SubjectStatus,
)

API_URL = "https://api.company-information.service.gov.uk"
"""The Companies House public data API."""

KEY_NAME = "companies_house"
"""The adapter key it needs, by its name in the global config."""

_ARTIFACT = "companies-house.json"


@dataclass(frozen=True)
class CompaniesHouseRunSettings:
    """What one run gets from the effective config: `companies_house.max_matches` and
    `max_people`, and the adapter key, `None` when no secret source has it (ADR-0014)."""

    max_matches: int
    max_people: int
    key: str | None = field(repr=False)


class CompaniesHouseAdapter:
    """Searches UK companies by an organization's name, or officers by a person's, and reads
    the top matches.

    For each company match it reads the company profile and every page of its officers,
    current and resigned. A company becomes an Organization with its `gb-coh` number; each officer a
    Person, or an Organization for a corporate officer, with its `gb-coh-officer` ID and an
    `officer_of` relation carrying the role and appointment dates (ADR-0035). The registry
    identifiers let reruns reuse the entities instead of adding new ones. Matches aren't
    linked to the subject: whether one is the same organization is the analyst's call.

    A Person's top matches each become a Person of their own, with their `gb-coh-officer` ID
    and month of birth, `officer_of` each company in their appointments, current and resigned.
    Only a match whose officer ID the subject already holds is the subject. The store keeps
    one relation per pair and would mix the dates of two roles, so several appointments at
    one company go into the relation's `appointments`, which a rerun doesn't update. The
    other officers of those companies aren't read. The search also returns corporate
    officers, which are left out. When it has more matches than were read, the subject's
    outcome carries the source's total, as `incomplete` if nothing else went wrong.

    Requests go one at a time through a `SourceClient`, which retries a rate limit; nothing
    else paces them (ADR-0030). A match, officer or appointment that can't be read is skipped
    and the subject reported `failed`, keeping what did arrive; a persistent rate limit
    reports it and every later subject `rate_limited`. A company without officers (404) has
    none to report. A rejected key fails the whole run. Every response, with its status, goes
    into one JSON artifact.
    """

    manifest = AdapterManifest(
        name="companies-house",
        version=__version__,
        accepts=frozenset({EntityType.ORGANIZATION, EntityType.PERSON}),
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
            if subject.type is EntityType.PERSON:
                records = api.people(subject, context.settings.max_people)
            else:
                records = api.companies(subject.value, context.settings.max_matches)
            try:
                async for record in records:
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


def _officer_id(appointments: str) -> str:
    """The officer ID in the link to an officer's appointments."""
    if not re.fullmatch(r"/officers/[A-Za-z0-9_-]+/appointments", appointments):
        raise SourceError("invalid officer appointments link")
    return appointments.removeprefix("/officers/").removesuffix("/appointments")


class _Role(BaseModel):
    officer_role: str = Field(min_length=1)
    appointed_on: str | None = None
    appointed_before: str | None = None
    resigned_on: str | None = None

    def attributes(self) -> dict[str, JsonValue]:
        dates = {
            "appointed_on": self.appointed_on,
            "appointed_before": self.appointed_before,
            "resigned_on": self.resigned_on,
        }
        return {"role": self.officer_role} | {k: v for k, v in dates.items() if v is not None}


def _officer_of(officer: str, company: str, attributes: dict[str, JsonValue]) -> RelationRecord:
    return RelationRecord(
        type=RelationType.OFFICER_OF,
        source=RefEndpoint(ref=officer),
        target=RefEndpoint(ref=company),
        attributes=attributes,
    )


class _Officer(_Role):
    name: str = Field(min_length=1)
    appointments: str = Field(validation_alias=AliasPath("links", "officer", "appointments"))

    def records(self, ref: str, company: str) -> tuple[EntityRecord, RelationRecord]:
        officer_id = _officer_id(self.appointments)
        corporate = self.officer_role.startswith("corporate-")
        officer = EntityRecord(
            ref=ref,
            type=EntityType.ORGANIZATION if corporate else EntityType.PERSON,
            value=self.name,
            identifiers=(f"gb-coh-officer:{officer_id}",),
        )
        return officer, _officer_of(ref, company, self.attributes())


class _OfficerMatch(BaseModel):
    """One result of the officer search."""

    appointments: str = Field(validation_alias=AliasPath("links", "self"))


class _MonthOfBirth(BaseModel):
    month: int = Field(ge=1, le=12)
    year: int = Field(ge=1000, le=9999)


class _Appointments(_Page):
    """One page of an officer's appointments, which also describes the officer."""

    name: str = Field(min_length=1)
    is_corporate_officer: bool = False
    date_of_birth: _MonthOfBirth | None = None

    def person(self, ref: str, officer_id: str) -> EntityRecord:
        born = self.date_of_birth
        return EntityRecord(
            ref=ref,
            type=EntityType.PERSON,
            value=self.name,
            identifiers=(f"gb-coh-officer:{officer_id}",),
            attributes={}
            if born is None
            else {"month_of_birth": f"{born.year:04}-{born.month:02}"},
        )


class _AppointedTo(_Match):
    company_name: str = Field(min_length=1)
    company_status: str | None = None

    def organization(self, ref: str) -> EntityRecord:
        return EntityRecord(
            ref=ref,
            type=EntityType.ORGANIZATION,
            value=self.company_name,
            identifiers=(f"gb-coh:{self.company_number}",),
            attributes=self.model_dump(include={"company_status"}, exclude_none=True),
        )


class _Appointment(_Role):
    appointed_to: _AppointedTo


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

    async def companies(self, name: str, limit: int) -> AsyncIterator[ContractRecord]:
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
        failed = False
        async for page in self.pages(_Page, path + "/officers", 100):
            for row in page.items:
                try:
                    officer = _Officer.model_validate(row)
                    records = officer.records(f"officer-{next(self.refs)}", company)
                except (ValidationError, SourceError):
                    failed = True
                    continue
                for record in records:
                    yield record
        if failed:
            raise SourceError("incomplete officer results")

    async def pages[P: _Page](self, model: type[P], path: str, size: int) -> AsyncIterator[P]:
        """Every page of the list at `path`, or none when the API has no such list (404)."""
        start = 0
        while True:
            page = await self.get(model, path, start_index=start, items_per_page=size)
            if page is None:
                if start:  # a later page vanished
                    raise SourceError(f"incomplete list {path}")
                return
            if page.start_index is not None and page.start_index != start:
                raise SourceError(f"unexpected page of {path}")
            yield page
            start += len(page.items)
            if page.total_results is None or start >= page.total_results:
                return
            if not page.items:
                raise SourceError(f"incomplete list {path}")

    async def people(self, subject: InputEntity, limit: int) -> AsyncIterator[ContractRecord]:
        """The top matches of an officer search, then the subject's outcome if there is one."""
        search = await self.get(_Page, "/search/officers", q=subject.value, items_per_page=limit)
        if search is None:
            return
        read = 0
        status: SubjectStatus | None = None
        for item in search.items[:limit]:
            try:
                officer_id = _officer_id(_OfficerMatch.model_validate(item).appointments)
                async for record in self.person(officer_id):
                    yield record
                read += 1
            except RateLimitedError as error:
                status = error.status
                break
            except (SourceError, ValidationError):
                status = "failed"
        total = search.total_results
        if total is not None and total <= read:
            total = None
        if total is not None and status is None:
            status = "incomplete"
        if status is not None:
            yield SubjectOutcomeRecord(subject=subject.id, status=status, total=total)

    async def person(self, officer_id: str) -> AsyncIterator[ContractRecord]:
        """One officer as a Person, their companies and roles; nothing for a corporate one."""
        ref: str | None = None
        appointments = _OfficerAppointments(self.refs)
        incomplete: SourceError | None = None
        try:
            async for page in self.pages(_Appointments, f"/officers/{officer_id}/appointments", 50):
                if page.is_corporate_officer:
                    return
                if ref is None:
                    ref = f"person-{next(self.refs)}"
                    yield page.person(ref, officer_id)
                for company in appointments.add(page.items):
                    yield company
        except SourceError as error:
            incomplete = error  # the pages that did arrive still count
        if ref is None:
            raise incomplete or SourceError(f"no appointments for the match {officer_id}")
        for relation in appointments.relations(ref):
            yield relation
        if incomplete is not None:
            raise incomplete
        if appointments.unreadable:
            raise SourceError("incomplete appointments")


class _OfficerAppointments:
    """One officer's appointments: the companies, each with every role held there."""

    def __init__(self, refs: Iterator[int]) -> None:
        self._refs = refs
        self._companies: dict[str, str] = {}
        self._roles: dict[str, list[dict[str, JsonValue]]] = {}
        self.unreadable = False
        """Whether an appointment was skipped because it can't be read."""

    def add(self, rows: Iterable[JsonValue]) -> Iterator[EntityRecord]:
        """Add a page's appointments; the companies that weren't named before."""
        for row in rows:
            try:
                appointment = _Appointment.model_validate(row)
                number = appointment.appointed_to.company_number
                if number not in self._companies:
                    company = f"company-{next(self._refs)}"
                    organization = appointment.appointed_to.organization(company)
                    self._companies[number] = company
                    yield organization
            except ValidationError:
                self.unreadable = True
                continue
            self._roles.setdefault(number, []).append(appointment.attributes())

    def relations(self, officer: str) -> Iterator[RelationRecord]:
        """The `officer_of` relation from the entity `officer` to each company."""
        for number, held in self._roles.items():
            attributes = held[0] if len(held) == 1 else {"appointments": list[JsonValue](held)}
            yield _officer_of(officer, self._companies[number], attributes)
